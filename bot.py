import asyncio
import html
import io
import logging
import re
import sys
import time
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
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

session = AiohttpSession(proxy=config.TELEGRAM_PROXY, timeout=60) if config.TELEGRAM_PROXY else AiohttpSession(timeout=60)
bot = Bot(token=config.TELEGRAM_BOT_TOKEN, session=session)
dp = Dispatcher()

# Персональный фильтр доступа только для вашего Telegram ID
ALLOWED_USER_ID = 8113972122
dp.message.filter(F.from_user.id == ALLOWED_USER_ID)
dp.callback_query.filter(F.from_user.id == ALLOWED_USER_ID)

repo = VacancyRepository()

# ID временных сервисных экранов (удаляются при переключении окон)
SETTINGS_MESSAGES: dict[int, int] = {}
ARCHIVE_SCREENS: dict[int, int] = {}
# Храним список всех ID статусных сообщений пользователя, чтобы ни одно окно не могло «застрять» в чате
PROGRESS_MESSAGES: dict[int, list[int]] = {}
PROGRESS_LOCKS: dict[int, asyncio.Lock] = {}

# Связка (user_id, vacancy_id) -> message_id постоянной карточки вакансии в чате
VACANCY_CHAT_MESSAGES: dict[tuple[int, int], int] = {}
CURRENT_VACANCY_ID: dict[int, int] = {}
ACTIVE_REPLY_KB: dict[int, str] = {}
# Храним ID сообщения-держателя нижней клавиатуры (его нельзя автоудалять, иначе пропадает меню)
REPLY_KB_ANCHOR_MSG: dict[int, int] = {}

USER_STATE: dict[int, dict] = {}
SEARCH_PROGRESS: dict[int, dict] = {}
LAST_SCAN_STATS: dict[int, dict] = {}
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

PAUSED_USERS: set[int] = set()
WAKEUP_EVENT = asyncio.Event()

# Минималистичная нижняя клавиатура (только 3 кнопки управления вакансией)
VACANCY_REPLY_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="➡️ Следующая вакансия")],
        [
            KeyboardButton(text="⭐ Добавить в избранное"),
            KeyboardButton(text="🚀 Отправить отклик"),
        ],
    ],
    resize_keyboard=True,
    is_persistent=True,
    one_time_keyboard=False,
)


def _get_progress_lock(chat_id: int) -> asyncio.Lock:
    if chat_id not in PROGRESS_LOCKS:
        PROGRESS_LOCKS[chat_id] = asyncio.Lock()
    return PROGRESS_LOCKS[chat_id]


async def ensure_reply_keyboard_visible(chat_id: int, force_refresh: bool = False):
    """
    Гарантирует, что нижняя клавиатура (VACANCY_REPLY_KEYBOARD) закреплена в чате.
    Сообщение-носитель НЕ удаляется таймером, чтобы клиент Telegram не скрывал меню.
    """
    if ACTIVE_REPLY_KB.get(chat_id) == "vacancy_min" and chat_id in REPLY_KB_ANCHOR_MSG and not force_refresh:
        return

    old_anchor_id = REPLY_KB_ANCHOR_MSG.pop(chat_id, None)
    try:
        sent_kb = await bot.send_message(
            chat_id=chat_id,
            text="🎛 <i>Панель управления вакансиями активна</i>",
            reply_markup=VACANCY_REPLY_KEYBOARD,
            parse_mode="HTML",
        )
        REPLY_KB_ANCHOR_MSG[chat_id] = sent_kb.message_id
        ACTIVE_REPLY_KB[chat_id] = "vacancy_min"
    except Exception:
        pass

    if old_anchor_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=old_anchor_id)
        except Exception:
            pass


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


# ==================== Унифицированная работа с БД ====================
def _db_execute(query: str, params: tuple = (), fetch: str = "none", dict_cursor: bool = False):
    row_f = dict_row if dict_cursor else None
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor(row_factory=row_f) as cur:
            cur.execute(query, params)
            if fetch == "one":
                res = cur.fetchone()
            elif fetch == "all":
                res = cur.fetchall()
            else:
                res = None
            conn.commit()
            return res


def clear_unviewed_vacancies_for_user(chat_id: int):
    _db_execute(
        "DELETE FROM user_vacancies WHERE user_id = %s AND is_viewed = FALSE AND is_favorite = FALSE",
        (chat_id,),
    )


def mark_vacancy_applied(user_id: int, vac_id: int):
    _db_execute(
        "UPDATE user_vacancies SET is_applied = TRUE WHERE user_id = %s AND vacancy_id = %s",
        (user_id, vac_id),
    )


def mark_vacancy_viewed(user_id: int, vac_id: int):
    _db_execute(
        "UPDATE user_vacancies SET is_viewed = TRUE WHERE user_id = %s AND vacancy_id = %s",
        (user_id, vac_id),
    )


def toggle_vacancy_favorite(user_id: int, vac_id: int) -> bool:
    res = _db_execute(
        "UPDATE user_vacancies SET is_favorite = NOT is_favorite WHERE user_id = %s AND vacancy_id = %s RETURNING is_favorite",
        (user_id, vac_id),
        fetch="one",
    )
    return res[0] if res else False


def get_user_profile(chat_id: int):
    return _db_execute("SELECT * FROM user_profiles WHERE chat_id = %s", (chat_id,), fetch="one", dict_cursor=True)


def get_single_user_vacancy(user_id: int, vac_id: int):
    return _db_execute(
        """
        SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
        FROM user_vacancies uv
        JOIN vacancies v ON v.id = uv.vacancy_id
        WHERE uv.user_id = %s AND uv.vacancy_id = %s
        """,
        (user_id, vac_id),
        fetch="one",
        dict_cursor=True,
    )


def extract_salary_numbers(salary_str: str) -> list[int]:
    if not salary_str or "не указана" in salary_str.lower():
        return []
    cleaned = re.sub(r"(\d)\s+(\d)", r"\1\2", salary_str.replace("\xa0", " "))
    return [int(n) for n in re.findall(r"\b\d{4,9}\b", cleaned)]


def matches_salary_filter(salary_str: str, min_salary: int) -> bool:
    if not min_salary or min_salary <= 0:
        return True
    nums = extract_salary_numbers(salary_str)
    return bool(nums and max(nums) >= min_salary)


