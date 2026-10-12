"""
Парсер вакансий с hh.ru через официальный публичный API.

Документация: https://api.hh.ru/openapi/redoc

Стратегия:
1. Забираем список вакансий (order_by=publication_time — сначала свежие),
   из него берём id, название, компанию, зарплату и краткий сниппет требований.
2. Полное описание (requirements) для КАЖДОЙ вакансии — отдельный запрос
   /vacancies/{id}. Чтобы не заваливать API лишними запросами, здесь мы
   используем только сниппет из списка; main.py при желании может дозапросить
   полное описание уже для тех вакансий, что оказались новыми (см. fetch_full_description).
"""
import logging
from datetime import datetime
from typing import List, Optional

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
    # сниппеты hh.ru приходят с <highlighttext> тегами
    return (
        text.replace("<highlighttext>", "")
        .replace("</highlighttext>", "")
        .strip()
    )


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        # hh.ru отдаёт формат вида "2024-05-01T10:00:00+0300"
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
        for keyword in self.keywords:
            try:
                all_vacancies.extend(self._fetch_for_keyword(keyword))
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
            requirements = " ".join(
                filter(None, [
                    _clean_html(snippet.get("requirement")),
                    _clean_html(snippet.get("responsibility")),
                ])
            )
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
        """Дозапрос полного описания вакансии — вызывать только для тех
        вакансий, что прошли дедупликацию (is_new), чтобы не тратить лимиты API."""
        url = f"{config.HH_API_URL}/{vacancy_id}"
        resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        description = _clean_html(data.get("description"))
        key_skills = ", ".join(s["name"] for s in data.get("key_skills", []))
        if key_skills:
            description += f"\n\nКлючевые навыки: {key_skills}"
        return description
