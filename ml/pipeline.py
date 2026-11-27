"""Шаги обучения и публикации CatBoost для Airflow."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile

from catboost import CatBoostRegressor
import numpy as np

from config import CAT_FEATURES, IMPORTANT_FEATURES
from model import ACTIVE_MODEL_NAME, BASE_MODEL_NAME, load_compatible_model, predict_prices
from ml.price_data import (
    PRICE, catboost_parameters, evaluate_predictions, load_offers, product_groups, sha256,
)
from ml.snapshots import ROOT, collect_snapshot


LOGGER = logging.getLogger(__name__)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as file:
        temp_path = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
            file.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def version_snapshot(run_dir: Path, state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    dvc = [sys.executable, "-m", "dvc"]
    env = dict(os.environ, DVC_SITE_CACHE_DIR=str(state_dir.resolve() / "dvc-site-cache"),
               DVC_NO_ANALYTICS="1")
    if not (state_dir / ".dvc" / "config").is_file():
        subprocess.run([*dvc, "init", "--no-scm"], cwd=state_dir, env=env, check=True)
    relative_snapshot = (run_dir / "snapshot").resolve().relative_to(state_dir.resolve())
    subprocess.run([*dvc, "add", str(relative_snapshot)], cwd=state_dir, env=env, check=True)


def prepare_dataset(run_dir: Path) -> None:
    snapshot = run_dir / "snapshot"
    csv_path = snapshot / "data.csv"
    metadata = read_json(snapshot / "metadata.json")
    if sha256(csv_path) != metadata["sha256"]:
        raise ValueError("Контрольная сумма снимка не совпала")
    if metadata["source"] == "23met.ru":
        min_coverage = float(os.getenv("METAL_MIN_SOURCE_COVERAGE", "0.7"))
        if not 0 < min_coverage <= 1:
            raise ValueError("METAL_MIN_SOURCE_COVERAGE должно быть в диапазоне (0, 1]")
        coverage = len(metadata["sources_with_prices"]) / len(metadata["requested_urls"])
        if coverage < min_coverage:
            raise ValueError(f"Прайс-листы с ценами получены из {coverage:.1%} источников")

    offers = load_offers(csv_path)
    holdout_mask = product_groups(offers).mod(5).eq(0)
    train = offers.loc[~holdout_mask]
    holdout = offers.loc[holdout_mask]
    if min(len(train), len(holdout)) < 100:
        raise ValueError(f"Мало данных для сравнения: train={len(train)}, holdout={len(holdout)}")
    train.to_csv(run_dir / "train.csv", index=False)
    holdout.to_csv(run_dir / "holdout.csv", index=False)
    LOGGER.info("Разбиение по характеристикам изделия: train=%s, holdout=%s", len(train), len(holdout))


def train_candidate(run_dir: Path) -> None:
    train = load_offers(run_dir / "train.csv")
    parameters = catboost_parameters()
    candidate = CatBoostRegressor(**parameters)
    candidate.fit(train[IMPORTANT_FEATURES], np.log1p(train[PRICE]), cat_features=CAT_FEATURES)
    candidate.save_model(str(run_dir / "candidate.cb"))
    write_json(run_dir / "training.json", {"rows": len(train), "parameters": parameters})


def current_path(models_dir: Path) -> Path:
    active = models_dir / ACTIVE_MODEL_NAME
    if active.is_file():
        return active
    return models_dir / BASE_MODEL_NAME


def evaluate_candidate(run_dir: Path, models_dir: Path) -> None:
    reference_path = current_path(models_dir)
    reference_hash = sha256(reference_path)
    candidate_path = run_dir / "candidate.cb"
    candidate = load_compatible_model(candidate_path)
    reference = load_compatible_model(reference_path)
    if sha256(reference_path) != reference_hash:
        raise RuntimeError("Действующая модель изменилась во время загрузки")

    holdout_path = run_dir / "holdout.csv"
    holdout = load_offers(holdout_path)
    threads = int(os.getenv("METAL_CATBOOST_THREADS", "4"))
    candidate_prices = predict_prices(candidate, holdout, threads)
    reference_prices = predict_prices(reference, holdout, threads)
    candidate_metrics = evaluate_predictions(holdout, candidate_prices)
    reference_metrics = evaluate_predictions(holdout, reference_prices)
    better = candidate_metrics["overall"]["rmsle"] < reference_metrics["overall"]["rmsle"]
    report = {
        "snapshot": read_json(run_dir / "snapshot" / "metadata.json"),
        "holdout_sha256": sha256(holdout_path),
        "training": read_json(run_dir / "training.json"),
        "candidate": {"sha256": sha256(candidate_path), "zero_prices": int((candidate_prices == 0).sum()),
                      **candidate_metrics},
        "reference": {"file": reference_path.name, "sha256": reference_hash,
                      "zero_prices": int((reference_prices == 0).sum()), **reference_metrics},
        "primary_metric": "rmsle",
        "candidate_better": better,
    }
    write_json(run_dir / "quality.json", report)
    LOGGER.info("RMSLE: кандидат %.5f, действующая модель %.5f",
                candidate_metrics["overall"]["rmsle"], reference_metrics["overall"]["rmsle"])


def publish_candidate(run_dir: Path, models_dir: Path, publish: bool) -> str:
    report = read_json(run_dir / "quality.json")
    if report["snapshot"]["source"] != "23met.ru" or not publish:
        return "dry_run"
    if not report["candidate_better"]:
        return "not_improved"

    candidate = run_dir / "candidate.cb"
    candidate_hash = report["candidate"]["sha256"]
    if sha256(candidate) != candidate_hash:
        raise RuntimeError("Файл кандидата изменился после проверки качества")

    active = models_dir / ACTIVE_MODEL_NAME
    with (models_dir / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reference_path = current_path(models_dir)
        reference_hash = sha256(reference_path)
        if reference_path == active and reference_hash == candidate_hash:
            return "published"
        if reference_hash != report["reference"]["sha256"]:
            raise RuntimeError("Действующая модель изменилась после оценки; требуется повторное сравнение")

        with NamedTemporaryFile(dir=models_dir, prefix=".catboost-", delete=False) as file:
            temp_path = Path(file.name)
            try:
                with candidate.open("rb") as source:
                    shutil.copyfileobj(source, file)
                file.flush()
                os.fsync(file.fileno())
                if sha256(temp_path) != candidate_hash:
                    raise RuntimeError("Проверка контрольной суммы копии кандидата не пройдена")
                temp_path.chmod(0o644)
                temp_path.replace(active)
            finally:
                temp_path.unlink(missing_ok=True)
    return "published"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["collect", "version", "prepare", "train", "evaluate", "publish"])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--state-dir", type=Path, default=ROOT / "pipeline-artifacts")
    parser.add_argument("--models-dir", type=Path, default=ROOT / "backend" / "models")
    parser.add_argument("--archive", action="store_true")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()

    if args.stage == "collect":
        collect_snapshot(args.run_dir, args.archive)
    elif args.stage == "version":
        version_snapshot(args.run_dir, args.state_dir)
    elif args.stage == "prepare":
        prepare_dataset(args.run_dir)
    elif args.stage == "train":
        train_candidate(args.run_dir)
    elif args.stage == "evaluate":
        evaluate_candidate(args.run_dir, args.models_dir)
    elif args.stage == "publish":
        outcome = publish_candidate(args.run_dir, args.models_dir, args.publish)
        write_json(args.run_dir / "deployment.json", {"status": outcome})
        LOGGER.info("Результат публикации: %s", outcome)


if __name__ == "__main__":
    main()