def get_vacancies_by_tab(tab: str, chat_id: int, limit: int = 100):
    user = get_user_profile(chat_id)
    min_sal = user.get("min_salary", 0) if user else 0

    if tab == "new":
        query = """
            SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
            FROM user_vacancies uv JOIN vacancies v ON v.id = uv.vacancy_id
            WHERE uv.user_id = %s AND uv.match_percentage >= %s AND NOT uv.is_viewed
            ORDER BY uv.created_at DESC LIMIT %s
        """
        params = (chat_id, config.MATCH_THRESHOLD, limit)
    elif tab == "viewed":
        query = """
            SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
            FROM user_vacancies uv JOIN vacancies v ON v.id = uv.vacancy_id
            WHERE uv.user_id = %s AND uv.match_percentage >= %s AND uv.is_viewed
            ORDER BY uv.created_at DESC LIMIT %s
        """
        params = (chat_id, config.MATCH_THRESHOLD, limit)
    else:
        query = """
            SELECT v.*, uv.match_percentage, uv.missing_skills, uv.is_viewed, uv.is_favorite, uv.is_applied
            FROM user_vacancies uv JOIN vacancies v ON v.id = uv.vacancy_id
            WHERE uv.user_id = %s AND uv.is_favorite
            ORDER BY uv.created_at DESC LIMIT %s
        """
        params = (chat_id, limit)

    raw_vacancies = _db_execute(query, params, fetch="all", dict_cursor=True) or []
    if min_sal > 0 and tab != "favorites":
        return [v for v in raw_vacancies if matches_salary_filter(v.get("salary", ""), min_sal)]
    return raw_vacancies


def get_unviewed_count(chat_id: int) -> int:
    return len(get_vacancies_by_tab("new", chat_id, limit=200))


def pause_user_search(chat_id: int):
    PAUSED_USERS.add(chat_id)


def resume_user_search(chat_id: int):
    PAUSED_USERS.discard(chat_id)
    WAKEUP_EVENT.set()


async def delete_tracked_message(store: dict[int, int], chat_id: int):
    msg_id = store.pop(chat_id, None)
    if msg_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass


async def _delete_all_progress_messages_unlocked(chat_id: int):
    """Удаляет все зарегистрированные окна ожидания для пользователя (вызывается внутри Lock)."""
    msg_ids = PROGRESS_MESSAGES.pop(chat_id, [])
    for mid in msg_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass


async def cleanup_status_messages(chat_id: int):
    """Потокобезопасно удаляет все окна статуса поиска из чата."""
    async with _get_progress_lock(chat_id):
        await _delete_all_progress_messages_unlocked(chat_id)


async def _auto_delete_notice(chat_id: int, message_id: int, delay: float = 3.0):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


# ==================== Системное сообщение о процессе поиска и таймер ====================
def _build_progress_bar(current: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    ratio = min(1.0, max(0.0, current / total))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def _format_sources_breakdown(sources_dict: dict[str, int]) -> str:
    if not sources_dict:
        return "FARPOST: 0, HH: 0"
    return ", ".join(f"{src.upper()}: {cnt}" for src, cnt in sources_dict.items())


def _format_countdown(next_search_ts: float) -> str:
    if not next_search_ts or next_search_ts <= 0:
        return "скоро..."
    remaining = max(0, int(round(next_search_ts - time.time())))
    mins, secs = divmod(remaining, 60)
    return f"{mins:02d}:{secs:02d}"


def init_user_scan_stats(chat_id: int):
    SEARCH_PROGRESS[chat_id] = {
        "active": True,
        "frame": 0,
        "stage": "Подключение к hh.ru и farpost.ru...",
        "llm_sources_queued": {},
        "llm_sources_done": {},
        "matched": 0,
        "current": 0,
        "total": 0,
        "current_title": "",
        "last_edit": 0.0,
        "next_search_ts": 0.0,
    }


def build_progress_message_content(chat_id: int, unviewed_count: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    prog = SEARCH_PROGRESS.get(chat_id)
    is_active = bool(prog and prog.get("active"))

    if is_active:
        spinner = SPINNER_FRAMES[prog.get("frame", 0) % len(SPINNER_FRAMES)]
        stage = prog.get("stage", "Поиск и фильтрация вакансий...")
        current = prog.get("current", 0)
        total = prog.get("total", 0)
        vac_title = prog.get("current_title", "")
        llm_queued_dict = prog.get("llm_sources_queued", {})
        sources_str = _format_sources_breakdown(llm_queued_dict)

        if total > 0:
            pct = int(round((current / total) * 100))
            bar = _build_progress_bar(current, total)
        else:
            pct = 0
            bar = _build_progress_bar(0, 10)

        lines = [
            f"{spinner} <b>Ведётся поиск и анализ вакансий...</b>",
            f"📊 <b>Рассмотрение новых вакансий завершено на: {pct}%</b>",
            f"<code>[{bar}] {pct}%</code>",
            f"📡 <b>Этап:</b> {html.escape(stage)}",
            f"🧠 <b>Обработано языковой моделью:</b> <b>{current} из {total}</b> вак. ({html.escape(sources_str)})",
        ]

        if vac_title:
            short_title = vac_title[:55] + ("..." if len(vac_title) > 55 else "")
            lines.append(f"🔎 <b>Проверяется:</b> <i>{html.escape(short_title)}</i>")

        if unviewed_count > 0:
            lines.append(f"\n🔔 <b>Найдено новых подходящих вакансий: {unviewed_count}!</b>")
            lines.append("<i>Нажмите кнопку ниже, чтобы ознакомиться с ними:</i>")
        else:
            lines.append("\n<i>Как только появится подходящая вакансия, здесь появится кнопка перехода.</i>")
    else:
        stats = LAST_SCAN_STATS.get(chat_id, {})
        llm_processed = stats.get("llm_processed", 0)
        sources_str = _format_sources_breakdown(stats.get("llm_sources_breakdown", {}))
        next_ts = stats.get("next_search_ts", 0.0)
        countdown_str = _format_countdown(next_ts)
        bar = _build_progress_bar(10, 10)

        lines = [
            "🎉 <b>Вы просмотрели все вакансии, которые были найдены на данный момент!</b>\n"
            if unviewed_count == 0
            else "",
            "✅ <b>Процесс рассмотрения найденных вакансий завершён на 100%!</b>",
            f"<code>[{bar}] 100%</code>",
            f"🧠 <b>Обработано языковой моделью за обращение:</b> <b>{llm_processed}</b> вак. ({html.escape(sources_str)})",
            f"⏳ <b>До следующего поиска осталось:</b> <code>{countdown_str}</code>",
        ]
        lines = [line for line in lines if line]

        if unviewed_count > 0:
            lines.append(f"\n🔔 <b>Доступно новых вакансий для рассмотрения: {unviewed_count}</b>")
            lines.append("<i>Нажмите кнопку ниже, чтобы ознакомиться с новыми вакансиями:</i>")
        else:
            lines.append("\n<i>Новых подходящих вакансий пока нет. Ожидаю следующего цикла мониторинга...</i>")

    kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text=f"📥 К новым вакансиям ({unviewed_count})", callback_data="go_to_new_vacancies")
            ]]
        )
        if unviewed_count > 0
        else None
    )
    return "\n".join(lines), kb


