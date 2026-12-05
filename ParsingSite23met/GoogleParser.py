import csv
from base64 import b64encode
import json
import logging
import os
import re
import ssl
from contextlib import closing
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter

from update_config import CONFIG_PATH, load_config, save_config


SCRAPERAPI_REQUEST_CREDITS = 25
SCRAPERAPI_JOBS_URL = "https://async.scraperapi.com/jobs"
PRICE_LIST_QUERY = "site:23met.ru прайс-лист"
GOOGLE_LOCATION = b"Moscow,Moscow,Russia"
LOGGER = logging.getLogger(__name__)
PRICE_LIST_PATH = re.compile(r"/plist/([\w-]+)/?", flags=re.ASCII)
MARKDOWN_LINK = re.compile(r"\]\(<?((?:https?://|/url\?|/goto\?)[^\s<>)]+)")
PRICE_LIST_BREADCRUMB = re.compile(
    r"(?:https?://23met\.ru|(?<![\w./-])23met\.ru)\s*›\s*plist\s*›\s*"
    r"([a-zA-Z0-9_-]+)(?![\w-]|\s*(?:\.\.|…))",
    flags=re.IGNORECASE,
)
SOURCE_LIST = Path(__file__).with_name("GoogleHTML") / "ALL_HREFS.json"


class GoogleDiscoveryUnavailable(RuntimeError):
    """Задание поиска недоступно или его результат не удалось загрузить."""


def select_scraperapi_account(config: dict) -> tuple[str, str] | None:
    accounts = config.get("API_KEYS")
    if not isinstance(accounts, dict):
        raise ValueError("В config.yaml ожидается раздел API_KEYS")
    for account_id, account in accounts.items():
        key = account.get("API_KEY")
        if not isinstance(key, str) or not key.strip():
            continue
        if account["MAX_CREDIT"] - account["USED_CREDIT"] >= SCRAPERAPI_REQUEST_CREDITS:
            return account_id, key.strip()
    return None


def scraperapi_search_key() -> str:
    key = os.getenv("SCRAPERAPI_KEY", "").strip()
    if key:
        return key
    try:
        account = select_scraperapi_account(load_config(CONFIG_PATH))
    except FileNotFoundError:
        raise ValueError(
            "Для поиска прайс-листов заполните ParsingSite23met/config.yaml или задайте SCRAPERAPI_KEY"
        ) from None
    if account is None:
        raise ValueError("В ParsingSite23met/config.yaml нет ключа ScraperAPI с доступными кредитами")
    return account[1]


def google_web_url(*, start: int = 0, num: int | None = None) -> str:
    location_length = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"[len(GOOGLE_LOCATION)]
    location = f"w+CAIQICI{location_length}{b64encode(GOOGLE_LOCATION).decode('ascii')}"
    params = {"q": PRICE_LIST_QUERY, "hl": "ru", "udm": "14", "uule": location}
    if start:
        params["start"] = str(start)
    if num is not None:
        params["num"] = str(num)
    return f"https://www.google.com/search?{urlencode(params)}"


def scraperapi_google_request(api_key: str, url: str) -> dict:
    return {
        "apiKey": api_key,
        "url": url,
        "apiParams": {"device_type": "desktop", "autoparse": False, "output_format": "markdown"},
        "timeoutSec": 240,
    }


