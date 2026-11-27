import json

from catboost import CatBoostRegressor
import numpy as np
import pandas as pd
import pytest

import model
from ml import pipeline, snapshots
from ml.price_data import PRICE, UNIT, load_offers, product_groups, sha256


def test_snapshot_preserves_price_units_and_source(tmp_path, monkeypatch):
    url = "https://23met.ru/plist/example"
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps([url]), encoding="utf-8")
    monkeypatch.setattr(snapshots, "SOURCE_LIST", sources)

    async def download(urls, directory):
        assert urls == {"example": url}
        directory.mkdir()
        (directory / "example.html").write_text(
            """<title>прайс-лист — 23MET.ru</title>
            <table class="tablesorter">
            <thead><tr><th>Наименование</th><th>Размер</th><th>Стандарт</th>
            <th colspan="2">Цена, р./т</th><th>Цена, р./шт.</th></tr></thead>
            <tbody><tr><td>Труба</td><td>40х2</td><td>ГОСТ 10704-91</td>
            <td>10 000 &gt;2т</td><td>11 000 1-2т</td><td>500</td></tr></tbody>
            </table>""",
            encoding="utf-8",
        )

    monkeypatch.setattr(snapshots, "download_price_lists", download)
    snapshots.collect_snapshot(tmp_path, archive=False)
    snapshot = tmp_path / "snapshot"
    offers = pd.read_csv(snapshot / "data.csv")
    assert set(zip(offers[UNIT], offers[PRICE])) == {("р./т", 10000), ("р./т", 11000), ("р./шт.", 500)}
    assert set(offers["Условие_цены"].dropna()) == {">2т", "1-2т"}
    assert offers["source_url"].tolist() == [url] * 3
    assert offers["Тип_стандарта"].tolist() == ["ГОСТ"] * 3
    metadata = pipeline.read_json(snapshot / "metadata.json")
    assert metadata["sources_with_prices"] == [url]
    assert metadata["collected_at"]
    assert metadata["sha256"] == sha256(snapshot / "data.csv")


def test_holdout_keeps_same_product_together(tmp_path):
    products = np.arange(1, 700)
    offers = pd.DataFrame({"Наименование": "Труба", "Размер_A": products, UNIT: "р./т", PRICE: 2 * products})
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    source = snapshot / "data.csv"
    pd.concat([offers, offers.assign(**{UNIT: "р./шт.", PRICE: products})]).to_csv(source, index=False)
    pipeline.write_json(snapshot / "metadata.json", {"source": "legacy_csv", "sha256": sha256(source)})

    pipeline.prepare_dataset(tmp_path)

    train = product_groups(load_offers(tmp_path / "train.csv"))
    holdout = product_groups(load_offers(tmp_path / "holdout.csv"))
    assert set(train).isdisjoint(holdout)
    assert len(train) + len(holdout) == 2 * len(products)


def test_publish_gate_and_backend_reload(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    features = pd.DataFrame({"Размер_A": [1.0, 2.0, 3.0, 4.0]})
    incumbent = models / model.BASE_MODEL_NAME
    candidate = tmp_path / "candidate.cb"
    active = models / model.ACTIVE_MODEL_NAME
    for multiplier, path in [(100, incumbent), (1, candidate)]:
        estimator = CatBoostRegressor(iterations=4, thread_count=1, verbose=False, allow_writing_files=False)
        estimator.fit(features, np.log1p(features["Размер_A"] * multiplier))
        estimator.save_model(str(path))

    monkeypatch.setattr(model, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(model, "_file_signatures", {})
    monkeypatch.setattr(model, "_loaded_path", None)
    monkeypatch.setattr(model, "model", CatBoostRegressor())
    original_predictions = model.get_model_predict(features)

    report_path = tmp_path / "quality.json"
    report = {
        "snapshot": {"source": "23met.ru"},
        "candidate_better": False,
        "candidate": {"sha256": sha256(candidate)},
        "reference": {"sha256": sha256(incumbent)},
    }
    pipeline.write_json(report_path, report)
    assert pipeline.publish_candidate(tmp_path, models, publish=True) == "not_improved"
    assert not active.exists()
    report["candidate_better"] = True
    pipeline.write_json(report_path, report)
    assert pipeline.publish_candidate(tmp_path, models, publish=False) == "dry_run"
    assert not active.exists()
    assert pipeline.publish_candidate(tmp_path, models, publish=True) == "published"
    assert pipeline.publish_candidate(tmp_path, models, publish=True) == "published"
    assert sha256(incumbent) == report["reference"]["sha256"]
    assert sha256(active) == report["candidate"]["sha256"]
    assert (model.get_model_predict(features) < original_predictions).all()

    active.write_bytes(b"invalid")
    last_predictions = model.get_model_predict(features)
    assert (last_predictions < original_predictions).all()
    with pytest.raises(RuntimeError, match="Действующая модель изменилась"):
        pipeline.publish_candidate(tmp_path, models, publish=True)
