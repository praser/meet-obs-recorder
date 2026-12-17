import json
import logging
import socket
from dataclasses import asdict

import pytest

from meetcloud import config, crypto, hooks

PUBLIC = "93.184.216.34"


def resolver(*ips):
    def resolve(host, port, *args, **kwargs):
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]
    return resolve


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://10.0.0.1/", "http://192.168.0.241/", "http://169.254.1.1/",
    "http://100.64.0.1/", "http://0.0.0.0/", "http://[::1]/", "http://[fd00::1]/",
    "http://[::ffff:192.168.0.1]/", "http://[::ffff:8.8.8.8]/", "http://224.0.0.1/", "http://240.0.0.1/",
    "http://[fe80::1]/", "ftp://example.com/x", "file:///etc/passwd", "http:///nohost",
])
def test_blocks_private_and_special_addresses(url):
    with pytest.raises(hooks.BlockedURL):
        hooks.check_url(url, resolve=resolver(PUBLIC))


def test_allows_public_and_returns_ips():
    assert hooks.check_url("https://example.com/hook?t=1", resolve=resolver(PUBLIC)) == [PUBLIC]
    assert hooks.check_url("http://8.8.8.8:8080/x") == ["8.8.8.8"]


def test_blocks_if_any_resolved_ip_is_private():
    with pytest.raises(hooks.BlockedURL):
        hooks.check_url("https://example.com/", resolve=resolver(PUBLIC, "10.1.2.3"))
    with pytest.raises(hooks.BlockedURL):
        hooks.check_url("https://example.com/", resolve=resolver())


def test_resolution_error_is_blocked():
    def boom(*a, **k):
        raise socket.gaierror("nope")
    with pytest.raises(hooks.BlockedURL):
        hooks.check_url("https://example.com/", resolve=boom)


class FakeConn:
    def __init__(self, status, log):
        self.status, self.log = status, log

    def request(self, method, target, body=None, headers=None):
        self.log["request"] = (method, target, body, headers)

    def getresponse(self):
        outer = self

        class R:
            status = outer.status

            def read(self, *a):
                return b""
        return R()

    def close(self):
        self.log["closed"] = True


def fake_connect(status=200, log=None):
    log = {} if log is None else log

    def connect(scheme, ip, port, hostname, timeout):
        log["connect"] = (scheme, ip, port, hostname, timeout)
        return FakeConn(status, log)
    return connect, log


def test_send_connects_to_checked_ip_not_new_lookup():
    calls = []

    def resolve(host, port, *a, **k):
        calls.append(host)
        ip = PUBLIC if len(calls) == 1 else "10.0.0.5"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    connect, log = fake_connect(204)
    assert hooks.send("POST", "https://example.com/h?x=1", {"A": "b"}, b"{}", resolve=resolve, connect=connect) == 204
    assert calls == ["example.com"]
    assert log["connect"] == ("https", PUBLIC, 443, "example.com", 10)
    assert log["request"][1] == "/h?x=1"


def test_send_ipv6_literal_and_port():
    connect, log = fake_connect()
    hooks.send("POST", "http://[2606:4700::1111]:8080/", {}, b"", connect=connect)
    assert log["connect"] == ("http", "2606:4700::1111", 8080, "2606:4700::1111", 10)


def test_send_blocked_does_not_connect():
    connect, log = fake_connect()
    with pytest.raises(hooks.BlockedURL):
        hooks.send("POST", "http://evil.test/", {}, b"", resolve=resolver("192.168.0.1"), connect=connect)
    assert "connect" not in log


def test_send_drops_forbidden_headers():
    connect, log = fake_connect()
    hooks.send("POST", "https://example.com/", {"host": "internal", "Content-Length": "1", "TRANSFER-ENCODING": "x",
                                               "Connection": "keep-alive", "X-Ok": "1"},
               b"abc", resolve=resolver(PUBLIC), connect=connect)
    assert log["request"][3] == {"X-Ok": "1"}


def test_redirect_is_failure_and_not_followed():
    connect, log = fake_connect(302)
    status = hooks.send("POST", "https://example.com/", {}, b"", resolve=resolver(PUBLIC), connect=connect)
    assert status == 302
    assert log["connect"][1] == PUBLIC  # only one connection, no follow-up


def add_hook(conn, settings, user_id, url="https://example.com/secret/path?token=abc", events=("*",),
             secret="topsecret", headers=None):
    conn.execute("INSERT OR IGNORE INTO users(id, email, created_at) VALUES (?, ?, 1)", (user_id, f"u{user_id}@x.com"))
    cur = conn.execute(
        "INSERT INTO webhooks(user_id, url, method, headers_enc, events_json, secret_enc) VALUES (?,?,?,?,?,?)",
        (user_id, url, "POST", crypto.seal(settings.DATA_KEY, json.dumps(headers or {})),
         json.dumps(list(events)), crypto.seal(settings.DATA_KEY, secret)))
    return cur.lastrowid


