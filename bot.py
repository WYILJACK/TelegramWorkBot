import asyncio
import html
import io
import logging
import re
import sys
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
import docx
import psycopg
from psycopg.rows import dict_row
from pypdf import PdfReader

import config
from db.repository import VacancyRepository
from matching.keywords_expander import expand_profession_keywords
from services.cookie_auth import HeadHunterCookieAuthService
from services.farpost_cookie_auth import FarpostCookieAuthService
from services.job_applicant import JobApplicantService, generate_quick_cover_letter

logging.basicConfig(level=logging.INFO, stream=sys.stdout)
logger = logging.getLogger("telegram_bot")

session = AiohttpSession(proxy=config.TELEGRAM_PROXY, timeout=60) if config.TELEGRAM_PROXY else AiohttpSession(
    timeout=60)
bot = Bot(token=config.TELEGRAM_BOT_TOKEN, session=session)
dp = Dispatcher()
repo = VacancyRepository()

ACTIVE_SCREENS: dict[int, int] = {}
ACTIVE_ALERT: dict[int, int] = {}
USER_STATE: dict[int, dict] = {}

PAUSED_USERS: set[int] = set()
WAKEUP_EVENT = asyncio.Event()

MAIN_MENU_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📥 Новые"), KeyboardButton(text="👁 Просмотренные")],
        [KeyboardButton(text="⭐ Избранное"), KeyboardButton(text="⚙️ Настройки")],
    ],
    resize_keyboard=True,
)


class ChangeCityFSM(StatesGroup):
    city = State()


class ChangeProfFSM(StatesGroup):
    profession = State()


class ChangeSalaryFSM(StatesGroup):
    salary = State()


class UploadResumeFSM(StatesGroup):
    resume = State()


class HHTokenFSM(StatesGroup):
    waiting_for_token = State()


class FarpostTokenFSM(StatesGroup):
    waiting_for_token = State()


# ==================== Воркер очереди (стека) откликов ====================
async def apply_queue_worker():
    logger.info("🚀 Ускоренный фоновый стек откликов запущен.")
    while True:
        try:
            task = await asyncio.to_thread(repo.get_next_pending_application)
            if not task:
                await asyncio.sleep(2)
                continue

            queue_id = task["queue_id"]
            user_id = task["user_id"]
            vac_id = task["vacancy_id"]
            url = task.get("url", "")
            title = task.get("title", "Без названия")
            company = task.get("company", "Не указана")
            reqs = task.get("requirements", "")
            source = task.get("source", "hh")
            resume_text = task.get("resume_text") or ""

            logger.info("Быстрая отправка отклика: %s [%s] (Пользователь: %s)", title, source, user_id)
            res = await JobApplicantService.apply(
                user_id=user_id,
                url=url,
                source=source,
                resume_text=resume_text,
                title=title,
                company=company,
                requirements=reqs,
            )

            if res.success:
                await asyncio.to_thread(repo.set_application_status, queue_id, "success", "")
                await asyncio.to_thread(mark_vacancy_applied, user_id, vac_id)
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=f"✅ <b>Отклик успешно отправлен!</b>\nВакансия: <b>{html.escape(title)}</b> ({html.escape(company)})\nПлощадка: <b>{source.upper()}</b>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            else:
                await asyncio.to_thread(repo.set_application_status, queue_id, "failed", res.message)
                logger.warning("Отклик завершился неудачно: %s", res.message)

            await asyncio.sleep(2)

        except Exception as e:
            logger.error("Ошибка в стеке откликов: %s", e)
            await asyncio.sleep(3)