def save_search_result(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(content)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def scraperapi_status_url(value: str, job_id: str) -> str:
    parsed = urlsplit(value)
    paths = {f"/jobs/{job_id}", f"/structured/google/search/{job_id}"}
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.netloc != "async.scraperapi.com"
        or parsed.path not in paths
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("ScraperAPI вернул недопустимый URL статуса задания")
    return f"https://async.scraperapi.com{parsed.path}"


def parse_google_response(payload: dict, *, structured: bool) -> list[str]:
    response = payload.get("response")
    if not isinstance(response, dict):
        raise RuntimeError("ScraperAPI не вернул результат задания Google")
    headers = response.get("headers") or {}
    target_status = str(response.get("statusCode", headers.get("sa-statuscode", "200")))
    if target_status != "200":
        raise RuntimeError(f"Запрос Google в ScraperAPI завершился с HTTP {target_status}")

    body = response.get("body", response)
    if not structured:
        if not isinstance(body, str) or not body.strip():
            raise RuntimeError("ScraperAPI вернул пустую страницу Google Web")
        return extract_page_links(body)
    if isinstance(body, str):
        body = body.lstrip("\ufeff \n\r\t")
        if body.startswith("{"):
            try:
                body = json.loads(body)
            except ValueError:
                raise RuntimeError("ScraperAPI вернул некорректный JSON выдачи Google") from None
        else:
            rows = csv.DictReader(StringIO(body))
            if rows.fieldnames and "link" in rows.fieldnames:
                body = {"organic_results": list(rows)}
    if not isinstance(body, dict):
        raise RuntimeError("ScraperAPI вернул выдачу Google в неизвестном формате")
    rows = body.get("organic_results")
    if rows is None and isinstance(body.get("search_information"), dict):
        return []
    if not isinstance(rows, list):
        raise RuntimeError("ScraperAPI не вернул список organic_results из Google")
    return [row["link"] for row in rows if isinstance(row, dict) and isinstance(row.get("link"), str)]


def extract_page_links(body: str) -> list[str]:
    links = MARKDOWN_LINK.findall(body)
    if re.search(r"<(?:a\s|cite\b)", body, re.IGNORECASE):
        page = BeautifulSoup(body, "lxml")
        links.extend(link["href"] for link in page.select("a[href]"))
        addresses = " ".join(cite.get_text(" ", strip=True) for cite in page.select("cite"))
    else:
        addresses = body
    links.extend(f"https://23met.ru/plist/{slug}" for slug in PRICE_LIST_BREADCRUMB.findall(addresses))
    return links


class ScraperAPITLSAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        context = ssl.create_default_context()
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
        super().init_poolmanager(connections, maxsize, block=block, ssl_context=context, **kwargs)


def scraperapi_session() -> requests.Session:
    session = requests.Session()
    try:
        with session.head(SCRAPERAPI_JOBS_URL, timeout=(6, 6), allow_redirects=False):
            return session
    except requests.RequestException:
        session.close()

    session = requests.Session()
    session.mount("https://async.scraperapi.com/", ScraperAPITLSAdapter())
    try:
        with session.head(SCRAPERAPI_JOBS_URL, timeout=(8, 8), allow_redirects=False):
            LOGGER.info("Соединение со ScraperAPI установлено по TLS 1.2")
            return session
    except requests.RequestException as error:
        session.close()
        raise GoogleDiscoveryUnavailable(
            f"Соединение со ScraperAPI не установлено до отправки задания ({type(error).__name__})"
        ) from None


def completed_google_web_body(payload: bytes) -> dict | None:
    text = payload.decode("utf-8", errors="ignore")
    match = re.search(r'"body"\s*:\s*"', text)
    if match is None:
        return None
    headers = text[:match.start()]
    if not (
        re.search(r'"status"\s*:\s*"finished"', headers)
        and re.search(r'"statusCode"\s*:\s*200\s*(?:,|})', headers)
    ):
        return None

    quoted_body = text[match.end() - 1:]
    try:
        body, _ = json.JSONDecoder().raw_decode(quoted_body)
    except ValueError:
        for trim in range(8):
            try:
                body = json.loads((quoted_body[:-trim] if trim else quoted_body) + '"')
                break
            except ValueError:
                continue
        else:
            return None
        results = re.search(r"^#{1,3} (?:Результаты поиска|Search Results)\s*$", body, re.MULTILINE)
        if results is None:
            return None
        navigation = re.search(
            r"^#{1,3} (?:Навигация по страницам|Page navigation|Ссылки в нижнем колонтитуле|Footer links)\s*$",
            body[results.end():],
            re.MULTILINE,
        )
        if navigation is None:
            return None
        body = body[results.start():results.end() + navigation.start()]
    return {"status": "finished", "response": {"statusCode": 200, "body": body}}


def read_google_job_status(response: requests.Response, *, markdown_job: bool) -> dict:
    data = bytearray()
    try:
        for chunk in response.iter_content(chunk_size=1024):
            data.extend(chunk)
    except requests.RequestException:
        if markdown_job and (payload := completed_google_web_body(data)) is not None:
            LOGGER.warning("Ответ ScraperAPI оборвался после получения полного блока результатов Google Web")
            return payload
        raise
    return json.loads(data)


def fetch_google_job(state_dir: Path, api_key: str | None, url: str) -> list[str]:
    job_path = state_dir / "scraperapi-web-job.id"
    if not job_path.exists():
        for name in ("scraperapi-job.id", "scraperapi-serp-job.id"):
            old_job_path = state_dir / name
            if old_job_path.exists():
                job_path = old_job_path
                break
    status_path = state_dir / "scraperapi-status.url"
    result_path = state_dir / "google-links.json"
    if result_path.is_file():
        return json.loads(result_path.read_text(encoding="utf-8"))
    old_result = state_dir / "google-search.json"
    if old_result.is_file():
        return parse_google_response({"response": json.loads(old_result.read_text(encoding="utf-8"))}, structured=True)

    with closing(scraperapi_session()) as session:
        return collect_google_job(session, job_path, status_path, result_path, api_key, url)


def collect_google_job(
    session: requests.Session, job_path: Path, status_path: Path, result_path: Path, api_key: str | None, url: str
) -> list[str]:
    if not job_path.exists():
        key = scraperapi_search_key() if api_key is None else api_key
        try:
            job_path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        else:
            try:
                response = session.post(
                    SCRAPERAPI_JOBS_URL,
                    json=scraperapi_google_request(key, url),
                    timeout=(15, 30),
                    allow_redirects=False,
                )
            except requests.RequestException as error:
                raise GoogleDiscoveryUnavailable(
                    f"Не удалось подтвердить отправку задания ScraperAPI ({type(error).__name__})"
                ) from None
            if response.status_code == 429 or response.status_code >= 500:
                raise GoogleDiscoveryUnavailable(f"ScraperAPI временно недоступен (HTTP {response.status_code})")
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"ScraperAPI отклонил задание (HTTP {response.status_code})")
            try:
                job = response.json()
                job_id = str(UUID(job["id"]))
            except (KeyError, TypeError, ValueError, AttributeError):
                raise RuntimeError("ScraperAPI не вернул ID созданного задания") from None
            save_search_result(job_path, job_id)
            if isinstance(job.get("statusUrl"), str):
                save_search_result(status_path, scraperapi_status_url(job["statusUrl"], job_id))

    try:
        job_id = str(UUID(job_path.read_text(encoding="utf-8").strip()))
    except ValueError:
        raise GoogleDiscoveryUnavailable(
            "Отправка задания ScraperAPI уже предпринималась. ID задания недоступен."
        ) from None
    job_url = f"{SCRAPERAPI_JOBS_URL}/{job_id}"
    status_url = (
        scraperapi_status_url(status_path.read_text(encoding="utf-8").strip(), job_id)
        if status_path.is_file()
        else job_url
    )
    LOGGER.info("Ожидаем результат Google от ScraperAPI")
    deadline = monotonic() + 300
    while monotonic() < deadline:
        try:
            response = session.get(status_url, timeout=(10, 30), allow_redirects=False, stream=True)
        except requests.RequestException as error:
            LOGGER.warning("Не удалось прочитать статус ScraperAPI (%s)", type(error).__name__)
            sleep(10)
            continue
        if response.status_code == 404 and status_url != job_url:
            response.close()
            status_url = job_url
            save_search_result(status_path, status_url)
            continue
        if response.status_code >= 500:
            LOGGER.warning("Эндпоинт статуса ScraperAPI вернул HTTP %s", response.status_code)
            response.close()
            sleep(10)
            continue
        if response.status_code != 200:
            response.close()
            raise RuntimeError(f"Не удалось прочитать статус задания ScraperAPI (HTTP {response.status_code})")
        try:
            payload = read_google_job_status(response, markdown_job=job_path.name == "scraperapi-web-job.id")
        except requests.RequestException as error:
            LOGGER.warning("Не удалось загрузить результат ScraperAPI (%s)", type(error).__name__)
            sleep(10)
            continue
        except ValueError:
            raise RuntimeError("ScraperAPI вернул некорректный ответ на запрос статуса") from None
        finally:
            response.close()
        status = payload.get("status")
        if status == "finished":
            links = parse_google_response(payload, structured=job_path.name == "scraperapi-serp-job.id")
            save_search_result(result_path, json.dumps(links, ensure_ascii=False))
            return links
        if status not in {"running", "pending", "queued"}:
            raise RuntimeError(f"ScraperAPI завершил задание Google со статусом {status!r}")
        sleep(10)
    raise GoogleDiscoveryUnavailable(
        "Истекло локальное ожидание задания ScraperAPI. Его статус доступен при повторе задачи."
    )


