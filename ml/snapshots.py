"""Сбор независимых снимков прайс-листов 23met.ru."""

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import aiohttp
import pandas as pd

from parser_23MET import ParserSite_23MET
from preProcessor import PreProcessor

from ml.price_data import KNOWN_UNITS, sha256


LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "ml" / "data" / "preprocessing_result.csv"
SOURCE_LIST = ROOT / "ParsingSite23met" / "GoogleHTML" / "ALL_HREFS.json"


async def download_price_lists(urls: dict[str, str], html_dir: Path) -> None:
    html_dir.mkdir()
    interval = float(os.getenv("METAL_REQUEST_INTERVAL_SECONDS", "15"))
    if not 0 < interval <= 120:
        raise ValueError("METAL_REQUEST_INTERVAL_SECONDS должно быть в диапазоне (0, 120]")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30),
        headers={"User-Agent": "MetalPriceResearch/1.0", "Accept": "text/html"},
    ) as session:
        for index, (slug, url) in enumerate(urls.items()):
            if index:
                await asyncio.sleep(interval)
            try:
                async with session.get(url, allow_redirects=False) as response:
                    if response.status in (403, 429):
                        retry_after = response.headers.get("Retry-After", "не указан")
                        raise RuntimeError(
                            f"Сайт ограничил доступ: HTTP {response.status} ({url}), Retry-After: {retry_after}"
                        )
                    if response.status != 200:
                        LOGGER.warning("HTTP %s при загрузке %s", response.status, url)
                    else:
                        html = await response.text()
                        if "Слишком много запросов" in html:
                            raise RuntimeError(f"Сайт ограничил доступ: {url}")
                        (html_dir / f"{slug}.html").write_text(html, encoding="utf-8")
            except (aiohttp.ClientError, TimeoutError) as error:
                LOGGER.warning("Ошибка загрузки %s: %s", url, error)


async def collect_live(snapshot: Path) -> dict:
    urls = {}
    for url in json.loads(SOURCE_LIST.read_text(encoding="utf-8")):
        parsed = urlsplit(url)
        match = re.fullmatch(r"/plist/([\w-]+)/?", parsed.path, flags=re.ASCII)
        if parsed.scheme == "https" and parsed.netloc == "23met.ru" and match:
            urls[match[1]] = url
    if not urls:
        raise ValueError(f"В {SOURCE_LIST} нет адресов прайс-листов 23met.ru")

    html_dir = snapshot.parent / "html"
    collected_from = datetime.now(timezone.utc).isoformat()
    await download_price_lists(urls, html_dir)
    collected_at = datetime.now(timezone.utc).isoformat()
    parser = ParserSite_23MET(data_dir=str(html_dir))
    raw = await parser.parsing(with_save_result=False, with_source=True)
    for optional in ("Размер", "Доп. размер", "Сталь", "ГОСТ"):
        if optional not in raw:
            raw[optional] = None
    if "Стандарт" in raw:
        raw["ГОСТ"] = raw["ГОСТ"].replace(r"^\s*$", None, regex=True).combine_first(raw["Стандарт"])
    raw_path = snapshot / "raw.csv"
    raw.insert(0, "source_url", raw.pop("source_slug").map(urls))
    raw.to_csv(raw_path)

    processed = PreProcessor(raw_path, keep_all_price_units=True).df
    prices = pd.to_numeric(processed["Цена"], errors="coerce")
    valid_prices = prices.gt(0) & prices.lt(float("inf")) & processed["Категория_цены"].isin(KNOWN_UNITS)
    sources_with_prices = sorted(processed.loc[valid_prices, "source_url"].unique())
    processed.to_csv(snapshot / "data.csv", index=False)
    return {
        "source": "23met.ru",
        "collected_from": collected_from,
        "collected_at": collected_at,
        "requested_urls": list(urls.values()),
        "sources_with_prices": sources_with_prices,
        "raw_rows": len(raw),
        "processed_rows": len(processed),
    }


def collect_snapshot(run_dir: Path, archive: bool) -> None:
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
            metadata = asyncio.run(collect_live(staged_snapshot))
        metadata["sha256"] = sha256(csv_path)
        (staged_snapshot / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        staged_snapshot.rename(snapshot)
    LOGGER.info("Сохранён снимок %s", snapshot)
