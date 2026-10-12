"""
Парсер вакансий с farpost.ru (раздел "Работа").

Все селекторы подтверждены на реальных сохранённых HTML-страницах.
Особенности:
  - Кодировка сайта — windows-1251.
  - Раздел — /rabota/vacansii/.
  - На странице отдельной вакансии используется как структурированная
    разметка schema.org JobPosting (<script type="application/ld+json">),
    так и секции HTML ("Работа и обязанности", "Требования", data-field атрибуты).
"""
import html
import json
import logging
import re
from typing import List, Optional
from urllib.parse import urljoin, quote_plus

import requests
from bs4 import BeautifulSoup

import config
from models import Vacancy
from parsers.base import BaseParser

logger = logging.getLogger(__name__)

BASE_URL = "https://www.farpost.ru"

CARD_SELECTOR = "tr.bull-list-item-js"


def _clean(text: str) -> str:
    """Разэкранирует HTML-сущности и убирает лишние пробелы."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    return re.sub(r"\s+", " ", cleaned).strip()


class FarpostParser(BaseParser):
    source_name = "farpost"

    def __init__(self, keywords=None, city=None):
        self.keywords = keywords or config.FARPOST_KEYWORDS
        self.city = city if city is not None else config.FARPOST_CITY
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": config.FARPOST_USER_AGENT})

        if getattr(config, "FARPOST_COOKIE", ""):
            self.session.headers.update({"Cookie": config.FARPOST_COOKIE})

        self.session.trust_env = not config.IGNORE_SYSTEM_PROXY

    def _base_section_url(self) -> str:
        if self.city:
            return f"{BASE_URL}/{self.city}/rabota/vacansii/"
        return f"{BASE_URL}/rabota/vacansii/"

    def fetch_vacancies(self) -> List[Vacancy]:
        all_vacancies: List[Vacancy] = []
        for keyword in self.keywords:
            all_vacancies.extend(self._fetch_for_keyword(keyword))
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

        # Проверка, распознал ли Farpost профессию по своему справочнику
        search_input = soup.find("input", {"name": "query"})
        echoed_value = search_input.get("value", "") if search_input else None
        if echoed_value != keyword:
            logger.warning(
                "farpost: похоже, %r не распознан как профессия из справочника "
                "farpost (поле поиска вернуло %r) — результаты ниже могут "
                "быть нерелевантны. Проверь вручную в браузере: %s",
                keyword, echoed_value, url,
            )

        rows = soup.select(CARD_SELECTOR)

        if not rows:
            logger.warning(
                "farpost: по селектору CARD_SELECTOR=%r ничего не найдено — "
                "вероятно, разметка сайта изменилась",
                CARD_SELECTOR,
            )

        vacancies = []
        for row in rows:
            vacancy = self._parse_row(row)
            if vacancy:
                vacancies.append(vacancy)
        return vacancies

    def _parse_row(self, row) -> Optional[Vacancy]:
        bull_item = row.select_one("div.bull-item[data-bulletin-id]")
        vacancy_id = bull_item.get("data-bulletin-id") if bull_item else None

        link_tag = row.select_one("a.bulletinLink")
        if not link_tag or not link_tag.get("href") or not vacancy_id:
            return None

        url = urljoin(BASE_URL, link_tag["href"])
        title = _clean(link_tag.get_text(strip=True))

        company_tag = row.select_one("div.bull-item__annotation-row")
        company = _clean(company_tag.get_text(strip=True)) if company_tag else ""

        price_tag = row.select_one("div.price-block__final-price")
        salary = _clean(price_tag.get_text(" ", strip=True)) if price_tag else ""

        return Vacancy(
            source=self.source_name,
            external_id=vacancy_id,
            title=title,
            company=company,
            salary=salary,
            requirements="",  # Детали догружаются в fetch_full_details
            url=url,
            published_at=None,
        )

    def fetch_full_details(self, url: str) -> dict:
        """
        Запрашивает страницу вакансии и возвращает:
        {"description", "company", "salary", "city"}
        """
        empty = {"description": "", "company": "", "salary": "", "city": ""}
        if not url:
            return empty
        try:
            resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
            resp.encoding = config.FARPOST_ENCODING
            resp.raise_for_status()
        except requests.RequestException as e:
            logger.warning("farpost: не удалось получить страницу вакансии %s: %s", url, e)
            return empty

        soup = BeautifulSoup(resp.text, "lxml")

        # 1. Сбор компании, зарплаты и города из JSON-LD
        company, salary, city = self._parse_job_posting_jsonld(soup)

        # Фолбэки по HTML-селекторам, если в JSON-LD поля не заполнены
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

        # 2. Сбор текстового описания (обязанности, требования, опыт, образование)
        sections = []

        # Образование и опыт (критично для deal-breakers в LLM-матчере)
        edu_el = soup.select_one('[data-field="education"]')
        if edu_el:
            sections.append(f"Образование: {_clean(edu_el.get_text(strip=True))}")

        exp_el = soup.select_one('[data-field="experience"]')
        if exp_el:
            sections.append(f"Требуемый опыт: {_clean(exp_el.get_text(strip=True))}")

        # Основной сбор по секциям <h3>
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

        # Фолбэк на атрибуты data-field, если разметка без <h3>
        if len(sections) <= 2:
            oblig_el = soup.select_one('[data-field="jobObligation"]')
            if oblig_el and not any("Работа и обязанности" in s for s in sections):
                sections.append(f"Работа и обязанности:\n{_clean(oblig_el.get_text(separator=' ', strip=True))}")

            req_el = soup.select_one('[data-field="jobRequirements"]')
            if req_el and not any("Требования" in s for s in sections):
                sections.append(f"Требования:\n{_clean(req_el.get_text(separator=' ', strip=True))}")

            text_el = soup.select_one('[data-field="text"]')
            if text_el and not any("Условия" in s for s in sections):
                sections.append(f"Условия работы:\n{_clean(text_el.get_text(separator=' ', strip=True))}")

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
        Извлекает компанию, зарплату и локацию из schema.org JobPosting JSON-LD.
        Возвращает кортеж: (company, salary, city)
        """
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict) or data.get("@type") != "JobPosting":
                continue

            # Компания
            hiring_org = data.get("hiringOrganization")
            if isinstance(hiring_org, dict):
                company = hiring_org.get("name", "")
            elif isinstance(hiring_org, str):
                company = hiring_org
            else:
                company = ""
            company = _clean(company)

            # Зарплата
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

            # Город
            city = ""
            job_loc = data.get("jobLocation") or {}
            if isinstance(job_loc, dict):
                addr = job_loc.get("address") or {}
                if isinstance(addr, dict):
                    city = addr.get("addressLocality") or addr.get("streetAddress", "")
            city = _clean(city)

            return company, salary, city

        return "", "", ""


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