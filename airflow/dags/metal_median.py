"""Ручное обучение и плановое дообучение median."""

from airflow.sdk import DAG
from metal_tasks import training_dag

dag: DAG = training_dag("median")
finetune_dag: DAG = training_dag("median", finetune=True)
