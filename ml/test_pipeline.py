from collections import Counter
import asyncio
from io import BytesIO
import json
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from catboost import CatBoostRegressor
import joblib
import numpy as np
import pandas as pd
import pytest
from scipy.sparse import issparse

import model
import price_snapshot
import GoogleParser
from ml import pipeline, snapshots, yt_store
from ml.model_methods import predict_tabular
from ml.price_data import PRICE, UNIT, load_offers, product_groups, sha256, validate_snapshot


def scraperapi_response(payload, status=200):
    response = GoogleParser.requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response._content_consumed = True
    return response


@pytest.mark.parametrize("source", ["saved", "yaml", "env"])
def test_snapshot_preserves_price_units_and_source(tmp_path, monkeypatch, source):
    url = "https://23met.ru/plist/example"
    saved_links = tmp_path / "links.json"
    pipeline.write_json(saved_links, [url])
    monkeypatch.setattr(price_snapshot, "SOURCE_LIST", saved_links)

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """API_KEYS:
  exhausted: {API_KEY: exhausted-key, MAX_CREDIT: 25, USED_CREDIT: 25}
  available: {API_KEY: yaml-key, MAX_CREDIT: 25, USED_CREDIT: 0}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(GoogleParser, "CONFIG_PATH", config_path)
    expected_key = "env-key" if source == "env" else "yaml-key"
    monkeypatch.setenv("SCRAPERAPI_KEY", "env-key" if source == "env" else "")

    job_id = "0962a8e0-5f1a-4e14-bf8c-5efcc18f0953"
    job_status_path = (
        f"/structured/google/search/{job_id}" if source == "env" else f"/jobs/{job_id}"
    )
    requests_sent = Counter()

    def submit(endpoint, *, json, **options):
        assert source != "saved", "Сохранённые ссылки не требуют вызова ScraperAPI"
        assert endpoint == "https://async.scraperapi.com/jobs"
        assert json["apiKey"] == expected_key
        google = urlsplit(json["url"])
        assert (google.scheme, google.netloc, google.path) == ("https", "www.google.com", "/search")
        query = parse_qs(google.query)
        assert query.pop("uule") == ["w+CAIQICIUTW9zY293LE1vc2NvdyxSdXNzaWE="]
        assert query == {"q": ["site:23met.ru прайс-лист"], "hl": ["ru"], "udm": ["14"]}
        assert json["apiParams"] == {"device_type": "desktop", "autoparse": False, "output_format": "markdown"}
        assert not options["allow_redirects"]
        requests_sent["submit"] += 1
        return SimpleNamespace(
            status_code=201,
            json=lambda: {"id": job_id, "statusUrl": f"http://async.scraperapi.com{job_status_path}"},
        )

    def poll(endpoint, **options):
        assert not options["allow_redirects"]
        requests_sent["poll"] += 1
        if source == "env" and requests_sent["poll"] == 1:
            assert endpoint == f"https://async.scraperapi.com{job_status_path}"
            return scraperapi_response({}, 404)
        assert endpoint == f"https://async.scraperapi.com/jobs/{job_id}"
        regular_poll = requests_sent["poll"] - int(source == "env")
        if regular_poll == 1:
            raise GoogleParser.requests.ConnectionError
        if regular_poll == 2:
            return scraperapi_response({"status": "running"})
        body = (
            "[Прайс-лист 23МЕТ https://23met.ru › plist › example](/goto?url=CAES123)"
            "\n[Другой сайт](https://example.com/plist/example)"
            if source == "env"
            else (
                '<a href="/goto?url=CAES123"><cite>https://23met.ru<span> › plist › example</span></cite></a>'
                f'<a href="{url}?from=google">Дубликат</a>'
                '<cite>https://sub.23met.ru › plist › regional</cite>'
                '<cite>https://23met.ru › plist › incomplete…</cite>'
            )
        )
        return scraperapi_response({"status": "finished", "response": {"statusCode": 200, "body": body}})

    monkeypatch.setattr(
        GoogleParser, "scraperapi_session", lambda: SimpleNamespace(post=submit, get=poll, close=lambda: None)
    )
    monkeypatch.setattr(GoogleParser, "sleep", lambda seconds: None)

    async def download(urls, directory, *, cooldown):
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

    monkeypatch.setattr(price_snapshot, "download_price_lists", download)
    snapshots.collect_snapshot(tmp_path, archive=False, refresh_sources=source != "saved")
    snapshot = tmp_path / "snapshot"
    offers = pd.read_csv(snapshot / "data.csv")
    assert set(zip(offers[UNIT], offers[PRICE])) == {("р./т", 10000), ("р./т", 11000), ("р./шт.", 500)}
    assert set(offers["Условие_цены"].dropna()) == {">2т", "1-2т"}
    assert offers["source_url"].tolist() == [url] * 3
    assert offers["Тип_стандарта"].tolist() == ["ГОСТ"] * 3
    metadata = pipeline.read_json(snapshot / "metadata.json")
    assert metadata["requested_urls"] == [url]
    assert metadata["collected_at"]
    assert metadata["sha256"] == sha256(snapshot / "data.csv")
    assert pipeline.read_json(tmp_path / "ALL_HREFS.json") == [url]
    assert pipeline.read_json(snapshot / "ALL_HREFS.json") == [url]
    if source == "saved":
        assert not requests_sent
        assert metadata["links_source"] == "saved"
    else:
        assert metadata["links_source"] == "google"
        assert (tmp_path / "scraperapi-status.url").read_text() == f"https://async.scraperapi.com/jobs/{job_id}"
        assert GoogleParser.GoogleParser.discover_price_list_links(tmp_path)
        assert requests_sent == {"submit": 1, "poll": 3 + int(source == "env")}


def test_snapshot_keeps_call_for_price_and_skips_pages_without_price_list(tmp_path, monkeypatch):
    urls = [f"https://23met.ru/plist/{slug}" for slug in ("quote", "wrong-table", "no-table")]
    links = tmp_path / "links.json"
    pipeline.write_json(links, urls)
    monkeypatch.setattr(price_snapshot, "SOURCE_LIST", links)
    html_dir = tmp_path / "html"
    html_dir.mkdir()
    title = "<title>прайс-лист — 23MET.ru</title>"
    (html_dir / "quote.html").write_text(title + """
        <table class="tablesorter">
        <thead><tr><th>Наименование</th><th>Цена, р./т</th></tr></thead>
        <tbody><tr><td>Труба</td><td>звоните</td></tr></tbody>
        </table>""", encoding="utf-8")
    (html_dir / "wrong-table.html").write_text(title + """
        <table class="tablesorter">
        <thead><tr><th>Наименование</th><th>Контакт</th></tr></thead>
        <tbody><tr><td>Отдел продаж</td><td>Москва</td></tr></tbody>
        </table>""", encoding="utf-8")
    (html_dir / "no-table.html").write_text(title, encoding="utf-8")

    snapshots.collect_snapshot(tmp_path, archive=False, refresh_sources=False)
    snapshot = tmp_path / "snapshot"
    validate_snapshot(snapshot)
    raw = pd.read_csv(snapshot / "raw.csv")
    processed = pd.read_csv(snapshot / "data.csv")
    assert raw["Цена, р./т"].tolist() == ["звоните"]
    assert processed["source_url"].tolist() == [urls[0]]
    assert processed["Звоните"].tolist() == [True]
    assert processed[PRICE].isna().all()
    assert load_offers(snapshot / "data.csv").empty
    assert pipeline.read_json(snapshot / "ALL_HREFS.json") == urls


def test_scraperapi_reads_legacy_structured_cache(tmp_path):
    url = "https://23met.ru/plist/example"
    (tmp_path / "google-search.json").write_text(
        json.dumps({"organic_results": [{"link": url}]}), encoding="utf-8"
    )
    assert GoogleParser.GoogleParser.discover_price_list_links(tmp_path) == [url]


def test_standalone_refresh_uses_shared_search_and_writes_source_list(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(
        "API_KEYS:\n  tester: {API_KEY: test-key, MAX_CREDIT: 50, USED_CREDIT: 0}\n",
        encoding="utf-8",
    )
    source_list = tmp_path / "ALL_HREFS.json"
    monkeypatch.setattr(GoogleParser, "CONFIG_PATH", config)
    monkeypatch.setattr(GoogleParser, "SOURCE_LIST", source_list)
    offsets = []

    def discover(state_dir, api_key, *, start, num):
        assert state_dir.is_dir() and api_key == "test-key" and num == 10
        offsets.append(start)
        return [f"https://23met.ru/plist/supplier-{start}"]

    monkeypatch.setattr(GoogleParser.GoogleParser, "discover_price_list_links", discover)
    urls = GoogleParser.GoogleParser.refresh_saved_price_lists(num=10, start=0, stop=10)
    assert offsets == [0, 10]
    assert pipeline.read_json(source_list) == list(urls.values())
    assert len(urls) == 2
    assert GoogleParser.load_config(config)["API_KEYS"]["tester"]["USED_CREDIT"] == 50


def test_scraperapi_uncertain_submission_is_not_repeated(tmp_path, monkeypatch):
    submitted = []

    def time_out(*args, **kwargs):
        submitted.append(True)
        raise GoogleParser.requests.exceptions.ReadTimeout("api_key=test-key")

    monkeypatch.setattr(
        GoogleParser, "scraperapi_session", lambda: SimpleNamespace(post=time_out, close=lambda: None)
    )
    discover = GoogleParser.GoogleParser.discover_price_list_links
    with pytest.raises(RuntimeError, match="ReadTimeout") as error:
        discover(tmp_path, "test-key")
    assert "test-key" not in str(error.value)
    with pytest.raises(RuntimeError, match="ID задания недоступен"):
        discover(tmp_path, "test-key")
    assert len(submitted) == 1


def test_scraperapi_rejects_status_url_on_another_host(tmp_path, monkeypatch):
    job_id = "0962a8e0-5f1a-4e14-bf8c-5efcc18f0953"

    def unexpected_request(*args, **kwargs):
        pytest.fail("Запрос статуса ушёл на посторонний хост")

    monkeypatch.setattr(GoogleParser, "scraperapi_session", lambda: SimpleNamespace(
        post=lambda *args, **kwargs: scraperapi_response(
            {"id": job_id, "statusUrl": f"https://example.com/jobs/{job_id}"}, 201
        ),
        get=unexpected_request,
        close=lambda: None,
    ))
    with pytest.raises(ValueError, match="недопустимый URL"):
        GoogleParser.GoogleParser.discover_price_list_links(tmp_path, "test-key")
    assert (tmp_path / "scraperapi-web-job.id").read_text() == job_id


def test_scraperapi_reads_complete_google_results_before_truncated_footer():
    url = "https://23met.ru/plist/example"
    text = f"# Результаты поиска\n[Прайс]({url})\n# Навигация по страницам\nОборванный ответ"
    encoded = json.dumps({"status": "finished", "response": {"statusCode": 200, "body": text}}, ensure_ascii=False)

    def status_response(prefix):
        def iter_content(**kwargs):
            yield prefix.encode()
            raise GoogleParser.requests.exceptions.ChunkedEncodingError
        return SimpleNamespace(iter_content=iter_content)

    prefix = encoded.split("Оборванный ответ", 1)[0]
    payload = GoogleParser.read_google_job_status(status_response(prefix), markdown_job=True)
    assert GoogleParser.parse_google_response(payload, structured=False) == [url]
    with pytest.raises(GoogleParser.requests.exceptions.ChunkedEncodingError):
        GoogleParser.read_google_job_status(status_response(prefix.split("Навигация", 1)[0]), markdown_job=True)


def test_price_lists_wait_after_429_and_keep_downloaded_pages(tmp_path, monkeypatch):
    response_statuses = iter((429, 200))
    requested = []
    sleeps = []
    now = 1000

    class Response:
        def __init__(self, status):
            self.status = status
            self.headers = {"Retry-After": "3"} if status == 429 else {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def text(self):
            return "fresh price list"

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, *, allow_redirects):
            assert not allow_redirects
            requested.append(url)
            return Response(next(response_statuses))

    async def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    monkeypatch.setattr(price_snapshot.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(price_snapshot.asyncio, "sleep", sleep)
    monkeypatch.setattr(price_snapshot, "time", lambda: now)
    html_dir = tmp_path / "html"
    html_dir.mkdir()
    (html_dir / "saved.html").write_text("existing price list")
    urls = {"saved": "https://23met.ru/plist/saved", "fresh": "https://23met.ru/plist/fresh"}
    asyncio.run(price_snapshot.download_price_lists(urls, html_dir))
    assert requested == [urls["fresh"]] * 2
    assert sleeps[-1] == 3
    assert (html_dir / "fresh.html").read_text() == "fresh price list"
    assert (html_dir / "saved.html").read_text() == "existing price list"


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
    assert not (tmp_path / "finetune.csv").exists()


@pytest.mark.parametrize("finetune", [False, True])
def test_download_only_target_partition(tmp_path, monkeypatch, finetune):
    client = SimpleNamespace(read_file=lambda path: BytesIO(path.encode()))
    monkeypatch.setattr(yt_store, "yt_client", lambda: client)
    args = ["ml.pipeline", "download", str(tmp_path)]
    expected = "2026-12-13T12-37-50" if finetune else "2026-11-27T22-10-42"
    if finetune:
        args.extend(["--finetune", "--snapshot-id", expected])
    monkeypatch.setattr(sys, "argv", args)
    pipeline.main()
    assert pipeline.read_json(tmp_path / "dataset.json")["snapshot_ids"] == [expected]
    assert (tmp_path / "snapshot/data.csv").read_text().endswith(expected + "/data.csv")


def test_fuzzy_release_example():
    from ml.release import release_decision

    def metrics(total, segment):
        return {"overall": {"rmsle": total}, "by_unit": {"р./м2": {"rmsle": segment}}}

    reference = metrics(.24030, .19303)
    result = release_decision(metrics(.23615, .19524), reference, [True, True, False, False], .016, .030)
    assert result["v"] == .6
    assert result["rules"]["8"]["q"] == pytest.approx(.215, abs=.001)
    assert result["score"] == pytest.approx(.1087, abs=.002)
    assert result["decision"] == "release"
    assert release_decision(metrics(.25, .19), reference, [])["decision"] == "keep"
    assert release_decision(metrics(.20, .22), reference, [])["decision"] == "keep"
    assert release_decision(metrics(.239, .20), reference, [])["decision"] == "keep"


@pytest.mark.parametrize("name", pipeline.MODEL_IDS)
def test_update_from_production(tmp_path, monkeypatch, name):
    models = tmp_path / "models"
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    sizes = np.arange(1, 700)
    monkeypatch.setattr(pipeline, "catboost_parameters", lambda: dict(
        thread_count=1, iterations=3, allow_writing_files=False, verbose=False))
    monkeypatch.setitem(pipeline.MLP_PARAMS, "max_iter", 3)
    monkeypatch.setattr(pipeline, "RATES", (0,))
    for update in (False, True):
        source = snapshot / "data.csv"
        rows = pd.DataFrame({"Наименование": "Труба", "Размер_A": sizes,
                             UNIT: "р./т", PRICE: sizes + (1500 if update else 1000)})
        if update:
            rows = rows.iloc[:320]
        rows.to_csv(source, index=False)
        pipeline.write_json(snapshot / "metadata.json", {
            "source": "23met.ru" if update else "legacy_csv", "sha256": sha256(source)})
        pipeline.write_json(tmp_path / "dataset.json", {
            "snapshot_id": "current" if update else pipeline.BASE_SNAPSHOT})
        pipeline.prepare_dataset(tmp_path, update)
        pipeline.train_model(tmp_path, name, models, update)
        pipeline.evaluate_model(tmp_path, models, name)
        report = pipeline.read_json(tmp_path / "quality.json")
        active = pipeline.active_path(models, name)
        if not update:
            assert pipeline.publish_candidate(tmp_path, models, True) == "published"
            assert active.is_file()
        else:
            train = load_offers(tmp_path / "finetune.csv")
            holdout = load_offers(tmp_path / "holdout.csv")
            assert len(train) + len(holdout) == len(rows)
            assert set(product_groups(train)).isdisjoint(product_groups(holdout))
            assert report["training"]["rows"] == len(train)
            assert report["training"]["parent_sha256"] == report["reference"]["sha256"] == sha256(active)
            assert report["candidate"]["sha256"] != sha256(active)
            assert report["candidate"]["overall"]["rows"] == report["reference"]["overall"]["rows"]
            assert report["candidate_better"] == (report["release"]["decision"] == "release")


@pytest.mark.parametrize("model_id", ["linear_regression", "mlp"])
def test_tabular_models_handle_unseen_text_categories_and_missing_sizes(tmp_path, model_id):
    sizes = np.arange(1, 321)
    pd.DataFrame({
        "Наименование": np.where(sizes % 2 == 0, "Труба стальная", "Лист оцинкованный"),
        "Размер_A": sizes,
        "Основная_марка": "ст3",
        "Условие_цены": np.where(sizes % 2 == 0, ">2т", "от 100 кг"),
        UNIT: "р./т",
        PRICE: 1000 + sizes,
    }).to_csv(tmp_path / "train.csv", index=False)
    pipeline.train_model(tmp_path, model_id)

    source = tmp_path / "holdout.csv"
    pd.DataFrame({
        "Наименование": ["Труба жаростойкая", "Труба стальная"],
        "Основная_марка": ["неизвестная марка", "ст3"],
        "Условие_цены": [">3т", ">2т"],
        "Размер_A": [np.nan, 18.0],
        UNIT: "р./т",
        PRICE: [1300, 1018],
    }).to_csv(source, index=False)
    holdout = load_offers(source)
    fitted = joblib.load(tmp_path / "candidate.joblib")
    features = fitted.regressor_.named_steps["features"]
    assert "ж" not in features.named_transformers_["text_0"].vocabulary_
    assert issparse(features.transform(holdout))
    prices = predict_tabular(fitted, holdout, threads=1)
    assert prices.shape == (2,)
    assert (np.isfinite(prices) & (prices > 0)).all()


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
