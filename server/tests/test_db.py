import sqlite3

import pytest
from cryptography.fernet import Fernet

from meetcloud import config, crypto, db


def test_migrate_idempotent(conn):
    first = conn.execute("PRAGMA user_version").fetchone()[0]
    db.migrate(conn)
    db.migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == first >= 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "invites", "login_tokens", "sessions", "api_keys", "rate_events",
            "meetings", "uploads", "jobs", "webhooks", "deliveries"} <= tables


def test_email_unique_case_insensitive(conn):
    conn.execute("INSERT INTO users(email, created_at) VALUES ('Ana@Example.com', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO users(email, created_at) VALUES ('ana@example.COM', 2)")


def test_seal_roundtrip_and_tamper():
    key = Fernet.generate_key().decode()
    sealed = crypto.seal(key, "segredo")
    assert "segredo" not in sealed
    assert crypto.open_(key, sealed) == "segredo"
    tampered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
    with pytest.raises(Exception):
        crypto.open_(key, tampered)


def test_token_and_hash():
    assert crypto.token() != crypto.token()
    assert len(crypto.hash_token("x")) == 64


def test_settings_missing_secret_names_variable(settings):
    env = {
        "BASE_URL": "https://meet.rocketcode.sh", "DB_PATH": "/data/meet.db",
        "DATA_KEY": settings.DATA_KEY, "LINK_KEY": settings.LINK_KEY, "RESEND_API_KEY": "r",
        "S3_ENDPOINT": "http://s3", "S3_BUCKET": "b", "S3_ACCESS_KEY_ID": "a", "S3_SECRET_ACCESS_KEY": "s",
        "STT_URL": "http://stt", "STT_MODEL": "m", "STT_API_KEY": "k", "TMP_DIR": "/tmp/meet",
    }
    ok = config.Settings.from_env(env)
    assert ok.MAIL_FROM == "Meet <meet@rocketcode.sh>" and ok.SECURE_COOKIES is True
    assert ok.storage["bucket"] == "b" and ok.storage["access_key_id"] == "a"
    for name in ("DATA_KEY", "RESEND_API_KEY", "S3_SECRET_ACCESS_KEY"):
        broken = {k: v for k, v in env.items() if k != name}
        with pytest.raises(SystemExit) as exc:
            config.Settings.from_env(broken)
        assert name in str(exc.value)
    assert config.Settings.from_env({**env, "SECURE_COOKIES": "false"}).SECURE_COOKIES is False


class _RacingConn:
    """Runs `before_begin` once, right before the first BEGIN: another process migrating in between."""

    def __init__(self, real, before_begin):
        self._real, self._hook = real, before_begin

    def execute(self, sql, *args):
        if sql.startswith("BEGIN") and self._hook:
            hook, self._hook = self._hook, None
            hook()
        return self._real.execute(sql, *args)


def test_migrate_concurrent_processes(settings):
    a = db.connect(settings.DB_PATH)
    b = db.connect(settings.DB_PATH)
    db.migrate(_RacingConn(b, lambda: db.migrate(a)))
    assert b.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    a.close()
    b.close()


def test_settings_repr_hides_secrets(settings):
    for text in (repr(settings), str(settings)):
        for secret in (settings.DATA_KEY, settings.LINK_KEY, settings.RESEND_API_KEY,
                       settings.S3_SECRET_ACCESS_KEY, settings.STT_API_KEY):
            assert secret not in text


# ---------- revisão final ----------

def _env(settings, **over):
    env = {"BASE_URL": "https://meet.rocketcode.sh", "DB_PATH": "/data/meet.db", "DATA_KEY": settings.DATA_KEY,
           "LINK_KEY": "L" * 32, "RESEND_API_KEY": "r", "S3_ENDPOINT": "http://s3", "S3_BUCKET": "b",
           "S3_ACCESS_KEY_ID": "a", "S3_SECRET_ACCESS_KEY": "s", "STT_URL": "http://stt", "STT_MODEL": "m",
           "STT_API_KEY": "k", "TMP_DIR": "/tmp/meet"}
    env.update(over)
    return env


