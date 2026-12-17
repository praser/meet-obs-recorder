"""Integration test against a real S3 endpoint. Skipped unless MEET_S3_LIVE holds a storage JSON.

  docker run -d --rm -p 127.0.0.1:19000:8333 chrislusf/seaweedfs server -s3
  MEET_S3_LIVE='{"endpoint":"http://127.0.0.1:19000","bucket":"t","region":"us-east-1",
                 "access_key_id":"...","secret_access_key":"..."}' python3 -m unittest host/test_s3_live.py
"""
import io
import json
import os
import unittest

import s3

STORAGE = json.loads(os.environ["MEET_S3_LIVE"]) if os.environ.get("MEET_S3_LIVE") else None
MIN_PART = 5 * 1024 * 1024


@unittest.skipUnless(STORAGE, "MEET_S3_LIVE not set")
class LiveTest(unittest.TestCase):
    def test_multipart_range_delete(self):
        key = "live-test/multipart.bin"
        part1 = bytes(range(256)) * (MIN_PART // 256)
        part2 = b"Z"
        upload_id = s3.create_multipart(STORAGE, key)
        try:
            e1 = s3.upload_part(STORAGE, key, upload_id, 1, io.BytesIO(part1), len(part1))
            e2 = s3.upload_part(STORAGE, key, upload_id, 2, [part2], len(part2))
            s3.complete_multipart(STORAGE, key, upload_id, [(2, e2), (1, e1)])
        except BaseException:
            s3.abort_multipart(STORAGE, key, upload_id)
            raise
        try:
            r = s3.get_object(STORAGE, key, range_header="bytes=0-99")
            try:
                self.assertEqual(r.status, 206)
                self.assertEqual(b"".join(r.iter()), part1[:100])
            finally:
                r.close()
            r = s3.get_object(STORAGE, key)
            try:
                self.assertEqual(int(r.headers["content-length"]), MIN_PART + 1)
                self.assertEqual(b"".join(r.iter(chunk=1 << 16)), part1 + part2)
            finally:
                r.close()
        finally:
            s3.delete_object(STORAGE, key)
        s3.delete_object(STORAGE, key)  # idempotent
        with self.assertRaises(s3.S3Error):
            s3.get_object(STORAGE, key)


if __name__ == "__main__":
    unittest.main()
