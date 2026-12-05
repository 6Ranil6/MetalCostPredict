# Для запуска airflow нужно

Выполнить команду:
```
docker compose -p metal-price -f docker-compose.analitics.yml up
```

Узнать пароль и пользователя для airlow
```
docker exec metal-price-airflow-1 cat /opt/airflow/simple_auth_manager_passwords.json.generated
```

Логин/Пароль для grafana:
```
admin/admin
```

Команда остановки:
```
docker compose -p metal-price -f docker-compose.yml -f docker-compose.analitics.yml \
  stop airflow grafana metrics-db ytsaurus-ui ytsaurus
```