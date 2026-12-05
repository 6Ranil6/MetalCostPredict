"""Подготовка локального артефакта перед записью в YTsaurus."""

import asyncio
import json
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from price_snapshot import collect_price_lists

from ml.price_data import sha256


LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "ml" / "data" / "preprocessing_result.csv"

def collect_snapshot(run_dir: Path, archive: bool, refresh_sources: bool = True) -> None:
    snapshot = run_dir / "snapshot"
    if snapshot.exists():
        return

    run_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=run_dir) as staging:
        staged_snapshot = Path(staging) / "snapshot"
        staged_snapshot.mkdir()
        csv_path = staged_snapshot / "data.csv"
        if archive:
            shutil.copyfile(ARCHIVE, csv_path)
            metadata = {"source": "legacy_csv", "collected_at": None}
        else:
            metadata = asyncio.run(collect_price_lists(staged_snapshot, refresh_sources, run_dir))
        metadata["sha256"] = sha256(csv_path)
        (staged_snapshot / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        staged_snapshot.rename(snapshot)
    LOGGER.info("Сохранён снимок %s", snapshot)
