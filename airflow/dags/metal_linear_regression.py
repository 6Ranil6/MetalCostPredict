"""Обучение и оценка линейной регрессии по снимку YTsaurus."""

from airflow.sdk import DAG
from metal_tasks import training_dag

dag: DAG = training_dag("linear_regression")
