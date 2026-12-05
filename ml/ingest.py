"""Команды сбора и выгрузки снимка для DAG metal_ingest."""

import argparse
import logging
from pathlib import Path


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["collect", "store"])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--snapshot-id", help="Ключ запуска для повторной выгрузки")
    parser.add_argument("--archive", action="store_true")
    parser.add_argument("--saved-links", action="store_true")
    args = parser.parse_args()
    if args.stage == "collect":
        from ml.snapshots import collect_snapshot

        collect_snapshot(args.run_dir, args.archive, refresh_sources=not args.saved_links)
    else:
        from ml.yt_store import upload_snapshot

        print(upload_snapshot(args.run_dir / "snapshot", args.snapshot_id or args.run_dir.name))


if __name__ == "__main__":
    main()
