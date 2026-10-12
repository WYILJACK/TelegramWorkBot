"""
Парсер вакансий hh.ru через RSS-фид поискового запроса.

⚠️ ВАЖНО — прочитай перед использованием:
Статус классического RSS-экспорта поиска на hh.ru в 2026 году не подтверждён
на 100%: это старая фича сайта, и её судьба неочевидна на фоне того, что
текущий раздел "автопоиск" в личном кабинете описан именно как подписка с
push/email/SMS-уведомлениями, а не как публичный RSS-URL.

Поэтому парсер:
  1. Пробует по очереди несколько URL-шаблонов из config.HH_RSS_URL_TEMPLATES.
  2. Строго проверяет, что ответ действительно похож на RSS/XML, а не на
     HTML-страницу (редирект на форму логина, капчу и т.п.) — иначе не
     пытается "притянуть" мусорные данные, а явно логирует ошибку.
  3. Запоминает первый сработавший шаблон и дальше использует только его —
     чтобы не дёргать по несколько URL на каждой итерации.

Если после первого запуска в логе видишь "не удалось получить рабочий RSS" —
считай RSS нерабочим для твоего аккаунта/региона и полагайся на email-резерв
(hh_email_parser.py), которая построена на официально задокументированной
фиче hh.ru.

Как проверить вручную (быстрее, чем гадать по логам):
  1. Возьми любой URL из HH_RSS_URL_TEMPLATES, подставь текст поиска и area.
  2. Открой в браузере. Если браузер показывает XML/RSS-ленту (или браузер
     предлагает открыть в приложении-читалке RSS) — работает, можно
     использовать. Если открывается обычная HTML-страница поиска или форма
     входа — не работает.
"""
import logging
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import quote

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
        for keyword in self.keywords:
            all_vacancies.extend(self._fetch_for_keyword(keyword))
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
                logger.warning("hh RSS: ответ %s не похож на RSS-ленту (см. docstring файла)", url)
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
            "hh RSS: не удалось получить рабочий RSS ни по одному из шаблонов. "
            "Скорее всего, эта фича недоступна — переключайся на email-резерв."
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

        # RSS не отдаёт компанию отдельным полем и не даёт надёжного способа
        # вытащить её из текста — оставляем пустой (модель Vacancy сама
        # подставит заглушку "Компания не указана"), а настоящую компанию
        # дозапрашиваем со страницы вакансии для новых вакансий, см. main.py
        # и fetch_full_details().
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
        match = re.search(r"/vacancy/(\d+)", url)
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
        no_tags = re.sub(r"<[^>]+>", " ", text or "")
        return re.sub(r"\s+", " ", no_tags).strip()

    def fetch_full_details(self, url: str) -> dict:
        """Дозапрос полных данных со страницы вакансии — вызывать только для
        новых вакансий (см. main.py). Возвращает {"description", "company",
        "key_skills"}, любое поле может быть пустым, если не нашлось /
        страница защищена капчей.

        Раньше здесь была попытка угадать компанию из заголовка RSS
        (формат "Вакансия (Компания)") — она оказалась неверной: в реальных
        заголовках hh.ru в скобках чаще уточнение специализации, а не
        компания (пример: "Fullstack-разработчик (JavaScript / TypeScript,
        PHP)"). Поэтому компанию теперь берём только со страницы вакансии.
        """
        empty = {"description": "", "company": "", "key_skills": ""}
        if not url:
            return empty
        try:
            resp = self.session.get(url, timeout=config.REQUEST_TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            logger.warning("hh RSS: не удалось получить страницу вакансии %s: %s", url, e)
            return empty

        if any(marker.lower() in resp.text.lower() for marker in CAPTCHA_MARKERS):
            logger.warning(
                "hh RSS: страница %s отдала капчу/защиту от бота — полные данные пропущены. "
                "Если это происходит часто, выключи HH_RSS_FETCH_FULL_TEXT в config.py.",
                url,
            )
            return empty

        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(resp.text, "lxml")

            # data-qa="vacancy-description" — блок с описанием вакансии.
            desc_tag = soup.select_one('[data-qa="vacancy-description"]')
            description = desc_tag.get_text(separator="\n", strip=True) if desc_tag else ""

            # data-qa="vacancy-company-name" — распространённый атрибут для
            # названия компании на странице вакансии hh.ru. Не проверено
            # мной вживую на всех типах страниц — если после запуска в
            # requirements/company будет пусто, пришли мне сохранённый HTML
            # такой страницы, поправлю селектор точно.
            company_tag = soup.select_one('[data-qa="vacancy-company-name"]')
            company = company_tag.get_text(strip=True) if company_tag else ""
            if not company:
                logger.warning(
                    "hh RSS: не удалось найти компанию на %s по селектору "
                    "vacancy-company-name — возможно, вёрстка отличается",
                    url,
                )

            # data-qa="skills-element" — отдельные теги "ключевых навыков",
            # которые сам hh.ru показывает под описанием. Более чистый
            # сигнал для сравнения с резюме на этапе 2, чем весь текст целиком.
            skill_tags = soup.select('[data-qa="skills-element"]')
            key_skills = ", ".join(t.get_text(strip=True) for t in skill_tags)

            return {"description": description, "company": company, "key_skills": key_skills}
        except Exception:
            logger.exception("hh RSS: ошибка при разборе страницы вакансии %s", url)
            return empty


if __name__ == "__main__":
    # Быстрый ручной тест: python parsers/hh_rss_parser.py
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
            if details["key_skills"]:
                v.requirements += f"\n\nКлючевые навыки: {details['key_skills']}"
        print(v.pretty())
        print("---")