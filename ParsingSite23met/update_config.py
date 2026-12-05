"""Чтение YAML-конфига и обновление счётчиков ScraperAPI."""

from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml


CONFIG_PATH = Path(__file__).with_name("config.yaml")


def load_config(file_path: Path = CONFIG_PATH) -> dict:
    try:
        with file_path.open(encoding="utf-8") as file:
            config = yaml.safe_load(file)
    except yaml.YAMLError:
        raise ValueError(f"Некорректный YAML в {file_path}") from None
    if not isinstance(config, dict):
        raise ValueError(f"В {file_path} ожидается YAML-словарь")
    return config


def save_config(config: dict, file_path: Path = CONFIG_PATH) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=file_path.parent, delete=False
    ) as file:
        temp_path = Path(file.name)
        try:
            yaml.safe_dump(config, file, allow_unicode=True, sort_keys=False)
            file.close()
            temp_path.replace(file_path)
        finally:
            temp_path.unlink(missing_ok=True)


def update_credits(file_path: Path = CONFIG_PATH) -> None:
    try:
        config = load_config(file_path)
    except (OSError, ValueError) as error:
        print(f"Не удалось прочитать конфиг: {error}")
        return

    today = date.today()
    update = config["UPDATE"]
    last_check = date.fromisoformat(str(update["LAST_CHECKING_DATE"]))
    if last_check >= today:
        print("Проверка сегодня уже проводилась.")
        return

    days_passed = (today - last_check).days
    print(f"Прошло дней с последней проверки: {days_passed}")
    if update["NEXT_UPDATE"] <= days_passed or days_passed >= 30:
        print("Время сброса кредитов!")
        for account in config["API_KEYS"].values():
            account["USED_CREDIT"] = 0
        update["NEXT_UPDATE"] = 30
    else:
        update["NEXT_UPDATE"] -= days_passed

    update["LAST_CHECKING_DATE"] = today.isoformat()
    save_config(config, file_path)