async def _render_or_send_progress(chat_id: int, force_send: bool = False, immediate: bool = False):
    """
    Потокобезопасно отрисовывает или редактирует строго ОДНО окно статуса поиска.
    Защищено asyncio.Lock от дублирования при одновременных событиях.
    """
    async with _get_progress_lock(chat_id):
        user_mode = USER_STATE.get(chat_id, {}).get("tab")
        if user_mode in ("settings", "viewed", "favorites", "reading_new") and not force_send:
            return

        now = time.time()
        prog = SEARCH_PROGRESS.setdefault(chat_id, {"active": False, "last_edit": 0.0})
        msg_list = PROGRESS_MESSAGES.get(chat_id, [])

        # Если по какой-то причине в списке больше 1 сообщения — удаляем лишние сразу
        if len(msg_list) > 1:
            for extra_id in msg_list[:-1]:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=extra_id)
                except Exception:
                    pass
            msg_list = [msg_list[-1]]
            PROGRESS_MESSAGES[chat_id] = msg_list

        msg_id = msg_list[0] if msg_list else None

        # Если сообщение уже есть, соблюдаем интервал редактирования 2.5 сек (кроме принудительных событий)
        if msg_id and not (immediate or force_send or (now - prog.get("last_edit", 0.0) >= 2.5)):
            return

        unviewed_count = await asyncio.to_thread(get_unviewed_count, chat_id)
        text, kb = build_progress_message_content(chat_id, unviewed_count=unviewed_count)

        if msg_id:
            prog["last_edit"] = now
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return
            except TelegramBadRequest as e:
                if "message is not modified" in str(e):
                    return
                # Если сообщение устарело или удалено пользователем — принудительно чистим его в Telegram
                await _delete_all_progress_messages_unlocked(chat_id)
            except Exception:
                # При сетевом таймауте НЕ сбрасываем msg_id, чтобы не плодить второе окно!
                return

        # Если окна ещё нет — создаём единственное окно
        if force_send or (user_mode not in ("reading_new", "settings", "viewed", "favorites") and (unviewed_count == 0 or immediate)):
            try:
                sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")
                PROGRESS_MESSAGES[chat_id] = [sent.message_id]
                prog["last_edit"] = now
            except Exception:
                pass


async def update_search_progress(
    chat_id: int,
    stage: str,
    current: int | None = None,
    total: int | None = None,
    current_title: str | None = None,
    matched_delta: int = 0,
    rejected_delta: int = 0,
    source_llm_queued: tuple[str, int] | None = None,
    force_send: bool = False,
    **kwargs,
):
    if chat_id in PAUSED_USERS:
        return
    if chat_id not in SEARCH_PROGRESS:
        init_user_scan_stats(chat_id)

    prog = SEARCH_PROGRESS[chat_id]
    prog["active"] = True
    prog["stage"] = stage
    prog["frame"] = prog.get("frame", 0) + 1

    # Поддержка как нового параметра source_llm_queued, так и старого source_fetched
    src_info = source_llm_queued or kwargs.get("source_fetched")
    if src_info is not None:
        src_name, llm_cnt = src_info
        prog["llm_sources_queued"][src_name] = llm_cnt
        prog["total"] = sum(prog["llm_sources_queued"].values())

    if current is not None:
        prog["current"] = current
    if total is not None:
        prog["total"] = total
    if current_title is not None:
        prog["current_title"] = current_title
    if matched_delta > 0:
        prog["matched"] = prog.get("matched", 0) + matched_delta

    await _render_or_send_progress(chat_id, force_send=force_send, immediate=(matched_delta > 0))


async def finish_search_progress(chat_id: int, next_search_ts: float = 0.0):
    prog = SEARCH_PROGRESS.get(chat_id)
    if prog:
        prog["active"] = False
        prog["next_search_ts"] = next_search_ts
        LAST_SCAN_STATS[chat_id] = {
            "llm_processed": prog.get("current", 0),
            "llm_sources_breakdown": dict(prog.get("llm_sources_queued", {})),
            "matched": prog.get("matched", 0),
            "next_search_ts": next_search_ts,
            "finished_at": time.strftime("%H:%M:%S"),
        }
    if PROGRESS_MESSAGES.get(chat_id):
        await _render_or_send_progress(chat_id, immediate=True)


async def refresh_waiting_timer(chat_id: int, next_search_ts: float):
    """Плавно обновляет таймер обратного отсчёта в существующем окне ожидания."""
    if chat_id in PAUSED_USERS or not PROGRESS_MESSAGES.get(chat_id):
        return
    user_mode = USER_STATE.get(chat_id, {}).get("tab")
    if user_mode in ("settings", "viewed", "favorites", "reading_new"):
        return

    if chat_id in LAST_SCAN_STATS:
        LAST_SCAN_STATS[chat_id]["next_search_ts"] = next_search_ts
    await _render_or_send_progress(chat_id, immediate=True)


async def notify_new_vacancy(chat_id: int):
    if not chat_id or chat_id in PAUSED_USERS:
        return
    fsm_ctx = dp.fsm.get_context(bot=bot, chat_id=chat_id, user_id=chat_id)
    if await fsm_ctx.get_state() is not None:
        return
    await _render_or_send_progress(chat_id, immediate=True)


async def auto_update_current_screen(chat_id: int, force_if_empty: bool = False):
    return


# ==================== Форматирование анализа навыков в 2 графы ====================
def format_skills_analysis(raw_skills: str, score: int = 0) -> str:
    """
    Форматирует раздел «Анализ навыков» в 2 отдельные читаемые графы:
    1) Недостающие навыки
    2) Учтённые навыки
    Поддерживает как новые записи, так и старые записи из кэша БД.
    """
    cleaned = (raw_skills or "").strip()
    if not cleaned or cleaned.lower() in ("полное соответствие стека", "нет", "none", "полное соответствие требованиям и компетенциям"):
        missing_val = "критических пробелов не выявлено" if score >= 80 else "разница в требуемом опыте/грейде"
        matched_val = "полное соответствие профилю и ключевым требованиям"
        return (
            f"\n   1) <b>Недостающие навыки:</b> {missing_val}"
            f"\n   2) <b>Учтённые навыки:</b> {matched_val}"
        )

    # Если строка уже содержит нумерацию 1) и 2)
    if "1)" in cleaned and "2)" in cleaned:
        lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
        out = []
        for line in lines:
            safe = html.escape(line)
            safe = re.sub(
                r"^1\)\s*(?:Недостающие навыки|Не хватает)\s*:\s*",
                "   1) <b>Недостающие навыки:</b> ",
                safe,
                flags=re.IGNORECASE,
            )
            safe = re.sub(
                r"^2\)\s*(?:Учтённые навыки|Учтенные навыки|Учтено)\s*:\s*",
                "   2) <b>Учтённые навыки:</b> ",
                safe,
                flags=re.IGNORECASE,
            )
            out.append(safe)
        return "\n" + "\n".join(out)

    missing_val = "не выявлено"
    matched_val = "базовое соответствие профилю"

    if "|" in cleaned:
        parts = [p.strip() for p in cleaned.split("|", 1)]
        for p in parts:
            p_low = p.lower()
            if p_low.startswith("не хватает:"):
                missing_val = p[len("не хватает:"):].strip() or "не выявлено"
            elif p_low.startswith("недостающие навыки:"):
                missing_val = p[len("недостающие навыки:"):].strip() or "не выявлено"
            elif p_low.startswith("учтено:"):
                matched_val = p[len("учтено:"):].strip() or "не указаны"
            elif p_low.startswith("учтённые навыки:") or p_low.startswith("учтенные навыки:"):
                matched_val = p.split(":", 1)[1].strip() or "не указаны"
    elif cleaned.lower().startswith("не хватает:"):
        missing_val = cleaned[len("не хватает:"):].strip() or "не выявлено"
    elif cleaned.lower().startswith("учтено:"):
        matched_val = cleaned[len("учтено:"):].strip() or "не указаны"
    else:
        missing_val = cleaned

    return (
        f"\n   1) <b>Недостающие навыки:</b> {html.escape(missing_val)}"
        f"\n   2) <b>Учтённые навыки:</b> {html.escape(matched_val)}"
    )


