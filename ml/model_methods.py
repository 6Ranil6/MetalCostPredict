"""Обучение и прогноз для исследуемых моделей без CatBoost."""

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer, TransformedTargetRegressor
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.impute import MissingIndicator, SimpleImputer
from sklearn.linear_model import LinearRegression
from sklearn.neural_network import MLPRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer, OneHotEncoder, StandardScaler
from threadpoolctl import threadpool_limits

from config import CAT_FEATURES, IMPORTANT_FEATURES, NUMERIC_FEATURES
from ml.price_data import PRICE, UNIT


RATES = (0, 10, 30, 50)
SEEDS = (42, 43, 44, 45, 46)
MASK_FEATURES = (
    "Размер_A", "Размер_B", "Размер_C", "Толщина", "Максимальная_длина",
    "Основная_марка", "Номер_стандарта",
)
MISSING_CATEGORIES = {"отсутствует", "не указан"}
TEXT_FEATURES = {"Наименование": 2048, "Условие_цены": 256}
CATEGORY_MIN_FREQUENCY = 5
TEXT_NGRAM_RANGE = (1, 4)
LINEAR_PARAMS = {"tol": 1e-5}
MLP_PARAMS = {
    "hidden_layer_sizes": (64, 32), "activation": "relu", "solver": "adam",
    "batch_size": 256, "max_iter": 80, "n_iter_no_change": 10, "random_state": 42,
}


def fit_median(train: pd.DataFrame, previous=None) -> tuple:
    # Для точного пересчёта медианы храним по одной цене на ключ предложения.
    state = train[[UNIT, "Наименование", PRICE]].copy()
    keys = train[IMPORTANT_FEATURES].astype({column: "float64" for column in NUMERIC_FEATURES})
    state.index = pd.util.hash_pandas_object(keys, index=False)
    if previous is not None:
        state = pd.concat([previous[3], state])
    train = state.loc[~state.index.duplicated(keep="last")]
    return (
        train.groupby([UNIT, "Наименование"])[PRICE].median(),
        train.groupby(UNIT)[PRICE].median(),
        train[PRICE].median(), train,
    )


def predict_median(model: tuple, test: pd.DataFrame) -> np.ndarray:
    by_product, by_unit, overall, _ = model
    keys = pd.MultiIndex.from_frame(test[[UNIT, "Наименование"]])
    return (
        pd.Series(by_product.reindex(keys).to_numpy(), index=test.index)
        .fillna(test[UNIT].map(by_unit))
        .fillna(overall)
        .to_numpy()
    )


def signed_log_sizes(values):
    numeric = np.asarray(values, dtype=np.float32)
    return np.sign(numeric) * np.log1p(np.abs(numeric))


def fit_tabular_regression(
    train: pd.DataFrame, model_id: str, threads: int
) -> TransformedTargetRegressor:
    numeric = Pipeline([
        ("log_sizes", FunctionTransformer(signed_log_sizes)),
        ("impute", SimpleImputer(strategy="median", keep_empty_features=True)),
        ("scale", StandardScaler()),
    ])
    categoricals = [column for column in CAT_FEATURES if column not in TEXT_FEATURES]
    features = ColumnTransformer([
        ("numeric", numeric, NUMERIC_FEATURES),
        ("missing", MissingIndicator(features="all"), NUMERIC_FEATURES),
        ("category", OneHotEncoder(
            handle_unknown="infrequent_if_exist",
            min_frequency=CATEGORY_MIN_FREQUENCY,
            dtype=np.float32,
        ), categoricals),
        *[
            (f"text_{index}", TfidfVectorizer(
                analyzer="char", ngram_range=TEXT_NGRAM_RANGE,
                max_features=limit, dtype=np.float32,
            ), column)
            for index, (column, limit) in enumerate(TEXT_FEATURES.items())
        ],
    ], sparse_threshold=1.0)
    if model_id == "linear_regression":
        estimator = LinearRegression(**LINEAR_PARAMS)
    elif model_id == "mlp":
        estimator = MLPRegressor(**MLP_PARAMS)
    else:
        raise ValueError(f"Неизвестная модель регрессии: {model_id}")
    model = TransformedTargetRegressor(
        regressor=Pipeline([("features", features), ("model", estimator)]),
        transformer=StandardScaler(),
    )
    with threadpool_limits(limits=threads):
        return model.fit(train, np.log1p(train[PRICE]))


def update_tabular(model, train, model_id, threads):
    """Сохраняем словари, масштабы и пространство признаков действующей модели."""
    with threadpool_limits(limits=threads):
        steps = model.regressor_.named_steps
        x = steps["features"].transform(train)
        y = model.transformer_.transform(np.log1p(train[[PRICE]].to_numpy())).ravel()
        estimator = steps["model"]
        if model_id == "linear_regression":
            # Шаг градиентного спуска по MSE с точным поиском длины шага.
            residual = y - estimator.predict(x)
            direction = x.T @ residual
            bias = residual.sum()
            projected = x @ direction + bias
            norm = projected @ projected
            if norm > 0:
                step = (residual @ projected) / norm
                estimator.coef_ += step * direction
                estimator.intercept_ += step * bias
        else:
            estimator.partial_fit(x, y)
    return model


def predict_tabular(model: TransformedTargetRegressor, test: pd.DataFrame, threads: int) -> np.ndarray:
    with threadpool_limits(limits=threads):
        log_price = model.predict(test).astype("float64")
    return np.expm1(np.maximum(log_price, 0))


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
