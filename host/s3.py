"""Minimal S3-compatible client (AWS Signature V4): streamed PUT, multipart, GET with Range, DELETE and presigned GET. Stdlib only."""
import hashlib
import hmac
import http.client
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

MAX_EXPIRES = 604800  # SigV4 presigned URLs: at most 7 days
CHUNK = 1024 * 1024
UNSIGNED = "UNSIGNED-PAYLOAD"


class S3Error(Exception):
    def __init__(self, message="", status=None):
        super().__init__(message)
        self.status = status
        self.headers = {}


def _enc(value, safe="-_.~"):
    return quote(value, safe=safe)


def object_key(storage, filename):
    return (storage.get("prefix") or "") + filename


def _location(storage, key):
    """Returns (scheme, host, canonical_path)."""
    parts = urlsplit(storage["endpoint"])
    encoded_key = "/".join(_enc(segment) for segment in key.split("/"))
    if storage.get("addressing", "path") == "virtual":
        return parts.scheme, f"{storage['bucket']}.{parts.netloc}", f"/{encoded_key}"
    return parts.scheme, parts.netloc, f"/{_enc(storage['bucket'])}/{encoded_key}"


def _signing_key(secret, day, region):
    key = hmac.new(("AWS4" + secret).encode(), day.encode(), hashlib.sha256).digest()
    for part in (region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def _sign(storage, canonical_request, amz_date):
    day = amz_date[:8]
    region = storage.get("region") or "auto"
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()])
    signature = hmac.new(_signing_key(storage["secret_access_key"], day, region), to_sign.encode(), hashlib.sha256).hexdigest()
    return scope, signature


def _amz_date(now):
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def presign_get(storage, key, *, now=None, expires=None):
    now = now or datetime.now(timezone.utc)
    if expires is None:
        expires = int(storage.get("url_expiry_days", 7) * 86400)
    expires = min(int(expires), MAX_EXPIRES)
    scheme, host, path = _location(storage, key)
    amz_date = _amz_date(now)
    region = storage.get("region") or "auto"
    credential = f"{storage['access_key_id']}/{amz_date[:8]}/{region}/s3/aws4_request"
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": credential,
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    query = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(params.items()))
    canonical = "\n".join(["GET", path, query, f"host:{host}", "", "host", UNSIGNED])
    _, signature = _sign(storage, canonical, amz_date)
    return f"{scheme}://{host}{path}?{query}&X-Amz-Signature={signature}"


def _canonical_query(query):
    return "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(query.items()))


def _send_body(conn, body, size):
    if body is None:
        return
    if isinstance(body, (bytes, bytearray)):
        conn.send(bytes(body))
    elif hasattr(body, "read"):
        remaining = size
        while remaining > 0:
            chunk = body.read(min(CHUNK, remaining))
            if not chunk:
                break
            conn.send(chunk)
            remaining -= len(chunk)
    else:
        for chunk in body:
            conn.send(chunk)


def _request(storage, method, key, *, query=None, headers=None, body=None, size=0, now=None, connect=None, timeout=60):
    """Sends a signed request (payload UNSIGNED-PAYLOAD). Returns (conn, response); the caller closes conn.

    `headers` are sent but not signed (SignedHeaders stays host;x-amz-content-sha256;x-amz-date)."""
    now = now or datetime.now(timezone.utc)
    scheme, host, url_path = _location(storage, key)
    if connect is None:
        connect = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    amz_date = _amz_date(now)
    canonical_query = _canonical_query(query or {})
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical = "\n".join([
        method, url_path, canonical_query,
        f"host:{host}", f"x-amz-content-sha256:{UNSIGNED}", f"x-amz-date:{amz_date}", "",
        signed_headers, UNSIGNED,
    ])
    scope, signature = _sign(storage, canonical, amz_date)

    conn = connect(host, timeout=timeout)
    try:
        conn.putrequest(method, url_path + (f"?{canonical_query}" if canonical_query else ""),
                        skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host)
        conn.putheader("x-amz-date", amz_date)
        conn.putheader("x-amz-content-sha256", UNSIGNED)
        if body is not None or method in ("PUT", "POST"):
            conn.putheader("Content-Length", str(size))
        for name, value in (headers or {}).items():
            conn.putheader(name, value)
        conn.putheader("Authorization", f"AWS4-HMAC-SHA256 Credential={storage['access_key_id']}/{scope}, "
                                        f"SignedHeaders={signed_headers}, Signature={signature}")
        conn.endheaders()
        _send_body(conn, body, size)
        return conn, conn.getresponse()
    except BaseException:
        conn.close()
        raise


