"""
Парсер вакансий hh.ru через письма-уведомления "автопоиска" (IMAP).

В отличие от RSS, эта фича официально задокументирована hh.ru (раздел
"Настройки → Уведомления → Поиск работы → электронная почта"), поэтому
считается более надёжным резервным каналом. Инструкция по настройке — в
README.md.

Как это работает:
  1. Подключаемся к твоему почтовому ящику по IMAP.
  2. Ищем письма от hh.ru (по подстроке в поле From, см. config.HH_EMAIL_SENDER_CONTAINS).
  3. В каждом письме ищем ссылки вида hh.ru/vacancy/<id> — этот паттерн URL
     стабилен уже больше 10 лет, поэтому парсинг по нему устойчивее, чем по
     CSS-классам, которые могут поменяться в любой момент.
  4. Для каждой найденной ссылки берём окружающий текст как черновой
     "requirements" (заголовок/сниппет), а полный текст при желании можно
     дозапросить со страницы вакансии (см. HHRssParser.fetch_full_description —
     переиспользуем тот же метод, т.к. хостинг тот же, hh.ru).
"""
import email
import imaplib
import logging
import re
from datetime import datetime
from email.header import decode_header
from typing import List, Optional

from bs4 import BeautifulSoup

import config
from models import Vacancy
from parsers.base import BaseParser

logger = logging.getLogger(__name__)

VACANCY_LINK_RE = re.compile(r"https?://[^\s\"'<>]*hh\.ru/vacancy/(\d+)[^\s\"'<>]*")


def _decode(value: Optional[str]) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = ""
    for text, enc in parts:
        if isinstance(text, bytes):
            decoded += text.decode(enc or "utf-8", errors="replace")
        else:
            decoded += text
    return decoded


class HHEmailParser(BaseParser):
    source_name = "hh"

    def __init__(self):
        self.host = config.IMAP_HOST
        self.port = config.IMAP_PORT
        self.user = config.IMAP_USER
        self.password = config.IMAP_PASSWORD
        self.folder = config.IMAP_FOLDER
        self.sender_contains = config.HH_EMAIL_SENDER_CONTAINS
        self.only_unseen = config.HH_EMAIL_ONLY_UNSEEN

    def fetch_vacancies(self) -> List[Vacancy]:
        try:
            conn = imaplib.IMAP4_SSL(self.host, self.port)
            conn.login(self.user, self.password)
        except imaplib.IMAP4.error as e:
            logger.error("hh email: не удалось подключиться/авторизоваться по IMAP: %s", e)
            return []

        vacancies: List[Vacancy] = []
        try:
            conn.select(self.folder)
            criterion = "UNSEEN" if self.only_unseen else "ALL"
            status, data = conn.search(None, criterion)
            if status != "OK":
                logger.error("hh email: поиск писем вернул статус %s", status)
                return []

            msg_ids = data[0].split()
            logger.info("hh email: найдено %d писем по критерию %s", len(msg_ids), criterion)

            for msg_id in msg_ids:
                try:
                    vacancies.extend(self._process_message(conn, msg_id))
                except Exception:
                    logger.exception("hh email: ошибка при разборе письма %s", msg_id)
        finally:
            try:
                conn.close()
            except imaplib.IMAP4.error:
                pass
            conn.logout()

        return vacancies

    def _process_message(self, conn: imaplib.IMAP4_SSL, msg_id: bytes) -> List[Vacancy]:
        status, msg_data = conn.fetch(msg_id, "(RFC822)")
        if status != "OK" or not msg_data or not msg_data[0]:
            return []

        raw = msg_data[0][1]
        msg = email.message_from_bytes(raw)

        from_addr = _decode(msg.get("From", ""))
        if self.sender_contains not in from_addr.lower():
            return []  # не от hh.ru — пропускаем, письмо останется непрочитанным

        html_body = self._extract_html(msg)
        if not html_body:
            logger.warning("hh email: в письме %s не нашлось HTML-части, пропускаю", msg_id)
            return []

        date_hdr = msg.get("Date")
        published = None
        if date_hdr:
            try:
                published = email.utils.parsedate_to_datetime(date_hdr)
            except (TypeError, ValueError):
                published = None

        return self._parse_html(html_body, published)

    @staticmethod
    def _extract_html(msg) -> str:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    charset = part.get_content_charset() or "utf-8"
                    return part.get_payload(decode=True).decode(charset, errors="replace")
            return ""
        elif msg.get_content_type() == "text/html":
            charset = msg.get_content_charset() or "utf-8"
            return msg.get_payload(decode=True).decode(charset, errors="replace")
        return ""

    def _parse_html(self, html: str, published: Optional[datetime]) -> List[Vacancy]:
        soup = BeautifulSoup(html, "lxml")
        seen_ids = set()
        vacancies = []

        for link_tag in soup.find_all("a", href=True):
            match = VACANCY_LINK_RE.search(link_tag["href"])
            if not match:
                continue
            vacancy_id = match.group(1)
            if vacancy_id in seen_ids:
                continue
            seen_ids.add(vacancy_id)

            title = link_tag.get_text(strip=True)
            if not title:
                continue  # ссылка без текста — скорее всего, не заголовок вакансии

            # Берём текст ближайшего "блока"-предка как контекст для
            # зарплаты/компании — best-effort, могут потребоваться правки
            # под конкретную вёрстку твоих писем (см. README).
            context_tag = link_tag.find_parent(["table", "div", "td"]) or link_tag
            context_text = context_tag.get_text(separator=" ", strip=True)

            salary = self._guess_salary(context_text)
            company = self._guess_company(context_text, title)

            vacancies.append(Vacancy(
                source=self.source_name,
                external_id=vacancy_id,
                title=title,
                company=company,
                salary=salary,
                requirements=context_text[:500],
                url=match.group(0),
                published_at=published,
            ))

        return vacancies

    @staticmethod
    def _guess_salary(text: str) -> str:
        match = re.search(
            r"(от\s+)?\d[\d\s]{2,}\s*(?:-|до)?\s*\d{0,}\s*(?:руб|₽|RUR|USD|EUR)",
            text,
            re.IGNORECASE,
        )
        return match.group(0).strip() if match else ""

    @staticmethod
    def _guess_company(text: str, title: str) -> str:
        # Убираем текст заголовка из контекста и берём остаток как
        # эвристическое предположение о компании — очень грубо, лучше
        # сверить вручную по своим письмам и поправить при необходимости.
        remainder = text.replace(title, "", 1).strip(" -–—|")
        return remainder[:120]


if __name__ == "__main__":
    # Быстрый ручной тест: python parsers/hh_email_parser.py
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    found = HHEmailParser().fetch_vacancies()
    print(f"\nНайдено вакансий в письмах: {len(found)}\n")
    for v in found:
        print(v.pretty())
        print("---")