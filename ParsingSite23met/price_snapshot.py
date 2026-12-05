"""Поиск и сбор прайс-листов для датированного снимка."""

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import os
from pathlib import Path
from time import time

import aiohttp

from GoogleParser import GoogleParser, SOURCE_LIST, price_list_urls, save_search_result
from parser_23MET import ParserSite_23MET
from preProcessor import PreProcessor


LOGGER = logging.getLogger(__name__)
DEFAULT_RATE_LIMIT_WAIT = 900


def retry_delay(retry_after: str | None) -> float:
    if retry_after is None:
        return DEFAULT_RATE_LIMIT_WAIT
    if retry_after.isascii() and retry_after.isdecimal():
        return max(1, int(retry_after))
    try:
        return max(1, parsedate_to_datetime(retry_after).timestamp() - time())
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_RATE_LIMIT_WAIT


async def wait_for_site(cooldown: Path) -> None:
    if cooldown.is_file():
        remaining = float(cooldown.read_text(encoding="utf-8")) - time()
        if remaining > 0:
            LOGGER.info("Пауза после HTTP 429 от 23met.ru, осталось %.0f с", remaining)
            await asyncio.sleep(remaining)


async def download_price_lists(urls: dict[str, str], html_dir: Path, *, cooldown: Path | None = None) -> None:
    html_dir.mkdir(exist_ok=True)
    cooldown = cooldown or html_dir.parent / "23met-retry-at"
    await wait_for_site(cooldown)
    interval = float(os.getenv("METAL_REQUEST_INTERVAL_SECONDS", "15"))
    if not 0 < interval <= 120:
        raise ValueError("METAL_REQUEST_INTERVAL_SECONDS должно быть в диапазоне (0, 120]")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30),
        headers={"User-Agent": "MetalPriceResearch/1.0", "Accept": "text/html"},
    ) as session:
        for index, (slug, url) in enumerate(urls.items()):
            output = html_dir / f"{slug}.html"
            if output.is_file():
                continue
            if index:
                await asyncio.sleep(interval)
            for attempt in range(2):
                try:
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status == 403:
                            raise RuntimeError(f"Сайт ограничил доступ: HTTP 403 ({url})")
                        if response.status == 200:
                            html = await response.text()
                            if "Слишком много запросов" not in html:
                                save_search_result(output, html)
                                break
                        elif response.status != 429:
                            LOGGER.warning("HTTP %s при загрузке %s", response.status, url)
                            break
                        delay = retry_delay(response.headers.get("Retry-After"))
                except (aiohttp.ClientError, TimeoutError) as error:
                    LOGGER.warning("Ошибка загрузки %s: %s", url, error)
                    break
                save_search_result(cooldown, str(time() + delay))
                if attempt:
                    raise RuntimeError(f"Сайт повторно ограничил доступ: HTTP 429 ({url})")
                await wait_for_site(cooldown)


async def collect_price_lists(snapshot: Path, refresh_sources: bool, run_dir: Path) -> dict:
    if refresh_sources:
        urls = await asyncio.to_thread(GoogleParser.refresh_price_list_urls, run_dir)
        link_source = "google"
    else:
        urls = price_list_urls(json.loads(SOURCE_LIST.read_text(encoding="utf-8")))
        link_source = "saved"

    if not urls:
        raise ValueError("В источнике ссылок нет адресов прайс-листов 23met.ru")
    hrefs = json.dumps(list(urls.values()), ensure_ascii=False, indent=2) + "\n"
    save_search_result(run_dir / "ALL_HREFS.json", hrefs)
    (snapshot / "ALL_HREFS.json").write_text(hrefs, encoding="utf-8")

    html_dir = run_dir / "html"
    collected_from = datetime.now(timezone.utc).isoformat()
    await download_price_lists(urls, html_dir, cooldown=run_dir.parent / "23met-retry-at")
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
    processed.to_csv(snapshot / "data.csv", index=False)
    return {
        "source": "23met.ru",
        "links_source": link_source,
        "collected_from": collected_from,
        "collected_at": collected_at,
        "requested_urls": list(urls.values()),
        "raw_rows": len(raw),
        "processed_rows": len(processed),
    }
