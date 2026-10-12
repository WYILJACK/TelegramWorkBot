import asyncio
from pathlib import Path
from playwright.async_api import async_playwright

import config

SESSIONS_DIR = Path("sessions")
SESSIONS_DIR.mkdir(exist_ok=True)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


async def get_system_browser(playwright, headless=False):
    args = [
        "--disable-blink-features=AutomationControlled",
        "--start-maximized",
    ]
    try:
        return await playwright.chromium.launch(
            channel="chrome",
            headless=headless,
            args=args,
        )
    except Exception:
        return await playwright.chromium.launch(
            channel="msedge",
            headless=headless,
            args=args,
        )


async def save_session(url: str, state_path: Path, site_name: str, user_id: int):
    print(f"\n==========================================")
    print(f"=== Авторизация {site_name} для User ID: {user_id} ===")
    print(f"==========================================")
    print("Открываю браузер...")

    async with async_playwright() as p:
        browser = await get_system_browser(p, headless=False)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            no_viewport=True,
        )
        page = await context.new_page()

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            print("ℹ️ Страница открыта (фоновые компоненты продолжают подгружаться).")

        print(f"\n👉 В открывшемся окне войдите в нужный аккаунт {site_name}.")
        print("После завершения входа вернитесь сюда в консоль:")
        input("Нажмите [ENTER] для сохранения сессии...")

        await context.storage_state(path=str(state_path))
        print(f"✅ Сессия успешно сохранена в файл: {state_path}")
        await browser.close()


async def main():
    default_id = str(config.TELEGRAM_CHAT_ID or "")
    prompt = f"Введите Telegram ID пользователя (по умолчанию {default_id}): " if default_id else "Введите Telegram ID пользователя: "
    raw_user_id = input(prompt).strip()
    user_id_str = raw_user_id if raw_user_id else default_id

    if not user_id_str.isdigit():
        print("❌ Ошибка: Telegram ID должен состоять только из цифр.")
        return

    user_id = int(user_id_str)
    hh_file = SESSIONS_DIR / f"{user_id}_hh_state.json"
    farpost_file = SESSIONS_DIR / f"{user_id}_farpost_state.json"

    print(f"\nВыбран пользователь ID: {user_id}")
    print("Выберите сайт для входа:")
    print("1 — HeadHunter (hh.ru)")
    print("2 — Farpost (farpost.ru)")
    print("3 — Оба по очереди")

    choice = input("Ваш выбор (1/2/3): ").strip()

    if choice == "1":
        await save_session("https://hh.ru/account/login", hh_file, "HeadHunter", user_id)
    elif choice == "2":
        await save_session("https://www.farpost.ru/sign", farpost_file, "Farpost", user_id)
    elif choice == "3":
        await save_session("https://hh.ru/account/login", hh_file, "HeadHunter", user_id)
        await save_session("https://www.farpost.ru/sign", farpost_file, "Farpost", user_id)
    else:
        print("Неверный ввод.")


if __name__ == "__main__":
    asyncio.run(main())