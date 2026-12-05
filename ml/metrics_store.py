"""Запись оценок моделей в PostgreSQL для панели Grafana."""

from contextlib import closing
import os

import psycopg2
from psycopg2.extras import Json


def publish_metrics(model_id: str, run_id: str, report: dict) -> None:
    with closing(psycopg2.connect(
        host=os.getenv("METAL_METRICS_HOST", "metrics-db"),
        dbname=os.getenv("METAL_METRICS_DATABASE", "metal_metrics"),
        user=os.getenv("METAL_METRICS_USER", "metal_metrics"),
        password=os.getenv("METAL_METRICS_PASSWORD", "metal_metrics"),
        connect_timeout=10,
    )) as connection, connection, connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO model_quality
                (model_id, run_id, snapshot_id, holdout_sha256, evaluated_at, report)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (model_id, run_id) DO UPDATE SET
                snapshot_id = EXCLUDED.snapshot_id,
                holdout_sha256 = EXCLUDED.holdout_sha256,
                evaluated_at = EXCLUDED.evaluated_at,
                report = EXCLUDED.report
        """, (
            model_id, run_id, report["snapshot_id"], report["holdout_sha256"],
            report["evaluated_at"], Json(report),
        ))