@pytest.mark.parametrize("bad", ["SEGREDO-nao-fernet", "SEGREDO" + "A" * 37, "c2VncmVkbw=="])
def test_settings_rejects_invalid_data_key_without_echo(settings, bad):
    with pytest.raises(SystemExit) as exc:
        config.Settings.from_env(_env(settings, DATA_KEY=bad))
    assert "DATA_KEY" in str(exc.value) and bad not in str(exc.value) and "SEGREDO" not in str(exc.value)


def test_settings_requires_long_link_key_without_echo(settings):
    for bad in ("SEGREDO", "SEGREDO" + "x" * 24):  # 7 e 31 caracteres
        with pytest.raises(SystemExit) as exc:
            config.Settings.from_env(_env(settings, LINK_KEY=bad))
        assert "LINK_KEY" in str(exc.value) and "SEGREDO" not in str(exc.value)
    assert config.Settings.from_env(_env(settings, LINK_KEY="x" * 32)).LINK_KEY == "x" * 32


def test_migrate_from_intermediate_version_keeps_data(settings):
    """Banco criado na versão 4 (antes de jobs.next_at, meetings.deleting, STT por conta e deliveries.meeting_id)."""
    conn = db.connect(settings.DB_PATH)
    conn.execute("BEGIN")
    for number in range(4):
        for statement in db.MIGRATIONS[number].split(";\n"):
            if statement.strip():
                conn.execute(statement)
    conn.execute("PRAGMA user_version = 4")
    conn.execute("COMMIT")
    conn.execute("INSERT INTO users(id, email, language, created_at) VALUES (1, 'a@x.com', 'pt', 10)")
    conn.execute("INSERT INTO meetings(id, user_id, room, status, created_at) VALUES ('m1', 1, 'sala', 'done', 11)")
    conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, status, updated_at) "
                 "VALUES (1, 'm1', 'u/1/m1/v.mov', 'up', 5, 5, 'complete', 12)")
    conn.execute("INSERT INTO jobs(user_id, meeting_id, status, updated_at) VALUES (1, 'm1', 'done', 13)")
    conn.execute("INSERT INTO webhooks(id, user_id, url) VALUES (7, 1, 'https://h.example/x')")
    conn.execute("INSERT INTO deliveries(user_id, webhook_id, event, body, status) VALUES (1, 7, 'e', '{}', 'done')")

    db.migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert tuple(conn.execute("SELECT email, language FROM users").fetchone()) == ("a@x.com", "pt")
    assert tuple(conn.execute("SELECT room, status, deleting FROM meetings").fetchone()) == ("sala", "done", 0)
    assert tuple(conn.execute("SELECT key, status FROM uploads").fetchone()) == ("u/1/m1/v.mov", "complete")
    assert tuple(conn.execute("SELECT status, next_at FROM jobs").fetchone()) == ("done", 0)
    assert tuple(conn.execute("SELECT stt_url, stt_model, stt_key_enc, stt_headers_enc FROM users").fetchone()) \
        == (None, None, None, None)
    assert tuple(conn.execute("SELECT event, status, meeting_id FROM deliveries").fetchone()) == ("e", "done", None)
    cols = {t: {r["name"] for r in conn.execute(f"PRAGMA table_info({t})")} for t in ("jobs", "meetings", "users",
                                                                                       "deliveries")}
    assert "next_at" in cols["jobs"] and "deleting" in cols["meetings"]
    assert {"stt_url", "stt_model", "stt_key_enc", "stt_headers_enc"} <= cols["users"]
    assert {"meeting_id", "created_at"} <= cols["deliveries"]
    indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "deliveries_meeting_idx" in indexes
    conn.close()
