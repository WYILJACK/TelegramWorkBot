"""
Парсер вакансий с farpost.ru (раздел "Работа").

Все селекторы ниже подтверждены на реальных сохранённых HTML-страницах
(страница списка вакансий и страница отдельной вакансии), а не угаданы —
в отличие от первой версии этого файла, где угаданный `div.bulletinLink`
не совпал с реальной вёрсткой (там `bulletinLink` — класс ссылки `<a>`,
а не `<div>`).

Важные находки:
  - Кодировка сайта — windows-1251, а не UTF-8. Если её не выставить явно,
    русский текст превратится в кракозябры.
  - Правильный путь раздела — /rabota/vacansii/, а не /job/vacancy/ (это
    была ошибка в первой версии).
  - На странице ОТДЕЛЬНОЙ вакансии farpost сам встраивает структурированные
    данные schema.org JobPosting (<script type="application/ld+json">) —
    оттуда чисто достаются title, компания (hiringOrganization.name), город и
    зарплата (baseSalary). Это НАДЁЖНЕЕ разбора HTML-вёрстки, потому что
    JSON-LD — стандарт, который сайты стараются не ломать (от него зависит
    попадание в Google для вакансий). Секции "Работа и обязанности",
    "Требования", "Образование" и "Опыт" берём из HTML по заголовкам <h3>
    и атрибутам data-field.
"""
import html
import json
import logging
import re
import time
from typing import List, Optional
from urllib.parse import urljoin, quote_plus

import requests
from bs4 import BeautifulSoup

import config
from models import Vacancy
from parsers.base import BaseParser

logger = logging.getLogger(__name__)

BASE_URL = "https://www.farpost.ru"

# Контейнер одной карточки в списке вакансий (поддержка табличной и блочной верстки)
CARD_SELECTOR = "tr.bull-list-item-js, div.bull-item[data-bulletin-id]"