def price_list_urls(links: list[str]) -> dict[str, str]:
    urls = {}
    for link in links:
        if not isinstance(link, str):
            continue
        try:
            parsed = urlsplit(link)
            if parsed.path in {"/url", "/goto"} and parsed.netloc in {"", "google.com", "www.google.com"}:
                query = parse_qs(parsed.query)
                parsed = urlsplit(query.get("url", query.get("q", [""]))[0])
        except ValueError:
            continue
        match = PRICE_LIST_PATH.fullmatch(parsed.path)
        if parsed.scheme == "https" and parsed.netloc == "23met.ru" and match:
            slug = match[1]
            urls[slug] = f"https://23met.ru/plist/{slug}"
    return urls


class GoogleParser:
    @staticmethod
    def discover_price_list_links(
        state_dir: Path, api_key: str | None = None, *, start: int = 0, num: int | None = None
    ) -> list[str]:
        html_path = state_dir / "google-search.html"
        if html_path.is_file():
            return extract_page_links(html_path.read_text(encoding="utf-8"))
        return fetch_google_job(state_dir, api_key, google_web_url(start=start, num=num))

    @staticmethod
    def refresh_price_list_urls(state_dir: Path) -> dict[str, str]:
        urls = price_list_urls(GoogleParser.discover_price_list_links(state_dir))
        save_search_result(
            state_dir / "ALL_HREFS.json", json.dumps(list(urls.values()), ensure_ascii=False, indent=2) + "\n"
        )
        LOGGER.info("Google нашёл %s ссылок на прайс-листы 23met.ru", len(urls))
        return urls

    @staticmethod
    def refresh_saved_price_lists(num: int, start: int, stop: int) -> dict[str, str]:
        if num < 1 or start < 0 or stop < start:
            raise ValueError("Ожидается num > 0 и 0 <= start <= stop")
        urls = {}
        with TemporaryDirectory(prefix="metal-google-") as temporary:
            for offset in range(start, stop + 1, num):
                config = load_config(CONFIG_PATH)
                account = select_scraperapi_account(config)
                if account is None:
                    raise ValueError("В config.yaml нет ключа ScraperAPI с доступными кредитами")
                account_id, key = account
                state_dir = Path(temporary) / str(offset)
                state_dir.mkdir()
                links = GoogleParser.discover_price_list_links(state_dir, key, start=offset, num=num)
                urls.update(price_list_urls(links))
                config = load_config(CONFIG_PATH)
                config["API_KEYS"][account_id]["USED_CREDIT"] += SCRAPERAPI_REQUEST_CREDITS
                save_config(config, CONFIG_PATH)
        if not urls:
            raise ValueError("Google Web не вернул ссылок на прайс-листы 23met.ru")
        save_search_result(
            SOURCE_LIST, json.dumps(list(urls.values()), ensure_ascii=False, indent=2) + "\n"
        )
        return urls
