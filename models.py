"""
Единый формат вакансии, в который приводятся данные из любого источника
(hh.ru, farpost, а в будущем — любой третий сайт).

Этап 2 (сравнение с резюме) и этап 3 (Telegram) работают только с этим
объектом и ничего не знают про особенности конкретного сайта.
"""
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional


@dataclass
class Vacancy:
    source: str            # "hh" | "farpost" | ...
    external_id: str       # id вакансии на сайте-источнике (для дедупликации)
    title: str             # название вакансии
    company: str            # компания
    salary: str            # зарплата текстом, например "150 000 - 200 000 руб."
    requirements: str       # требования / описание (текст, без HTML-тегов)
    url: str                # прямая ссылка на вакансию
    published_at: Optional[datetime] = None  # когда опубликована (если сайт отдаёт)

    def __post_init__(self):
        # Заглушки, чтобы пустые поля не терялись молча и были одинаковы
        # везде (в логах, в БД на этапе 2, в сообщениях Telegram на этапе 3),
        # а не только в pretty().
        if not self.salary:
            self.salary = "Зарплата не указана"
        if not self.company:
            self.company = "Компания не указана"

    def unique_key(self) -> str:
        """Ключ для дедупликации: уникален в рамках всей системы."""
        return f"{self.source}:{self.external_id}"

    def to_dict(self) -> dict:
        d = asdict(self)
        if self.published_at:
            d["published_at"] = self.published_at.isoformat()
        return d

    def pretty(self) -> str:
        """Человекочитаемое представление — удобно для логов и для теста
        перед тем, как в 3-м этапе это уйдёт в Telegram."""
        return (
            f"[{self.source}] {self.title}\n"
            f"Компания: {self.company}\n"
            f"Зарплата: {self.salary}\n"
            f"Требования: {self.requirements[:300]}"
            f"{'...' if len(self.requirements) > 300 else ''}\n"
            f"Ссылка: {self.url}"
        )