def _clean(text: str) -> str:
    """На farpost некоторые поля (например, название компании) хранятся в
    источнике задвоенно HTML-экранированными — из-за этого после обычного
    parsing иногда остаётся буквальное '&quot;' вместо кавычки. Разэкранируем
    и убираем лишние пробелы."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    return re.sub(r"\s+", " ", cleaned).strip()


class FarpostParser(BaseParser):
    source_name = "farpost"

    def __init__(self, keywords=None, city=None, cookies=None):
        self.keywords = keywords or config.FARPOST_KEYWORDS
        self.city = city if city is not None else config.FARPOST_CITY
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": config.FARPOST_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "https://www.farpost.ru/",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
        })

        # Универсальная подстановка кук (словарь, список словарей или строка)
        if cookies:
            if isinstance(cookies, dict):
                self.session.cookies.update({str(k): str(v) for k, v in cookies.items()})
            elif isinstance(cookies, list):
                for c in cookies:
                    if isinstance(c, dict) and "name" in c and "value" in c:
                        self.session.cookies.set(str(c["name"]), str(c["value"]))
            elif isinstance(cookies, str):
                self.session.headers.update({"Cookie": cookies})
        elif getattr(config, "FARPOST_COOKIE", ""):
            self.session.headers.update({"Cookie": config.FARPOST_COOKIE})

        self.session.trust_env = not config.IGNORE_SYSTEM_PROXY

    def _base_section_url(self) -> str:
        if self.city:
            return f"{BASE_URL}/{self.city}/rabota/vacansii/"
        return f"{BASE_URL}/rabota/vacansii/"

    def fetch_vacancies(self) -> List[Vacancy]:
        all_vacancies: List[Vacancy] = []
        seen_ids = set()
        for keyword in self.keywords:
            for v in self._fetch_for_keyword(keyword):
                if v.external_id not in seen_ids:
                    seen_ids.add(v.external_id)
                    all_vacancies.append(v)
        return all_vacancies

    def _fetch_for_keyword(self, keyword: str) -> List[Vacancy]:
        # Подтверждено на реальной сохранённой странице: farpost фильтрует
        # НЕ через ?query=, а через "красивый" путь /rabota/vacansii/+/<Профессия>/,
        # где <Профессия> — точное название из собственного справочника
        # профессий farpost (пробелы кодируются как "+", UTF-8).
        encoded_term = quote_plus(keyword)
        url = f"{self._base_section_url()}+/{encoded_term}/"

        try:
            resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
            resp.encoding = config.FARPOST_ENCODING
            resp.raise_for_status()
        except requests.RequestException as e:
            logger.error("farpost: ошибка запроса списка вакансий (%s): %s", url, e)
            return []

        soup = BeautifulSoup(resp.text, "lxml")

        # Диагностика: если farpost не распознал keyword как известную ему
        # профессию, он тихо отдаёт страницу без фильтрации (200 OK, не 404) —
        # отличить это можно по полю поиска: сайт обычно подставляет туда
        # распознанную профессию.
        search_input = soup.find("input", {"name": "query"})
        echoed_value = search_input.get("value", "") if search_input else None

        rows = soup.select(CARD_SELECTOR)

        if not rows:
            if search_input is None:
                logger.warning(
                    "farpost: сайт вернул страницу проверки/капчи для %s "
                    "(привяжите куки Farpost в настройках бота для обхода лимитов).",
                    url,
                )
            else:
                logger.warning(
                    "farpost: по селектору CARD_SELECTOR=%r ничего не найдено — "
                    "вероятно, вакансий нет или разметка изменилась (%s)",
                    CARD_SELECTOR, url,
                )
            return []

        if echoed_value is not None and echoed_value.lower() != keyword.lower():
            logger.warning(
                "farpost: похоже, %r не распознан как профессия из справочника "
                "farpost (поле поиска вернуло %r) — результаты ниже могут "
                "быть нерелевантны. Проверь вручную в браузере: %s",
                keyword, echoed_value, url,
            )

        vacancies = []
        for row in rows:
            vacancy = self._parse_row(row)
            if vacancy:
                vacancies.append(vacancy)
        return vacancies

    def _parse_row(self, row) -> Optional[Vacancy]:
        # data-bulletin-id на div.bull-item — надёжный числовой id вакансии
        vacancy_id = row.get("data-bulletin-id")
        if not vacancy_id:
            bull_item = row.select_one("div.bull-item[data-bulletin-id], [data-bulletin-id]")
            vacancy_id = bull_item.get("data-bulletin-id") if bull_item else None

        link_tag = row.select_one("a.bulletinLink, a[data-role='bulletin-link'], a.bull-item__self-link")
        if not link_tag or not link_tag.get("href"):
            return None

        url = urljoin(BASE_URL, link_tag["href"])
        if not vacancy_id:
            id_match = re.search(r"-(\d+)\.html", url)
            vacancy_id = id_match.group(1) if id_match else None

        if not vacancy_id:
            return None

        title = _clean(link_tag.get_text(strip=True))
        if not title:
            return None

        company_tag = row.select_one("div.bull-item__annotation-row, .ellipsis-text__left-side")
        company = _clean(company_tag.get_text(strip=True)) if company_tag else ""

        price_tag = row.select_one("div.price-block__final-price, .finalPrice, [data-role='price']")
        salary = _clean(price_tag.get_text(" ", strip=True)) if price_tag else ""

        return Vacancy(
            source=self.source_name,
            external_id=str(vacancy_id),
            title=title,
            company=company,
            salary=salary,
            requirements="",  # подробности — только на странице вакансии, см. fetch_full_details
            url=url,
            published_at=None,
        )

    def fetch_full_details(self, url: str) -> dict:
        """
        Дозапрос полных данных со страницы вакансии.
        Возвращает {"description", "company", "salary", "city"}.
        """
        empty = {"description": "", "company": "", "salary": "", "city": ""}
        if not url:
            return empty
        try:
            time.sleep(0.15)
            resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
            resp.encoding = config.FARPOST_ENCODING
            resp.raise_for_status()
        except requests.RequestException as e:
            logger.warning("farpost: не удалось получить страницу вакансии %s: %s", url, e)
            return empty

        soup = BeautifulSoup(resp.text, "lxml")

        # 1. Сбор компании, зарплаты, города и JSON-LD описания
        company, salary, city, jsonld_desc = self._parse_job_posting_jsonld(soup)

        if not company:
            comp_el = soup.select_one('[data-field="firmTitle"], .seller-summary-user, .userNick a')
            if comp_el:
                company = _clean(comp_el.get_text(strip=True))

        if not salary:
            sal_el = soup.select_one('[data-field*="salaryMin"], .viewbull-summary-price__value')
            if sal_el:
                salary = _clean(sal_el.get_text(" ", strip=True))

        if not city:
            place_el = soup.select_one('[data-field="district~jobPlacement"], [data-field="city"]')
            if place_el:
                city = _clean(place_el.get_text(strip=True))

        # 2. Сбор всех текстовых блоков со страницы
        sections = []

        edu_el = soup.select_one('[data-field="education"]')
        if edu_el:
            sections.append(f"Образование: {_clean(edu_el.get_text(strip=True))}")

        exp_el = soup.select_one('[data-field="experience"]')
        if exp_el:
            sections.append(f"Требуемый опыт: {_clean(exp_el.get_text(strip=True))}")

        oblig_el = soup.select_one('[data-field="jobObligation"]')
        if oblig_el:
            sections.append(f"Работа и обязанности:\n{_clean(oblig_el.get_text(separator=' ', strip=True))}")

        req_el = soup.select_one('[data-field="jobRequirements"]')
        if req_el:
            sections.append(f"Требования:\n{_clean(req_el.get_text(separator=' ', strip=True))}")

        text_el = soup.select_one('[data-field="text"]')
        if text_el:
            sections.append(f"Условия работы:\n{_clean(text_el.get_text(separator=' ', strip=True))}")

        # Если по data-field ничего не нашлось, собираем по заголовкам <h3> или берем из JSON-LD
        if not sections:
            for h3 in soup.find_all("h3"):
                heading = h3.get_text(strip=True)
                if heading not in ("Работа и обязанности", "Требования"):
                    continue
                parts = []
                for sib in h3.find_next_siblings():
                    if sib.name == "h3":
                        break
                    text = sib.get_text(" ", strip=True)
                    if text:
                        parts.append(text)
                if parts:
                    sections.append(f"{heading}:\n" + "\n".join(parts))

        if not sections and jsonld_desc:
            sections.append(f"Описание вакансии:\n{jsonld_desc}")

        description = "\n\n".join(sections).strip()

        return {
            "description": description,
            "company": company,
            "salary": salary,
            "city": city,
        }

    @staticmethod
    def _parse_job_posting_jsonld(soup) -> tuple:
        """
        Достаёт компанию, зарплату, локацию и описание из schema.org JobPosting JSON-LD.
        Возвращает кортеж: (company, salary, city, description)
        """
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict) or data.get("@type") != "JobPosting":
                continue

            hiring_org = data.get("hiringOrganization")
            if isinstance(hiring_org, dict):
                company = hiring_org.get("name", "")
            elif isinstance(hiring_org, str):
                company = hiring_org
            else:
                company = ""
            company = _clean(company)

            salary = ""
            base_salary = data.get("baseSalary") or {}
            value = base_salary.get("value") or {}
            currency = base_salary.get("currency", "")
            min_v = value.get("minValue")
            max_v = value.get("maxValue")
            if min_v and max_v:
                salary = f"{min_v} - {max_v} {currency}".replace(".00", "")
            elif min_v:
                salary = f"от {min_v} {currency}".replace(".00", "")
            elif max_v:
                salary = f"до {max_v} {currency}".replace(".00", "")

            city = ""
            job_loc = data.get("jobLocation") or {}
            if isinstance(job_loc, dict):
                addr = job_loc.get("address") or {}
                if isinstance(addr, dict):
                    city = addr.get("addressLocality") or addr.get("streetAddress", "")
            city = _clean(city)

            jsonld_desc = _clean(data.get("description", ""))

            return company, salary, city, jsonld_desc

        return "", "", "", ""


if __name__ == "__main__":
    # Быстрый ручной тест: python parsers/farpost_parser.py
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = FarpostParser()
    found = parser.fetch_vacancies()
    print(f"\nНайдено вакансий: {len(found)}\n")
    for v in found[:5]:
        details = parser.fetch_full_details(v.url)
        if details["company"]:
            v.company = details["company"]
        if details["salary"]:
            v.salary = details["salary"]
        if details["description"]:
            v.requirements = details["description"]
        print(v.pretty())
        print(f"Город: {details.get('city')}")
        print("---")