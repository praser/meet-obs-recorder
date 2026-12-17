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
    def __init__(self, status, body=b""):
        self.status, self._body = status, body

    def read(self):
        return self._body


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


if __name__ == "__main__":
    unittest.main()
