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
    bot,
    dp,
    finish_search_progress,
    init_user_scan_stats,
    notify_new_vacancy,
    refresh_waiting_timer,
    update_search_progress,
)
from db.repository import RawVacancy, VacancyRepository, init_db
from matching.llm_matcher import match_vacancy, quick_pre_filter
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

TARGET_USER_ID = 8113972122


def get_target_user_profile():
    """Возвращает профиль целевого пользователя (8113972122)."""
    try:
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT * FROM user_profiles 
                    WHERE chat_id = %s 
                      AND profession IS NOT NULL 
                      AND profession != ''
                    """,
                    (TARGET_USER_ID,),
                )
                return cur.fetchone()
    except Exception as e:
        logger.warning(f"Не удалось получить профиль пользователя {TARGET_USER_ID}: {e}")
        return None


def get_evaluated_external_ids_set(user_id: int) -> set[tuple[str, str]]:
    """Загружает все уже оцененные вакансии пользователя одним SQL-запросом."""
    try:
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT LOWER(v.source), v.external_id
                    FROM user_vacancies uv
                    JOIN vacancies v ON v.id = uv.vacancy_id
                    WHERE uv.user_id = %s
                    """,
                    (user_id,),
                )
                return {(row[0], str(row[1])) for row in cur.fetchall()}
    except Exception as e:
        logger.warning(f"Ошибка загрузки кэша оценок для {user_id}: {e}")
        return set()


