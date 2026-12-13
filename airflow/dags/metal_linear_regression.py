"""Ручное обучение и плановое дообучение linear_regression."""

from airflow.sdk import DAG
from metal_tasks import training_dag

dag: DAG = training_dag("linear_regression")
finetune_dag: DAG = training_dag("linear_regression", finetune=True)
