import re
import sys
import time

from meetcloud import db


def create_owner(conn, email, now):
    """Retorna True se criou; False se já existe um dono."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM users WHERE is_owner=1").fetchone():
            conn.execute("ROLLBACK")
            return False
        conn.execute("INSERT INTO users(email, is_owner, created_at) VALUES (?, 1, ?)", (email, int(now)))
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise


def main(argv, env):
    if len(argv) != 2 or argv[0] != "create-owner":
        print("uso: python -m meetcloud.admin create-owner <email>", file=sys.stderr)
        return 2
    email = argv[1].strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        print("e-mail inválido", file=sys.stderr)
        return 2
    path = (env.get("DB_PATH") or "").strip()
    if not path:
        print("variável de ambiente obrigatória ausente: DB_PATH", file=sys.stderr)
        return 2
    conn = db.connect(path)
    try:
        db.migrate(conn)
        if not create_owner(conn, email, time.time()):
            print("já existe um dono; nada foi feito", file=sys.stderr)
            return 1
    finally:
        conn.close()
    print(f"dono criado: {email}")
    return 0


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], os.environ))