# ==================== Карточки новых вакансий и единые обработчики кнопок ====================
def build_new_vacancy_message(v: dict, chat_id: int, show_next_button: bool = True) -> tuple[str, InlineKeyboardMarkup]:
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
    skills_block = format_skills_analysis(raw_skills, score)

    source_raw = (v.get("source") or "").lower()
    source_title = "HeadHunter (hh.ru)" if "hh" in source_raw else ("Farpost (farpost.ru)" if "farpost" in source_raw else v.get("source", ""))
    title_line = f"<a href='{html.escape(url)}'>{title}</a>" if url else title

    text = (
        f"📌 <b>Должность:</b> {title_line}\n"
        f"🏢 <b>Компания:</b> {company}\n"
        f"📍 <b>Город объявления:</b> {city}\n"
        f"🌐 <b>Источник:</b> {source_title}\n"
        f"💰 <b>Зарплата:</b> {salary}\n"
        f"📊 <b>Соответствие резюме:</b> {score}%\n"
        f"⚠️ <b>Анализ навыков:</b>{skills_block}"
    )
    if url:
        text += f"\n🔗 <a href='{html.escape(url)}'>Открыть вакансию на сайте</a>"

    rows = []
    if show_next_button:
        rows.append([InlineKeyboardButton(text="➡️ Следующая вакансия", callback_data=f"next_vac:{vac_id}")])

    fav_text = "💔 В избранном (убрать)" if is_fav else "⭐ Добавить в избранное"
    rows.append([InlineKeyboardButton(text=fav_text, callback_data=f"fav_vac:{vac_id}")])

    if is_applied or q_status == "success":
        apply_text, apply_cb = "✅ Отклик отправлен", "noop"
    elif in_queue and q_status in ("pending", "processing"):
        apply_text, apply_cb = "⏳ Отклик отправляется...", "noop"
    else:
        apply_text, apply_cb = "🚀 Отправить отклик", f"apply_vac:{vac_id}"

    rows.append([InlineKeyboardButton(text=apply_text, callback_data=apply_cb)])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _message_has_next_button(message: types.Message) -> bool:
    if not message or not message.reply_markup:
        return False
    return any(
        btn.callback_data and btn.callback_data.startswith("next_vac:")
        for row in message.reply_markup.inline_keyboard
        for btn in row
    )


async def send_next_new_vacancy(chat_id: int, force_kb_refresh: bool = False):
    if chat_id in PAUSED_USERS:
        resume_user_search(chat_id)

    # Сразу блокируем создание фоновых окон прогресса на время показа карточки
    USER_STATE[chat_id] = {"tab": "reading_new"}

    await delete_tracked_message(ARCHIVE_SCREENS, chat_id)
    await delete_tracked_message(SETTINGS_MESSAGES, chat_id)
    await cleanup_status_messages(chat_id)

    # Гарантируем, что нижняя клавиатура видна и не удаляется таймером
    await ensure_reply_keyboard_visible(chat_id, force_refresh=force_kb_refresh)

    prev_vac_id = CURRENT_VACANCY_ID.get(chat_id)
    if prev_vac_id:
        prev_msg_id = VACANCY_CHAT_MESSAGES.get((chat_id, prev_vac_id))
        if prev_msg_id:
            prev_v = await asyncio.to_thread(get_single_user_vacancy, chat_id, prev_vac_id)
            if prev_v:
                _, prev_kb = await asyncio.to_thread(build_new_vacancy_message, prev_v, chat_id, False)
                try:
                    await bot.edit_message_reply_markup(chat_id=chat_id, message_id=prev_msg_id, reply_markup=prev_kb)
                except Exception:
                    pass

    vacancies = await asyncio.to_thread(get_vacancies_by_tab, "new", chat_id, 1)

    if not vacancies:
        USER_STATE[chat_id] = {"tab": "waiting_new"}
        await _render_or_send_progress(chat_id, force_send=True)
        return

    v = vacancies[0]
    vac_id = v["id"]
    CURRENT_VACANCY_ID[chat_id] = vac_id
    await asyncio.to_thread(mark_vacancy_viewed, chat_id, vac_id)

    text, kb = await asyncio.to_thread(build_new_vacancy_message, v, chat_id, True)
    sent = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=kb,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    VACANCY_CHAT_MESSAGES[(chat_id, vac_id)] = sent.message_id


async def _refresh_card_markup(chat_id: int, vac_id: int, fallback_msg: types.Message | None = None):
    v = await asyncio.to_thread(get_single_user_vacancy, chat_id, vac_id)
    if not v:
        return
    if fallback_msg:
        keep_next = _message_has_next_button(fallback_msg)
        _, kb = await asyncio.to_thread(build_new_vacancy_message, v, chat_id, keep_next)
        try:
            await fallback_msg.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
    else:
        msg_id = VACANCY_CHAT_MESSAGES.get((chat_id, vac_id))
        if msg_id:
            is_curr = CURRENT_VACANCY_ID.get(chat_id) == vac_id
            _, kb = await asyncio.to_thread(build_new_vacancy_message, v, chat_id, is_curr)
            try:
                await bot.edit_message_reply_markup(chat_id=chat_id, message_id=msg_id, reply_markup=kb)
            except Exception:
                pass


async def _enqueue_application(chat_id: int, vac_id: int) -> tuple[bool, str]:
    v = await asyncio.to_thread(get_single_user_vacancy, chat_id, vac_id)
    if not v:
        return False, "Вакансия не найдена."

    source = (v.get("source") or "hh").lower()
    if "farpost" in source:
        has_sess = bool(await asyncio.to_thread(repo.get_farpost_session, chat_id))
        if not has_sess:
            return False, "⚠️ Сначала привяжите аккаунт Farpost в меню /settings!"
    else:
        has_sess = bool(await asyncio.to_thread(repo.get_hh_session, chat_id))
        if not has_sess:
            return False, "⚠️ Сначала привяжите аккаунт HeadHunter в меню /settings!"

    await asyncio.to_thread(repo.push_to_apply_queue, chat_id, vac_id)
    return True, f"🚀 Отклик на вакансию «{v.get('title', '')}» поставлен в очередь!"


