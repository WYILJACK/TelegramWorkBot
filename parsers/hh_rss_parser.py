"""
Парсер вакансий hh.ru через RSS-фид поискового запроса с полным обогащением данных.
"""
import html
import logging
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import quote

from bs4 import BeautifulSoup
import feedparser
import requests

import config
from models import Vacancy
from parsers.base import BaseParser

logger = logging.getLogger(__name__)

CAPTCHA_MARKERS = ("Подтвердите, что вы не робот", "hcaptcha", "recaptcha")


class HHRssParser(BaseParser):
    source_name = "hh"

    def __init__(self, keywords=None, area=None):
        self.keywords = keywords or config.SEARCH_KEYWORDS
        self.area = area or config.HH_RSS_AREA_ID
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": config.HH_RSS_USER_AGENT})
        self.session.trust_env = not config.IGNORE_SYSTEM_PROXY
        self._working_template: Optional[str] = None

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
        templates = [self._working_template] if self._working_template else config.HH_RSS_URL_TEMPLATES
        text = quote(keyword)

        for template in templates:
            url = template.format(text=text, area=self.area)
            try:
                resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
                resp.raise_for_status()
            except requests.RequestException as e:
                logger.warning("hh RSS: запрос %s не удался: %s", url, e)
                continue

            if not self._looks_like_rss(resp.text):
                logger.warning("hh RSS: ответ %s не похож на RSS-ленту", url)
                continue

            feed = feedparser.parse(resp.text)
            if feed.bozo and not feed.entries:
                logger.warning("hh RSS: %s не распарсился как валидный фид", url)
                continue

            if not self._working_template:
                self._working_template = template
                logger.info("hh RSS: рабочий шаблон URL найден и запомнен: %s", template)

            return [self._entry_to_vacancy(e) for e in feed.entries]

        logger.error(
            "hh RSS: не удалось получить рабочий RSS ни по одному из шаблонов."
        )
        return []

    @staticmethod
    def _looks_like_rss(text: str) -> bool:
        head = text[:500].lower()
        if any(marker.lower() in text for marker in CAPTCHA_MARKERS):
            return False
        return "<rss" in head or "<?xml" in head or "<feed" in head

    def _entry_to_vacancy(self, entry) -> Vacancy:
        url = entry.get("link", "")
        vacancy_id = self._extract_id(url) or entry.get("id", "")
        title = entry.get("title", "")
        summary = entry.get("summary", "") or ""

        salary = self._guess_salary(summary) or self._guess_salary(title)

        published = None
        if entry.get("published_parsed"):
            published = datetime(*entry["published_parsed"][:6])

        return Vacancy(
            source=self.source_name,
            external_id=vacancy_id or url,
            title=title,
            company="",
            salary=salary,
            requirements=self._strip_html(summary),
            url=url,
            published_at=published,
        )

    @staticmethod
    def _extract_id(url: str) -> Optional[str]:
        match = re.search(r"/vacancy/(\d+)", url or "")
        return match.group(1) if match else None

    @staticmethod
    def _guess_salary(text: str) -> str:
        match = re.search(
            r"(от\s+)?\d[\d\s]{2,}\s*(?:-|до)?\s*\d{0,}\s*(?:руб|₽|RUR|USD|EUR)",
            text,
            re.IGNORECASE,
        )
        return match.group(0).strip() if match else ""

    @staticmethod
    def _strip_html(text: str) -> str:
        if not text:
            return ""
        soup = BeautifulSoup(text, "lxml")
        cleaned = soup.get_text(separator="\n", strip=True)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in html.unescape(cleaned).splitlines()]
        return "\n".join(line for line in lines if line)

    def _fetch_details_via_api(self, vacancy_id: str) -> Optional[dict]:
        """Получает полные структурированные данные вакансии через публичный API hh.ru."""
        api_base = getattr(config, "HH_API_URL", "https://api.hh.ru/vacancies").rstrip("/")
        api_url = f"{api_base}/{vacancy_id}"
        try:
            resp = self.session.get(
                api_url,
                headers={"User-Agent": getattr(config, "HH_USER_AGENT", "JobMonitorBot/1.0")},
                timeout=config.REQUEST_TIMEOUT,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception:
            return None

        employer = (data.get("employer") or {}).get("name", "")
        company = re.sub(r"\s+", " ", employer).strip()

        header_lines = []
        exp_name = (data.get("experience") or {}).get("name")
        if exp_name:
            header_lines.append(f"Требуемый опыт работы: {exp_name}")

        emp_name = (data.get("employment") or {}).get("name")
        sched_name = (data.get("schedule") or {}).get("name")
        if emp_name or sched_name:
            modes = ", ".join(filter(None, [emp_name, sched_name]))
            header_lines.append(f"Занятость и график: {modes}")

        licenses = [
            lic.get("id") for lic in (data.get("driver_license_types") or []) if isinstance(lic, dict) and lic.get("id")
        ]
        if licenses:
            header_lines.append(f"Требуются водительские права категории: {', '.join(licenses)}")

        raw_desc = data.get("description") or ""
        body_text = self._strip_html(raw_desc)

        key_skills = ", ".join(
            s.get("name", "").strip()
            for s in (data.get("key_skills") or [])
            if isinstance(s, dict) and s.get("name")
        )

        parts = []
        if header_lines:
            parts.append("\n".join(header_lines))
        if body_text:
            parts.append(body_text)
        if key_skills:
            parts.append(f"Ключевые навыки: {key_skills}")

        full_description = "\n\n".join(parts).strip()
        if not full_description:
            return None

        return {
            "description": full_description,
            "company": company,
            "key_skills": key_skills,
        }

    def fetch_full_details(self, url: str) -> dict:
        """
        Дозапрос полных данных со страницы вакансии (API hh.ru + HTML-фоллбэк).
        Возвращает {"description", "company", "key_skills"}.
        """
        empty = {"description": "", "company": "", "key_skills": ""}
        if not url:
            return empty

        vacancy_id = self._extract_id(url)
        if vacancy_id:
            api_details = self._fetch_details_via_api(vacancy_id)
            if api_details and api_details.get("description"):
                return api_details

        try:
            resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            logger.warning("hh RSS: не удалось получить страницу вакансии %s: %s", url, e)
            return empty

        if any(marker.lower() in resp.text.lower() for marker in CAPTCHA_MARKERS):
            logger.warning("hh RSS: страница %s отдала капчу — полные данные пропущены.", url)
            return empty

        try:
            soup = BeautifulSoup(resp.text, "lxml")

            header_lines = []
            exp_tag = soup.select_one('[data-qa="vacancy-experience"], [data-qa="work-experience-text"]')
            if exp_tag:
                header_lines.append(f"Требуемый опыт работы: {exp_tag.get_text(' ', strip=True)}")

            emp_tags = soup.select(
                '[data-qa="vacancy-view-employment-mode"], '
                '[data-qa="common-employment-text"], '
                '[data-qa="work-formats-text"], '
                '[data-qa="work-schedule-by-days-text"]'
            )
            if emp_tags:
                emp_str = "; ".join(dict.fromkeys(t.get_text(" ", strip=True) for t in emp_tags if t.get_text(strip=True)))
                if emp_str:
                    header_lines.append(f"Условия занятости: {emp_str}")

            desc_tag = soup.select_one('[data-qa="vacancy-description"]')
            body_text = desc_tag.get_text(separator="\n", strip=True) if desc_tag else ""

            # Используем separator=" " чтобы соседние <span>ИП</span><span>Жуков</span> не склеивались в "ИПЖуков"
            company_tag = soup.select_one('[data-qa="vacancy-company-name"]')
            company = re.sub(r"\s+", " ", company_tag.get_text(" ", strip=True)).strip() if company_tag else ""

            skill_tags = soup.select('[data-qa="skills-element"], [data-qa*="vacancy-skill"]')
            key_skills = ", ".join(dict.fromkeys(t.get_text(" ", strip=True) for t in skill_tags if t.get_text(strip=True)))

            parts = []
            if header_lines:
                parts.append("\n".join(header_lines))
            if body_text:
                parts.append(body_text)
            if key_skills:
                parts.append(f"Ключевые навыки: {key_skills}")

            description = "\n\n".join(parts).strip()
            return {"description": description, "company": company, "key_skills": key_skills}
        except Exception:
            logger.exception("hh RSS: ошибка при разборе страницы вакансии %s", url)
            return empty


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = HHRssParser()
    found = parser.fetch_vacancies()
    print(f"\nНайдено вакансий: {len(found)}\n")
    for v in found[:3]:
        details = parser.fetch_full_details(v.url)
        if details["company"]:
            v.company = details["company"]
        if details["description"]:
            v.requirements = details["description"]
        print(v.pretty())
        print("---")