# ==================== База данных и вспомогательные функции ====================
def clear_unviewed_vacancies_for_user(chat_id: int):
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE
                FROM user_vacancies
                WHERE user_id = %s
                  AND is_viewed = FALSE
                  AND is_favorite = FALSE;
                """,
                (chat_id,),
            )
            conn.commit()


def mark_vacancy_applied(user_id: int, vac_id: int):
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE user_vacancies SET is_applied = TRUE WHERE user_id = %s AND vacancy_id = %s",
                (user_id, vac_id),
            )
            conn.commit()


def pause_user_search(chat_id: int):
    PAUSED_USERS.add(chat_id)


def resume_user_search(chat_id: int):
    PAUSED_USERS.discard(chat_id)
    WAKEUP_EVENT.set()


def extract_salary_numbers(salary_str: str) -> list[int]:
    if not salary_str or "не указана" in salary_str.lower():
        return []
    cleaned = re.sub(r"(\d)\s+(\d)", r"\1\2", salary_str.replace("\xa0", " "))
    return [int(n) for n in re.findall(r"\b\d{4,9}\b", cleaned)]


def matches_salary_filter(salary_str: str, min_salary: int) -> bool:
    if not min_salary or min_salary <= 0:
        return True
    nums = extract_salary_numbers(salary_str)
    if not nums:
        return False
    return max(nums) >= min_salary


async def cleanup_alert(chat_id: int):
    alert_id = ACTIVE_ALERT.pop(chat_id, None)
    if alert_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=alert_id)
        except Exception:
            pass


async def cleanup_screen(chat_id: int):
    screen_id = ACTIVE_SCREENS.pop(chat_id, None)
    if screen_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=screen_id)
        except Exception:
            pass


async def notify_new_vacancy(chat_id: int):
    if not chat_id or chat_id in ACTIVE_ALERT:
        return

    fsm_ctx = dp.fsm.get_context(bot=bot, chat_id=chat_id, user_id=chat_id)
    if await fsm_ctx.get_state() is not None or chat_id in PAUSED_USERS:
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="👀 Посмотреть новые вакансии", callback_data="open_new_vacancies")
        ]]
    )

    try:
        msg = await bot.send_message(
            chat_id=chat_id,
            text="🔔 <b>Есть новая вакансия, которая вам подходит!</b>",
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        ACTIVE_ALERT[chat_id] = msg.message_id
    except TelegramNetworkError as e:
        logger.warning(f"Таймаут отправки уведомления пользователю {chat_id}: {e}")
    except Exception as e:
        logger.warning(f"Не удалось отправить уведомление {chat_id}: {e}")


async def send_fresh_screen(chat_id: int, text: str, reply_markup=None):
    await cleanup_alert(chat_id)
    await cleanup_screen(chat_id)

    sent = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )
    ACTIVE_SCREENS[chat_id] = sent.message_id
    return sent


def get_user_profile(chat_id: int):
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM user_profiles WHERE chat_id = %s", (chat_id,))
            return cur.fetchone()


def get_vacancies_by_tab(tab: str, chat_id: int, limit: int = 100):
    user = get_user_profile(chat_id)
    min_sal = user.get("min_salary", 0) if user else 0

    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            if tab == "new":
                cur.execute(
                    """
                    SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
                    FROM user_vacancies uv
                             JOIN vacancies v ON v.id = uv.vacancy_id
                    WHERE uv.user_id = %s
                      AND uv.match_percentage >= %s
                      AND NOT uv.is_viewed
                    ORDER BY uv.created_at DESC LIMIT %s
                    """,
                    (chat_id, config.MATCH_THRESHOLD, limit),
                )
            elif tab == "viewed":
                cur.execute(
                    """
                    SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
                    FROM user_vacancies uv
                             JOIN vacancies v ON v.id = uv.vacancy_id
                    WHERE uv.user_id = %s
                      AND uv.match_percentage >= %s
                      AND uv.is_viewed
                    ORDER BY uv.created_at DESC LIMIT %s
                    """,
                    (chat_id, config.MATCH_THRESHOLD, limit),
                )
            elif tab == "favorites":
                cur.execute(
                    """
                    SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
                    FROM user_vacancies uv
                             JOIN vacancies v ON v.id = uv.vacancy_id
                    WHERE uv.user_id = %s
                      AND uv.is_favorite
                    ORDER BY uv.created_at DESC LIMIT %s
                    """,
                    (chat_id, limit),
                )
            raw_vacancies = cur.fetchall()

    if min_sal > 0:
        return [v for v in raw_vacancies if matches_salary_filter(v.get("salary", ""), min_sal)]
    return raw_vacancies


def mark_vacancy_viewed(user_id: int, vac_id: int):
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE user_vacancies SET is_viewed = TRUE WHERE user_id = %s AND vacancy_id = %s",
                (user_id, vac_id),
            )
            conn.commit()


def toggle_vacancy_favorite(user_id: int, vac_id: int) -> bool:
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE user_vacancies
                SET is_favorite = NOT is_favorite
                WHERE user_id = %s
                  AND vacancy_id = %s RETURNING is_favorite
                """,
                (user_id, vac_id),
            )
            res = cur.fetchone()
            conn.commit()
            return res[0] if res else False


TAB_NAMES = {
    "new": "📥 Новые",
    "viewed": "👁 Просмотренные",
    "favorites": "⭐ Избранное",
}