@dp.callback_query(F.data == "noop")
async def on_noop(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass


@dp.callback_query(F.data.startswith("next_vac:"))
async def on_next_vacancy_button(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass
    await send_next_new_vacancy(callback.from_user.id)


@dp.message(F.text == "➡️ Следующая вакансия")
async def on_reply_next_vacancy(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    await send_next_new_vacancy(message.chat.id)


@dp.callback_query(F.data.startswith("fav_vac:"))
async def on_fav_vacancy_button(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    vac_id = int(callback.data.split(":")[1])
    new_state = await asyncio.to_thread(toggle_vacancy_favorite, user_id, vac_id)
    try:
        await callback.answer("⭐ Добавлено в избранное!" if new_state else "💔 Удалено из избранного")
    except Exception:
        pass
    await _refresh_card_markup(user_id, vac_id, fallback_msg=callback.message)


@dp.message(F.text == "⭐ Добавить в избранное")
async def on_reply_fav_vacancy(message: types.Message):
    chat_id = message.chat.id
    try:
        await message.delete()
    except Exception:
        pass

    vac_id = CURRENT_VACANCY_ID.get(chat_id)
    if not vac_id:
        note = await bot.send_message(chat_id=chat_id, text="⚠️ Сначала откройте вакансию кнопкой «➡️ Следующая вакансия».")
        asyncio.create_task(_auto_delete_notice(chat_id, note.message_id))
        return

    new_state = await asyncio.to_thread(toggle_vacancy_favorite, chat_id, vac_id)
    await _refresh_card_markup(chat_id, vac_id)
    status_str = "⭐ Добавлено в избранное" if new_state else "💔 Убрано из избранного"
    note = await bot.send_message(chat_id=chat_id, text=f"<b>{status_str}</b>", parse_mode="HTML")
    asyncio.create_task(_auto_delete_notice(chat_id, note.message_id, delay=2.5))


@dp.callback_query(F.data.startswith("apply_vac:"))
async def on_apply_vacancy_button(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    vac_id = int(callback.data.split(":")[1])
    ok, msg = await _enqueue_application(user_id, vac_id)
    try:
        await callback.answer(msg, show_alert=not ok)
    except Exception:
        pass
    if ok and callback.message:
        VACANCY_CHAT_MESSAGES[(user_id, vac_id)] = callback.message.message_id
        await _refresh_card_markup(user_id, vac_id, fallback_msg=callback.message)


@dp.message(F.text == "🚀 Отправить отклик")
async def on_reply_apply_vacancy(message: types.Message):
    chat_id = message.chat.id
    try:
        await message.delete()
    except Exception:
        pass

    vac_id = CURRENT_VACANCY_ID.get(chat_id)
    if not vac_id:
        note = await bot.send_message(chat_id=chat_id, text="⚠️ Сначала откройте вакансию кнопкой «➡️ Следующая вакансия».")
        asyncio.create_task(_auto_delete_notice(chat_id, note.message_id))
        return

    ok, msg = await _enqueue_application(chat_id, vac_id)
    if ok:
        await _refresh_card_markup(chat_id, vac_id)
    note = await bot.send_message(chat_id=chat_id, text=f"<b>{html.escape(msg)}</b>", parse_mode="HTML")
    asyncio.create_task(_auto_delete_notice(chat_id, note.message_id, delay=3.5))


@dp.callback_query(F.data == "go_to_new_vacancies")
async def on_go_to_new_vacancies(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass

    chat_id = callback.from_user.id
    await state.clear()
    if chat_id in PAUSED_USERS:
        resume_user_search(chat_id)

    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            pass

    SETTINGS_MESSAGES.pop(chat_id, None)
    await cleanup_status_messages(chat_id)
    await delete_tracked_message(ARCHIVE_SCREENS, chat_id)
    await send_next_new_vacancy(chat_id, force_kb_refresh=True)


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
                await _refresh_card_markup(user_id, vac_id)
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


# ==================== Разделы "Просмотренные" и "Избранное" ====================
TAB_NAMES = {"viewed": "👁 Просмотренные", "favorites": "⭐ Избранное"}


def render_archive_card(vacancies: list, index: int, tab: str, min_sal: int = 0, chat_id: int = 0) -> tuple[str, InlineKeyboardMarkup]:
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
    skills_block = format_skills_analysis(raw_skills, score)

    source_raw = (v.get("source") or "").lower()
    source_title = "HeadHunter (hh.ru)" if "hh" in source_raw else ("Farpost (farpost.ru)" if "farpost" in source_raw else v.get("source", ""))
    filter_info = f" | Фильтр: от {min_sal:,} ₽".replace(",", " ") if min_sal > 0 else ""

    text = (
        f"<b>{TAB_NAMES.get(tab, 'Вакансии')} [{index + 1}/{total}]{filter_info}</b>\n\n"
        f"📌 <b>Должность:</b> {title}\n"
        f"🏢 <b>Компания:</b> {company}\n"
        f"📍 <b>Город объявления:</b> {city}\n"
        f"🌐 <b>Источник:</b> {source_title}\n"
        f"💰 <b>Зарплата:</b> {salary}\n"
        f"📊 <b>Соответствие резюме:</b> {score}%\n"
        f"⚠️ <b>Анализ навыков:</b>{skills_block}\n"
    )

    nav_row = []
    if index > 0:
        nav_row.append(InlineKeyboardButton(text="⬅ Назад", callback_data=f"nav:{tab}:{index - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"• {index + 1}/{total} •", callback_data="noop"))
    if index < total - 1:
        nav_row.append(InlineKeyboardButton(text="Вперёд ➡", callback_data=f"nav:{tab}:{index + 1}"))

    if is_applied or q_status == "success":
        apply_btn_text, apply_cb_data = "✅ Вы откликнулись", "noop"
    elif in_queue and q_status in ("pending", "processing"):
        apply_btn_text, apply_cb_data = "⏳ Отклик отправляется...", "noop"
    else:
        apply_btn_text, apply_cb_data = "🚀 Отправить отклик", f"apply:{tab}:{vac_id}:{index}"

    fav_icon = "💔 В избранном (убрать)" if is_fav else "⭐ Добавить в избранное"

    buttons = [
        nav_row,
        [
            InlineKeyboardButton(text=apply_btn_text, callback_data=apply_cb_data),
            InlineKeyboardButton(text=fav_icon, callback_data=f"fav:{tab}:{vac_id}:{index}"),
        ],
        [
            InlineKeyboardButton(text="⚡ Сопроводительное", callback_data=f"cover:{vac_id}"),
            InlineKeyboardButton(text="🔗 Ссылка на вакансию", url=url),
        ],
        [InlineKeyboardButton(text="📥 К новым вакансиям", callback_data="go_to_new_vacancies")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def show_archive_tab(chat_id: int, tab: str, index: int = 0, is_edit: bool = False, callback: types.CallbackQuery = None):
    if chat_id in PAUSED_USERS:
        resume_user_search(chat_id)

    USER_STATE[chat_id] = {"tab": tab, "index": index}
    await delete_tracked_message(SETTINGS_MESSAGES, chat_id)
    await cleanup_status_messages(chat_id)

    user = await asyncio.to_thread(get_user_profile, chat_id)
    min_sal = user.get("min_salary", 0) if user else 0
    vacancies = await asyncio.to_thread(get_vacancies_by_tab, tab, chat_id)

    if not vacancies:
        text = f"Пока нет вакансий в разделе <b>{TAB_NAMES.get(tab, 'раздел')}</b>."
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📥 К новым вакансиям", callback_data="go_to_new_vacancies")]])
    else:
        safe_index = max(0, min(index, len(vacancies) - 1))
        CURRENT_VACANCY_ID[chat_id] = vacancies[safe_index]["id"]
        text, keyboard = await asyncio.to_thread(render_archive_card, vacancies, safe_index, tab, min_sal, chat_id)

    if is_edit and callback and callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return
        except Exception:
            pass

    await delete_tracked_message(ARCHIVE_SCREENS, chat_id)
    sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard, parse_mode="HTML")
    ARCHIVE_SCREENS[chat_id] = sent.message_id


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
    fp_session = repo.get_farpost_session(chat_id)

    text = (
        "⚙️ <b>Панель управления поиском</b>\n\n"
        f"👤 <b>Ваш Telegram ID:</b> <code>{chat_id}</code>\n"
        f"📍 <b>Город поиска:</b> {city}\n"
        f"💼 <b>Профессия:</b> {prof}\n"
        f"🔍 <b>Смежные направления:</b> {queries}\n"
        f"💰 <b>Фильтр зарплаты:</b> {sal_str}\n"
        f"📄 <b>Резюме:</b> {resume_status}\n\n"
        f"🔐 <b>Автоотклик HH.ru:</b> {'✅ Подключен' if hh_session else '❌ Не привязан'}\n"
        f"🔐 <b>Автоотклик Farpost:</b> {'✅ Подключен' if fp_session else '❌ Не привязан'}\n\n"
        "<i>Нажмите кнопку ниже для изменения параметров. При переходе «К новым вакансиям» это сообщение настроек автоматически удалится:</i>"
    )

    hh_btn = InlineKeyboardButton(text="🚪 Отвязать HH", callback_data="logout_hh") if hh_session else InlineKeyboardButton(text="🔑 Войти в HH (токен)", callback_data="auth:hh")
    fp_btn = InlineKeyboardButton(text="🚪 Отвязать Farpost", callback_data="logout_farpost") if fp_session else InlineKeyboardButton(text="🔑 Войти в Farpost (куки)", callback_data="auth:farpost")

    kb = [
        [InlineKeyboardButton(text="📍 Город", callback_data="set:city"), InlineKeyboardButton(text="💼 Профессия", callback_data="set:prof")],
        [InlineKeyboardButton(text="💰 Зарплата", callback_data="set:salary"), InlineKeyboardButton(text="📄 Загрузить резюме", callback_data="set:resume")],
    ]
    if resume_len > 0:
        kb.append([InlineKeyboardButton(text="👁 Посмотреть резюме", callback_data="view:resume")])
    kb.append([hh_btn, fp_btn])
    kb.append([InlineKeyboardButton(text="📥 К новым вакансиям", callback_data="go_to_new_vacancies")])

    return text, InlineKeyboardMarkup(inline_keyboard=kb)


async def show_or_update_settings_message(chat_id: int, text: str, kb: InlineKeyboardMarkup):
    USER_STATE[chat_id] = {"tab": "settings", "index": 0}
    await delete_tracked_message(ARCHIVE_SCREENS, chat_id)
    await cleanup_status_messages(chat_id)

    msg_id = SETTINGS_MESSAGES.get(chat_id)
    if msg_id:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, reply_markup=kb, parse_mode="HTML")
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return
        except Exception:
            pass
        await delete_tracked_message(SETTINGS_MESSAGES, chat_id)

    sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")
    SETTINGS_MESSAGES[chat_id] = sent.message_id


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

    display_text = resume_text[:3500] + ("\n\n<i>... [Текст обрезан]</i>" if len(resume_text) > 3500 else "")
    text = f"📄 <b>Ваше текущее резюме:</b>\n\n{html.escape(display_text)}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data="back_to_settings")],
            [InlineKeyboardButton(text="📥 К новым вакансиям", callback_data="go_to_new_vacancies")],
        ]
    )
    if callback.message:
        SETTINGS_MESSAGES[callback.from_user.id] = callback.message.message_id
    await show_or_update_settings_message(callback.from_user.id, text, kb)


@dp.callback_query(F.data == "back_to_settings")
async def on_back_to_settings(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass
    await state.clear()
    if callback.message:
        SETTINGS_MESSAGES[callback.from_user.id] = callback.message.message_id
    text, kb = await asyncio.to_thread(render_settings_screen, callback.from_user.id)
    await show_or_update_settings_message(callback.from_user.id, text, kb)


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    resume_user_search(message.chat.id)
    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, "Действие отменено.\n\n" + text, kb)


@dp.message(F.text == "⚙️ Настройки")
@dp.message(Command("settings"))
async def open_settings(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, text, kb)


async def _start_setting_prompt(callback: types.CallbackQuery, state: FSMContext, target_state: State, prompt_html: str):
    try:
        await callback.answer()
    except Exception:
        pass
    chat_id = callback.message.chat.id
    SETTINGS_MESSAGES[chat_id] = callback.message.message_id
    pause_user_search(chat_id)
    await state.set_state(target_state)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data="back_to_settings")]])
    try:
        await callback.message.edit_text(prompt_html, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data == "set:city")
async def on_set_city(callback: types.CallbackQuery, state: FSMContext):
    await _start_setting_prompt(
        callback, state, ChangeCityFSM.city,
        "📍 <b>Укажите город</b>\n\nНапишите название города (например: <code>Владивосток</code>, <code>Москва</code>):",
    )


@dp.message(ChangeCityFSM.city)
async def process_city_input(message: types.Message, state: FSMContext):
    city = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass

    await asyncio.to_thread(
        _db_execute,
        "INSERT INTO user_profiles (chat_id, city, updated_at) VALUES (%s, %s, NOW()) ON CONFLICT (chat_id) DO UPDATE SET city = EXCLUDED.city, updated_at = NOW()",
        (message.chat.id, city),
    )
    await state.clear()
    await asyncio.to_thread(clear_unviewed_vacancies_for_user, message.chat.id)
    init_user_scan_stats(message.chat.id)
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, f"✅ Город изменён на <b>{html.escape(city)}</b>!\n\n" + text, kb)


@dp.callback_query(F.data == "set:prof")
async def on_set_prof(callback: types.CallbackQuery, state: FSMContext):
    await _start_setting_prompt(
        callback, state, ChangeProfFSM.profession,
        "💼 <b>Укажите профессию</b>\n\nНапишите специальность (например: <code>Инженер</code>, <code>Руководитель отдела</code>, <code>Python разработчик</code>):",
    )


@dp.message(ChangeProfFSM.profession)
async def process_prof_input(message: types.Message, state: FSMContext):
    prof = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass

    await show_or_update_settings_message(
        message.chat.id,
        f"🧠 <i>Подбираю смежные направления для «{html.escape(prof)}»...</i>",
        InlineKeyboardMarkup(inline_keyboard=[]),
    )
    expanded = await asyncio.to_thread(expand_profession_keywords, prof)

    await asyncio.to_thread(
        _db_execute,
        """
        INSERT INTO user_profiles (chat_id, profession, search_queries, updated_at)
        VALUES (%s, %s, %s, NOW())
        ON CONFLICT (chat_id) DO UPDATE SET profession = EXCLUDED.profession, search_queries = EXCLUDED.search_queries, updated_at = NOW()
        """,
        (message.chat.id, prof, expanded),
    )
    await state.clear()
    await asyncio.to_thread(clear_unviewed_vacancies_for_user, message.chat.id)
    init_user_scan_stats(message.chat.id)
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, f"✅ Профессия изменена на <b>{html.escape(prof)}</b>!\n\n" + text, kb)


