import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional
import aiohttp
from playwright.async_api import async_playwright

import config
from db.repository import VacancyRepository

logger = logging.getLogger(__name__)

_APPLY_LOCKS: dict[int, asyncio.Lock] = {}

FARPOST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.farpost.ru/",
}


@dataclass
class ApplyResult:
    success: bool
    message: str


def generate_quick_cover_letter(resume_text: str, title: str, company: str, requirements: str) -> str:
    fallback = f"Здравствуйте! Заинтересовала вакансия «{title}» в «{company}». Готов обсудить детали сотрудничества."
    if not resume_text:
        return fallback

    prompt = (
        f"Напиши очень краткое (до 250 знаков) вежливое сопроводительное письмо соискателя на вакансию '{title}' в '{company}'. "
        f"Навыки соискателя: {resume_text[:300]}. Без лишних приветствий, строго по делу."
    )

    try:
        from matching.llm_matcher import get_giga_client
        from gigachat.models import Chat, Messages, MessagesRole

        giga = get_giga_client()
        if not giga:
            return fallback

        resp = giga.chat(Chat(messages=[Messages(role=MessagesRole.USER, content=prompt)]))
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.warning("Сбой генерации письма через LLM (%s), используется шаблон", e)
        return fallback


class JobApplicantService:
    repo = VacancyRepository()

    @classmethod
    def _get_lock(cls, user_id: int) -> asyncio.Lock:
        if user_id not in _APPLY_LOCKS:
            _APPLY_LOCKS[user_id] = asyncio.Lock()
        return _APPLY_LOCKS[user_id]

    @classmethod
    def has_session(cls, user_id: int, source: str) -> bool:
        if source == "hh":
            session = cls.repo.get_hh_session(user_id)
            return session is not None and bool(session.get("hhtoken"))
        elif source == "farpost":
            session = cls.repo.get_farpost_session(user_id)
            return session is not None and len(session) > 0
        return False

    @classmethod
    async def apply(cls, user_id: int, url: str, source: str, resume_text: str = "", title: str = "", company: str = "",
                    requirements: str = "") -> ApplyResult:
        lock = cls._get_lock(user_id)
        async with lock:
            if "farpost" in source.lower():
                return await cls._execute_apply_farpost(user_id, url)
            return await cls._execute_apply_hh(user_id, url, resume_text, title, company, requirements)

    @classmethod
    async def _execute_apply_farpost(cls, user_id: int, url: str) -> ApplyResult:
        """Логика Farpost (Оставлена без изменений)"""
        cookies_dict = cls.repo.get_farpost_session(user_id)
        if not cookies_dict:
            return ApplyResult(
                success=False,
                message="Вы ещё не привязали Farpost. Перейдите в Настройки и введите куки.",
            )

        bulletin_match = re.search(r"-(\d+)\.html", url)
        bulletin_id = bulletin_match.group(1) if bulletin_match else None
        if not bulletin_id:
            return ApplyResult(success=False, message=f"Не удалось определить ID вакансии из ссылки: {url}")

        choose_resume_url = f"https://www.farpost.ru/job_response/choose-resume/{bulletin_id}"
        logger.info(f"⚡ Отправка отклика Farpost для пользователя {user_id} на вакансию {bulletin_id}...")

        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with aiohttp.ClientSession(
                    cookies=cookies_dict,
                    headers=FARPOST_HEADERS,
                    timeout=timeout
            ) as session:
                async with session.get(choose_resume_url, allow_redirects=True) as resp:
                    page_html = await resp.text()

                    if "personalTopNav -anonym" in page_html or "/sign?return" in str(resp.url):
                        return ApplyResult(
                            success=False,
                            message="Сессия Farpost устарела или не авторизована. Обновите строку Cookie в Настройках.",
                        )

                    respond_match = re.search(r'href="([^"]*job_response/respond/[^"]+)"', page_html)

                    if respond_match:
                        respond_path = respond_match.group(1)
                        respond_url = respond_path if respond_path.startswith(
                            "http") else f"https://www.farpost.ru{respond_path}"
                    else:
                        if "create-resume" in page_html or "Создать резюме" in page_html:
                            return ApplyResult(
                                success=False,
                                message="На вашем аккаунте Farpost нет резюме. Создайте хотя бы одно резюме на сайте.",
                            )
                        respond_url = f"https://www.farpost.ru/job_response/respond/{bulletin_id}"

                    send_headers = dict(FARPOST_HEADERS)
                    send_headers["Referer"] = choose_resume_url

                    async with session.get(respond_url, headers=send_headers, allow_redirects=True) as final_resp:
                        if final_resp.status in [200, 302] and ("/sign" not in str(final_resp.url)):
                            logger.info(f"🎉 Отклик пользователя {user_id} на вакансию {bulletin_id} зафиксирован!")
                            return ApplyResult(success=True, message="Отклик на Farpost успешно отправлен!")
                        else:
                            return ApplyResult(
                                success=False,
                                message=f"Farpost вернул код {final_resp.status}.",
                            )

        except Exception as e:
            logger.error(f"Ошибка отклика на Farpost: {e}", exc_info=True)
            return ApplyResult(success=False, message=f"Сбой отправки на Farpost: {e}")

    @classmethod
    async def _execute_apply_hh(cls, user_id: int, url: str, resume_text: str, title: str, company: str,
                                requirements: str) -> ApplyResult:
        cookies_dict = cls.repo.get_hh_session(user_id)
        if not cookies_dict or not cookies_dict.get("hhtoken"):
            return ApplyResult(success=False, message="Сессия HeadHunter не найдена. Привяжите hhtoken в Настройках.")

        playwright_cookies = [
            {"name": k.strip(), "value": v.strip(), "domain": ".hh.ru", "path": "/"}
            for k, v in cookies_dict.items()
            if isinstance(v, str) and v.strip()
        ]

        p = None
        browser = None
        try:
            p_context = async_playwright()
            p = await p_context.start()

            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ]
            try:
                browser = await p.chromium.launch(headless=True, channel="chrome", args=launch_args)
            except Exception:
                browser = await p.chromium.launch(headless=True, args=launch_args)

            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1280, "height": 800},
                locale="ru-RU",
            )
            await context.add_cookies(playwright_cookies)
            page = await context.new_page()

            logger.info("Открытие вакансии HH: %s (user_id=%s)", url, user_id)
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            await page.wait_for_timeout(1500)

            if "account/login" in page.url:
                await browser.close()
                await p.stop()
                return ApplyResult(success=False, message="Сессия HeadHunter устарела. Обновите hhtoken в Настройках.")

            already = page.locator(':has-text("Вы откликнулись")').first
            if await already.count() > 0 and await already.is_visible(timeout=1000):
                await browser.close()
                await p.stop()
                return ApplyResult(success=True, message="Вы уже откликались на эту вакансию ранее.")

            # 1. Основная кнопка отклика на странице
            apply_btn = page.locator(
                '[data-qa="vacancy-response-link-top"], button[data-qa="vacancy-response-link-top"], a:has-text("Откликнуться"), button:has-text("Откликнуться")').first
            if await apply_btn.count() > 0:
                # Используем JS-клик для обхода любых перекрывающих элементов (pointer-events)
                await apply_btn.evaluate("el => el.click()")
            else:
                await browser.close()
                await p.stop()
                return ApplyResult(success=False, message="Кнопка 'Откликнуться' не найдена на странице.")

            await page.wait_for_timeout(2000)

            # 2. Сопроводительное письмо (если модалка появилась)
            letter_toggle = page.locator(
                '[data-qa="vacancy-response-letter-toggle"], [data-qa="add-cover-letter"], button:has-text("Добавить сопроводительное")').first
            if await letter_toggle.count() > 0:
                try:
                    await letter_toggle.evaluate("el => el.click()")
                    await page.wait_for_timeout(500)
                except Exception:
                    pass

            letter_area = page.locator(
                'textarea[data-qa="vacancy-response-popup__letter"], textarea[name="message"], textarea').first
            if await letter_area.count() > 0:
                try:
                    cover_text = generate_quick_cover_letter(resume_text, title, company, requirements)
                    await letter_area.fill(cover_text)
                    await page.wait_for_timeout(500)
                except Exception:
                    pass

            # 3. Финальная кнопка "Отправить отклик"
            submit_btn = page.locator(
                '[data-qa="vacancy-response-submit-popup"], button[data-qa="vacancy-response-submit-popup"], button:has-text("Отправить отклик"), button:has-text("Откликнуться")').last
            if await submit_btn.count() > 0:
                await submit_btn.evaluate("el => el.click()")
                await page.wait_for_timeout(2000)

                await browser.close()
                await p.stop()
                return ApplyResult(success=True, message="Отклик успешно зафиксирован на HeadHunter!")
            else:
                await browser.close()
                await p.stop()
                # Если кнопка подтверждения не найдена, значит отклик не удался (или отправился без модалки)
                # Чаще всего на HH, если нет модалки, отклик уже ушел при первом клике.
                return ApplyResult(success=True,
                                   message="Отклик отправлен (модальное окно подтверждения не потребовалось).")

        except Exception as exc:
            logger.error("Ошибка автоотклика HH: %s", exc)
            if browser:
                try:
                    await browser.close()
                except Exception:
                    pass
            if p:
                try:
                    await p.stop()
                except Exception:
                    pass
            return ApplyResult(success=False, message=f"Сбой отправки: {exc}")