import re

import pytest
from cryptography.fernet import Fernet

from meetcloud import config, db


@pytest.fixture
def settings(tmp_path):
    return config.Settings(
        BASE_URL="http://testserver",
        DB_PATH=str(tmp_path / "meet.db"),
        DATA_KEY=Fernet.generate_key().decode(),
        LINK_KEY="test-link-key-0123456789abcdef0123456789",
        RESEND_API_KEY="re_test",
        MAIL_FROM="Meet <meet@rocketcode.sh>",
        S3_ENDPOINT="http://s3.test",
        S3_BUCKET="meet",
        S3_ACCESS_KEY_ID="AKIATEST",
        S3_SECRET_ACCESS_KEY="secret",
        STT_URL="http://stt.test/v1/audio/transcriptions",
        STT_MODEL="test-model",
        STT_API_KEY="stt-key",
        TMP_DIR=str(tmp_path / "tmp"),
        SECURE_COOKIES=False,
    )


@pytest.fixture
def conn(settings):
    connection = db.connect(settings.DB_PATH)
    db.migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def outbox_mail():
    """List of 'sent' e-mails; a mailer under test appends dicts to it."""
    return []


class _Response:
    def __init__(self, status, headers, data):
        self.status, self.headers, self._data = status, headers, data

    def iter(self, chunk=1 << 20):
        for i in range(0, len(self._data), chunk):
            yield self._data[i:i + chunk]

    def close(self):
        pass


class FakeS3:
    """In-memory stand-in for host/s3.py: same function signatures, objects kept in a dict."""

    def __init__(self):
        import s3 as real

        self.S3Error = real.S3Error
        self.object_key = real.object_key
        self.objects = {}
        self.content_types = {}
        self.multiparts = {}
        self._next = 0

    def put_object(self, storage, key, path, *, content_type=None, now=None, connect=None, timeout=60):
        with open(path, "rb") as f:
            self.objects[key] = f.read()
        self.content_types[key] = content_type

    def create_multipart(self, storage, key, *, now=None, connect=None, timeout=60):
        self._next += 1
        upload_id = f"upload-{self._next}"
        self.multiparts[upload_id] = {"key": key, "parts": {}}
        return upload_id

    def _upload(self, key, upload_id):
        upload = self.multiparts.get(upload_id)
        if upload is None or upload["key"] != key:
            raise self.S3Error("HTTP 404: NoSuchUpload")
        return upload

    def upload_part(self, storage, key, upload_id, part_number, body, size, *, now=None, connect=None, timeout=60):
        upload = self._upload(key, upload_id)
        data = bytes(body) if isinstance(body, (bytes, bytearray)) else body.read(size)
        upload["parts"][part_number] = data
        return f'"etag-{part_number}-{len(data)}"'

    def complete_multipart(self, storage, key, upload_id, parts, *, now=None, connect=None, timeout=60):
        upload = self._upload(key, upload_id)
        data = b""
        for number, etag in sorted(parts):
            part = upload["parts"].get(number)
            if part is None or etag != f'"etag-{number}-{len(part)}"':
                raise self.S3Error(f"HTTP 400: InvalidPart {number}")
            data += part
        self.objects[key] = data
        del self.multiparts[upload_id]

    def abort_multipart(self, storage, key, upload_id, *, now=None, connect=None, timeout=60):
        self.multiparts.pop(upload_id, None)

    def delete_object(self, storage, key, *, now=None, connect=None, timeout=60):
        self.objects.pop(key, None)
        self.content_types.pop(key, None)

    def get_object(self, storage, key, *, range_header=None, now=None, connect=None, timeout=60):
        if key not in self.objects:
            raise self.S3Error("HTTP 404: NoSuchKey", 404)
        data = self.objects[key]
        total = len(data)
        headers = {"content-length": str(total), "accept-ranges": "bytes"}
        if self.content_types.get(key):
            headers["content-type"] = self.content_types[key]
        status = 200
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match or not (match.group(1) or match.group(2)):
                raise self.S3Error("HTTP 416: InvalidRange", 416)
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else total - 1
            else:
                start, end = max(total - int(match.group(2)), 0), total - 1
            end = min(end, total - 1)
            if start >= total or start > end:
                error = self.S3Error("HTTP 416: InvalidRange", 416)
                error.headers = {"content-range": f"bytes */{total}"}
                raise error
            data = data[start:end + 1]
            status = 206
            headers["content-range"] = f"bytes {start}-{end}/{total}"
            headers["content-length"] = str(len(data))
        return _Response(status, headers, data)

    def presign_get(self, storage, key, *, now=None, expires=None):
        return f"http://s3.test/{key}?expires={expires}"


@pytest.fixture
def fake_s3():
    return FakeS3()