@dp.callback_query(F.data == "set:salary")
async def on_set_salary(callback: types.CallbackQuery, state: FSMContext):
    await _start_setting_prompt(
        callback, state, ChangeSalaryFSM.salary,
        "💰 <b>Фильтр по зарплате</b>\n\nВведите минимальную сумму (например: <code>80000</code>). Для сброса введите <code>0</code>:",
    )


@dp.message(ChangeSalaryFSM.salary)
async def process_salary_input(message: types.Message, state: FSMContext):
    text_val = message.text.strip().replace(" ", "").replace("₽", "")
    try:
        await message.delete()
    except Exception:
        pass

    salary_val = int(text_val) if text_val.isdigit() else 0
    await asyncio.to_thread(
        _db_execute,
        "INSERT INTO user_profiles (chat_id, min_salary, updated_at) VALUES (%s, %s, NOW()) ON CONFLICT (chat_id) DO UPDATE SET min_salary = EXCLUDED.min_salary, updated_at = NOW()",
        (message.chat.id, salary_val),
    )
    await state.clear()
    resume_user_search(message.chat.id)

    sal_msg = f"от {salary_val:,} ₽".replace(",", " ") if salary_val > 0 else "фильтр выключен"
    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, f"✅ Зарплатный порог: <b>{sal_msg}</b>!\n\n" + text, kb)


