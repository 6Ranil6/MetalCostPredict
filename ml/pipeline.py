"""Шаги обучения, оценки и публикации моделей для Airflow."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
from datetime import datetime, timezone
from functools import partial
from tempfile import NamedTemporaryFile

from catboost import CatBoostRegressor
import joblib
import numpy as np
import pandas as pd

from config import CAT_FEATURES, IMPORTANT_FEATURES
from model import ACTIVE_MODEL_NAME, BASE_MODEL_NAME, load_compatible_model, predict_prices
from ml.price_data import (
    PRICE, catboost_parameters, evaluate_predictions, load_offers, price_metrics, product_groups, sha256,
    validate_snapshot,
)
from ml.model_methods import (
    CATEGORY_MIN_FREQUENCY, LINEAR_PARAMS, MLP_PARAMS, RATES, SEEDS, TEXT_FEATURES,
    TEXT_NGRAM_RANGE, fit_median, fit_tabular_regression, mask_observed_features,
    predict_median, predict_tabular,
)


ROOT = Path(__file__).resolve().parents[1]
MODEL_IDS = ("catboost", "linear_regression", "mlp", "median")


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


def prepare_dataset(run_dir: Path) -> None:
    dataset_path = run_dir / "dataset.json"
    snapshot_ids = read_json(dataset_path).get("snapshot_ids", []) if dataset_path.is_file() else []
    snapshots = [run_dir / "historical_snapshots" / name for name in snapshot_ids[:-1]]
    snapshots.append(run_dir / "snapshot")
    dated = []
    for snapshot in snapshots:
        collected_at = validate_snapshot(snapshot).get("collected_at")
        observed_at = pd.to_datetime(collected_at, utc=True).timestamp() if collected_at else float("-inf")
        dated.append((observed_at, snapshot))

    offers = pd.concat([
        load_offers(snapshot / "data.csv", include_unpriced=True)
        for _, snapshot in sorted(dated, key=lambda item: item[0])
    ], ignore_index=True)
    offers = offers.drop_duplicates(subset=IMPORTANT_FEATURES, keep="last")
    offers = offers.loc[np.isfinite(offers[PRICE]) & offers[PRICE].gt(0)]
    holdout_mask = product_groups(offers).mod(5).eq(0)
    train = offers.loc[~holdout_mask]
    holdout = offers.loc[holdout_mask]
    if min(len(train), len(holdout)) < 100:
        raise ValueError(f"Мало данных для сравнения: train={len(train)}, holdout={len(holdout)}")
    train.to_csv(run_dir / "train.csv", index=False)
    holdout.to_csv(run_dir / "holdout.csv", index=False)
    LOGGER.info("Снимков: %s. Разбиение по группам изделий: train=%s, holdout=%s", len(snapshots), len(train), len(holdout))


def train_model(run_dir: Path, model_id: str) -> None:
    train = load_offers(run_dir / "train.csv")
    training = {"rows": len(train)}
    if model_id == "catboost":
        parameters = catboost_parameters()
        candidate = CatBoostRegressor(**parameters)
        candidate.fit(train[IMPORTANT_FEATURES], np.log1p(train[PRICE]), cat_features=CAT_FEATURES)
        candidate.save_model(str(run_dir / "candidate.cb"))
    else:
        if model_id == "median":
            parameters = {}
            candidate = fit_median(train)
        else:
            parameters = LINEAR_PARAMS if model_id == "linear_regression" else MLP_PARAMS
            candidate = fit_tabular_regression(train, model_id, catboost_parameters()["thread_count"])
            training["preprocessing"] = {
                "category_min_frequency": CATEGORY_MIN_FREQUENCY,
                "tfidf_char_ngram_range": TEXT_NGRAM_RANGE,
                "tfidf_feature_limits": TEXT_FEATURES,
            }
            if model_id == "mlp":
                training["iterations"] = candidate.regressor_.named_steps["model"].n_iter_
        joblib.dump(candidate, run_dir / "candidate.joblib")
    write_json(run_dir / "training.json", {**training, "parameters": parameters})


def current_path(models_dir: Path) -> Path:
    active = models_dir / ACTIVE_MODEL_NAME
    if active.is_file():
        return active
    return models_dir / BASE_MODEL_NAME


def evaluate_model(run_dir: Path, models_dir: Path, model_id: str) -> None:
    holdout_path = run_dir / "holdout.csv"
    holdout = load_offers(holdout_path)
    threads = catboost_parameters()["thread_count"]
    if model_id == "catboost":
        candidate_path = run_dir / "candidate.cb"
        candidate = load_compatible_model(candidate_path)
        predict = partial(predict_prices, candidate, thread_count=threads)
    else:
        candidate_path = run_dir / "candidate.joblib"
        candidate = joblib.load(candidate_path)
        predict = (
            partial(predict_median, candidate)
            if model_id == "median"
            else partial(predict_tabular, candidate, threads=threads)
        )

    candidate_prices = predict(holdout)
    candidate_metrics = evaluate_predictions(holdout, candidate_prices)
    dataset = read_json(run_dir / "dataset.json")
    report = {
        "snapshot_id": dataset["snapshot_id"],
        "snapshot_ids": dataset.get("snapshot_ids", [dataset["snapshot_id"]]),
        "snapshot": read_json(run_dir / "snapshot" / "metadata.json"),
        "holdout_sha256": sha256(holdout_path),
        "training": read_json(run_dir / "training.json"),
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "candidate": {"sha256": sha256(candidate_path), "zero_prices": int((candidate_prices == 0).sum()),
                      **candidate_metrics},
        "primary_metric": "rmsle",
        "missing_experiment": evaluate_missingness(holdout, predict, candidate_metrics["overall"]),
    }
    if model_id == "catboost":
        report["feature_importance"] = dict(zip(
            candidate.feature_names_, map(float, candidate.get_feature_importance(thread_count=threads))
        ))
        reference_path = current_path(models_dir)
        reference_hash = sha256(reference_path)
        reference = load_compatible_model(reference_path)
        if sha256(reference_path) != reference_hash:
            raise RuntimeError("Действующая модель изменилась во время загрузки")
        reference_prices = predict_prices(reference, holdout, threads)
        reference_metrics = evaluate_predictions(holdout, reference_prices)
        report["reference"] = {
            "file": reference_path.name, "sha256": reference_hash,
            "zero_prices": int((reference_prices == 0).sum()), **reference_metrics,
        }
        report["candidate_better"] = (
            candidate_metrics["overall"]["rmsle"] < reference_metrics["overall"]["rmsle"]
        )
    write_json(run_dir / "quality.json", report)
    LOGGER.info("%s RMSLE %.5f", model_id, candidate_metrics["overall"]["rmsle"])


def evaluate_missingness(holdout, predict, baseline: dict) -> dict:
    actual = holdout[PRICE].to_numpy()
    results = {}
    for rate in RATES:
        scores = [
            price_metrics(actual, predict(mask_observed_features(holdout, rate / 100, seed)))
            for seed in SEEDS
        ] if rate else [baseline]
        results[str(rate)] = {
            "rmsle": float(np.mean([score["rmsle"] for score in scores])),
            "rmsle_std": float(np.std([score["rmsle"] for score in scores])),
            "mdape_pct": float(np.mean([score["mdape_pct"] for score in scores])),
            "mape_pct": float(np.mean([score["mape_pct"] for score in scores])),
            "repeats": len(scores),
        }
    return results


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
    parser.add_argument("stage", choices=["download", "prepare", "train", "evaluate", "metrics", "publish"])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--models-dir", type=Path, default=ROOT / "backend" / "models")
    parser.add_argument("--model", choices=MODEL_IDS, default="catboost")
    parser.add_argument("--run-id")
    parser.add_argument("--snapshot-id")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()

    if args.stage == "download":
        from ml.yt_store import download_training_snapshots

        snapshot_ids = download_training_snapshots(args.snapshot_id, args.run_dir)
        write_json(args.run_dir / "dataset.json", {
            "snapshot_id": args.snapshot_id or snapshot_ids[-1], "snapshot_ids": snapshot_ids,
        })
    elif args.stage == "prepare":
        prepare_dataset(args.run_dir)
    elif args.stage == "train":
        train_model(args.run_dir, args.model)
    elif args.stage == "evaluate":
        evaluate_model(args.run_dir, args.models_dir, args.model)
    elif args.stage == "metrics":
        from ml.metrics_store import publish_metrics

        if not args.run_id:
            parser.error("metrics requires --run-id")
        publish_metrics(args.model, args.run_id, read_json(args.run_dir / "quality.json"))
    elif args.stage == "publish":
        if args.model != "catboost":
            parser.error("publish only supports catboost")
        outcome = publish_candidate(args.run_dir, args.models_dir, args.publish)
        write_json(args.run_dir / "deployment.json", {"status": outcome})
        LOGGER.info("Результат публикации: %s", outcome)


if __name__ == "__main__":
    main()