def render_vacancy_card(vacancies: list, index: int, tab: str, min_sal: int = 0, chat_id: int = 0) -> tuple[
    str, InlineKeyboardMarkup]:
    v = vacancies[index]
    total = len(vacancies)

    title = html.escape(v.get("title") or "Без названия")
    company = html.escape(v.get("company") or "Не указана")
    city = html.escape(v.get("city") or "Не указан")
    salary = html.escape(v.get("salary") or "Не указана")
    score = v.get("match_percentage", 0)
    url = v.get("url", "")
    vac_id = v.get("id")
    is_fav = v.get("is_favorite", False)
    is_applied = v.get("is_applied", False)

    in_queue, q_status = repo.is_in_queue_or_applied(chat_id, vac_id)

    raw_skills = (v.get("missing_skills") or "").strip()
    if not raw_skills or raw_skills.lower() in ["полное соответствие стека", "нет", "none"]:
        skills = "Полное соответствие стека" if score >= 80 else "Стек совпадает (разница в требуемом опыте/грейде)"
    else:
        skills = html.escape(raw_skills)

    source_raw = (v.get("source") or "").lower()
    source_title = "HeadHunter (hh.ru)" if "hh" in source_raw else (
        "Farpost (farpost.ru)" if "farpost" in source_raw else v.get("source", ""))

    filter_info = f" | Фильтр: от {min_sal:,} ₽".replace(",", " ") if min_sal > 0 else ""
    tab_title = TAB_NAMES.get(tab, "Вакансии")

    text = (
        f"<b>{tab_title} [{index + 1}/{total}]{filter_info}</b>\n\n"
        f"📌 <b>Должность:</b> {title}\n"
        f"🏢 <b>Компания:</b> {company}\n"
        f"📍 <b>Город объявления:</b> {city}\n"
        f"🌐 <b>Источник:</b> {source_title}\n"
        f"💰 <b>Зарплата:</b> {salary}\n"
        f"📊 <b>Соответствие резюме:</b> {score}%\n"
        f"⚠️ <b>Чего не хватает:</b> {skills}\n"
    )

    buttons = []

    nav_row = []
    if index > 0:
        nav_row.append(InlineKeyboardButton(text="⬅ Назад", callback_data=f"nav:{tab}:{index - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"• {index + 1}/{total} •", callback_data="noop"))
    if index < total - 1:
        nav_row.append(InlineKeyboardButton(text="Вперёд ➡", callback_data=f"nav:{tab}:{index + 1}"))
    buttons.append(nav_row)

    if is_applied:
        apply_btn_text = "✅ Вы откликнулись"
        apply_cb_data = "noop"
    elif in_queue and q_status in ("pending", "processing"):
        apply_btn_text = "⏳ В процессе отправки..." if q_status == "processing" else "⏳ В очереди на отклик"
        apply_cb_data = "noop"
    else:
        apply_btn_text = "🚀 Откликнуться"
        apply_cb_data = f"apply:{tab}:{vac_id}:{index}"

    fav_icon = "💔 Из избранного" if is_fav else "❤ В избранное"

    buttons.append([
        InlineKeyboardButton(text=apply_btn_text, callback_data=apply_cb_data),
        InlineKeyboardButton(text=fav_icon, callback_data=f"fav:{tab}:{vac_id}:{index}"),
    ])

    buttons.append([
        InlineKeyboardButton(text="⚡ Сопроводительное", callback_data=f"cover:{vac_id}"),
        InlineKeyboardButton(text="🔗 Ссылка на вакансию", url=url),
    ])

    buttons.append([
        InlineKeyboardButton(text="📥 Новые", callback_data="nav:new:0"),
        InlineKeyboardButton(text="👁 Архив", callback_data="nav:viewed:0"),
        InlineKeyboardButton(text="⭐ Избранное", callback_data="nav:favorites:0"),
    ])

    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def auto_update_current_screen(chat_id: int):
    if chat_id in PAUSED_USERS:
        return

    fsm_ctx = dp.fsm.get_context(bot=bot, chat_id=chat_id, user_id=chat_id)
    if await fsm_ctx.get_state() is not None:
        return

    state = USER_STATE.get(chat_id, {})
    if state.get("tab") != "new":
        return

    screen_id = ACTIVE_SCREENS.get(chat_id)
    if not screen_id:
        return

    user = await asyncio.to_thread(get_user_profile, chat_id)
    min_sal = user.get("min_salary", 0) if user else 0
    vacancies = await asyncio.to_thread(get_vacancies_by_tab, "new", chat_id)
    if not vacancies:
        return

    curr_idx = state.get("index", 0)
    safe_idx = max(0, min(curr_idx, len(vacancies) - 1))
    text, keyboard = await asyncio.to_thread(
        render_vacancy_card, vacancies, safe_idx, "new", min_sal, chat_id
    )
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=screen_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.warning("Ошибка автообновления: %s", e)
    except Exception:
        pass


async def show_tab(chat_id: int, tab: str, index: int = 0, is_edit: bool = False, callback: types.CallbackQuery = None):
    if chat_id in PAUSED_USERS:
        resume_user_search(chat_id)

    USER_STATE[chat_id] = {"tab": tab, "index": index}
    user = await asyncio.to_thread(get_user_profile, chat_id)
    min_sal = user.get("min_salary", 0) if user else 0
    vacancies = await asyncio.to_thread(get_vacancies_by_tab, tab, chat_id)
    tab_title = TAB_NAMES.get(tab, "раздел")

    empty_markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📥 Новые", callback_data="nav:new:0"),
        InlineKeyboardButton(text="👁 Просмотренные", callback_data="nav:viewed:0"),
        InlineKeyboardButton(text="⭐ Избранное", callback_data="nav:favorites:0"),
    ]])

    if not vacancies:
        filter_note = f" (с фильтром от {min_sal:,} ₽)".replace(",", " ") if min_sal > 0 else ""
        text = f"Пока нет вакансий в категории <b>{tab_title}</b>{filter_note}."
        if is_edit and callback:
            try:
                await callback.message.edit_text(text, reply_markup=empty_markup, parse_mode="HTML")
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e):
                    raise
        else:
            await send_fresh_screen(chat_id, text, empty_markup)
        return

    safe_index = max(0, min(index, len(vacancies) - 1))
    text, keyboard = await asyncio.to_thread(
        render_vacancy_card, vacancies, safe_index, tab, min_sal, chat_id
    )

    if is_edit and callback:
        try:
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e):
                raise
    else:
        await send_fresh_screen(chat_id, text, keyboard)


