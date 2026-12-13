"""Ручное обучение и плановое дообучение mlp."""

from airflow.sdk import DAG
from metal_tasks import training_dag

dag: DAG = training_dag("mlp")
finetune_dag: DAG = training_dag("mlp", finetune=True)
