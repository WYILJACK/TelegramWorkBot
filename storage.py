"""
Простое персистентное хранилище "уже виденных" вакансий на базе JSON-файла.

Задача этапа 1 — только парсинг и обнаружение НОВЫХ вакансий, поэтому полноценная
БД (SQLite/Postgres) появится в этапе 2. Но интерфейс класса сделан так, что
замена реализации на БД не потребует менять main.py и парсеры — там используются
только is_new() и mark_seen().
"""
import json
import logging
from pathlib import Path
from typing import Set

logger = logging.getLogger(__name__)


class SeenStorage:
    def __init__(self, path: str):
        self.path = Path(path)
        self._seen: Set[str] = self._load()

    def _load(self) -> Set[str]:
        if not self.path.exists():
            return set()
        try:
            with self.path.open("r", encoding="utf-8") as f:
                return set(json.load(f))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Не удалось прочитать %s (%s), начинаю с пустого набора", self.path, e)
            return set()

    def _save(self) -> None:
        with self.path.open("w", encoding="utf-8") as f:
            json.dump(sorted(self._seen), f, ensure_ascii=False, indent=2)

    def is_new(self, unique_key: str) -> bool:
        return unique_key not in self._seen

    def mark_seen(self, unique_key: str) -> None:
        self._seen.add(unique_key)
        self._save()

    def mark_seen_many(self, unique_keys) -> None:
        self._seen.update(unique_keys)
        self._save()