# ==================== Добавление в очередь откликов ====================
@dp.callback_query(F.data.startswith("apply:"))
async def on_apply_button(callback: types.CallbackQuery):
    try:
        await callback.answer("⏳ Добавлено в очередь! Отклик отправляется...", show_alert=False)
    except Exception:
        pass

    _, tab, vac_id_str, idx_str = callback.data.split(":")
    vac_id = int(vac_id_str)
    idx = int(idx_str)
    user_id = callback.from_user.id

    def get_source():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT source FROM vacancies WHERE id = %s", (vac_id,))
                return cur.fetchone()

    v_row = await asyncio.to_thread(get_source)
    source = (v_row["source"] if v_row else "hh").lower()

    if "farpost" in source:
        fp_sess = await asyncio.to_thread(repo.get_farpost_session, user_id)
        if not fp_sess:
            await callback.message.answer(
                "⚠️ Вы ещё не привязали аккаунт Farpost.\nПерейдите в <b>⚙️ Настройки</b> ➔ <b>🔑 Войти в Farpost (куки)</b>.",
                parse_mode="HTML",
            )
            return
    else:
        hh_sess = await asyncio.to_thread(repo.get_hh_session, user_id)
        if not hh_sess:
            await callback.message.answer(
                "⚠️ Вы ещё не привязали HeadHunter.\nПерейдите в <b>⚙️ Настройки</b> ➔ <b>🔑 Войти в HH (токен)</b>.",
                parse_mode="HTML",
            )
            return

    await asyncio.to_thread(repo.push_to_apply_queue, user_id, vac_id)
    await show_tab(user_id, tab, idx, is_edit=True, callback=callback)


# ==================== Меню настроек ====================
def render_settings_screen(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    user = get_user_profile(chat_id)
    city = user.get("city") or "Не указан" if user else "Не указан"
    prof = user.get("profession") or "Не указана" if user else "Не указана"
    queries = ", ".join(user.get("search_queries") or []) if user else "Нет"
    min_sal = user.get("min_salary", 0) if user else 0
    sal_str = f"от {min_sal:,} ₽".replace(",", " ") if min_sal > 0 else "Без ограничений"

    resume_raw = user.get("resume_text") or "" if user else ""
    resume_len = len(resume_raw)
    resume_status = f"Загружено ({resume_len} симв.)" if resume_len > 0 else "Не загружено"

    hh_session = repo.get_hh_session(chat_id)
    hh_connected = "✅ Подключен" if hh_session else "❌ Не привязан"

    fp_session = repo.get_farpost_session(chat_id)
    fp_connected = "✅ Подключен" if fp_session else "❌ Не привязан"

    text = (
        "⚙️ <b>Панель управления поиском</b>\n\n"
        f"👤 <b>Ваш Telegram ID:</b> <code>{chat_id}</code>\n"
        f"📍 <b>Город поиска:</b> {city}\n"
        f"💼 <b>Профессия:</b> {prof}\n"
        f"🔍 <b>Смежные направления:</b> {queries}\n"
        f"💰 <b>Фильтр зарплаты:</b> {sal_str}\n"
        f"📄 <b>Резюме:</b> {resume_status}\n\n"
        f"🔐 <b>Автоотклик HH.ru:</b> {hh_connected}\n"
        f"🔐 <b>Автоотклик Farpost:</b> {fp_connected}\n\n"
        "<i>Нажмите кнопку ниже для изменения параметров:</i>"
    )

    hh_auth_button = (
        InlineKeyboardButton(text="🚪 Отвязать HH", callback_data="logout_hh")
        if hh_session
        else InlineKeyboardButton(text="🔑 Войти в HH (токен)", callback_data="auth:hh")
    )

    fp_auth_button = (
        InlineKeyboardButton(text="🚪 Отвязать Farpost", callback_data="logout_farpost")
        if fp_session
        else InlineKeyboardButton(text="🔑 Войти в Farpost (куки)", callback_data="auth:farpost")
    )

    keyboard_buttons = [
        [
            InlineKeyboardButton(text="📍 Город", callback_data="set:city"),
            InlineKeyboardButton(text="💼 Профессия", callback_data="set:prof"),
        ],
        [
            InlineKeyboardButton(text="💰 Зарплата", callback_data="set:salary"),
            InlineKeyboardButton(text="📄 Загрузить резюме", callback_data="set:resume"),
        ],
    ]

    # Добавляем кнопку просмотра резюме, если оно уже сохранено
    if resume_len > 0:
        keyboard_buttons.append([
            InlineKeyboardButton(text="👁 Посмотреть резюме", callback_data="view:resume")
        ])

    keyboard_buttons.append([
        hh_auth_button,
        fp_auth_button,
    ])
    keyboard_buttons.append([
        InlineKeyboardButton(text="📥 К вакансиям", callback_data="nav:new:0"),
    ])

    return text, InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)