@dp.callback_query(F.data == "set:resume")
async def on_set_resume(callback: types.CallbackQuery, state: FSMContext):
    await _start_setting_prompt(
        callback, state, UploadResumeFSM.resume,
        "📄 <b>Загрузка резюме</b>\n\nОтправьте файл резюме (<b>.pdf</b> или <b>.docx</b>) или текст сообщением:",
    )


@dp.message(UploadResumeFSM.resume)
async def process_resume_upload(message: types.Message, state: FSMContext):
    resume_text = ""
    if message.document:
        doc = message.document
        mime = doc.mime_type or ""
        fname = (doc.file_name or "").lower()
        file = await bot.get_file(doc.file_id)
        file_bytes = await bot.download_file(file.file_path)
        raw_bytes = io.BytesIO(file_bytes.read())
        try:
            if "pdf" in mime or fname.endswith(".pdf"):
                reader = PdfReader(raw_bytes)
                resume_text = "\n".join(p.extract_text() or "" for p in reader.pages)
            elif "word" in mime or fname.endswith(".docx"):
                docx_file = docx.Document(raw_bytes)
                parts = [p.text.strip() for p in docx_file.paragraphs if p.text and p.text.strip()]
                seen_cells = set()
                for table in docx_file.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            if id(cell._tc) in seen_cells:
                                continue
                            seen_cells.add(id(cell._tc))
                            cell_text = "\n".join(
                                p.text.strip() for p in cell.paragraphs if p.text and p.text.strip()
                            )
                            if cell_text:
                                parts.append(cell_text)
                resume_text = "\n".join(parts)
        except Exception as e:
            await message.answer(f"Не удалось прочитать файл: {e}")
            return
    else:
        resume_text = message.text or ""

    try:
        await message.delete()
    except Exception:
        pass

    await asyncio.to_thread(
        _db_execute,
        "INSERT INTO user_profiles (chat_id, resume_text, updated_at) VALUES (%s, %s, NOW()) ON CONFLICT (chat_id) DO UPDATE SET resume_text = EXCLUDED.resume_text, updated_at = NOW()",
        (message.chat.id, resume_text.strip()),
    )
    await state.clear()
    await asyncio.to_thread(clear_unviewed_vacancies_for_user, message.chat.id)
    init_user_scan_stats(message.chat.id)
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, "✅ Резюме успешно сохранено!\n\n" + text, kb)


@dp.callback_query(F.data == "auth:hh")
async def on_auth_hh_start(callback: types.CallbackQuery, state: FSMContext):
    await _start_setting_prompt(
        callback, state, HHTokenFSM.waiting_for_token,
        "🔐 <b>Авторизация в HeadHunter</b>\n\nСкопируйте значение <code>hhtoken</code> из Cookies на сайте hh.ru через F12 и отправьте ответным сообщением:",
    )


@dp.message(HHTokenFSM.waiting_for_token)
async def process_hh_token(message: types.Message, state: FSMContext):
    raw_token = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass

    await show_or_update_settings_message(message.chat.id, "⏳ <i>Проверяю сессию на HeadHunter...</i>", InlineKeyboardMarkup(inline_keyboard=[]))
    cookies = HeadHunterCookieAuthService.extract_cookies(raw_token)
    is_valid, err_msg, user_info = await HeadHunterCookieAuthService.validate_session(cookies)

    if not is_valid:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data="back_to_settings")]])
        await show_or_update_settings_message(message.chat.id, f"❌ <b>Ошибка валидации HH:</b> {html.escape(err_msg)}", kb)
        return

    user_name = (user_info or {}).get("name", "Соискатель")
    await asyncio.to_thread(repo.save_hh_session, message.chat.id, cookies, user_name)
    await state.clear()
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, f"🎉 <b>Авторизация HH сохранена ({html.escape(user_name)})!</b>\n\n" + text, kb)


@dp.callback_query(F.data == "logout_hh")
async def on_logout_hh(callback: types.CallbackQuery):
    await asyncio.to_thread(repo.delete_hh_session, callback.from_user.id)
    try:
        await callback.answer("Сессия HH удалена")
    except Exception:
        pass
    text, kb = await asyncio.to_thread(render_settings_screen, callback.from_user.id)
    await show_or_update_settings_message(callback.from_user.id, "🚪 Вы вышли из аккаунта HeadHunter.\n\n" + text, kb)


