"""Хранение неизменяемых снимков в локальном YTsaurus."""

from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
from zoneinfo import ZoneInfo

import pandas as pd
from yt.wrapper import JsonFormat, YtClient

from config import CAT_FEATURES
from ml.price_data import OFFER_COLUMNS, load_offers, validate_snapshot


def yt_client() -> YtClient:
    return YtClient(
        proxy=os.getenv("METAL_YT_PROXY", "localhost:8000"),
        config={"proxy": {"enable_proxy_discovery": False}},
    )


def snapshot_directory(directory: str) -> str:
    root = os.getenv("METAL_YT_ROOT", "//home/metal-prices").rstrip("/")
    return f"{root}/{directory}"


def snapshot_path(snapshot_id: str, *, directory: str = "snapshots") -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", snapshot_id):
        raise ValueError("Некорректный идентификатор снимка")
    return f"{snapshot_directory(directory)}/{snapshot_id}"


def publish_dated_snapshot(client: YtClient, source: str) -> str:
    """Публикует папку по времени создания offers в открытой транзакции."""
    creation_time = client.get(f"{source}/offers/@creation_time")
    created = datetime.fromisoformat(creation_time).astimezone(ZoneInfo("Europe/Moscow"))
    snapshot_id = created.strftime("%Y-%m-%dT%H-%M-%S")
    target = snapshot_path(snapshot_id)
    if source == target:
        return snapshot_id
    if client.exists(target):
        snapshot_id += f"_{created.microsecond:06d}"
        target = snapshot_path(snapshot_id)
        if source == target:
            return snapshot_id

    client.move(
        source, target, preserve_creation_time=True, preserve_modification_time=True,
        preserve_account=True, preserve_owner=True, preserve_acl=True,
        preserve_expiration_time=True, preserve_expiration_timeout=True,
    )
    return snapshot_id


def upload_snapshot(snapshot: Path, run_key: str) -> str:
    csv_path = snapshot / "data.csv"
    metadata = validate_snapshot(snapshot)

    legacy_path = snapshot_path(run_key)
    snapshots_dir = legacy_path.rsplit("/", 1)[0]
    path = snapshot_path(run_key, directory="snapshot_runs")
    runs_dir = path.rsplit("/", 1)[0]
    client = yt_client()
    client.create("map_node", snapshots_dir, recursive=True, ignore_existing=True)
    client.create("map_node", runs_dir, ignore_existing=True)
    with client.Transaction():
        for existing in (path, legacy_path):
            if not client.exists(existing):
                continue
            if client.get(f"{existing}/@sha256") != metadata["sha256"]:
                raise ValueError(f"У запуска {run_key} уже есть снимок с другими данными")
            published_path = client.get(f"{existing}/@path")
            if published_path == legacy_path:
                snapshot_id = publish_dated_snapshot(client, legacy_path)
                client.link(snapshot_path(snapshot_id), path)
                return snapshot_id
            return published_path.rsplit("/", 1)[1]

        client.create("map_node", path, attributes={"sha256": metadata["sha256"]})
        for filename in ("data.csv", "metadata.json", "raw.csv", "ALL_HREFS.json"):
            file_path = snapshot / filename
            if file_path.is_file():
                client.create("file", f"{path}/{filename}")
                with file_path.open("rb") as data:
                    client.write_file(f"{path}/{filename}", data)

        schema = [
            {"name": column, "type": "string" if column in CAT_FEATURES else "double"}
            for column in OFFER_COLUMNS
        ]
        table = f"{path}/offers"
        client.create("table", table, attributes={"schema": schema})
        offers = load_offers(csv_path)
        rows = (
            {
                column: (str(value) if column in CAT_FEATURES else float(value))
                for column, value in zip(OFFER_COLUMNS, row)
                if pd.notna(value)
            }
            for row in offers.itertuples(index=False, name=None)
        )
        client.write_table(table, rows, format=JsonFormat())
        snapshot_id = publish_dated_snapshot(client, path)
        client.link(snapshot_path(snapshot_id), path)
        return snapshot_id


def download_training_snapshots(snapshot_id: str | None, run_dir: Path) -> list[str]:
    """Скачивает все снимки, при заданном ID — по этот снимок включительно."""
    client = yt_client()
    root = snapshot_directory("snapshots")
    nodes = client.list(root, attributes=["type", "creation_time"]) if client.exists(root) else []
    snapshots = sorted(
        (datetime.fromisoformat(node.attributes["creation_time"]), str(node))
        for node in nodes
        if node.attributes["type"] == "map_node"
    )
    ids = [name for _, name in snapshots]
    if not ids:
        raise ValueError(f"В {root} нет снимков для обучения. Сначала запустите metal_ingest.")
    anchor_id = snapshot_id or ids[-1]
    if anchor_id not in ids:
        path = snapshot_path(anchor_id)
        if not client.exists(path):
            path = snapshot_path(anchor_id, directory="snapshot_runs")
        if client.exists(path):
            anchor_id = client.get(f"{path}/@path").rsplit("/", 1)[1]
    if anchor_id not in ids:
        raise ValueError(f"Снимок {snapshot_id} отсутствует в каталоге {root}")
    ids = ids[:ids.index(anchor_id) + 1]
    for name in ids:
        directory = run_dir / "snapshot" if name == anchor_id else run_dir / "historical_snapshots" / name
        download_snapshot_files(client, snapshot_path(name), directory)
    return ids


def download_snapshot_files(client: YtClient, path: str, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for filename in ("data.csv", "metadata.json"):
        with closing(client.read_file(f"{path}/{filename}")) as source:
            with (directory / filename).open("wb") as destination:
                shutil.copyfileobj(source, destination)
