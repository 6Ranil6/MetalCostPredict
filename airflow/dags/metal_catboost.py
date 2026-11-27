"""Сбор данных, проверка и публикация модели оценки стоимости."""

from datetime import timedelta
import hashlib
import os
from pathlib import Path
import subprocess
import sys

from airflow.sdk import Param, dag, get_current_context, task
import pendulum


@dag(
    dag_id="metal_catboost",
    schedule=os.getenv("METAL_RETRAIN_SCHEDULE", "0 3 * * *"),
    start_date=pendulum.datetime(2026, 1, 1, tz="Europe/Moscow"),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    params={"archive_mode": Param(False, type="boolean", description="Проверка на архивном CSV без публикации")},
    tags=["metal-price", "catboost"],
)
def metal_catboost():
    @task(execution_timeout=timedelta(hours=1))
    def run_stage(stage: str) -> None:
        context = get_current_context()
        run_id = context["run_id"]
        run_key = hashlib.sha256(run_id.encode()).hexdigest()[:24]
        project = Path(os.getenv("METAL_PROJECT_DIR", Path(__file__).resolve().parents[2]))
        state = Path(os.getenv("METAL_STATE_DIR", project / "pipeline-artifacts"))
        models = Path(os.getenv("METAL_MODEL_DIR", project / "backend" / "models"))
        run_dir = state / "runs" / run_key
        print(f"Airflow run {run_id}: {run_dir}", flush=True)
        command = [
            os.getenv("METAL_PYTHON", sys.executable), "-m", "ml.pipeline",
            stage, str(run_dir), "--state-dir", str(state), "--models-dir", str(models),
        ]
        command.append("--archive" if context["params"]["archive_mode"] else "--publish")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(map(str, (project, project / "backend", project / "ParsingSite23met")))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        subprocess.run(command, check=True, cwd=project, env=env)

    collect = run_stage.override(task_id="collect_snapshot")("collect")
    version = run_stage.override(task_id="version_snapshot")("version")
    prepare = run_stage.override(task_id="prepare_dataset")("prepare")
    train = run_stage.override(task_id="train_catboost")("train")
    evaluate = run_stage.override(task_id="evaluate_quality")("evaluate")
    publish = run_stage.override(task_id="publish_if_improved")("publish")
    collect >> version >> prepare >> train >> evaluate >> publish


metal_catboost()
