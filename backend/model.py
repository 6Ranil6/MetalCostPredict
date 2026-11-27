"""Загрузка и использование модели CatBoost."""

import logging
from pathlib import Path
from threading import Lock

import numpy as np
import pandas as pd
from catboost import CatBoostError, CatBoostRegressor

from config import BASE_DIR, CAT_FEATURES, IMPORTANT_FEATURES


LOGGER = logging.getLogger(__name__)
ACTIVE_MODEL_NAME = "model.active.cb"
BASE_MODEL_NAME = "model.cb"
model = CatBoostRegressor()
_load_lock = Lock()
_file_signatures = {}
_loaded_path = None


def load_compatible_model(path: Path) -> CatBoostRegressor:
    loaded = CatBoostRegressor().load_model(str(path))
    features = loaded.feature_names_
    categorical = {features[index] for index in loaded.get_cat_feature_indices()}
    if (
        not features
        or len(set(features)) != len(features)
        or not set(features).issubset(IMPORTANT_FEATURES)
        or categorical != set(features).intersection(CAT_FEATURES)
    ):
        raise ValueError(f"Модель {path} несовместима со схемой признаков backend")
    return loaded


def available_model_paths(base_dir: Path) -> tuple[Path, Path, Path]:
    return (
        base_dir / "models" / ACTIVE_MODEL_NAME,
        base_dir / "models" / BASE_MODEL_NAME,
        base_dir / "modles" / BASE_MODEL_NAME,
    )


def load_local_model() -> None:
    """Подхватывает атомарно опубликованную модель при следующем прогнозе."""
    global model, _loaded_path

    with _load_lock:
        for path in available_model_paths(Path(BASE_DIR)):
            try:
                info = path.stat()
            except FileNotFoundError:
                _file_signatures.pop(path, None)
                continue
            except OSError:
                LOGGER.exception("Не удалось прочитать сведения о модели %s", path)
                continue

            signature = (info.st_ino, info.st_mtime_ns, info.st_size)
            if _file_signatures.get(path) == signature:
                if path == _loaded_path:
                    return
                continue

            try:
                loaded = load_compatible_model(path)
            except (CatBoostError, OSError, ValueError):
                LOGGER.exception("Не удалось загрузить модель %s", path)
                _file_signatures[path] = signature
                if path == _loaded_path:
                    return
                continue

            if _loaded_path is not None and _loaded_path != path:
                _file_signatures.pop(_loaded_path, None)
            model = loaded
            _loaded_path = path
            _file_signatures[path] = signature
            LOGGER.info("Загружена модель CatBoost из %s", path)
            return


def predict_prices(
    estimator: CatBoostRegressor, df: pd.DataFrame, thread_count: int = -1
) -> np.ndarray:
    prediction = estimator.predict(
        df[estimator.feature_names_], thread_count=thread_count
    )
    return np.maximum(np.expm1(np.atleast_1d(prediction)), 0)


def get_model_predict(df: pd.DataFrame) -> np.ndarray:
    load_local_model()
    return predict_prices(model, df)
