"""滚动快照清理 CLI：清理所有备份快照里的已彻底删除用户。

用法：
  python scripts/purge_snapshots.py --settings config/settings.yaml [--no-vacuum]
"""
import argparse
import logging
from contextlib import closing
from pathlib import Path

from pismor.core.config import load_settings
from pismor.core.db import get_conn
from pismor.serving.snapshot_purge import purge_snapshots


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path("config/settings.yaml"))
    parser.add_argument("--no-vacuum", action="store_true",
                        help="只删除行不重写快照（不回收文件空间，调试用）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    settings = load_settings(args.settings)
    with closing(get_conn(settings.db_path)) as conn:
        stats = purge_snapshots(conn, settings.backup.root / "db",
                                vacuum=not args.no_vacuum)
    print(f"snapshots={stats['snapshots']} purged={stats['purged']} skipped={stats['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
