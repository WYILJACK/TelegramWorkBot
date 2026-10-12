"""
Общий интерфейс для всех парсеров сайтов.

Каждый источник (hh, farpost, будущий третий сайт) реализует BaseParser
и main.py работает со всеми одинаково — через fetch_vacancies().
"""
from abc import ABC, abstractmethod
from typing import List

from models import Vacancy


class BaseParser(ABC):
    #  короткое имя источника, совпадает с Vacancy.source
    source_name: str = "base"

    @abstractmethod
    def fetch_vacancies(self) -> List[Vacancy]:
        """Вернуть список вакансий по текущим поисковым запросам.
        Не занимается дедупликацией — этим занимается main.py."""
        raise NotImplementedError