# --- Просмотр описания резюме ---
@dp.callback_query(F.data == "view:resume")
async def on_view_resume(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass

    user = await asyncio.to_thread(get_user_profile, callback.from_user.id)
    resume_text = (user.get("resume_text") or "").strip() if user else ""

    if not resume_text:
        await callback.answer("Резюме пока не загружено!", show_alert=True)
        return

    # Защита от превышения лимита сообщения Telegram (4096 символов)
    max_len = 3500
    display_text = resume_text[:max_len]
    if len(resume_text) > max_len:
        display_text += "\n\n<i>... [Текст обрезан из-за ограничения длины сообщения Telegram]</i>"

    text = f"📄 <b>Ваше текущее резюме:</b>\n\n{html.escape(display_text)}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data="back_to_settings")
        ]]
    )

    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        await send_fresh_screen(callback.from_user.id, text, kb)


@dp.callback_query(F.data == "back_to_settings")
async def on_back_to_settings(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass

    text, kb = await asyncio.to_thread(render_settings_screen, callback.from_user.id)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        await send_fresh_screen(callback.from_user.id, text, kb)


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    resume_user_search(message.chat.id)
    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id, "Действие отменено.\n\n" + text, kb)


@dp.message(F.text == "⚙️ Настройки")
@dp.message(Command("settings"))
async def open_settings(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    USER_STATE[message.chat.id] = {"tab": "settings", "index": 0}
    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id, text, kb)


# --- Смена города ---
@dp.callback_query(F.data == "set:city")
async def on_set_city(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    pause_user_search(callback.message.chat.id)
    await state.set_state(ChangeCityFSM.city)
    try:
        await callback.message.edit_text(
            "📍 <b>Укажите город</b>\n\nНапишите название города (например: <code>Владивосток</code>, <code>Москва</code>):\n<i>Для отмены: /cancel</i>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass


@dp.message(ChangeCityFSM.city)
async def process_city_input(message: types.Message, state: FSMContext):
    city = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass

    def save_city():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_profiles (chat_id, city, updated_at)
                    VALUES (%s, %s, NOW()) ON CONFLICT (chat_id) DO
                    UPDATE SET city = EXCLUDED.city, updated_at = NOW()
                    """,
                    (message.chat.id, city),
                )
                conn.commit()

    await asyncio.to_thread(save_city)
    await state.clear()
    await asyncio.to_thread(clear_unviewed_vacancies_for_user, message.chat.id)
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id, f"✅ Город изменён на <b>{city}</b>!\nПоиск запущен.\n\n" + text, kb)


# --- Смена профессии ---
@dp.callback_query(F.data == "set:prof")
async def on_set_prof(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    pause_user_search(callback.message.chat.id)
    await state.set_state(ChangeProfFSM.profession)
    try:
        await callback.message.edit_text(
            "💼 <b>Укажите профессию</b>\n\nНапишите специальность (например: <code>Инженер</code>, <code>Официант</code>, <code>Python разработчик</code>):\n<i>Для отмены: /cancel</i>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass


@dp.message(ChangeProfFSM.profession)
async def process_prof_input(message: types.Message, state: FSMContext):
    prof = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass

    status_msg = await bot.send_message(message.chat.id, f"🧠 Подбираю направления для «{prof}»...")
    expanded = await asyncio.to_thread(expand_profession_keywords, prof)
    try:
        await status_msg.delete()
    except Exception:
        pass

    def save_prof():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_profiles (chat_id, profession, search_queries, updated_at)
                    VALUES (%s, %s, %s, NOW()) ON CONFLICT (chat_id) DO
                    UPDATE
                        SET profession = EXCLUDED.profession,
                        search_queries = EXCLUDED.search_queries,
                        updated_at = NOW()
                    """,
                    (message.chat.id, prof, expanded),
                )
                conn.commit()

    await asyncio.to_thread(save_prof)
    await state.clear()
    await asyncio.to_thread(clear_unviewed_vacancies_for_user, message.chat.id)
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id, f"✅ Профессия изменена на <b>{prof}</b>!\n\n" + text, kb)


