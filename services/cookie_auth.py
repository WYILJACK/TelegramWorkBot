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
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
}


class HeadHunterCookieAuthService:
    @staticmethod
    def extract_cookies(raw_data: str) -> Dict[str, str]:
        """
        Извлекает cookies из:
        1. JSON списка / словаря (расширение Cookie-Editor)
        2. Строки Cookie Header ('hhtoken=...; _xsrf=...')
        3. Сырого значения токена (длинная строка букв/цифр)
        """
        cleaned = raw_data.strip()

        # 1. Формат JSON
        if (cleaned.startswith("[") and cleaned.endswith("]")) or (cleaned.startswith("{") and cleaned.endswith("}")):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, list):
                    return {
                        item["name"]: item["value"]
                        for item in parsed
                        if isinstance(item, dict) and "name" in item and "value" in item
                    }
                elif isinstance(parsed, dict):
                    return {str(k): str(v) for k, v in parsed.items()}
            except json.JSONDecodeError:
                pass

        # 2. Формат заголовка: key=value; key2=value2
        if "=" in cleaned:
            cookies = {}
            for item in cleaned.split(";"):
                if "=" in item:
                    k, v = item.strip().split("=", 1)
                    cookies[k.strip()] = v.strip()
            if "hhtoken" in cookies:
                return cookies

        # 3. Чистое значение токена
        token = re.sub(r'["\';\s]', '', cleaned)
        return {"hhtoken": token}

    @classmethod
    async def validate_session(
        cls, cookies: Dict[str, str]
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """
        Проверяет сессию запросом к разделу резюме соискателя (/applicant/resumes).
        Возвращает: (успех: bool, текст_ошибки: Optional[str], инфо: Optional[dict])
        """
        token = cookies.get("hhtoken")
        if not token:
            return False, "В отправленных данных не найден параметр `hhtoken`.", None

        # Очищаем токен от случайных спецсимволов
        token = token.strip().strip("'").strip('"')
        cookies["hhtoken"] = token

        url = "https://hh.ru/applicant/resumes"

        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(
                cookies=cookies,
                headers=DEFAULT_HEADERS,
                timeout=timeout
            ) as session:
                async with session.get(url, allow_redirects=True) as response:
                    final_url = str(response.url)

                    # Если редиректит на страницу логина — токен не подходит
                    if "account/login" in final_url or "hh.ru/login" in final_url:
                        return False, "HeadHunter перенаправил на форму входа. Токен устарел или неверен.", None

                    html_text = await response.text()

                    # Проверка на наличие формы входа в теле страницы
                    if 'data-qa="account-login-page"' in html_text or 'data-qa="login-input-username"' in html_text:
                        return False, "Сессия не авторизована. Скопируйте актуальный hhtoken из личного кабинета.", None

                    # Если сработала защита Cloudflare/капча
                    if "cloudflare" in html_text.lower() and response.status == 403:
                        return False, "HeadHunter заблокировал прямой сетевой запрос. Попробуйте повторить через пару минут.", None

                    # Поиск имени соискателя
                    name_match = re.search(r'data-qa="mainmenu_applicantProfile"[^>]*>([^<]+)<', html_text)
                    if not name_match:
                        name_match = re.search(r'class="[^"]*applicant-name[^"]*"[^>]*>([^<]+)<', html_text)
                    user_name = name_match.group(1).strip() if name_match else "Соискатель"

                    # Подсчет количества резюме
                    resumes_count = len(re.findall(r'data-qa="resume-title"', html_text))

                    user_info = {
                        "name": user_name,
                        "resumes_count": resumes_count,
                        "hhtoken": token,
                    }
                    return True, None, user_info

        except aiohttp.ClientError as err:
            logger.error("Сетевая ошибка при проверке сессии HH: %s", err)
            # Если возникла сетевая ошибка, но токен валидного формата (не менее 20 символов), принимаем его условно
            if len(token) > 20:
                logger.warning("Сетевой сбой при валидации, но токен hhtoken сохранён условно.")
                return True, None, {"name": "Соискатель", "resumes_count": 0, "hhtoken": token}
            return False, f"Сетевая ошибка при обращении к HH: {str(err)}", None
        except Exception as err:
            logger.exception("Ошибка проверки сессии: %s", err)
            return False, f"Внутренняя ошибка проверки: {str(err)}", None