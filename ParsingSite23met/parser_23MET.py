from base import Parser
from GoogleParser import GoogleParser, SOURCE_LIST, price_list_urls

import aiohttp
import asyncio
import aiolimiter
from bs4 import BeautifulSoup

import json
import os
import re
import pandas as pd
import numpy as np
from typing import Union


class ParserSite_23MET(Parser):
    def __init__(
        self,
        base_url: str = "https://23met.ru",
        proxy_list: list = None,
        max_rate: int = 1,
        time_period: int = 10,
        data_dir: str = "23MET_DATA",
    ):
        """
        Args:
            base_url (str, optional): доменное имя сайта. Defaults to "https://23met.ru".
            proxy_list (list, optional): Список прокси адресов. Defaults to None.
            max_rate (int, optional): Количество запросов за time_period. Defaults to 1.
            time_period (int, optional): Время за которое выполняется max_rate запросов. Defaults to 10.
        """

        super().__init__(base_url, proxy_list)
        self.__limiter = aiolimiter.AsyncLimiter(
            max_rate=max_rate, time_period=time_period
        )
        self._dir_path = os.path.abspath(data_dir)
        os.makedirs(self._dir_path, exist_ok=True)
        self.__file_paths = None
        self.__unique_columns_name = None

    async def __get_and_save_site_data(
        self, session: aiohttp.ClientSession, url: str, accept: str
    ) -> None:
        """
        Получение html страницы и ее сохранение в файл
        Args:
            session (aiohttp.ClientSession): Сессия
            url (str): url
            accept (str, optional): типы файлов, которые клиент может принять (отображается браузером в header-e). Defaults to '*/*'.
        Returns:
            None
        """
        data = await self.get_html(session=session, url=url, accept=accept)
        if self.__checking(data):
            file_path = os.path.join(self._dir_path, url.split("/")[-1] + ".html")
            await self.put_file(path=file_path, data=data)

    async def __process_single_url_with_limiter(
        self, session: aiohttp.ClientSession, url: str, accept: str
    ) -> None:
        """
        Получение html страницы и ее сохранение в файл, но с ограничением по количеству запросов за определенное время. Настройка кол-ва запросов за определенное время производится при инициализации объекта, с помощью параметров max_rate и time_period.
        Args:
            session (aiohttp.ClientSession): Сессия
            url (str): url
            accept (str, optional): типы файлов, которые клиент может принять (отображается браузером в header-e). Defaults to '*/*'.
        Returns:
            None
        """
        async with self.__limiter:
            await self.__get_and_save_site_data(session=session, url=url, accept=accept)

    def __checking(self, html: str) -> bool:
        """
        Проверяет подходящий ли сайт или нет
        Args:
            html (str): код html страницы

        Returns:
            bool: True- подходит, False - неподходит
        """
        try:
            soup = BeautifulSoup(html, "lxml")
        except TypeError:
            print(html, "тип None")
            return False
        title_tag = soup.find("title")
        if title_tag is not None and re.search(
            r"прайс-лист — 23MET.ru\Z", soup.find("title").text
        ):
            return True
        return False

    async def save_data(
        self,
        accept: str = "*/*",
        with_update_sites_info: bool = False,
        num: int = 100,
        start: int = 0,
        stop: int = 100,
    ) -> None:
        """
        Получает данные со всех сайтов (выданных Google-поиском) и сохраняет их в файлы
        Args:
            accept (str, optional): типы файлов, которые клиент может принять (отображается браузером в header-e). Defaults to '*/*'
            with_update_sites_info (bool, optional): Просто обновить все сайты или полностью спарсить и Google-поиск?. Defaults to False.
            num (int, optional): Кол-во сайтов отображаемое Googl-ом на одной ее html странице . Defaults to 100.
            start (int, optional): С какого сайта начать отображать страницы в Google поиске. Defaults to 0.
            stop (int, optional): На каком сайте закончить отображать страницы в Google поиске. Defaults to 100.
        Returns:
            None
        """

        if with_update_sites_info:
            urls = await asyncio.to_thread(GoogleParser.refresh_saved_price_lists, num, start, stop)
        else:
            urls = price_list_urls(json.loads(SOURCE_LIST.read_text(encoding="utf-8")))

        async with aiohttp.ClientSession() as session:
            tasks = []
            for url in urls.values():
                task = asyncio.create_task(
                    self.__process_single_url_with_limiter(
                        session=session, url=url, accept=accept
                    )
                )
                tasks.append(task)
            await asyncio.gather(*tasks)

    @staticmethod
    def _table_columns(header, expand_prices: bool) -> list[str]:
        columns = []
        price_columns = {}
        for column in header.find_all("th"):
            name = column.get_text(strip=True)
            if not expand_prices or not name.startswith("Цена, "):
                columns.append(name)
                continue
            colspan = column.get("colspan", "1")
            width = int(colspan) if colspan.isdecimal() else 1
            for _ in range(max(width, 1)):
                occurrence = price_columns.get(name, 0) + 1
                price_columns[name] = occurrence
                columns.append(name if occurrence == 1 else f"{name} [{occurrence}]")
        return columns

    def _price_tables(self, soup: BeautifulSoup, expand_prices: bool):
        for table in soup.find_all("table", "tablesorter"):
            header, body = table.find("thead"), table.find("tbody")
            if header is None or body is None:
                continue
            columns = self._table_columns(header, expand_prices)
            if "Наименование" not in columns or len(columns) != len(set(columns)):
                continue
            if expand_prices and not any(column.startswith("Цена, ") for column in columns):
                continue
            yield columns, body

    async def __get_one_site_unique_columns_name(
        self, file_path: str, expand_prices: bool = False
    ) -> Union[None, set]:
        """
        Ищет уникальное название колонки для одного сайта(file_path)
        Args:
            file_path (str): абсолютный путь к файлу

        Returns:
            Union[None, set]: Если None, то не нашлось уникальных названий колонок
        """

        html = await self.get_file(file_path)
        unique_column_names = set()
        if self.__checking(html):
            soup = BeautifulSoup(html, "lxml")
            for columns, _ in self._price_tables(soup, expand_prices):
                unique_column_names.update(columns)
            return unique_column_names
        else:
            return None

    async def __get_all_unique_columns_name(self, expand_prices: bool = False) -> list:
        """
        Возвращает список всех уникальных названий колонок со всех сайтов
        Returns:
            list: список всех уникальных названий колонок со всех сайтов
        """
        tasks = []
        if not self.__file_paths:
            print("Не был инициализирован self.__file_paths. Создаю его сам")
            file_names = os.listdir(self._dir_path)
            self.__file_paths = [
                os.path.join(self._dir_path, file_name) for file_name in file_names
            ]

        for file_path in self.__file_paths:
            tasks.append(
                asyncio.create_task(
                    self.__get_one_site_unique_columns_name(file_path, expand_prices)
                )
            )
        results = [result for result in await asyncio.gather(*tasks) if result]
        return sorted({item for result in results for item in result})

    async def _parsing_one_site(
        self, file_path: str, expand_prices: bool = False
    ) -> Union[None, dict]:
        """
        Парсит 1 сайт(в file_path)
        Args:
            file_path (str): абсолютный путь к файлу

        Returns:
            Union[None, dict]: Если None, то не удалось спарсить сайт. dict - данные, которые удалось спарсить
        """
        html = await self.get_file(file_path)
        data = dict()
        if not self.__unique_columns_name:
            print(
                "Переменная self.__unique_columns_name не была инициализирована. Инициализирую ее!"
            )
            self.__unique_columns_name = await self.__get_all_unique_columns_name(expand_prices)
        for column_name in self.__unique_columns_name:
            data[column_name] = []

        if self.__checking(html):
            soup = BeautifulSoup(html, "lxml")
            for columns_name, body in self._price_tables(soup, expand_prices):
                trS_in_tbody = body.find_all("tr")
                for tr_in_tbody in trS_in_tbody:
                    tdS_in_tbody = tr_in_tbody.find_all("td")
                    if len(tdS_in_tbody) < len(columns_name):
                        continue
                    for column_name, td_in_tbody in zip(columns_name, tdS_in_tbody):
                        if td_in_tbody.text == "":
                            data[column_name].append(None)
                        else:
                            data[column_name].append(td_in_tbody.text)

                    for unique_column_name in self.__unique_columns_name:
                        if unique_column_name not in columns_name:
                            data[unique_column_name].append(None)
            return data if data.get("Наименование") else None

        else:
            return None

    def __delete_intermediate_data(self) -> None:
        """
        Удаление ненужных/промежуточных файлов

        Returns:
            None
        """
        for file_path in self.__file_paths:
            os.remove(file_path)

    async def parsing(
        self, with_save_result: bool = True, with_source: bool = False
    ) -> pd.DataFrame:
        """
        Парсинг данных из сайтов.
        Args:
            with_save_result (bool, optional): Сохранить ли результат в csv файл?. Defaults to True.
            with_source: Сохранить источник и все тарифы прайс-листа.

        Returns:
            pd.DataFrame: DataFrame - в котором храниться все спарщенные данные
        """
        file_names = sorted(os.listdir(self._dir_path))
        if with_source:
            file_names = [name for name in file_names if name.endswith(".html")]
        self.__file_paths = [
            os.path.join(self._dir_path, file_name) for file_name in file_names
        ]
        self.__unique_columns_name = await self.__get_all_unique_columns_name(with_source)
        data = dict()
        for column_name in self.__unique_columns_name:
            data[column_name] = []

        main_df = pd.DataFrame(data)
        tasks = []
        for file_path in self.__file_paths:
            tasks.append(asyncio.create_task(self._parsing_one_site(file_path, with_source)))
        results = await asyncio.gather(*tasks)

        sites_without_needing_data = []
        df_s = dict()
        for index, result in enumerate(results):
            if not result:
                sites_without_needing_data.append(self.__file_paths[index])
            else:
                try:
                    file_path = self.__file_paths[index]
                    frame = pd.DataFrame(data=result)
                    if with_source:
                        frame["source_slug"] = os.path.splitext(
                            os.path.basename(file_path)
                        )[0]
                    df_s[file_path] = frame
                except ValueError:
                    print("Не все масивы одной длинны тут:", self.__file_paths[index])
        files_not_parsing = [
            os.path.join(self._dir_path, "result.csv"),
            os.path.join(self._dir_path, "preprocessing_result.csv"),
        ]
        if sites_without_needing_data:
            print(
                "Эти сайты не подходят под шаблон парсинга:",
                [
                    site
                    for site in sites_without_needing_data
                    if site not in files_not_parsing
                ],
            )

        if not df_s:
            raise ValueError("В скачанных страницах не найдено ни одного прайс-листа")
        main_df = pd.concat(list(df_s.values()), ignore_index=True)
        if main_df.empty:
            raise ValueError("В скачанных прайс-листах не найдено строк с изделиями")
        main_df = main_df.sort_values(by="Наименование", ignore_index=True)
        if with_save_result:
            temp_file_path = os.path.join(self._dir_path, "result.csv")

            if os.path.isfile(temp_file_path):
                temp_df = pd.read_csv(temp_file_path, index_col=0)
                main_df = pd.concat([main_df, temp_df], axis=0)
                main_df.drop_duplicates(inplace=True)
                main_df.reset_index(inplace=True)
                main_df.drop(columns=["index"], inplace=True)
                for column in main_df.columns:
                    main_df[column] = main_df[column].replace([" ", ""], np.nan)
            main_df.to_csv(temp_file_path)

        return main_df

    async def run(
        self,
        accept: str = "*/*",
        num: int = 100,
        start: int = 0,
        stop: int = 100,
        with_update_sites_info: bool = False,
        with_save_result: bool = True,
        with_remove_intermediate_data: bool = False,
    ) -> pd.DataFrame:
        """
        Основной метод, после запуска которого выполнятся все необходимые методы в нужной последовательности, а именно:
        1) Сохранение всех данных из html страниц в файлы
        2) Забор нужной информации из этих файлов
        3) При необходимости удаление промежуточных файлов

        Args:
            accept (str, optional): типы файлов, которые клиент может принять (отображается браузером в header-e). Defaults to '*/*'
            with_update_sites_info (bool, optional): Просто обновить все сайты или полностью спарсить и Google-поиск?. Defaults to False.
            num (int, optional): Кол-во сайтов отображаемое Googl-ом на одной ее html странице . Defaults to 100.
            start (int, optional): С какого сайта начать отображать страницы в Google поиске. Defaults to 0.
            stop (int, optional): На каком сайте закончить отображать страницы в Google поиске. Defaults to 100.
            with_save_result (bool, optional): Сохранить результат в файл?. Defaults to True.
            with_remove_intermediate_data (bool, optional): Удалить промежуточные файлы?. Defaults to False.

        Returns:
            pd.DataFrame
        """

        print("Начинаю процесс скачивания данных с сайта")
        await self.save_data(
            accept=accept,
            with_update_sites_info=with_update_sites_info,
            num=num,
            start=start,
            stop=stop,
        )

        print("Начинаю процесс забора данных со скаченных сайтов")
        main_df = await self.parsing(with_save_result=with_save_result)

        if with_remove_intermediate_data:
            print("Удаляю все промежуточные данные")
            self.__delete_intermediate_data()

        return main_df