# --- Смена фильтра зарплаты ---
@dp.callback_query(F.data == "set:salary")
async def on_set_salary(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    pause_user_search(callback.message.chat.id)
    await state.set_state(ChangeSalaryFSM.salary)
    try:
        await callback.message.edit_text(
            "💰 <b>Фильтр по зарплате</b>\n\nВведите минимальную сумму (например: <code>80000</code>). Для сброса введите <code>0</code>:",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass


@dp.message(ChangeSalaryFSM.salary)
async def process_salary_input(message: types.Message, state: FSMContext):
    text_val = message.text.strip().replace(" ", "").replace("₽", "")
    try:
        await message.delete()
    except Exception:
        pass

    salary_val = int(text_val) if text_val.isdigit() else 0

    def save_salary():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_profiles (chat_id, min_salary, updated_at)
                    VALUES (%s, %s, NOW()) ON CONFLICT (chat_id) DO
                    UPDATE SET min_salary = EXCLUDED.min_salary, updated_at = NOW()
                    """,
                    (message.chat.id, salary_val),
                )
                conn.commit()

    await asyncio.to_thread(save_salary)
    await state.clear()
    resume_user_search(message.chat.id)

    sal_msg = f"от {salary_val:,} ₽".replace(",", " ") if salary_val > 0 else "фильтр выключен"
    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id, f"✅ Зарплатный порог: <b>{sal_msg}</b>!\n\n" + text, kb)


# --- Загрузка резюме ---
@dp.callback_query(F.data == "set:resume")
async def on_set_resume(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    pause_user_search(callback.message.chat.id)
    await state.set_state(UploadResumeFSM.resume)
    try:
        await callback.message.edit_text(
            "📄 <b>Загрузка резюме</b>\n\nОтправьте файл резюме (<b>.pdf</b> или <b>.docx</b>) или текст сообщением:",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass


@dp.message(UploadResumeFSM.resume)
async def process_resume_upload(message: types.Message, state: FSMContext):
    resume_text = ""
    if message.document:
        doc = message.document
        mime = doc.mime_type or ""
        fname = (doc.file_name or "").lower()
        if "pdf" in mime or fname.endswith(".pdf"):
            file = await bot.get_file(doc.file_id)
            file_bytes = await bot.download_file(file.file_path)
            try:
                reader = PdfReader(io.BytesIO(file_bytes.read()))
                resume_text = "\n".join(p.extract_text() or "" for p in reader.pages)
            except Exception as e:
                await message.answer(f"Не удалось прочитать PDF: {e}")
                return
        elif "word" in mime or fname.endswith(".docx"):
            file = await bot.get_file(doc.file_id)
            file_bytes = await bot.download_file(file.file_path)
            try:
                docx_file = docx.Document(io.BytesIO(file_bytes.read()))
                resume_text = "\n".join([p.text for p in docx_file.paragraphs if p.text])
            except Exception as e:
                await message.answer(f"Не удалось прочитать Word: {e}")
                return
    else:
        resume_text = message.text or ""

    try:
        await message.delete()
    except Exception:
        pass

    def save_resume():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_profiles (chat_id, resume_text, updated_at)
                    VALUES (%s, %s, NOW()) ON CONFLICT (chat_id) DO
                    UPDATE SET resume_text = EXCLUDED.resume_text, updated_at = NOW()
                    """,
                    (message.chat.id, resume_text.strip()),
                )
                conn.commit()

    await asyncio.to_thread(save_resume)
    await state.clear()
    await asyncio.to_thread(clear_unviewed_vacancies_for_user, message.chat.id)
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id, "✅ Резюме успешно сохранено!\n\n" + text, kb)


