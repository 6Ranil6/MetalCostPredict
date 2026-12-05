"""Расчёт и оценка медианного ориентира по снимку YTsaurus."""

from airflow.sdk import DAG
from metal_tasks import training_dag

dag: DAG = training_dag("median")