def _error(status, body):
    return S3Error(f"HTTP {status}: {body[:300].decode('utf-8', 'replace')}", status)


def _call(storage, method, key, *, ok=None, **kwargs):
    """Runs a request to completion. Returns (status, headers, body); raises S3Error unless 2xx or status in `ok`."""
    conn, resp = _request(storage, method, key, **kwargs)
    try:
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        if not (200 <= resp.status < 300 or resp.status in (ok or ())):
            raise _error(resp.status, body)
        return resp.status, headers, body
    finally:
        conn.close()


def put_object(storage, key, path, *, now=None, connect=None, timeout=60, content_type=None):
    headers = {"Content-Type": content_type} if content_type else None
    with open(path, "rb") as f:
        _call(storage, "PUT", key, headers=headers, body=f, size=os.path.getsize(path),
              now=now, connect=connect, timeout=timeout)


def create_multipart(storage, key, *, now=None, connect=None, timeout=60):
    _, _, body = _call(storage, "POST", key, query={"uploads": ""}, now=now, connect=connect, timeout=timeout)
    match = re.search(rb"<UploadId>([^<]+)</UploadId>", body)
    if not match:
        raise S3Error(f"resposta sem UploadId: {body[:300].decode('utf-8', 'replace')}")
    return match.group(1).decode()


def upload_part(storage, key, upload_id, part_number, body, size, *, now=None, connect=None, timeout=60):
    _, headers, _ = _call(storage, "PUT", key, query={"partNumber": str(part_number), "uploadId": upload_id},
                          body=body, size=size, now=now, connect=connect, timeout=timeout)
    etag = headers.get("etag")
    if not etag:
        raise S3Error("resposta sem ETag")
    return etag


def complete_multipart(storage, key, upload_id, parts, *, now=None, connect=None, timeout=60):
    xml = "<CompleteMultipartUpload>" + "".join(
        f"<Part><PartNumber>{number}</PartNumber><ETag>{escape(etag)}</ETag></Part>"
        for number, etag in sorted(parts)
    ) + "</CompleteMultipartUpload>"
    payload = xml.encode()
    _, _, body = _call(storage, "POST", key, query={"uploadId": upload_id}, body=payload, size=len(payload),
                       headers={"Content-Type": "application/xml"}, now=now, connect=connect, timeout=timeout)
    if b"<Error>" in body:  # S3 may answer 200 and fail in the body
        raise S3Error(f"HTTP 200: {body[:300].decode('utf-8', 'replace')}", 200)


def abort_multipart(storage, key, upload_id, *, now=None, connect=None, timeout=60):
    _call(storage, "DELETE", key, query={"uploadId": upload_id}, now=now, connect=connect, timeout=timeout)


def delete_object(storage, key, *, now=None, connect=None, timeout=60):
    _call(storage, "DELETE", key, ok=(404,), now=now, connect=connect, timeout=timeout)


class S3Response:
    """Open response of get_object: status, headers (lowercase names), iter() over the body, close()."""

    def __init__(self, conn, resp):
        self._conn, self._resp = conn, resp
        self.status = resp.status
        self.headers = {k.lower(): v for k, v in resp.getheaders()}

    def iter(self, chunk=1 << 20):
        while True:
            data = self._resp.read(chunk)
            if not data:
                return
            yield data

    def close(self):
        self._conn.close()


def get_object(storage, key, *, range_header=None, now=None, connect=None, timeout=60):
    headers = {"Range": range_header} if range_header else None
    conn, resp = _request(storage, "GET", key, headers=headers, now=now, connect=connect, timeout=timeout)
    if not 200 <= resp.status < 300:
        try:
            error = _error(resp.status, resp.read())
            error.headers = {k.lower(): v for k, v in resp.getheaders()}
            raise error
        finally:
            conn.close()
    return S3Response(conn, resp)
