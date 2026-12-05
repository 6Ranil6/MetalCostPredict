# Порты сервисов

## Основной проект

| Сервис | Адрес | Назначение |
| --- | --- | --- |
| YTsaurus (`ytsaurus`) | [http://localhost:8000/api](http://localhost:8000/api) | HTTP API. Адрес прокси для клиента `yt` — `localhost:8000` |
| YTsaurus UI (`ytsaurus-ui`) | [http://localhost:8001](http://localhost:8001) | Просмотр таблиц и файлов в YTsaurus |
| Airflow (`airflow`) | [http://localhost:8080](http://localhost:8080) | Интерфейс DAG |
| Grafana (`grafana`) | [http://localhost:3000](http://localhost:3000) | [Панель качества моделей](http://localhost:3000/d/metal-model-quality) |
| Сайт (`frontend`) | [http://localhost:8081](http://localhost:8081) | Интерфейс оценки цены |
| Backend (`backend`) | [http://localhost:5111/health](http://localhost:5111/health) | API на порту `5111` |
| PostgreSQL приложения (`db`) | `postgresql://localhost:5430/postgres` | Подключение через клиент PostgreSQL |
| PostgreSQL метрик (`metrics-db`) | `postgresql://metrics-db:5432/metal_metrics` | Доступ внутри сети Docker |

## Отдельный стек MLflow

Адреса доступны при запуске `ml/mlflow/docker-compose.yml`.

| Сервис | Адрес |
| --- | --- |
| MLflow (`mlflow`) | [http://localhost:5000](http://localhost:5000) |
| MinIO API (`minio`) | [http://localhost:9005](http://localhost:9005) |
| MinIO Console (`minio`) | [http://localhost:9006](http://localhost:9006) |
| PostgreSQL MLflow (`db`) | `postgresql://localhost:5431/mlflowdb` |