@dp.callback_query(F.data == "auth:farpost")
async def on_auth_farpost_start(callback: types.CallbackQuery, state: FSMContext):
    await _start_setting_prompt(
        callback, state, FarpostTokenFSM.waiting_for_token,
        "🔐 <b>Авторизация в Farpost (farpost.ru)</b>\n\n"
        "1. Откройте <a href='https://farpost.ru'>farpost.ru</a> под своим аккаунтом.\n"
        "2. Нажмите <b>F12</b> ➔ <b>Network</b> ➔ обновите страницу (F5).\n"
        "3. Скопируйте строку заголовка <code>Cookie: ...</code> из первого запроса и отправьте сюда:",
    )


@dp.message(FarpostTokenFSM.waiting_for_token)
async def process_farpost_token(message: types.Message, state: FSMContext):
    raw_text = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass

    await show_or_update_settings_message(message.chat.id, "⏳ <i>Проверяю сессию на Farpost...</i>", InlineKeyboardMarkup(inline_keyboard=[]))
    cookies = FarpostCookieAuthService.extract_cookies(raw_text)
    is_valid, err_msg, user_info = await FarpostCookieAuthService.validate_session(cookies)

    if not is_valid:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data="back_to_settings")]])
        await show_or_update_settings_message(message.chat.id, f"❌ <b>Ошибка валидации Farpost:</b>\n{html.escape(err_msg)}", kb)
        return

    user_name = (user_info or {}).get("name", "Пользователь Farpost")
    await asyncio.to_thread(repo.save_farpost_session, message.chat.id, cookies, user_name)
    await state.clear()
    resume_user_search(message.chat.id)

    text, kb = await asyncio.to_thread(render_settings_screen, message.chat.id)
    await show_or_update_settings_message(message.chat.id, f"🎉 <b>Авторизация Farpost сохранена ({html.escape(user_name)})!</b>\n\n" + text, kb)


@dp.callback_query(F.data == "logout_farpost")
async def on_logout_farpost(callback: types.CallbackQuery):
    await asyncio.to_thread(repo.delete_farpost_session, callback.from_user.id)
    try:
        await callback.answer("Сессия Farpost удалена")
    except Exception:
        pass
    text, kb = await asyncio.to_thread(render_settings_screen, callback.from_user.id)
    await show_or_update_settings_message(callback.from_user.id, "🚪 Вы вышли из аккаунта Farpost.\n\n" + text, kb)


# ==================== Команды и навигация по архиву ====================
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


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if message.chat.id in PAUSED_USERS:
        resume_user_search(message.chat.id)
    try:
        await message.delete()
    except Exception:
        pass

    await asyncio.to_thread(
        _db_execute,
        "INSERT INTO user_profiles (chat_id, updated_at) VALUES (%s, NOW()) ON CONFLICT (chat_id) DO NOTHING",
        (message.chat.id,),
    )

    old_anchor = REPLY_KB_ANCHOR_MSG.pop(message.chat.id, None)
    sent = await bot.send_message(
        chat_id=message.chat.id,
        text=(
            "👋 <b>Добро пожаловать в Smart Job Monitor!</b>\n\n"
            "Используйте кнопку <b>«Меню»</b> (или команду /settings), чтобы указать профессию, резюме и привязать HH/Farpost для автооткликов."
        ),
        reply_markup=VACANCY_REPLY_KEYBOARD,
        parse_mode="HTML",
    )
    REPLY_KB_ANCHOR_MSG[message.chat.id] = sent.message_id
    ACTIVE_REPLY_KB[message.chat.id] = "vacancy_min"

    if old_anchor:
        try:
            await bot.delete_message(chat_id=message.chat.id, message_id=old_anchor)
        except Exception:
            pass


@dp.message(F.text == "📥 Новые")
@dp.message(Command("new"))
async def menu_new(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    await send_next_new_vacancy(message.chat.id, force_kb_refresh=True)


@dp.message(F.text == "👁 Просмотренные")
@dp.message(Command("viewed"))
async def menu_viewed(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    await show_archive_tab(message.chat.id, "viewed", 0, is_edit=False)


@dp.message(F.text == "⭐ Избранное")
@dp.message(Command("favorites"))
async def menu_favorites(message: types.Message, state: FSMContext):
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    await show_archive_tab(message.chat.id, "favorites", 0, is_edit=False)


@dp.callback_query(F.data.startswith("nav:"))
async def on_navigate_archive(callback: types.CallbackQuery):
    try:
        await callback.answer()
    except Exception:
        pass
    _, tab, idx_str = callback.data.split(":")
    await show_archive_tab(callback.from_user.id, tab, int(idx_str), is_edit=True, callback=callback)


@dp.callback_query(F.data.startswith("fav:"))
async def on_favorite_archive(callback: types.CallbackQuery):
    _, tab, vac_id_str, idx_str = callback.data.split(":")
    new_state = await asyncio.to_thread(toggle_vacancy_favorite, callback.from_user.id, int(vac_id_str))
    try:
        await callback.answer("Добавлено в избранное ⭐" if new_state else "Удалено из избранного")
    except Exception:
        pass
    await show_archive_tab(callback.from_user.id, tab, int(idx_str), is_edit=True, callback=callback)


@dp.callback_query(F.data.startswith("apply:"))
async def on_apply_archive_button(callback: types.CallbackQuery):
    _, tab, vac_id_str, idx_str = callback.data.split(":")
    user_id = callback.from_user.id
    ok, msg = await _enqueue_application(user_id, int(vac_id_str))
    try:
        await callback.answer(msg, show_alert=not ok)
    except Exception:
        pass
    if ok:
        await show_archive_tab(user_id, tab, int(idx_str), is_edit=True, callback=callback)


@dp.callback_query(F.data.startswith("cover:"))
async def on_cover_letter(callback: types.CallbackQuery):
    try:
        await callback.answer("Генерирую сопроводительное письмо...")
    except Exception:
        pass

    vac_id = int(callback.data.split(":")[1])
    user = await asyncio.to_thread(get_user_profile, callback.from_user.id)
    if not user or not user.get("resume_text"):
        await callback.message.answer("Сначала загрузите резюме в настройках (/settings)!")
        return

    v = await asyncio.to_thread(get_single_user_vacancy, callback.from_user.id, vac_id)
    if not v:
        return

    letter = await asyncio.to_thread(
        generate_quick_cover_letter,
        user.get("resume_text") or "",
        v["title"],
        v["company"],
        v["requirements"],
    )
    await callback.message.answer(
        f"✉ <b>Сопроводительное письмо для «{html.escape(v['title'])}»:</b>\n\n"
        f"<code>{html.escape(letter)}</code>\n\n"
        "<i>Нажмите на текст, чтобы скопировать.</i>",
        parse_mode="HTML",
    )