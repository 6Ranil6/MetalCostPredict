# Локальный пайплайн оценки стоимости металлопродукции

В DAG `metal_catboost` шесть последовательно выполняемых задач.

| Задача | Результат |
| --- | --- |
| `collect_snapshot` | Независимый снимок прайс-листов с временем сбора и URL источника каждой строки |
| `version_snapshot` | Указатель `snapshot.dvc` и локальная копия снимка в кэше DVC |
| `prepare_dataset` | Обучающая и контрольная выборки. Предложения с одинаковыми характеристиками изделия попадают в одну выборку |
| `train_catboost` | CatBoost на CPU с гиперпараметрами из `ml/best_params.json`. Целевая переменная — `log1p(Цена)` |
| `evaluate_quality` | `quality.json` с RMSLE, MdAPE и MAPE кандидата и действующей модели на одной контрольной выборке. Ошибки рассчитаны также по каждой единице цены |
| `publish_if_improved` | Публикация при строгом снижении RMSLE. Решение сохраняется в `deployment.json` |

В проверочном режиме используется архив `ml/data/preprocessing_result.csv`, а публикация отключена. В рабочем режиме обучение использует около 80% актуального снимка. Остальная часть служит для сравнения. Группы назначаются по стабильному хешу характеристик. Единица цены и условия продажи не входят в ключ группы, поэтому, например, одно изделие с ценой за тонну и за штуку не появится в двух выборках.

## Запуск

Из корня проекта, при работающем Docker:

```bash
docker compose -p metal-price -f docker-compose.yml -f docker-compose.airflow.yml up --build -d
```

`-p metal-price` задаёт имя проекта Compose. Это нужно для каталога с кириллическим названием. Если backend уже запущен под другим именем проекта Compose, подставь его во все команды.

Интерфейс Airflow доступен по адресу [http://localhost:8080](http://localhost:8080). Пользователь `admin`. Сгенерированный пароль хранится в контейнере и доступен командой:

```bash
docker compose -p metal-price -f docker-compose.yml -f docker-compose.airflow.yml exec airflow \
  cat /opt/airflow/simple_auth_manager_passwords.json.generated
```

Сначала можно прогнать весь DAG на архиве. Эта команда работает и при приостановленном расписании:

```bash
docker compose -p metal-price -f docker-compose.yml -f docker-compose.airflow.yml exec airflow \
  airflow dags test metal_catboost -f /opt/airflow/dags/metal_catboost.py -c '{"archive_mode":true}'
```

Для регулярного сбора включи DAG в интерфейсе. По умолчанию запуск запланирован на 03:00 МСК каждый день, пропущенные даты не догоняются. Период задаёт `METAL_RETRAIN_SCHEDULE`, например `0 3 * * 1` для запуска по понедельникам. Для ручного сбора и публикации запусти DAG с `archive_mode=false`.

Список адресов берётся из `ParsingSite23met/GoogleHTML/ALL_HREFS.json`. Запросы идут последовательно, с интервалом `METAL_REQUEST_INTERVAL_SECONDS` (15 секунд по умолчанию). При HTTP 403 или 429 задача сбора останавливается. Если пригодные цены получены менее чем из 70% адресов, подготовка данных завершается ошибкой. Порог задаёт `METAL_MIN_SOURCE_COVERAGE`. Для обучения и контрольного сравнения требуется не менее 100 ценовых наблюдений в каждой выборке.

Если для одной строки прайс-листа указано несколько тарифов, снимок сохраняет каждую цену с её единицей и условием продажи.

## Артефакты и действующая модель

Артефакты Airflow хранятся в томе `airflow_home` по пути `/opt/airflow/state/runs/`. Каталог конкретного запуска указан в его логах. `snapshot/data.csv` содержит структурированные наблюдения, а `snapshot/metadata.json` содержит время сбора, покрытие источников и SHA-256. DVC ведёт локальный кэш в `state/.dvc`.

Скопировать результаты запусков из контейнера в проект можно так:

```bash
mkdir -p pipeline-artifacts
docker compose -p metal-price -f docker-compose.yml -f docker-compose.airflow.yml cp \
  airflow:/opt/airflow/state/runs ./pipeline-artifacts/airflow-runs
```

Кандидат записывается атомарно в `backend/models/model.active.cb`. Backend загружает его при следующем запросе на прогноз. Существующий `model.cb` служит резервной моделью. Перед записью пайплайн проверяет хеши кандидата и действующей модели, чтобы результат проверки качества относился к тем же файлам.

При оценке используется то же преобразование, что в backend. Логарифмический прогноз переводится обратно в цену, а значения ниже нуля заменяются нулём. Отчёт показывает число нулевых прогнозов для обеих моделей.

## Воспроизведение экспериментов НИР

Скрипт сравнивает модели на общем групповом разбиении и измеряет чувствительность CatBoost к пропускам.

```bash
python3.12 -m venv /tmp/metal-nir-venv
/tmp/metal-nir-venv/bin/pip install -r airflow/requirements.txt
PYTHONPATH=.:backend /tmp/metal-nir-venv/bin/python -m ml.research \
  --dataset ml/data/preprocessing_result.csv --output ml/research_results.json
```

Для повторения экспериментов на актуальных наблюдениях передай `snapshot/data.csv` проверенного запуска через `--dataset` и задай отдельный файл результатов через `--output`.
