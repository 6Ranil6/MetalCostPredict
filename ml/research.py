"""Воспроизводимое сравнение моделей и эксперимент с пропусками для НИР."""

import argparse
import json
from pathlib import Path

from catboost import CatBoostRegressor
import matplotlib
import numpy as np
import pandas as pd
import sklearn
from sklearn.model_selection import GroupKFold

from config import CAT_FEATURES, IMPORTANT_FEATURES
from model import predict_prices
from ml.model_methods import (
    LINEAR_PARAMS, MASK_FEATURES, MLP_PARAMS, RATES, SEEDS,
    fit_median, fit_tabular_regression, mask_observed_features, missing_mask,
    predict_median, predict_tabular,
)
from ml.price_data import (
    PRICE, UNIT, catboost_parameters, evaluate_predictions, load_offers,
    price_metrics, product_groups, sha256,
)


TABULAR_MODELS = {"Линейная регрессия": "linear_regression", "MLP": "mlp"}
MODELS = ("Медиана", "CatBoost", *TABULAR_MODELS)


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
        predictions["Медиана"][test_index] = predict_median(fit_median(train), test)
        for name, model_id in TABULAR_MODELS.items():
            fitted = fit_tabular_regression(train, model_id, parameters["thread_count"])
            predictions[name][test_index] = predict_tabular(fitted, test, parameters["thread_count"])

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
    results["CatBoost"]["missing_experiment"] = missingness

    return {
        "dataset": {
            "name": dataset.name, "sha256": sha256(dataset), "offers": len(offers),
            "product_groups": groups.nunique(), "unit_counts": offers[UNIT].value_counts().to_dict(),
            "missing_pct": {feature: 100 * missing_mask(offers[feature]).mean()
                            for feature in IMPORTANT_FEATURES},
        },
        "parameters": {"catboost": parameters, "linear_regression": LINEAR_PARAMS,
                       "mlp": MLP_PARAMS, "mask_seeds": SEEDS,
                       "mask_features": MASK_FEATURES, "scikit_learn_version": sklearn.__version__},
        "models": results,
        "folds": folds,
        "catboost_importance": dict(zip(IMPORTANT_FEATURES, np.mean(importances, axis=0))),
    }


def plot_results(result: dict, output: Path) -> None:
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(10, 4), layout="constrained")
    palette = ["#627583", "#216873", "#9b5a37", "#6d5297"]
    errors = [result["models"][name]["overall"]["rmsle"] for name in MODELS]
    axes[0].barh(MODELS[::-1], errors[::-1], color=palette[::-1])
    axes[0].set_xlabel("RMSLE")
    axes[0].set_title("Сравнение моделей")
    for index, error in enumerate(errors[::-1]):
        axes[0].annotate(f"{error:.3f}".replace(".", ","), (error, index),
                         xytext=(5, 0), textcoords="offset points", va="center")
    axes[0].set_xlim(0, max(errors) * 1.2)

    for name, color in zip(MODELS, palette):
        experiment = result["models"][name].get("missing_experiment")
        if experiment is None:
            continue
        scores = [experiment[str(rate)] for rate in RATES]
        axes[1].errorbar(RATES, [score["rmsle"] for score in scores],
                         yerr=[score["rmsle_std"] for score in scores],
                         marker="o", capsize=3, color=color, label=name)
    axes[1].set_xticks(RATES)
    axes[1].set_xlabel("Дополнительно скрытые значения, %")
    axes[1].set_ylabel("RMSLE")
    axes[1].set_title("Влияние пропусков")
    axes[1].grid(axis="y", alpha=0.25)
    axes[1].legend(fontsize=8, frameon=False)
    fig.savefig(output, dpi=180)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("ml/data/preprocessing_result.csv"))
    parser.add_argument("--output", type=Path, default=Path("ml/research_cross_validation.json"))
    args = parser.parse_args()
    result = run_experiments(args.dataset)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                           encoding="utf-8")
    plot_results(result, args.output.with_suffix(".png"))


if __name__ == "__main__":
    main()
