"""Общая подготовка данных и метрики для пайплайна и НИР."""

import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

from config import CAT_FEATURES, IMPORTANT_FEATURES
from data_validation import prepare_input_data


PRICE = "Цена"
UNIT = "Категория_цены"
OFFER_COLUMNS = [*IMPORTANT_FEATURES, PRICE]
PRODUCT_FEATURES = [
    feature for feature in IMPORTANT_FEATURES if feature not in {UNIT, "Условие_цены"}
]
KNOWN_UNITS = {"р./т", "р./кг", "р./пог.м", "р./м2", "р./шт."}


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def validate_snapshot(snapshot: Path) -> dict:
    csv_path = snapshot / "data.csv"
    metadata = json.loads((snapshot / "metadata.json").read_text(encoding="utf-8"))
    if sha256(csv_path) != metadata["sha256"]:
        raise ValueError("Контрольная сумма снимка не совпала")
    return metadata


def load_offers(path: Path, *, include_unpriced: bool = False) -> pd.DataFrame:
    offers = pd.read_csv(
        path, dtype={feature: "string" for feature in CAT_FEATURES}, low_memory=False
    )
    if not {PRICE, UNIT, "Наименование"}.issubset(offers.columns):
        raise ValueError("Отсутствуют обязательные колонки цены, единицы или наименования")

    prepare_input_data(offers)
    offers[PRICE] = pd.to_numeric(offers[PRICE], errors="coerce")
    valid = offers[UNIT].isin(KNOWN_UNITS) & offers["Наименование"].ne("отсутствует")
    if include_unpriced:
        return offers.loc[valid, OFFER_COLUMNS]
    priced = np.isfinite(offers[PRICE]) & offers[PRICE].gt(0)
    return offers.loc[valid & priced, OFFER_COLUMNS].drop_duplicates(ignore_index=True)


def product_groups(offers: pd.DataFrame) -> pd.Series:
    """Группирует одинаковые характеристики независимо от цены и её единицы."""
    product = offers[PRODUCT_FEATURES].copy()
    numeric = [column for column in PRODUCT_FEATURES if column not in CAT_FEATURES]
    product[numeric] = product[numeric].astype("float64")
    return pd.util.hash_pandas_object(product, index=False)


def catboost_parameters() -> dict:
    parameters_path = Path(__file__).with_name("best_params.json")
    parameters = json.loads(parameters_path.read_text(encoding="utf-8"))
    parameters.update(
        task_type="CPU",
        thread_count=int(os.getenv("METAL_CATBOOST_THREADS", "4")),
        allow_writing_files=False,
    )
    return parameters


def price_metrics(actual: np.ndarray, predicted: np.ndarray) -> dict:
    if not np.isfinite(predicted).all() or (predicted < 0).any():
        raise ValueError("Модель предсказывает отрицательные или бесконечные цены")
    relative_error = np.abs(predicted - actual) / actual
    log_error = np.log1p(predicted) - np.log1p(actual)
    return {
        "rows": len(actual),
        "rmsle": float(np.sqrt(np.mean(log_error ** 2))),
        "mdape_pct": float(100 * np.median(relative_error)),
        "mape_pct": float(100 * np.mean(relative_error)),
    }


def evaluate_predictions(offers: pd.DataFrame, predicted: np.ndarray) -> dict:
    actual = offers[PRICE].to_numpy()
    by_unit = {}
    for unit in sorted(offers[UNIT].unique()):
        mask = offers[UNIT].eq(unit).to_numpy()
        by_unit[unit] = price_metrics(actual[mask], predicted[mask])
    return {"overall": price_metrics(actual, predicted), "by_unit": by_unit}
