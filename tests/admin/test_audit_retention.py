from contextlib import closing
from datetime import datetime, timedelta, timezone

from pismor.admin.audit import purge_admin_audit
from pismor.core.db import get_conn, init_schema


def test_purge_admin_audit_keeps_recent_rows(tmp_path):
    db = tmp_path / "audit.db"
    with closing(get_conn(db)) as conn:
        init_schema(conn, None)
        now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        old = (now - timedelta(days=40)).isoformat(timespec="microseconds")
        fresh = (now - timedelta(days=1)).isoformat(timespec="microseconds")
        conn.executemany(
            "INSERT INTO admin_audit (actor,action,target,ts) VALUES (?,?,?,?)",
            [("a", "old", "t", old), ("a", "fresh", "t", fresh)],
        )
        conn.commit()

        # 0 = 永久保留
        assert purge_admin_audit(conn, 0, now=now) == 0
        assert conn.execute(
            "SELECT COUNT(*) c FROM admin_audit").fetchone()["c"] == 2

        assert purge_admin_audit(conn, 30, now=now) == 1
        rows = conn.execute("SELECT action FROM admin_audit").fetchall()
        assert [r["action"] for r in rows] == ["fresh"]