def get_cached_requirements_map(source: str) -> dict[str, str]:
    """Загружает уже известные описания вакансий из БД одним запросом."""
    try:
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT external_id, requirements 
                    FROM vacancies 
                    WHERE LOWER(source) = LOWER(%s) 
                      AND requirements IS NOT NULL 
                      AND requirements != ''
                    """,
                    (source,),
                )
                return {str(row[0]): row[1] for row in cur.fetchall()}
    except Exception:
        return {}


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

    farpost_supported_cities = [
        "vladivostok", "владивосток",
        "khabarovsk", "хабаровск",
        "ussuriysk", "уссурийск",
        "nakhodka", "находка",
    ]
    city_for_fp = (raw_city or "").strip().lower()

    if "farpost" in sources and any(c in city_for_fp for c in farpost_supported_cities):
        fp_cookies = repo.get_farpost_session(chat_id) if chat_id else None
        try:
            parsers["farpost"] = FarpostParser(keywords=farpost_queries, city=farpost_city, cookies=fp_cookies)
        except TypeError:
            parsers["farpost"] = FarpostParser(keywords=farpost_queries, city=farpost_city)

    if "hh" in sources:
        user_cookies = repo.get_hh_session(chat_id) if chat_id else None
        try:
            parsers["hh"] = HHRssParser(keywords=hh_queries, area=hh_area, cookies=user_cookies)
        except TypeError:
            parsers["hh"] = HHRssParser(keywords=hh_queries, area=hh_area)

    return parsers, hh_queries, farpost_queries, raw_city


def try_match_resume(
    vacancy_title: str,
    company: str,
    requirements: str,
    resume_text: str,
    user_profession: str = "",
):
    if not resume_text:
        return None

    try:
        vacancy_full_text = (
            f"Должность: {vacancy_title}\n"
            f"Компания: {company or 'Не указана'}\n"
            f"Требования и описание: {requirements or 'Требования подробно не указаны'}"
        )
        return match_vacancy(
            resume_text,
            vacancy_full_text,
            vacancy_title=vacancy_title,
            user_profession=user_profession,
        )
    except Exception as e:
        logger.error(f"Не удалось сравнить с резюме: {e}", exc_info=True)
        return None


async def collect_user_vacancies(user, repo: VacancyRepository):
    """
    Собирает вакансии со всех площадок и передаёт в статистику интерфейса
    именно количество НОВЫХ вакансий, отправляемых на обработку языковой моделью (LLM).
    """
    chat_id = user["chat_id"]
    if chat_id in PAUSED_USERS:
        logger.info(f"⏸ Пропускаем сбор для пользователя {chat_id}: ввод настроек.")
        return []

    init_user_scan_stats(chat_id)

    user_prof = user.get("profession") or ""
    resume_text = user.get("resume_text") or ""
    if not resume_text:
        try:
            resume_text = await asyncio.to_thread(extract_resume_text, config.RESUME_FILE_PATH)
        except Exception:
            pass

    parsers, hh_kw, fp_kw, city = await asyncio.to_thread(get_parsers_for_profile, user, repo)
    logger.info(f"👤 [{chat_id}] Поиск для '{user_prof}' в г. {city} (HH: {hh_kw})")

    await update_search_progress(chat_id, f"Сканирую площадки вакансий ({', '.join(parsers.keys())})...")

    evaluated_set = await asyncio.to_thread(get_evaluated_external_ids_set, chat_id)

    user_tasks = []
    total_raw_across_sources = 0

    for source_name, parser in parsers.items():
        if chat_id in PAUSED_USERS or WAKEUP_EVENT.is_set():
            break

        await update_search_progress(chat_id, f"Проверяю новые вакансии на {source_name.upper()}...")

        try:
            vacancies = await asyncio.to_thread(parser.fetch_vacancies)
        except Exception as e:
            logger.error(f"[{chat_id}] Ошибка парсера {source_name}: {e}")
            continue

        raw_count = len(vacancies)
        total_raw_across_sources += raw_count

        cached_reqs_map = await asyncio.to_thread(get_cached_requirements_map, source_name)

        new_for_user = []
        seen_in_batch = set()
        skipped_cached = 0

        for v in vacancies:
            key = (v.source.lower(), str(v.external_id))
            if key in evaluated_set or key in seen_in_batch:
                skipped_cached += 1
                continue
            seen_in_batch.add(key)

            v_city = getattr(v, "city", None) or city
            reqs = v.requirements or cached_reqs_map.get(str(v.external_id), "")
            raw_vac = RawVacancy(
                source=v.source,
                external_id=v.external_id,
                title=v.title,
                url=v.url,
                company=v.company,
                salary=v.salary,
                requirements=reqs,
                city=v_city,
            )

            if resume_text:
                pre_res = quick_pre_filter(resume_text, raw_vac.title, raw_vac.requirements, user_prof)
                if pre_res is not None:
                    vac_id, _ = await asyncio.to_thread(repo.save_raw_vacancy, raw_vac)
                    await asyncio.to_thread(
                        repo.save_user_match,
                        chat_id,
                        vac_id,
                        pre_res.percentage,
                        pre_res.status,
                        pre_res.missing_skills,
                    )
                    skipped_cached += 1
                    continue

            new_for_user.append((raw_vac, v, parser))

        # Передаём в UI количество вакансий, которые реально пойдут в LLM
        await update_search_progress(
            chat_id,
            stage=f"{source_name.upper()}: новых для оценки ИИ — {len(new_for_user)} вак.",
            source_llm_queued=(source_name, len(new_for_user)),
        )

        logger.info(
            f"👤 [{chat_id}] {source_name}: всего просмотрено в выдаче {raw_count}, "
            f"уже в базе (кэш): {skipped_cached}, новых в очередь к LLM: {len(new_for_user)}"
        )
        user_tasks.extend(new_for_user)
        await asyncio.sleep(0.02)

    logger.info(
        f"📊 [{chat_id}] Суммарно получено за обращение к HH и Farpost: {total_raw_across_sources} вак. "
        f"(новых для глубокой оценки LLM: {len(user_tasks)})"
    )
    return user_tasks


async def evaluate_single_vacancy(
    user,
    raw_vac,
    v,
    parser,
    repo: VacancyRepository,
    curr_idx: int = 1,
    total_count: int = 1,
):
    """Оценивает вакансию через LLM и увеличивает счётчик обработанных ИИ вакансий."""
    chat_id = user["chat_id"]
    if chat_id in PAUSED_USERS:
        return

    user_city = user.get("city") or ""
    user_prof = user.get("profession") or ""
    resume_text = user.get("resume_text") or ""

    if not resume_text:
        try:
            resume_text = await asyncio.to_thread(extract_resume_text, config.RESUME_FILE_PATH)
        except Exception:
            pass

    await update_search_progress(
        chat_id,
        stage=f"ИИ-анализ вакансий ({v.source.upper()})",
        current=curr_idx - 1,
        total=total_count,
        current_title=raw_vac.title,
    )

    vac_id, is_globally_new = await asyncio.to_thread(repo.save_raw_vacancy, raw_vac)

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
            if details.get("key_skills"):
                raw_vac.requirements += f"\n\nКлючевые навыки: {details['key_skills']}"

            await asyncio.to_thread(repo.update_details, raw_vac)
        except Exception as e:
            logger.warning("Не удалось дозапросить детали (%s): %s", v.url, e)

    if not is_city_suitable(raw_vac.city, user_city, raw_vac.title, raw_vac.requirements):
        await asyncio.to_thread(
            repo.save_user_match, chat_id, vac_id, 0, "ДРУГОЙ ГОРОД", f"Город вакансии: {raw_vac.city}"
        )
        await update_search_progress(
            chat_id,
            stage=f"Отсеяно по городу ({raw_vac.city})",
            current=curr_idx,
            total=total_count,
            source_llm_done=v.source.lower(),
            rejected_delta=1,
        )
        return

    if resume_text:
        match_res = await asyncio.to_thread(
            try_match_resume, raw_vac.title, raw_vac.company, raw_vac.requirements, resume_text, user_prof
        )

        if match_res and match_res.percentage == -1:
            logger.warning(f"Пропуск сохранения для '{v.title}': API перегружен, оценка отложена.")
            return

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
        logger.info(f"⚡ Подходит пользователю {chat_id}! Добавляю кнопку 'К новым вакансиям'...")
        await update_search_progress(
            chat_id,
            stage=f"Найдена подходящая вакансия ({score}%)",
            current=curr_idx,
            total=total_count,
            current_title=raw_vac.title,
            source_llm_done=v.source.lower(),
            matched_delta=1,
        )
        await notify_new_vacancy(chat_id)
    else:
        await update_search_progress(
            chat_id,
            stage=f"ИИ-анализ вакансий ({v.source.upper()})",
            current=curr_idx,
            total=total_count,
            current_title=raw_vac.title,
            source_llm_done=v.source.lower(),
            rejected_delta=1,
        )


async def monitoring_worker():
    repo = VacancyRepository()
    logger.info(f"Персональный мониторинг запущен для ID {TARGET_USER_ID}. Интервал: {config.CHECK_INTERVAL_SECONDS} сек.")

    while True:
        WAKEUP_EVENT.clear()
        start_time = time.time()

        try:
            user = await asyncio.to_thread(get_target_user_profile)
            if not user:
                logger.info(f"Профиль пользователя {TARGET_USER_ID} не найден или не указана профессия.")
            else:
                uid = user["chat_id"]
                tasks = await collect_user_vacancies(user, repo)
                total_tasks = len(tasks)

                for idx, (raw_vac, v, parser) in enumerate(tasks, start=1):
                    if WAKEUP_EVENT.is_set() or uid in PAUSED_USERS:
                        break
                    await evaluate_single_vacancy(
                        user,
                        raw_vac,
                        v,
                        parser,
                        repo,
                        curr_idx=idx,
                        total_count=total_tasks,
                    )
                    await asyncio.sleep(0.05)

                elapsed = time.time() - start_time
                sleep_time = max(0, config.CHECK_INTERVAL_SECONDS - elapsed)
                next_search_ts = time.time() + sleep_time

                await finish_search_progress(uid, next_search_ts=next_search_ts)

        except Exception as e:
            logger.error(f"Ошибка в цикле мониторинга: {e}", exc_info=True)

        elapsed = time.time() - start_time
        sleep_time = max(0, config.CHECK_INTERVAL_SECONDS - elapsed)
        next_search_ts = time.time() + sleep_time
        logger.info(f"Цикл завершён за {elapsed:.1f} сек, ожидание {sleep_time:.1f} сек...")

        # Цикл ожидания с живым обновлением таймера обратного отсчёта каждые 5 секунд
        while time.time() < next_search_ts and not WAKEUP_EVENT.is_set():
            wait_chunk = min(5.0, max(0.1, next_search_ts - time.time()))
            try:
                await asyncio.wait_for(WAKEUP_EVENT.wait(), timeout=wait_chunk)
                logger.info("⚡ Получен сигнал пробуждения (изменение настроек)!")
                break
            except asyncio.TimeoutError:
                await refresh_waiting_timer(TARGET_USER_ID, next_search_ts)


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