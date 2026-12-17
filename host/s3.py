"""Minimal S3-compatible client (AWS Signature V4): streamed PUT and presigned GET. Stdlib only."""
import hashlib
import hmac
import http.client
import os
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

MAX_EXPIRES = 604800  # SigV4 presigned URLs: at most 7 days
CHUNK = 1024 * 1024
UNSIGNED = "UNSIGNED-PAYLOAD"


class S3Error(Exception):
    pass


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


def put_object(storage, key, path, *, now=None, connect=None, timeout=60):
    now = now or datetime.now(timezone.utc)
    scheme, host, url_path = _location(storage, key)
    if connect is None:
        connect = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    amz_date = _amz_date(now)
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical = "\n".join([
        "PUT", url_path, "",
        f"host:{host}", f"x-amz-content-sha256:{UNSIGNED}", f"x-amz-date:{amz_date}", "",
        signed_headers, UNSIGNED,
    ])
    scope, signature = _sign(storage, canonical, amz_date)
    size = os.path.getsize(path)

    conn = connect(host, timeout=timeout)
    try:
        conn.putrequest("PUT", url_path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host)
        conn.putheader("x-amz-date", amz_date)
        conn.putheader("x-amz-content-sha256", UNSIGNED)
        conn.putheader("Content-Length", str(size))
        conn.putheader("Authorization", f"AWS4-HMAC-SHA256 Credential={storage['access_key_id']}/{scope}, "
                                        f"SignedHeaders={signed_headers}, Signature={signature}")
        conn.endheaders()
        with open(path, "rb") as f:
            while chunk := f.read(CHUNK):
                conn.send(chunk)
        resp = conn.getresponse()
        body = resp.read()
        if not 200 <= resp.status < 300:
            raise S3Error(f"HTTP {resp.status}: {body[:300].decode('utf-8', 'replace')}")
    finally:
        conn.close()
