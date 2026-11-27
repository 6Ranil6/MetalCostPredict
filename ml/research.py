"""Воспроизводимое сравнение моделей и эксперимент с пропусками для НИР."""

import argparse
import json
from pathlib import Path

from catboost import CatBoostRegressor
import matplotlib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.model_selection import GroupKFold
from sklearn.preprocessing import TargetEncoder
from threadpoolctl import threadpool_limits

from config import CAT_FEATURES, IMPORTANT_FEATURES, NUMERIC_FEATURES
from model import predict_prices
from ml.price_data import (
    PRICE, UNIT, catboost_parameters, evaluate_predictions, load_offers,
    price_metrics, product_groups, sha256,
)


MODELS = ("Медиана", "HistGradientBoosting", "CatBoost")
RATES = (0, 10, 30, 50)
SEEDS = (42, 43, 44, 45, 46)
MASK_FEATURES = (
    "Размер_A", "Размер_B", "Размер_C", "Толщина", "Максимальная_длина",
    "Основная_марка", "Номер_стандарта",
)
MISSING_CATEGORIES = {"отсутствует", "не указан"}
HIST_PARAMS = {
    "max_iter": 350, "learning_rate": 0.08, "max_leaf_nodes": 31,
    "early_stopping": False, "random_state": 42,
}


