import logging
import re
import requests

logger = logging.getLogger(__name__)

# Кеш в памяти, чтобы не дёргать API повторно для одного и того же города
CITY_CACHE: dict[str, dict] = {}

# Особые алиасы Farpost, которые отличаются от стандартной транслитерации
FARPOST_ALIASES = {
    "санкт-петербург": "spb",
    "питер": "spb",
    "москва": "moskva",
}

TRANSLIT_TABLE = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def transliterate_slug(text: str) -> str:
    """Преобразует название города в латинский slug (например: 'Владивосток' -> 'vladivostok')."""
    text = text.strip().lower()
    if text in FARPOST_ALIASES:
        return FARPOST_ALIASES[text]

    slug = ""
    for char in text:
        slug += TRANSLIT_TABLE.get(char, char)
    # Заменяем пробелы и дефисы
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")
    return slug


def get_hh_area_id(city_name: str) -> str:
    """Динамически запрашивает ID региона через публичный справочник HH API."""
    cleaned = city_name.strip()
    try:
        resp = requests.get(
            "https://api.hh.ru/suggests/areas",
            params={"text": cleaned},
            headers={"User-Agent": "JobMonitoringBot/1.0"},
            timeout=5,
        )
        if resp.status_code == 200:
            items = resp.json().get("items", [])
            if items:
                # Берём первое наиболее точное совпадение
                area_id = str(items[0]["id"])
                logger.info(f"HH API определил город '{cleaned}' как ID: {area_id} ({items[0].get('text')})")
                return area_id
    except Exception as e:
        logger.warning(f"Ошибка резолва города через HH API: {e}")

    # Fallback: 113 — вся Россия
    return "113"


def resolve_city_dynamic(city_name: str) -> tuple[str, str]:
    """
    Принимает строку с любым городом и возвращает:
    (farpost_slug, hh_area_id)
    """
    cleaned = city_name.strip().lower()
    if not cleaned:
        return "vladivostok", "22"

    if cleaned in CITY_CACHE:
        cached = CITY_CACHE[cleaned]
        return cached["farpost"], cached["hh"]

    hh_id = get_hh_area_id(city_name)
    farpost_slug = transliterate_slug(city_name)

    CITY_CACHE[cleaned] = {"farpost": farpost_slug, "hh": hh_id}
    return farpost_slug, hh_id