def test_emit_filters_by_event_and_signs(conn, settings):
    mine = add_hook(conn, settings, 1, events=["meeting.finished"])
    add_hook(conn, settings, 1, events=["upload.started"])
    everything = add_hook(conn, settings, 1, events=["*"], headers={"X-Team": "a"})
    add_hook(conn, settings, 2, events=["*"])  # other user
    hooks.emit(conn, 1, "meeting.finished", {"meeting_id": "m1"}, now=1000)
    rows = conn.execute("SELECT * FROM deliveries ORDER BY id").fetchall()
    assert [r["webhook_id"] for r in rows] == [mine, everything]
    assert all(r["status"] == "pending" and r["next_at"] == 1000 and r["attempts"] == 0 for r in rows)
    body = json.loads(rows[0]["body"])
    assert body["event"] == "meeting.finished" and body["meeting_id"] == "m1" and "timestamp" in body

    sent = []
    hooks.run_due(conn, settings, now=1000, send=lambda m, u, h, b: sent.append((m, u, h, b)) or 200)
    assert len(sent) == 2
    import hashlib
    import hmac
    method, url, headers, raw = sent[1]
    assert method == "POST" and url.startswith("https://example.com/")
    assert headers["X-Meet-Signature"] == "sha256=" + hmac.new(b"topsecret", raw, hashlib.sha256).hexdigest()
    assert headers["X-Team"] == "a" and headers["Content-Type"] == "application/json"
    assert {r["status"] for r in conn.execute("SELECT status FROM deliveries")} == {"done"}


def test_mac_timestamp_preserved(conn, settings):
    add_hook(conn, settings, 1)
    hooks.emit(conn, 1, "upload.started", {"timestamp": "2026-01-02T03:04:05-03:00", "meeting_id": "m"}, now=5000)
    body = json.loads(conn.execute("SELECT body FROM deliveries").fetchone()["body"])
    assert body["timestamp"] == "2026-01-02T03:04:05-03:00"
    assert list(body)[:2] == ["event", "timestamp"]


def test_retries_then_failed_logs_without_path_or_secret(conn, settings, caplog):
    add_hook(conn, settings, 1, headers={"Authorization": "Bearer hunter2"})
    hooks.emit(conn, 1, "meeting.finished", {"meeting_id": "m1"}, now=100)

    def failing(*a):
        raise RuntimeError("https://example.com/secret/path?token=abc boom hunter2")

    with caplog.at_level(logging.DEBUG):
        assert hooks.run_due(conn, settings, now=100, send=failing) == 1
        row = conn.execute("SELECT * FROM deliveries").fetchone()
        assert (row["attempts"], row["status"], row["next_at"]) == (1, "pending", 102)
        assert hooks.run_due(conn, settings, now=101, send=failing) == 0  # not due yet
        assert hooks.run_due(conn, settings, now=102, send=failing) == 1
        row = conn.execute("SELECT * FROM deliveries").fetchone()
        assert (row["attempts"], row["next_at"]) == (2, 110)
        assert hooks.run_due(conn, settings, now=110, send=lambda *a: 500) == 1
    row = conn.execute("SELECT * FROM deliveries").fetchone()
    assert (row["attempts"], row["status"]) == (3, "failed")
    assert hooks.run_due(conn, settings, now=999, send=failing) == 0
    text = caplog.text
    assert "https://example.com" in text
    for leak in ("secret/path", "token=abc", "hunter2", "topsecret", "meeting_id"):
        assert leak not in text


def test_blocked_url_counts_as_failure(conn, settings):
    add_hook(conn, settings, 1, url="http://10.0.0.1/x")
    hooks.emit(conn, 1, "e", {}, now=1)
    hooks.run_due(conn, settings, now=1)  # default send: blocked, no network
    row = conn.execute("SELECT * FROM deliveries").fetchone()
    assert (row["attempts"], row["status"]) == (1, "pending")


def test_allow_private_for_tests(conn, settings):
    from dataclasses import replace
    open_settings = replace(settings, ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=True)
    assert hooks.check_url("http://127.0.0.1:9/", allow_private=True) == ["127.0.0.1"]
    connect, log = fake_connect(200)
    assert hooks.send("POST", "http://127.0.0.1:9/", {}, b"", connect=connect, allow_private=True) == 200
    assert log["connect"][1] == "127.0.0.1"
    assert open_settings.ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS is True


def test_allow_private_refused_with_https_base_url(settings):
    env = {k: str(v) for k, v in asdict(settings).items()}
    env["ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS"] = "1"
    assert config.Settings.from_env(env).ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS is True
    env["BASE_URL"] = "https://meet.rocketcode.sh"
    with pytest.raises(SystemExit):
        config.Settings.from_env(env)
    env["ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS"] = "0"
    assert config.Settings.from_env(env).ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS is False


def test_deliveries_index_exists(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "deliveries_due_idx" in names
