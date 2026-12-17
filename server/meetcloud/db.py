import sqlite3

MIGRATIONS = [
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        email TEXT NOT NULL UNIQUE COLLATE NOCASE,
        is_owner INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        language TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL
    );
    CREATE TABLE invites (
        id INTEGER PRIMARY KEY,
        token_hash TEXT NOT NULL UNIQUE,
        created_by INTEGER NOT NULL REFERENCES users(id),
        expires_at INTEGER NOT NULL,
        used_at INTEGER
    );
    CREATE TABLE login_tokens (
        id INTEGER PRIMARY KEY,
        email TEXT NOT NULL COLLATE NOCASE,
        token_hash TEXT NOT NULL UNIQUE,
        expires_at INTEGER NOT NULL,
        used_at INTEGER
    );
    CREATE TABLE sessions (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        token_hash TEXT NOT NULL UNIQUE,
        csrf TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER
    );
    CREATE TABLE api_keys (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        key_hash TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        revoked_at INTEGER
    );
    CREATE TABLE rate_events (
        kind TEXT NOT NULL,
        subject TEXT NOT NULL,
        at INTEGER NOT NULL
    );
    CREATE INDEX rate_events_idx ON rate_events(kind, subject, at);
    CREATE TABLE meetings (
        id TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id),
        room TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL DEFAULT '',
        mac_path TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'uploading'
            CHECK (status IN ('uploading', 'queued', 'processing', 'done', 'failed')),
        language TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, id)
    );
    CREATE TABLE uploads (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        meeting_id TEXT NOT NULL,
        key TEXT NOT NULL,
        s3_upload_id TEXT NOT NULL,
        size INTEGER NOT NULL,
        part_size INTEGER NOT NULL,
        parts_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'open',
        updated_at INTEGER NOT NULL,
        FOREIGN KEY (user_id, meeting_id) REFERENCES meetings(user_id, id) ON DELETE CASCADE
    );
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        meeting_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        updated_at INTEGER NOT NULL,
        FOREIGN KEY (user_id, meeting_id) REFERENCES meetings(user_id, id) ON DELETE CASCADE
    );
    CREATE TABLE webhooks (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        url TEXT NOT NULL,
        method TEXT NOT NULL DEFAULT 'POST',
        headers_enc TEXT NOT NULL DEFAULT '',
        events_json TEXT NOT NULL DEFAULT '["*"]',
        secret_enc TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE deliveries (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        webhook_id INTEGER NOT NULL REFERENCES webhooks(id) ON DELETE CASCADE,
        event TEXT NOT NULL,
        body TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_at INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending'
    );
    """,
    """
    ALTER TABLE login_tokens ADD COLUMN invite_id INTEGER REFERENCES invites(id)
    """,
    """
    CREATE INDEX deliveries_due_idx ON deliveries(status, next_at)
    """,
    """
    CREATE INDEX jobs_status_idx ON jobs(status)
    """,
    """
    ALTER TABLE jobs ADD COLUMN next_at INTEGER NOT NULL DEFAULT 0
    """,
    """
    ALTER TABLE meetings ADD COLUMN deleting INTEGER NOT NULL DEFAULT 0
    """,
    """
    ALTER TABLE users ADD COLUMN stt_url TEXT;
    ALTER TABLE users ADD COLUMN stt_model TEXT;
    ALTER TABLE users ADD COLUMN stt_key_enc TEXT;
    ALTER TABLE users ADD COLUMN stt_headers_enc TEXT
    """,
    """
    ALTER TABLE deliveries ADD COLUMN meeting_id TEXT;
    ALTER TABLE deliveries ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX deliveries_meeting_idx ON deliveries(user_id, meeting_id)
    """,
]


def connect(path):
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(conn):
    """Applies pending migrations in order; idempotent and safe across processes.

    The write lock is taken before the version is read, so a process that lost
    the race sees the winner's user_version and skips the steps already applied.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for number in range(version, len(MIGRATIONS)):
            for statement in MIGRATIONS[number].split(";\n"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number + 1}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
