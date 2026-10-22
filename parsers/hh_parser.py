"""
Парсер вакансий с hh.ru через официальный публичный API.
"""
import html
import logging
import re
from datetime import datetime
from typing import List, Optional

from bs4 import BeautifulSoup
import requests

import config
from models import Vacancy
from parsers.base import BaseParser

logger = logging.getLogger(__name__)


def _format_salary(salary: Optional[dict]) -> str:
    if not salary:
        return ""
    s_from = salary.get("from")
    s_to = salary.get("to")
    currency = salary.get("currency") or ""
    gross = salary.get("gross")

    if s_from and s_to:
        text = f"{s_from:,} - {s_to:,} {currency}".replace(",", " ")
    elif s_from:
        text = f"от {s_from:,} {currency}".replace(",", " ")
    elif s_to:
        text = f"до {s_to:,} {currency}".replace(",", " ")
    else:
        text = ""

    if text and gross is False:
        text += " (на руки)"
    return text.strip()


def _clean_html(text: Optional[str]) -> str:
    if not text:
        return ""
    raw = text.replace("<highlighttext>", "").replace("</highlighttext>", "")
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "lxml")
        cleaned = soup.get_text(separator="\n", strip=True)
    else:
        cleaned = raw
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in html.unescape(cleaned).splitlines()]
    return "\n".join(line for line in lines if line)


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


class HHParser(BaseParser):
    source_name = "hh"

    def __init__(self, keywords=None, area=None, per_page=None):
        self.keywords = keywords or config.SEARCH_KEYWORDS
        self.area = area or config.HH_AREA_ID
        self.per_page = per_page or config.HH_PER_PAGE
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": config.HH_USER_AGENT})

    def fetch_vacancies(self) -> List[Vacancy]:
        all_vacancies: List[Vacancy] = []
        seen_ids = set()
        for keyword in self.keywords:
            try:
                for v in self._fetch_for_keyword(keyword):
                    if v.external_id not in seen_ids:
                        seen_ids.add(v.external_id)
                        all_vacancies.append(v)
            except requests.RequestException as e:
                logger.error("hh.ru: ошибка запроса для '%s': %s", keyword, e)
        return all_vacancies

    def _fetch_for_keyword(self, keyword: str) -> List[Vacancy]:
        params = {
            "text": keyword,
            "area": self.area,
            "order_by": "publication_time",
            "per_page": self.per_page,
            "page": 0,
        }
        resp = self.session.get(config.HH_API_URL, params=params, timeout=config.REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        result = []
        for item in data.get("items", []):
            snippet = item.get("snippet") or {}
            exp_name = (item.get("experience") or {}).get("name", "")
            sched_name = (item.get("schedule") or {}).get("name", "")

            req_parts = []
            if exp_name:
                req_parts.append(f"Требуемый опыт: {exp_name}.")
            if sched_name:
                req_parts.append(f"График: {sched_name}.")
            if snippet.get("requirement"):
                req_parts.append(f"Требования: {_clean_html(snippet.get('requirement'))}")
            if snippet.get("responsibility"):
                req_parts.append(f"Обязанности: {_clean_html(snippet.get('responsibility'))}")

            requirements = " ".join(req_parts).strip()
            employer = (item.get("employer") or {}).get("name", "")

            result.append(Vacancy(
                source=self.source_name,
                external_id=str(item["id"]),
                title=item.get("name", ""),
                company=employer,
                salary=_format_salary(item.get("salary")),
                requirements=requirements,
                url=item.get("alternate_url", ""),
                published_at=_parse_dt(item.get("published_at")),
            ))
        return result

    def fetch_full_description(self, vacancy_id: str) -> str:
        """Дозапрос полного описания вакансии со стажем, графиком, правами и ключевыми навыками."""
        url = f"{config.HH_API_URL}/{vacancy_id}"
        resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        header_lines = []
        exp_name = (data.get("experience") or {}).get("name")
        if exp_name:
            header_lines.append(f"Требуемый опыт работы: {exp_name}")

        emp_name = (data.get("employment") or {}).get("name")
        sched_name = (data.get("schedule") or {}).get("name")
        if emp_name or sched_name:
            header_lines.append(f"Занятость и график: {', '.join(filter(None, [emp_name, sched_name]))}")

        licenses = [
            lic.get("id") for lic in (data.get("driver_license_types") or []) if isinstance(lic, dict) and lic.get("id")
        ]
        if licenses:
            header_lines.append(f"Требуются водительские права категории: {', '.join(licenses)}")

        description = _clean_html(data.get("description"))
        key_skills = ", ".join(s["name"] for s in data.get("key_skills", []) if s.get("name"))

        parts = []
        if header_lines:
            parts.append("\n".join(header_lines))
        if description:
            parts.append(description)
        if key_skills:
            parts.append(f"Ключевые навыки: {key_skills}")

        return "\n\n".join(parts).strip()