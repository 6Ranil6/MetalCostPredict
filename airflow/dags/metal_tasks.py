"""Общий запуск команд и зависимость от снимка YTsaurus."""

from datetime import timedelta
import fcntl
import hashlib
import os
from pathlib import Path
import subprocess
import sys

from airflow.sdk import Asset, Param, dag, get_current_context, task
import pendulum


PRICE_SNAPSHOT = Asset("yt://metal-prices/snapshots/scheduled")
TASK_TIMEOUT = timedelta(hours=1)
LOCAL_START_DATE = pendulum.datetime(2026, 1, 1, tz="Europe/Moscow")


def run_location():
    context = get_current_context()
    run_id = context["run_id"]
    dag_id = context["ti"].dag_id
    project = Path(os.getenv("METAL_PROJECT_DIR", Path(__file__).resolve().parents[2]))
    state = Path(os.getenv("METAL_STATE_DIR", project / "pipeline-artifacts"))
    run_key = hashlib.sha256(run_id.encode()).hexdigest()[:24]
    return project, state / "runs" / dag_id / run_key


def run_command(module: str, stage: str, *options: str, capture_output: bool = False) -> str | None:
    project, run_dir = run_location()
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(map(str, (project, project / "backend", project / "ParsingSite23met")))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    print(f"Каталог запуска: {run_dir}", flush=True)
    result = subprocess.run([
        env.get("METAL_PYTHON", sys.executable), "-m", module, stage, str(run_dir), *options,
    ], check=True, cwd=project, env=env, text=True,
       stdout=subprocess.PIPE if capture_output else None)
    return result.stdout.strip() if capture_output else None


def training_dag(model_id: str, *, finetune: bool = False):
    @dag(
        dag_id=f"metal_{model_id}" + ("_finetune" if finetune else ""),
        schedule=[PRICE_SNAPSHOT] if finetune else None,
        start_date=LOCAL_START_DATE,
        catchup=False,
        max_active_runs=1,
        auto_register=False,
        is_paused_upon_creation=False,
        params={
            "publish_model": Param(True, type="boolean", description="Разрешить публикацию модели"),
        },
        tags=["metal-price", model_id, "finetune" if finetune else "train"],
    )
    def train_and_evaluate():
        @task(execution_timeout=TASK_TIMEOUT)
        def run_stage(stage: str) -> None:
            context = get_current_context()
            project, run_dir = run_location()
            models = os.getenv("METAL_MODEL_DIR", str(project / "backend" / "models"))
            options = ["--model", model_id, "--models-dir", models, "--run-id", context["run_id"]]
            if finetune:
                options.append("--finetune")
            if finetune and stage == "download":
                batches = context.get("triggering_asset_events") or {}
                events = [event for batch in batches.values() for event in batch]
                if len(events) != 1:
                    raise ValueError("Для дообучения нужен один снимок планового metal_ingest")
                options.extend(["--snapshot-id", events[0].extra["snapshot_id"]])
            if stage == "publish" and context["params"]["publish_model"]:
                options.append("--publish")
            # Один локальный Airflow делит память с YTsaurus. Не запускаем
            # несколько тяжёлых процессов Python одновременно.
            runs = run_dir.parents[1]
            runs.mkdir(parents=True, exist_ok=True)
            with (runs / ".model-stage.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                run_command("ml.pipeline", stage, *options)

        download = run_stage.override(task_id="download_snapshot", retries=2, retry_delay=timedelta(minutes=1))("download")
        prepare = run_stage.override(task_id="prepare_dataset")("prepare")
        train = run_stage.override(task_id=("finetune_" if finetune else "train_") + model_id)("train")
        evaluate = run_stage.override(task_id="evaluate_quality")("evaluate")
        metrics = run_stage.override(task_id="metrics_handler")("metrics")
        download >> prepare >> train >> evaluate >> metrics
        metrics >> run_stage.override(task_id="publish_if_improved")("publish")

    return train_and_evaluate()
