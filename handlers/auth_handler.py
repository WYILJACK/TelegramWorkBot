import html
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from db.repository import VacancyRepository
from services.cookie_auth import HeadHunterCookieAuthService

router = Router(name="hh_auth_router")
repo = VacancyRepository()


class CookieAuthStates(StatesGroup):
    waiting_for_cookie = State()


def get_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_cookie_auth")]
        ]
    )


def get_logout_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚪 Выйти из аккаунта HH", callback_data="logout_hh")]
        ]
    )


@router.message(F.text == "/auth")
@router.message(F.text == "/login")
async def cmd_auth(message: Message, state: FSMContext):
    """Проверка текущего статуса сессии или запуск привязки токена."""
    existing_cookies = repo.get_hh_session(message.from_user.id)
    if existing_cookies:
        is_valid, _, user_info = await HeadHunterCookieAuthService.validate_session(existing_cookies)
        if is_valid:
            name = html.escape(user_info.get("name", "Соискатель"))
            resumes = user_info.get("resumes_count", 0)
            await message.answer(
                f"✅ <b>Вы уже авторизованы на HeadHunter!</b>\n\n"
                f"👤 Профиль: <b>{name}</b>\n"
                f"📄 Активных резюме: <b>{resumes}</b>\n\n"
                f"Чтобы сменить аккаунт или обновить токен, нажмите кнопку ниже:",
                parse_mode="HTML",
                reply_markup=get_logout_keyboard(),
            )
            return

    instruction = (
        "🔐 <b>Авторизация на HeadHunter</b>\n\n"
        "Для работы без блокировок и капчи бот использует сессионный токен <code>hhtoken</code>.\n\n"
        "<b>Как получить токен за 1 минуту:</b>\n"
        "1. Войдите в свой профиль на сайте <a href='https://hh.ru'>hh.ru</a> с компьютера.\n"
        "2. Нажмите <b>F12</b> (панель разработчика).\n"
        "3. Перейдите во вкладку <b>Application</b> (в Firefox — <i>Хранилище</i>) → <b>Cookies</b> → <code>https://hh.ru</code>.\n"
        "4. Найдите строку <code>hhtoken</code>, скопируйте её значение из столбца <b>Value</b>.\n"
        "<i>(Либо экспортируйте JSON через расширение Cookie-Editor)</i>.\n\n"
        "👉 <b>Отправьте скопированный токен в ответном сообщении:</b>"
    )

    await message.answer(
        instruction,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=get_cancel_keyboard(),
    )
    await state.set_state(CookieAuthStates.waiting_for_cookie)


@router.callback_query(F.data == "cancel_cookie_auth")
async def cb_cancel_cookie_auth(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("❌ Привязка аккаунта отменена.")
    await callback.answer()


@router.callback_query(F.data == "logout_hh")
async def cb_logout_hh(callback: CallbackQuery):
    repo.delete_hh_session(callback.from_user.id)
    await callback.message.edit_text("🚪 Сессия HeadHunter удалена из базы данных. Для подключения введите /auth.")
    await callback.answer("Вы вышли из аккаунта")


@router.message(CookieAuthStates.waiting_for_cookie)
async def process_cookie_data(message: Message, state: FSMContext):
    raw_text = message.text.strip() if message.text else ""

    # Удаляем сообщение с чувствительным токеном из чата
    try:
        await message.delete()
    except Exception:
        pass

    status_msg = await message.answer("⏳ Проверяю токен на серверах HeadHunter...")

    cookies = HeadHunterCookieAuthService.extract_cookies(raw_text)
    if not cookies or not cookies.get("hhtoken"):
        await status_msg.edit_text(
            "❌ Не удалось извлечь <code>hhtoken</code>.\n\n"
            "Убедитесь, что отправили именно значение токена (длинную строку букв и цифр) "
            "или корректный JSON-дамп.",
            parse_mode="HTML",
            reply_markup=get_cancel_keyboard(),
        )
        return

    is_valid, err_msg, user_info = await HeadHunterCookieAuthService.validate_session(cookies)
    if not is_valid:
        await status_msg.edit_text(
            f"❌ <b>Ошибка валидации сессии:</b>\n{err_msg}\n\n"
            "Попробуйте обновить страницу в браузере и скопировать токен заново.",
            parse_mode="HTML",
            reply_markup=get_cancel_keyboard(),
        )
        return

    user_name = user_info.get("name", "Соискатель")
    resumes_count = user_info.get("resumes_count", 0)

    # Сохраняем в таблицу user_hh_sessions через VacancyRepository
    repo.save_hh_session(message.from_user.id, cookies, user_name=user_name)
    await state.clear()

    await status_msg.edit_text(
        f"🎉 <b>Авторизация успешно сохранена!</b>\n\n"
        f"👤 Соискатель: <b>{html.escape(user_name)}</b>\n"
        f"📄 Найдено резюме: <b>{resumes_count}</b>\n\n"
        f"Бот подключен к аккаунту и готов к работе.",
        parse_mode="HTML",
    )


@router.message(F.text == "/status")
async def cmd_check_status(message: Message):
    """Проверка текущего статуса привязки."""
    existing_cookies = repo.get_hh_session(message.from_user.id)
    if not existing_cookies:
        await message.answer("⚠️ Аккаунт HH не подключен. Отправьте /auth для входа.")
        return

    is_valid, err_msg, user_info = await HeadHunterCookieAuthService.validate_session(existing_cookies)
    if is_valid:
        await message.answer(
            f"🟢 <b>Сессия HeadHunter активна</b>\n"
            f"👤 Соискатель: <b>{html.escape(user_info.get('name', ''))}</b>\n"
            f"📄 Доступных резюме: <b>{user_info.get('resumes_count', 0)}</b>",
            parse_mode="HTML",
            reply_markup=get_logout_keyboard(),
        )
    else:
        await message.answer(
            f"🔴 <b>Сессия истекла:</b> {err_msg}\n\nОбновите токен через /auth",
            parse_mode="HTML",
        )