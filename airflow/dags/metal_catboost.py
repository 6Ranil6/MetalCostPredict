"""Ручное обучение и плановое дообучение catboost."""

from airflow.sdk import DAG
from metal_tasks import training_dag

dag: DAG = training_dag("catboost")
finetune_dag: DAG = training_dag("catboost", finetune=True)
