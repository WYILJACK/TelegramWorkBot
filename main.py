import asyncio
import logging
import sys
import time

import psycopg
from psycopg.rows import dict_row

import config
from bot import (
    PAUSED_USERS,
    WAKEUP_EVENT,
    auto_update_current_screen,
    bot,
    dp,
    notify_new_vacancy,
)
from db.repository import RawVacancy, VacancyRepository, init_db
from matching.llm_matcher import match_vacancy
from parsers.farpost_parser import FarpostParser
from parsers.hh_rss_parser import HHRssParser
from resume.reader import extract_resume_text
from utils.city_resolver import resolve_city_dynamic

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("main")


def get_all_active_users():
    """Получает список всех пользователей с указанной профессией."""
    try:
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT * FROM user_profiles 
                    WHERE profession IS NOT NULL AND profession != ''
                    ORDER BY updated_at DESC
                    """
                )
                return cur.fetchall()
    except Exception as e:
        logger.warning(f"Не удалось получить список пользователей: {e}")
        return []


def is_city_suitable(vacancy_city: str, user_city: str, vacancy_title: str = "", requirements: str = "") -> bool:
    if not user_city:
        return True

    text_to_check = f"{vacancy_city} {vacancy_title} {requirements}".lower()
    if any(rem in text_to_check for rem in ["удаленн", "дистанционн", "remote", "удалённ"]):
        return True

    if not vacancy_city:
        return True

    u_norm = user_city.strip().lower()
    v_norm = vacancy_city.strip().lower()

    if u_norm in v_norm or v_norm in u_norm:
        return True

    aliases = {
        "vladivostok": "владивосток",
        "spb": "санкт-петербург",
        "peterburg": "санкт-петербург",
        "moscow": "москва",
        "khabarovsk": "хабаровск",
    }
    for eng, ru in aliases.items():
        if (eng in u_norm and ru in v_norm) or (ru in u_norm and eng in v_norm):
            return True

    return False


def get_parsers_for_profile(profile, repo: VacancyRepository):
    sources = [s.strip().lower() for s in config.SOURCES]
    parsers = {}

    chat_id = profile.get("chat_id")
    raw_city = profile.get("city") or config.FARPOST_CITY
    farpost_city, hh_area = resolve_city_dynamic(raw_city)

    hh_queries = profile.get("search_queries") or [profile.get("profession")]
    hh_queries = [q.strip() for q in hh_queries if q and q.strip()]

    farpost_queries = [profile.get("profession") or "Программист"]

    farpost_supported_cities = ["vladivostok", "владивосток", "khabarovsk", "хабаровск", "ussuriysk", "уссурийск", "nakhodka", "находка"]
    city_for_fp = (raw_city or "").strip().lower()

    if "farpost" in sources and any(c in city_for_fp for c in farpost_supported_cities):
        parsers["farpost"] = FarpostParser(keywords=farpost_queries, city=farpost_city)

    if "hh" in sources:
        user_cookies = repo.get_hh_session(chat_id) if chat_id else None
        try:
            parsers["hh"] = HHRssParser(keywords=hh_queries, area=hh_area, cookies=user_cookies)
        except TypeError:
            parsers["hh"] = HHRssParser(keywords=hh_queries, area=hh_area)

    return parsers, hh_queries, farpost_queries, raw_city


def try_match_resume(vacancy_title: str, company: str, requirements: str, resume_text: str):
    if not resume_text:
        return None

    try:
        vacancy_full_text = (
            f"Должность: {vacancy_title}\n"
            f"Компания: {company or 'Не указана'}\n"
            f"Требования и описание: {requirements or 'Требования подробно не указаны'}"
        )
        return match_vacancy(resume_text, vacancy_full_text)
    except Exception as e:
        logger.error(f"Не удалось сравнить с резюме: {e}", exc_info=True)
        return None


async def process_user_vacancies(user, repo: VacancyRepository):
    chat_id = user["chat_id"]
    user_city = user.get("city") or ""
    resume_text = user.get("resume_text") or ""

    if not resume_text and chat_id == int(config.TELEGRAM_CHAT_ID or 0):
        try:
            resume_text = await asyncio.to_thread(extract_resume_text, config.RESUME_FILE_PATH)
        except Exception:
            pass

    parsers, hh_kw, fp_kw, city = await asyncio.to_thread(get_parsers_for_profile, user, repo)
    logger.info(f"👤 [{chat_id}] Поиск для '{user['profession']}' в г. {city} (HH: {hh_kw})")

    for source_name, parser in parsers.items():
        if chat_id in PAUSED_USERS:
            logger.info(f"⏸ Пропускаем пользователя {chat_id}: ввод настроек.")
            return

        try:
            vacancies = await asyncio.to_thread(parser.fetch_vacancies)
        except Exception as e:
            logger.error(f"[{chat_id}] Ошибка парсера {source_name}: {e}")
            continue

        await asyncio.sleep(0.05)

        # Отбираем вакансии, которые пользователь еще не оценивал (БЕЗ предварительного сохранения в базу)
        vacancies_to_process = []
        for v in vacancies:
            v_city = getattr(v, "city", None) or city
            raw_vac = RawVacancy(
                source=v.source,
                external_id=v.external_id,
                title=v.title,
                url=v.url,
                company=v.company,
                salary=v.salary,
                requirements=v.requirements,
                city=v_city,
            )
            has_evaluated = await asyncio.to_thread(
                repo.has_user_evaluated_by_external, chat_id, v.source, v.external_id
            )
            if not has_evaluated:
                vacancies_to_process.append((raw_vac, v))

        logger.info(
            f"👤 [{chat_id}] {source_name}: получено {len(vacancies)} вакансий, новых для оценки: {len(vacancies_to_process)}"
        )

        for raw_vac, v in vacancies_to_process:
            if chat_id in PAUSED_USERS:
                return

            await asyncio.sleep(0.05)

            # Сохраняем в общий каталог vacancies
            vac_id, is_globally_new = await asyncio.to_thread(repo.save_raw_vacancy, raw_vac)

            # Если требований нет или они слишком короткие — загружаем полную страницу
            needs_details = not raw_vac.requirements or len(raw_vac.requirements.strip()) < 40
            if hasattr(parser, "fetch_full_details") and (is_globally_new or needs_details):
                try:
                    details = await asyncio.to_thread(parser.fetch_full_details, v.url)
                    if details.get("company"):
                        raw_vac.company = details["company"]
                    if details.get("salary"):
                        raw_vac.salary = details["salary"]
                    if details.get("description"):
                        raw_vac.requirements = details["description"]
                    if details.get("city"):
                        raw_vac.city = details["city"]

                    await asyncio.to_thread(repo.update_details, raw_vac)
                except Exception as e:
                    logger.warning("Не удалось дозапросить детали: %s", e)

            # Фильтрация по городу
            if not is_city_suitable(raw_vac.city, user_city, raw_vac.title, raw_vac.requirements):
                await asyncio.to_thread(
                    repo.save_user_match, chat_id, vac_id, 0, "ДРУГОЙ ГОРОД", f"Город вакансии: {raw_vac.city}"
                )
                continue

            # Оценка соответствия резюме
            if resume_text:
                match_res = await asyncio.to_thread(
                    try_match_resume, raw_vac.title, raw_vac.company, raw_vac.requirements, resume_text
                )

                # При временной перегрузке API не фиксируем 0%
                if match_res and match_res.percentage == -1:
                    logger.warning(f"Пропуск сохранения для {v.title}: API перегружен, оценка отложена.")
                    continue

                score = match_res.percentage if match_res else 0
                status = match_res.status if match_res else "НЕ ОЦЕНЕНО"
                missing = match_res.missing_skills if match_res else ""
                is_match = match_res.is_match if match_res else False
            else:
                score = 50
                status = "БЕЗ РЕЗЮМЕ"
                missing = "Резюме не загружено в настройках"
                is_match = True

            await asyncio.to_thread(repo.save_user_match, chat_id, vac_id, score, status, missing)

            reason_log = f" ({missing})" if not is_match else ""
            logger.info(f"[{chat_id}][{v.source}] {v.title} — {score}%{reason_log}")

            if is_match:
                logger.info(f"⚡ Подходит пользователю {chat_id}! Отправляю уведомление...")
                await notify_new_vacancy(chat_id)
                await auto_update_current_screen(chat_id)

            await asyncio.sleep(0.1)


async def monitoring_worker():
    repo = VacancyRepository()
    logger.info(f"Многопользовательский мониторинг запущен. Интервал: {config.CHECK_INTERVAL_SECONDS} сек.")

    while True:
        WAKEUP_EVENT.clear()
        start_time = time.time()

        try:
            users = await asyncio.to_thread(get_all_active_users)
            if not users:
                logger.info("Нет активных пользователей с заполненной профессией. Ожидание регистрации...")
            else:
                # Конкурентная обработка пользователей без блокировки бота
                sem = asyncio.Semaphore(2)

                async def process_with_limit(u):
                    async with sem:
                        await process_user_vacancies(u, repo)

                await asyncio.gather(*(process_with_limit(u) for u in users), return_exceptions=True)

        except Exception as e:
            logger.error(f"Ошибка в цикле мониторинга: {e}", exc_info=True)

        elapsed = time.time() - start_time
        sleep_time = max(0, config.CHECK_INTERVAL_SECONDS - elapsed)
        logger.info(f"Цикл завершён за {elapsed:.1f} сек, ожидание {sleep_time:.1f} сек...")

        try:
            await asyncio.wait_for(WAKEUP_EVENT.wait(), timeout=sleep_time)
            logger.info("⚡ Получен сигнал пробуждения (изменение настроек)!")
        except asyncio.TimeoutError:
            pass


async def main():
    await asyncio.to_thread(init_db)

    monitoring_task = asyncio.create_task(monitoring_worker())

    logger.info("Запуск Telegram-бота...")
    try:
        await dp.start_polling(bot)
    finally:
        monitoring_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Работа системы завершена.")