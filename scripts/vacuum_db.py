"""主库 VACUUM：回收删除后的空闲页（含 vec0 shadow table）。

DELETE 只把页放进 freelist，文件不会变小（实测 248 KB 删完仍是 248 KB）；彻底删除
或大轮换之后需要 VACUUM 才真正回收。VACUUM 会锁库、耗时与库体积成正比，因此不要
塞进日批自动执行——在低峰或停写窗口手动跑：

  python scripts/vacuum_db.py --settings config/settings.yaml
"""
import argparse
from contextlib import closing
from pathlib import Path

from pismor.core.config import load_settings
from pismor.core.db import get_conn


def vacuum(conn) -> dict:
    before = conn.execute("PRAGMA page_count").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.execute("VACUUM")
    after = conn.execute("PRAGMA page_count").fetchone()[0]
    return {"pages_before": int(before), "pages_after": int(after),
            "bytes_before": int(before) * page_size,
            "bytes_after": int(after) * page_size}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path("config/settings.yaml"))
    args = parser.parse_args(argv)
    settings = load_settings(args.settings)
    with closing(get_conn(settings.db_path)) as conn:
        stats = vacuum(conn)
    print(f"pages {stats['pages_before']} -> {stats['pages_after']} "
          f"({stats['bytes_before'] / 1e6:.1f}MB -> {stats['bytes_after'] / 1e6:.1f}MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
