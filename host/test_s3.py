import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import s3

AWS_EXAMPLE = {
    "endpoint": "https://s3.amazonaws.com", "region": "us-east-1", "bucket": "examplebucket",
    "access_key_id": "AKIAIOSFODNN7EXAMPLE", "secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "addressing": "virtual",
}
MINIO = {
    "endpoint": "http://minio.local:9000", "region": "auto", "bucket": "bucket",
    "access_key_id": "minio", "secret_access_key": "minio-secret", "prefix": "meet/", "url_expiry_days": 7,
}
NOW = datetime(2013, 5, 24, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status, self._body, self._headers = status, body, headers or {}
        self._io = io.BytesIO(body)

    def read(self, amt=None):
        return self._io.read() if amt is None else self._io.read(amt)

    def getheaders(self):
        return list(self._headers.items())


class FakeConnection:
    instances = []

    def __init__(self, netloc, timeout=None):
        self.netloc, self.headers, self.body, self.status = netloc, {}, b"", 200
        FakeConnection.instances.append(self)

    def putrequest(self, method, path, **kwargs):
        self.method, self.path = method, path

    def putheader(self, name, value):
        self.headers[name] = value

    def endheaders(self):
        pass

    def send(self, data):
        self.body += data

    def getresponse(self):
        return FakeResponse(self.status, b"<Error>AccessDenied</Error>" if self.status >= 300 else b"")

    def close(self):
        pass


class S3Test(unittest.TestCase):
    def test_presign_matches_aws_example(self):
        url = s3.presign_get(AWS_EXAMPLE, "test.txt", now=NOW, expires=86400)
        parsed = urlparse(url)
        self.assertEqual(parsed.netloc, "examplebucket.s3.amazonaws.com")
        self.assertEqual(parsed.path, "/test.txt")
        q = parse_qs(parsed.query)
        self.assertEqual(q["X-Amz-Credential"], ["AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request"])
        self.assertEqual(q["X-Amz-Signature"], ["aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"])

    def test_path_addressing_url(self):
        url = s3.presign_get(MINIO, s3.object_key(MINIO, "x.txt"), now=NOW)
        self.assertTrue(url.startswith("http://minio.local:9000/bucket/meet/x.txt?"), url)
        self.assertEqual(parse_qs(urlparse(url).query)["X-Amz-Expires"], ["604800"])

    def test_key_with_spaces_and_accents(self):
        url = s3.presign_get(MINIO, s3.object_key(MINIO, "Reunião (2).mov"), now=NOW)
        self.assertIn("/bucket/meet/Reuni%C3%A3o%20%282%29.mov?", url)

    def test_expiry_capped_at_7_days(self):
        url = s3.presign_get({**MINIO, "url_expiry_days": 30}, "k", now=NOW)
        self.assertEqual(parse_qs(urlparse(url).query)["X-Amz-Expires"], ["604800"])

    def test_put_sends_streamed_body_and_headers(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.m4a"
            f.write_bytes(b"x" * 200_000)
            FakeConnection.instances.clear()
            s3.put_object(MINIO, "meet/Reunião (2).m4a", str(f), now=NOW, connect=FakeConnection)
        c = FakeConnection.instances[0]
        self.assertEqual((c.netloc, c.method), ("minio.local:9000", "PUT"))
        self.assertEqual(c.path, "/bucket/meet/Reuni%C3%A3o%20%282%29.m4a")
        self.assertEqual(c.body, b"x" * 200_000)
        self.assertEqual(c.headers["Content-Length"], "200000")
        self.assertEqual(c.headers["x-amz-content-sha256"], "UNSIGNED-PAYLOAD")
        self.assertEqual(c.headers["Host"], "minio.local:9000")
        self.assertTrue(c.headers["Authorization"].startswith(
            "AWS4-HMAC-SHA256 Credential=minio/20130524/auto/s3/aws4_request, "
            "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="))

    def test_put_error_raises(self):
        class Denied(FakeConnection):
            def getresponse(self):
                return FakeResponse(403, b"<Error>AccessDenied</Error>")

        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a"
            f.write_bytes(b"1")
            with self.assertRaisesRegex(s3.S3Error, "HTTP 403: <Error>AccessDenied"):
                s3.put_object(MINIO, "k", str(f), now=NOW, connect=Denied)


class ScriptedConnection(FakeConnection):
    """Records the request and answers with a scripted status/body/headers."""
    reply = (200, b"", {})
    closed = False

    def putrequest(self, method, path, **kwargs):
        super().putrequest(method, path, **kwargs)
        self.order = []

    def putheader(self, name, value):
        super().putheader(name, value)
        self.order.append(name)

    def getresponse(self):
        status, body, headers = self.reply
        return FakeResponse(status, body, headers)

    def close(self):
        self.closed = True


def scripted(status=200, body=b"", headers=None):
    ScriptedConnection.instances.clear()
    return type("C", (ScriptedConnection,), {"reply": (status, body, headers or {})})


def signed_headers(conn):
    auth = conn.headers["Authorization"]
    return auth.split("SignedHeaders=")[1].split(",")[0]


class MultipartTest(unittest.TestCase):
    def test_create_multipart_parses_upload_id(self):
        conn = scripted(200, b"<InitiateMultipartUploadResult><UploadId>abc</UploadId></InitiateMultipartUploadResult>")
        upload_id = s3.create_multipart(MINIO, "meet/k.mov", now=NOW, connect=conn)
        self.assertEqual(upload_id, "abc")
        c = FakeConnection.instances[0]
        self.assertEqual((c.method, c.path), ("POST", "/bucket/meet/k.mov?uploads="))
        self.assertEqual(c.headers["x-amz-content-sha256"], "UNSIGNED-PAYLOAD")
        self.assertEqual(signed_headers(c), "host;x-amz-content-sha256;x-amz-date")
        self.assertTrue(c.closed)

    def test_create_multipart_without_upload_id_raises(self):
        with self.assertRaises(s3.S3Error):
            s3.create_multipart(MINIO, "k", now=NOW, connect=scripted(200, b"<x/>"))

    def test_upload_part_streams_and_returns_etag(self):
        conn = scripted(200, b"", {"ETag": '"etag3"'})
        chunks = [b"a" * 10, b"b" * 5, b"c" * 7]
        etag = s3.upload_part(MINIO, "k", "abc", 3, iter(chunks), 22, now=NOW, connect=conn)
        self.assertEqual(etag, '"etag3"')
        c = FakeConnection.instances[0]
        self.assertEqual((c.method, c.path), ("PUT", "/bucket/k?partNumber=3&uploadId=abc"))
        self.assertEqual(c.headers["Content-Length"], "22")
        self.assertEqual(c.body, b"".join(chunks))

    def test_upload_part_accepts_file_object(self):
        conn = scripted(200, b"", {"ETag": '"e"'})
        s3.upload_part(MINIO, "k", "u/id+x", 1, io.BytesIO(b"z" * 3_000_000), 3_000_000, now=NOW, connect=conn)
        c = FakeConnection.instances[0]
        self.assertEqual(c.path, "/bucket/k?partNumber=1&uploadId=u%2Fid%2Bx")
        self.assertEqual(len(c.body), 3_000_000)

    def test_upload_part_error_raises(self):
        with self.assertRaisesRegex(s3.S3Error, "HTTP 500"):
            s3.upload_part(MINIO, "k", "abc", 1, [b"x"], 1, now=NOW, connect=scripted(500, b"boom"))

    def test_upload_part_without_etag_raises(self):
        with self.assertRaises(s3.S3Error):
            s3.upload_part(MINIO, "k", "abc", 1, [b"x"], 1, now=NOW, connect=scripted(200))

    def test_complete_sends_ordered_xml(self):
        conn = scripted(200, b"<CompleteMultipartUploadResult/>")
        s3.complete_multipart(MINIO, "k", "abc", [(2, '"b"'), (1, '"a"')], now=NOW, connect=conn)
        c = FakeConnection.instances[0]
        self.assertEqual((c.method, c.path), ("POST", "/bucket/k?uploadId=abc"))
        self.assertEqual(c.body, (
            b"<CompleteMultipartUpload>"
            b'<Part><PartNumber>1</PartNumber><ETag>"a"</ETag></Part>'
            b'<Part><PartNumber>2</PartNumber><ETag>"b"</ETag></Part>'
            b"</CompleteMultipartUpload>"))
        self.assertEqual(c.headers["Content-Length"], str(len(c.body)))

    def test_complete_200_with_error_body_raises(self):
        conn = scripted(200, b"<Error><Code>InternalError</Code></Error>")
        with self.assertRaisesRegex(s3.S3Error, "InternalError"):
            s3.complete_multipart(MINIO, "k", "abc", [(1, '"a"')], now=NOW, connect=conn)

    def test_complete_http_error_raises(self):
        with self.assertRaisesRegex(s3.S3Error, "HTTP 400"):
            s3.complete_multipart(MINIO, "k", "abc", [(1, '"a"')], now=NOW, connect=scripted(400, b"<Error/>"))

    def test_abort_multipart(self):
        s3.abort_multipart(MINIO, "k", "abc", now=NOW, connect=scripted(204))
        c = FakeConnection.instances[0]
        self.assertEqual((c.method, c.path), ("DELETE", "/bucket/k?uploadId=abc"))

    def test_query_signature_matches_known_vector(self):
        # Computed with botocore S3SigV4Auth (payload UNSIGNED-PAYLOAD) for POST /bucket/meet/k.mov?uploads
        conn = scripted(200, b"<UploadId>abc</UploadId>")
        s3.create_multipart(MINIO, "meet/k.mov", now=NOW, connect=conn)
        auth = FakeConnection.instances[0].headers["Authorization"]
        self.assertEqual(auth, (
            "AWS4-HMAC-SHA256 Credential=minio/20130524/auto/s3/aws4_request, "
            "SignedHeaders=host;x-amz-content-sha256;x-amz-date, "
            "Signature=1e834a4d0d42d686a87d5d3f6bb28550a56b7c9cfe280902b15115c602957d96"))


class ObjectTest(unittest.TestCase):
    def test_get_object_range(self):
        headers = {"Content-Range": "bytes 0-99/1000", "Content-Length": "100", "ETag": '"e"'}
        conn = scripted(206, b"x" * 100, headers)
        r = s3.get_object(MINIO, "k", range_header="bytes=0-99", now=NOW, connect=conn)
        c = FakeConnection.instances[0]
        self.assertEqual((c.method, c.path), ("GET", "/bucket/k"))
        self.assertEqual(c.headers["Range"], "bytes=0-99")
        self.assertEqual(signed_headers(c), "host;x-amz-content-sha256;x-amz-date")
        self.assertEqual(r.status, 206)
        self.assertEqual(r.headers["content-range"], "bytes 0-99/1000")
        self.assertEqual(r.headers["content-length"], "100")
        self.assertEqual(b"".join(r.iter(chunk=30)), b"x" * 100)
        r.close()
        self.assertTrue(c.closed)

    def test_get_object_without_range(self):
        r = s3.get_object(MINIO, "k", now=NOW, connect=scripted(200, b"hi"))
        self.assertNotIn("Range", FakeConnection.instances[0].headers)
        self.assertEqual(r.status, 200)
        self.assertEqual(b"".join(r.iter()), b"hi")
        r.close()

    def test_get_object_missing_raises_and_closes(self):
        conn = scripted(404, b"<Error>NoSuchKey</Error>")
        with self.assertRaisesRegex(s3.S3Error, "HTTP 404") as ctx:
            s3.get_object(MINIO, "k", now=NOW, connect=conn)
        self.assertEqual(ctx.exception.status, 404)
        self.assertTrue(FakeConnection.instances[0].closed)

    def test_delete_object(self):
        s3.delete_object(MINIO, "k", now=NOW, connect=scripted(204))
        c = FakeConnection.instances[0]
        self.assertEqual((c.method, c.path), ("DELETE", "/bucket/k"))

    def test_delete_object_404_ok(self):
        s3.delete_object(MINIO, "k", now=NOW, connect=scripted(404, b"<Error/>"))

    def test_delete_object_error_raises(self):
        with self.assertRaisesRegex(s3.S3Error, "HTTP 403"):
            s3.delete_object(MINIO, "k", now=NOW, connect=scripted(403, b"<Error/>"))

    def test_put_object_content_type(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.txt"
            f.write_bytes(b"1")
            s3.put_object(MINIO, "k", str(f), now=NOW, connect=scripted(200), content_type="text/plain")
        c = FakeConnection.instances[0]
        self.assertEqual(c.headers["Content-Type"], "text/plain")
        self.assertEqual(signed_headers(c), "host;x-amz-content-sha256;x-amz-date")


if __name__ == "__main__":
    unittest.main()