def median_predictions(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    keys = [UNIT, "Наименование"]
    by_product = train.groupby(keys)[PRICE].median()
    by_unit = train.groupby(UNIT)[PRICE].median()
    estimates = by_product.reindex(pd.MultiIndex.from_frame(test[keys])).to_numpy()
    return (
        pd.Series(estimates, index=test.index)
        .fillna(test[UNIT].map(by_unit))
        .fillna(train[PRICE].median())
        .to_numpy()
    )


def histogram_predictions(
    train: pd.DataFrame, test: pd.DataFrame, target: pd.Series
) -> np.ndarray:
    inner_splits = list(GroupKFold(n_splits=5).split(train, groups=product_groups(train)))
    encoder = TargetEncoder(target_type="continuous", cv=inner_splits)
    train_encoded = encoder.fit_transform(train[CAT_FEATURES], target)
    test_encoded = encoder.transform(test[CAT_FEATURES])
    train_features = np.column_stack([train[NUMERIC_FEATURES], train_encoded])
    test_features = np.column_stack([test[NUMERIC_FEATURES], test_encoded])
    model = HistGradientBoostingRegressor(**HIST_PARAMS).fit(train_features, target)
    return np.expm1(model.predict(test_features))


def missing_mask(values: pd.Series) -> pd.Series:
    if values.name in NUMERIC_FEATURES:
        return values.isna()
    return values.str.lower().isin(MISSING_CATEGORIES)


def mask_observed_features(test: pd.DataFrame, rate: float, seed: int) -> pd.DataFrame:
    masked = test.copy()
    rng = np.random.default_rng(seed)
    for feature in MASK_FEATURES:
        selected = ~missing_mask(test[feature]) & (rng.random(len(test)) < rate)
        masked.loc[selected, feature] = np.nan if feature in NUMERIC_FEATURES else "отсутствует"
    return masked


def run_experiments(dataset: Path) -> dict:
    offers = load_offers(dataset)
    groups = product_groups(offers)
    parameters = catboost_parameters()
    predictions = {name: np.empty(len(offers)) for name in MODELS}
    masked_predictions = {
        rate: [np.empty(len(offers)) for _ in SEEDS] for rate in RATES if rate
    }
    importances = []
    folds = []
    for fold, (train_index, test_index) in enumerate(
        GroupKFold(n_splits=3).split(offers, groups=groups), start=1
    ):
        train, test = offers.iloc[train_index], offers.iloc[test_index]
        target = np.log1p(train[PRICE])
        predictions["Медиана"][test_index] = median_predictions(train, test)
        with threadpool_limits(limits=parameters["thread_count"]):
            predictions["HistGradientBoosting"][test_index] = histogram_predictions(train, test, target)

        model = CatBoostRegressor(**parameters)
        model.fit(train[IMPORTANT_FEATURES], target, cat_features=CAT_FEATURES)
        predictions["CatBoost"][test_index] = predict_prices(model, test, parameters["thread_count"])
        importances.append(model.feature_importances_)
        for rate, seed_predictions in masked_predictions.items():
            for seed, result in zip(SEEDS, seed_predictions):
                masked = mask_observed_features(test, rate / 100, seed + 100 * fold)
                result[test_index] = predict_prices(model, masked, parameters["thread_count"])

        folds.append({
            "fold": fold, "train_rows": len(train), "test_rows": len(test),
            "metrics": {name: price_metrics(test[PRICE].to_numpy(), values[test_index])
                        for name, values in predictions.items()},
        })
        print(f"Завершено разбиение {fold}/3", flush=True)

    results = {
        name: evaluate_predictions(offers, predicted) for name, predicted in predictions.items()
    }
    missingness = {}
    for rate in RATES:
        repeats = masked_predictions.get(rate, [predictions["CatBoost"]])
        scores = [
            price_metrics(offers[PRICE].to_numpy(), predictions) for predictions in repeats
        ]
        missingness[str(rate)] = {
            "repeats": len(scores),
            "rmsle": float(np.mean([score["rmsle"] for score in scores])),
            "rmsle_std": float(np.std([score["rmsle"] for score in scores])),
            "mdape_pct": float(np.mean([score["mdape_pct"] for score in scores])),
        }

    return {
        "dataset": {
            "name": dataset.name, "sha256": sha256(dataset), "offers": len(offers),
            "product_groups": groups.nunique(), "unit_counts": offers[UNIT].value_counts().to_dict(),
            "missing_pct": {feature: 100 * missing_mask(offers[feature]).mean()
                            for feature in IMPORTANT_FEATURES},
        },
        "parameters": {"catboost": parameters, "histogram": HIST_PARAMS, "mask_seeds": SEEDS,
                       "mask_features": MASK_FEATURES, "scikit_learn_version": sklearn.__version__},
        "models": results,
        "folds": folds,
        "missing_experiment": missingness,
        "catboost_importance": dict(zip(IMPORTANT_FEATURES, np.mean(importances, axis=0))),
    }


def plot_results(result: dict, output: Path) -> None:
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(10, 4), layout="constrained")
    errors = [result["models"][name]["overall"]["rmsle"] for name in MODELS]
    axes[0].barh(MODELS[::-1], errors[::-1], color=["#196674", "#508d98", "#8ca7ad"])
    axes[0].set_xlabel("RMSLE")
    axes[0].set_title("Сравнение моделей")
    for index, error in enumerate(errors[::-1]):
        axes[0].annotate(f"{error:.3f}".replace(".", ","), (error, index),
                         xytext=(5, 0), textcoords="offset points", va="center")
    axes[0].set_xlim(0, max(errors) * 1.2)

    scores = [result["missing_experiment"][str(rate)] for rate in RATES]
    axes[1].errorbar(RATES, [score["rmsle"] for score in scores],
                     yerr=[score["rmsle_std"] for score in scores],
                     marker="o", capsize=4, color="#196674")
    axes[1].set_xticks(RATES)
    axes[1].set_xlabel("Дополнительно скрытые значения, %")
    axes[1].set_ylabel("RMSLE")
    axes[1].set_title("Влияние пропусков на CatBoost")
    axes[1].grid(axis="y", alpha=0.25)
    fig.savefig(output, dpi=180)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("ml/data/preprocessing_result.csv"))
    parser.add_argument("--output", type=Path, default=Path("ml/research_results.json"))
    args = parser.parse_args()
    result = run_experiments(args.dataset)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                           encoding="utf-8")
    plot_results(result, args.output.with_suffix(".png"))


if __name__ == "__main__":
    main()
