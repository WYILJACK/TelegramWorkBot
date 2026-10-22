"""
Парсер вакансий с farpost.ru (раздел "Работа").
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

# Известные поля карточки вакансии на Farpost и их человекочитаемые заголовки
FARPOST_DATA_FIELDS = [
    ("profession", "Профессия"),
    ("Sphere", "Сфера деятельности"),
    ("education", "Образование"),
    ("experience", "Требуемый опыт"),
    ("employment", "Занятость"),
    ("schedule", "График работы"),
    ("workSchedule", "График работы"),
    ("driverLicense", "Водительские права"),
    ("transport", "Наличие транспорта / автомобиля"),
    ("car", "Наличие автомобиля"),
    ("auto", "Наличие автомобиля"),
    ("medicalBook", "Медицинская книжка"),
    ("jobObligation", "Работа и обязанности"),
    ("jobRequirements", "Требования"),
    ("additionalRequirements", "Дополнительные требования"),
    ("conditions", "Условия работы"),
    ("jobConditions", "Условия работы"),
    ("text", "Описание и условия работы"),
    ("note", "Примечание"),
]


def _clean(text: str) -> str:
    """Разэкранирует HTML-сущности и нормализует пробелы."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", cleaned).strip()


def _clean_multiline(text: str) -> str:
    """Разэкранирует HTML и сохраняет переносы строк между пунктами требований."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    lines = [re.sub(r"\s+", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line)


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
                    "farpost: по селектору CARD_SELECTOR=%r ничего не найдено (%s)",
                    CARD_SELECTOR, url,
                )
            return []

        if echoed_value is not None and echoed_value.lower() != keyword.lower():
            logger.warning(
                "farpost: похоже, %r не распознан как профессия из справочника "
                "farpost (поле поиска вернуло %r): %s",
                keyword, echoed_value, url,
            )

        vacancies = []
        for row in rows:
            vacancy = self._parse_row(row)
            if vacancy:
                vacancies.append(vacancy)
        return vacancies

    def _parse_row(self, row) -> Optional[Vacancy]:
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

        title = _clean(link_tag.get_text(" ", strip=True))
        if not title:
            return None

        company_tag = row.select_one("div.bull-item__annotation-row, .ellipsis-text__left-side")
        company = _clean(company_tag.get_text(" ", strip=True)) if company_tag else ""

        price_tag = row.select_one("div.price-block__final-price, .finalPrice, [data-role='price']")
        salary = _clean(price_tag.get_text(" ", strip=True)) if price_tag else ""

        return Vacancy(
            source=self.source_name,
            external_id=str(vacancy_id),
            title=title,
            company=company,
            salary=salary,
            requirements="",
            url=url,
            published_at=None,
        )

    def fetch_full_details(self, url: str) -> dict:
        """
        Дозапрос полных данных со страницы вакансии.
        Собирает все поля анкеты (включая транспорт, права, условия, обязанности и требования),
        секции <h3> и JSON-LD без потери блоков.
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
                company = _clean(comp_el.get_text(" ", strip=True))

        if not salary:
            sal_el = soup.select_one('[data-field*="salary"], .viewbull-summary-price__value')
            if sal_el:
                salary = _clean(sal_el.get_text(" ", strip=True))

        if not city:
            place_el = soup.select_one('[data-field="district~jobPlacement"], [data-field="city"]')
            if place_el:
                city = _clean(place_el.get_text(" ", strip=True))

        sections: list[str] = []
        seen_texts: set[str] = set()

        def _add_section(label: str, val: str):
            val_cleaned = _clean_multiline(val)
            if not val_cleaned:
                return
            norm = re.sub(r"\W+", "", val_cleaned.lower())
            if not norm or norm in seen_texts:
                return
            seen_texts.add(norm)
            if label:
                sections.append(f"{label}:\n{val_cleaned}" if "\n" in val_cleaned or len(val_cleaned) > 70 else f"{label}: {val_cleaned}")
            else:
                sections.append(val_cleaned)

        # 2. Извлекаем известные атрибуты data-field
        for field_key, label in FARPOST_DATA_FIELDS:
            el = soup.select_one(f'[data-field="{field_key}"]')
            if el:
                _add_section(label, el.get_text(separator="\n", strip=True))

        # 3. Дополнительно обходим ВСЕ поля внутри блока описания (#fieldsetView / .field),
        # чтобы не пропустить нестандартные поля («Наличие транспорта», «Водительские права», «Особые условия» и т.д.)
        for field_row in soup.select("#fieldsetView .field, .viewbull-field__container, div.field"):
            label_el = field_row.select_one(".label, .fieldLabel, .viewbull-field__label, dt, h3")
            value_el = field_row.select_one(".value, .fieldValue, .viewbull-field__value, dd, [data-field]")
            if value_el:
                lbl = _clean(label_el.get_text(" ", strip=True)).rstrip(":") if label_el else ""
                if lbl.lower() in ("компания", "организация", "зарплата", "оплата", "адрес", "район"):
                    continue
                _add_section(lbl or "Параметр вакансии", value_el.get_text(separator="\n", strip=True))

        # 4. Проверяем все секции с заголовками <h3> (Работа и обязанности, Требования, Условия и др.)
        for h3 in soup.find_all(["h3", "h2"]):
            heading = _clean(h3.get_text(" ", strip=True)).rstrip(":")
            if not heading or not any(
                kw in heading.lower()
                for kw in ("обязан", "требован", "услов", "описан", "работа", "навык", "транспорт", "авто", "дополнит")
            ):
                continue
            parts = []
            for sib in h3.find_next_siblings():
                if sib.name in ("h3", "h2"):
                    break
                text = sib.get_text("\n", strip=True)
                if text:
                    parts.append(text)
            if parts:
                _add_section(heading, "\n".join(parts))

        # 5. Если в JSON-LD есть описание (или дополнительные абзацы, не попавшие в HTML-поля), добавляем его
        if jsonld_desc:
            combined_so_far = " ".join(sections).lower()
            # Проверяем, не упущен ли текст из JSON-LD (например, если в HTML спарсились только Образование и Опыт)
            if len(combined_so_far) < len(jsonld_desc) * 0.75:
                _add_section("Полное описание вакансии", jsonld_desc)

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
            value = base_salary.get("value") if isinstance(base_salary, dict) else {}
            if isinstance(value, dict):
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

            raw_desc = data.get("description", "") or ""
            if "<" in raw_desc and ">" in raw_desc:
                desc_soup = BeautifulSoup(raw_desc, "lxml")
                jsonld_desc = _clean_multiline(desc_soup.get_text(separator="\n", strip=True))
            else:
                jsonld_desc = _clean_multiline(raw_desc)

            return company, salary, city, jsonld_desc

        return "", "", "", ""


if __name__ == "__main__":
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