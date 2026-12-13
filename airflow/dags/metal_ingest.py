"""Сбор прайс-листов и публикация датированного снимка в YTsaurus."""

import os

from airflow.sdk.exceptions import AirflowSkipException
from airflow.sdk import Metadata, Param, dag, get_current_context, task

from metal_tasks import LOCAL_START_DATE, PRICE_SNAPSHOT, TASK_TIMEOUT, run_command


@dag(
    dag_id="metal_ingest",
    schedule=os.getenv("METAL_COLLECTION_SCHEDULE", "0 3 * * *"),
    start_date=LOCAL_START_DATE,
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    params={
        "archive_mode": Param(False, type="boolean", description="Загрузить архивный CSV"),
        "refresh_sources": Param(
            True,
            type="boolean",
            description="Найти новые ссылки через Google. Запрос ScraperAPI расходует кредиты.",
        ),
    },
    tags=["metal-price", "ytsaurus"],
)
def metal_ingest():
    @task(execution_timeout=TASK_TIMEOUT)
    def collect_snapshot() -> None:
        params = get_current_context()["params"]
        options = []
        if params["archive_mode"]:
            options.append("--archive")
        if not params["refresh_sources"]:
            options.append("--saved-links")
        run_command("ml.ingest", "collect", *options)

    @task(execution_timeout=TASK_TIMEOUT)
    def store_in_ytsaurus():
        snapshot_id = run_command("ml.ingest", "store", capture_output=True)
        if not snapshot_id:
            raise RuntimeError("YTsaurus не вернул идентификатор снимка")
        print(f"Снимок YTsaurus: {snapshot_id}", flush=True)
        return snapshot_id

    @task(outlets=[PRICE_SNAPSHOT])
    def notify_finetune(snapshot_id):
        context = get_current_context()
        if context["dag_run"].run_type != "scheduled" or context["params"]["archive_mode"]:
            raise AirflowSkipException("Для ручного запуска дообучение не запланировано")
        yield Metadata(PRICE_SNAPSHOT, {"snapshot_id": snapshot_id})

    snapshot = store_in_ytsaurus()
    collect_snapshot() >> snapshot
    notify_finetune(snapshot)


metal_ingest()
