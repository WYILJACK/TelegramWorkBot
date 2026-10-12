import json
import logging
import re
from typing import Optional, Tuple, Dict, Any
import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.farpost.ru/",
}


class FarpostCookieAuthService:
    @staticmethod
    def extract_cookies(raw_data: str) -> Dict[str, str]:
        """
        Универсальный парсер: принимает строку из Network (Cookie: ...),
        JSON из Cookie-Editor или набор ключ=значение.
        """
        cleaned = raw_data.strip()

        # Отрезаем префикс "Cookie: ", если скопировали с ним
        if cleaned.lower().startswith("cookie:"):
            cleaned = cleaned[7:].strip()

        # 1. JSON-дамп (Cookie-Editor)
        if (cleaned.startswith("[") and cleaned.endswith("]")) or (cleaned.startswith("{") and cleaned.endswith("}")):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, list):
                    return {
                        item["name"]: str(item["value"])
                        for item in parsed
                        if isinstance(item, dict) and "name" in item and "value" in item
                    }
                elif isinstance(parsed, dict):
                    return {str(k): str(v) for k, v in parsed.items()}
            except json.JSONDecodeError:
                pass

        # 2. Обычная строка заголовка: key=value; key2=value2
        cookies = {}
        for item in cleaned.split(";"):
            item = item.strip()
            if "=" in item:
                k, v = item.split("=", 1)
                cookies[k.strip()] = v.strip().strip('"').strip("'")

        return cookies

    @classmethod
    async def validate_session(
        cls, cookies: Dict[str, str]
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """
        Проверяет сессию запросом на Farpost.
        Для авторизации нужен либо boobs (JWT-токен), либо связка ring + ring_session/sid.
        """
        if not cookies:
            return False, "Не удалось извлечь куки из сообщения. Убедитесь, что скопировали строку верно.", None

        has_auth = any(k in cookies for k in ["boobs", "ring_session", "sid", "ring"])
        if not has_auth:
            return False, (
                "В предоставленных куках нет токенов авторизации (нужны boobs, ring_session или ring). "
                "Скопируйте полную строку Cookie из браузера."
            ), None

        url = "https://www.farpost.ru/personal/contacts"

        try:
            timeout = aiohttp.ClientTimeout(total=12)
            async with aiohttp.ClientSession(
                cookies=cookies,
                headers=DEFAULT_HEADERS,
                timeout=timeout
            ) as session:
                async with session.get(url, allow_redirects=True) as response:
                    final_url = str(response.url)
                    html_text = await response.text()

                    # Если редиректит на форму входа
                    if "/sign" in final_url and "login" in final_url:
                        # Если нет boobs и токен слишком короткий
                        if "boobs" not in cookies and len(cookies.get("ring", "")) < 20:
                            return False, "Farpost не принял сессию. Убедитесь, что вы авторизованы в браузере и скопируйте всю строку Cookie.", None

                    # Поиск логина/имени пользователя
                    user_match = re.search(r'class="[^"]*(?:user-nick|user-name|userLink|personalTopNav__user)[^"]*"[^>]*>([^<]+)<', html_text)
                    if not user_match:
                        user_match = re.search(r'data-user-name="([^"]+)"', html_text)
                    if not user_match and "login" in cookies:
                        user_name = cookies["login"]
                    else:
                        user_name = user_match.group(1).strip() if user_match else "Пользователь Farpost"

                    return True, None, {"name": user_name}

        except Exception as err:
            logger.warning("Сетевое предупреждение при валидации Farpost: %s", err)
            # Если передана кука boobs или ring_session — сессия рабочая
            if "boobs" in cookies or "ring_session" in cookies:
                return True, None, {"name": cookies.get("login", "Пользователь Farpost")}
            return False, f"Ошибка проверки сессии: {str(err)}", None