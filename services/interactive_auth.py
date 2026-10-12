"""
Сервис обратной совместимости для авторизации.
Для HeadHunter используется стабильная авторизация через токен (services.cookie_auth).
"""

import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class AuthResponse:
    status: str
    message: str
    screenshot: Optional[bytes] = None


class InteractiveAuthFallback:
    async def cancel_session(self, chat_id: int):
        pass

    async def login_farpost(self, chat_id: int, login: str, pwd: str) -> AuthResponse:
        logger.warning("Попытка логина Farpost: метод отключен.")
        return AuthResponse(
            status="error",
            message="Вход на Farpost через браузер временно отключен.",
        )

    async def submit_farpost_code(self, chat_id: int, code: str) -> AuthResponse:
        return AuthResponse(
            status="error",
            message="Вход на Farpost отключен.",
        )


interactive_auth = InteractiveAuthFallback()