# --- Авторизация HeadHunter ---
@dp.callback_query(F.data == "auth:hh")
async def on_auth_hh_start(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    pause_user_search(callback.message.chat.id)
    await state.set_state(HHTokenFSM.waiting_for_token)
    try:
        await callback.message.edit_text(
            "🔐 <b>Авторизация в HeadHunter</b>\n\n"
            "Скопируйте значение <code>hhtoken</code> из Cookies на сайте hh.ru через F12 и отправьте ответным сообщением:\n"
            "<i>Для отмены: /cancel</i>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass


@dp.message(HHTokenFSM.waiting_for_token)
async def process_hh_token(message: types.Message, state: FSMContext):
    raw_token = message.text.strip() if message.text else ""
    try:
        await message.delete()
    except Exception:
        pass

    status_msg = await bot.send_message(message.chat.id, "⏳ <i>Проверяю сессию на HeadHunter...</i>", parse_mode="HTML")
    cookies = HeadHunterCookieAuthService.extract_cookies(raw_token)

    is_valid, err_msg, user_info = await HeadHunterCookieAuthService.validate_session(cookies)
    try:
        await status_msg.delete()
    except Exception:
        pass

    if not is_valid:
        await bot.send_message(message.chat.id, f"❌ Ошибка валидации: {err_msg}\nПопробуйте ещё раз или /cancel:")
        return

    user_name = user_info.get("name", "Соискатель") if user_info else "Соискатель"
    await asyncio.to_thread(repo.save_hh_session, message.chat.id, cookies, user_name)
    await state.clear()
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id,
                            f"🎉 <b>Авторизация HH сохранена!</b>\nПрофиль: <b>{html.escape(user_name)}</b>\n\n" + text,
                            kb)


@dp.callback_query(F.data == "logout_hh")
async def on_logout_hh(callback: types.CallbackQuery):
    await asyncio.to_thread(repo.delete_hh_session, callback.from_user.id)
    try:
        await callback.answer("Сессия HH удалена")
    except Exception:
        pass
    text, kb = await asyncio.to_thread(render_settings_screen, callback.from_user.id)
    try:
        await callback.message.edit_text("🚪 Вы вышли из аккаунта HeadHunter.\n\n" + text, reply_markup=kb,
                                         parse_mode="HTML")
    except TelegramBadRequest:
        pass


# --- Авторизация Farpost ---
@dp.callback_query(F.data == "auth:farpost")
async def on_auth_farpost_start(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    pause_user_search(callback.message.chat.id)
    await state.set_state(FarpostTokenFSM.waiting_for_token)
    try:
        await callback.message.edit_text(
            "🔐 <b>Авторизация в Farpost (farpost.ru)</b>\n\n"
            "Чтобы бот отправлял отклики от вашего имени, скопируйте cookies из браузера:\n\n"
            "<b>Инструкция:</b>\n"
            "1. Откройте <a href='https://farpost.ru'>farpost.ru</a> в браузере под своим аккаунтом.\n"
            "2. Нажмите <b>F12</b> ➔ вкладка <b>Network (Сеть)</b> ➔ обновите страницу (F5).\n"
            "3. Кликните по первому запросу (название <code>farpost.ru</code>) ➔ найдите раздел <b>Request Headers</b>.\n"
            "4. Скопируйте всю строку заголовка <code>Cookie: ...</code>.\n\n"
            "👉 <b>Отправьте скопированную строку ответным сообщением:</b>\n"
            "<i>Для отмены: /cancel</i>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except TelegramBadRequest:
        pass


@dp.message(FarpostTokenFSM.waiting_for_token)
async def process_farpost_token(message: types.Message, state: FSMContext):
    raw_text = message.text.strip() if message.text else ""
    try:
        await message.delete()
    except Exception:
        pass

    status_msg = await bot.send_message(message.chat.id, "⏳ <i>Проверяю сессию на Farpost...</i>", parse_mode="HTML")
    cookies = FarpostCookieAuthService.extract_cookies(raw_text)

    is_valid, err_msg, user_info = await FarpostCookieAuthService.validate_session(cookies)
    try:
        await status_msg.delete()
    except Exception:
        pass

    if not is_valid:
        await bot.send_message(
            message.chat.id,
            f"❌ <b>Ошибка валидации Farpost:</b>\n{err_msg}\n\n"
            "Попробуйте ещё раз или введите /cancel:",
            parse_mode="HTML",
        )
        return

    user_name = user_info.get("name", "Пользователь Farpost") if user_info else "Пользователь Farpost"
    await asyncio.to_thread(repo.save_farpost_session, message.chat.id, cookies, user_name)
    await state.clear()
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await send_fresh_screen(message.chat.id,
                            f"🎉 <b>Авторизация Farpost успешно сохранена!</b>\nПрофиль: <b>{html.escape(user_name)}</b>\n\n" + text,
                            kb)


@dp.callback_query(F.data == "logout_farpost")
async def on_logout_farpost(callback: types.CallbackQuery):
    await asyncio.to_thread(repo.delete_farpost_session, callback.from_user.id)
    try:
        await callback.answer("Сессия Farpost удалена")
    except Exception:
        pass
    text, kb = await asyncio.to_thread(render_settings_screen, callback.from_user.id)
    try:
        await callback.message.edit_text("🚪 Вы вышли из аккаунта Farpost.\n\n" + text, reply_markup=kb,
                                         parse_mode="HTML")
    except TelegramBadRequest:
        pass


# ==================== Навигация ====================
@dp.startup()
async def set_main_menu(bot: Bot):
    commands = [
        BotCommand(command="start", description="Главный экран"),
        BotCommand(command="new", description="📥 Новые вакансии"),
        BotCommand(command="viewed", description="👁 Просмотренные вакансии"),
        BotCommand(command="favorites", description="⭐ Избранные вакансии"),
        BotCommand(command="settings", description="⚙️ Настройки"),
    ]
    for attempt in range(3):
        try:
            await bot.set_my_commands(commands, request_timeout=20)
            logger.info("Меню команд успешно зарегистрировано в Telegram.")
            break
        except Exception as e:
            logger.warning(f"Попытка {attempt + 1}: не удалось установить команды Telegram ({e})")
            await asyncio.sleep(2)

    asyncio.create_task(apply_queue_worker())


@dp.callback_query(F.data == "open_new_vacancies")
async def on_open_new_vacancies(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass
    await show_tab(callback.from_user.id, "new", 0, is_edit=False)


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if message.chat.id in PAUSED_USERS:
        resume_user_search(message.chat.id)
    try:
        await message.delete()
    except Exception:
        pass

    def add_profile():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_profiles (chat_id, updated_at)
                    VALUES (%s, NOW()) ON CONFLICT (chat_id) DO NOTHING
                    """,
                    (message.chat.id,),
                )
                conn.commit()

    await asyncio.to_thread(add_profile)

    await send_fresh_screen(
        message.chat.id,
        "👋 <b>Добро пожаловать в Smart Job Monitor!</b>\n\n"
        "Зайдите в <b>⚙️ Настройки</b>, чтобы указать профессию, резюме и привязать HH/Farpost для автооткликов.",
        MAIN_MENU_KEYBOARD,
    )


@dp.message(F.text == "📥 Новые")
@dp.message(Command("new"))
async def menu_new(message: types.Message):
    try:
        await message.delete()
    except Exception:
        pass
    await show_tab(message.chat.id, "new", 0, is_edit=False)


@dp.message(F.text == "👁 Просмотренные")
@dp.message(Command("viewed"))
async def menu_viewed(message: types.Message):
    try:
        await message.delete()
    except Exception:
        pass
    await show_tab(message.chat.id, "viewed", 0, is_edit=False)


@dp.message(F.text == "⭐ Избранное")
@dp.message(Command("favorites"))
async def menu_favorites(message: types.Message):
    try:
        await message.delete()
    except Exception:
        pass
    await show_tab(message.chat.id, "favorites", 0, is_edit=False)


@dp.callback_query(F.data.startswith("nav:"))
async def on_navigate(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass

    _, tab, idx_str = callback.data.split(":")
    idx = int(idx_str)

    if tab == "new":
        current_vacs = await asyncio.to_thread(get_vacancies_by_tab, "new", callback.from_user.id)
        curr_idx = USER_STATE.get(callback.from_user.id, {}).get("index", 0)
        if 0 <= curr_idx < len(current_vacs):
            await asyncio.to_thread(mark_vacancy_viewed, callback.from_user.id, current_vacs[curr_idx]["id"])

    await show_tab(callback.from_user.id, tab, idx, is_edit=True, callback=callback)


@dp.callback_query(F.data.startswith("fav:"))
async def on_favorite(callback: types.CallbackQuery):
    _, tab, vac_id_str, idx_str = callback.data.split(":")
    vac_id = int(vac_id_str)
    new_state = await asyncio.to_thread(toggle_vacancy_favorite, callback.from_user.id, vac_id)

    status_msg = "Добавлено в избранное ⭐" if new_state else "Удалено из избранного"
    try:
        await callback.answer(status_msg, show_alert=False)
    except Exception:
        pass
    await show_tab(callback.from_user.id, tab, int(idx_str), is_edit=True, callback=callback)


@dp.callback_query(F.data.startswith("cover:"))
async def on_cover_letter(callback: types.CallbackQuery):
    try:
        await callback.answer("Генерирую сопроводительное письмо...", show_alert=False)
    except Exception:
        pass

    vac_id = int(callback.data.split(":")[1])
    user = await asyncio.to_thread(get_user_profile, callback.from_user.id)
    if not user or not user.get("resume_text"):
        await callback.message.answer("Сначала загрузите резюме в настройках!")
        return

    def fetch_vac():
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM vacancies WHERE id = %s", (vac_id,))
                return cur.fetchone()

    v = await asyncio.to_thread(fetch_vac)
    if not v:
        return

    letter = await asyncio.to_thread(
        generate_quick_cover_letter,
        user.get("resume_text") or "",
        v["title"],
        v["company"],
        v["requirements"]
    )
    await callback.message.answer(
        f"✉ <b>Сопроводительное письмо для «{html.escape(v['title'])}»:</b>\n\n"
        f"<code>{html.escape(letter)}</code>\n\n"
        "<i>Нажмите на текст, чтобы скопировать.</i>",
        parse_mode="HTML",
    )