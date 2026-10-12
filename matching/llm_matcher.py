import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole

import config

logger = logging.getLogger(__name__)

_GIGA_CLIENT: GigaChat | None = None
_API_LOCK = threading.Lock()
_LAST_REQUEST_TIME: float = 0.0


def get_giga_client() -> GigaChat | None:
    global _GIGA_CLIENT
    if not config.GIGACHAT_CREDENTIALS:
        return None
    if _GIGA_CLIENT is None:
        _GIGA_CLIENT = GigaChat(
            credentials=config.GIGACHAT_CREDENTIALS,
            scope=getattr(config, "GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            model=getattr(config, "GIGACHAT_MODEL", "GigaChat"),
            verify_ssl_certs=False,
            timeout=25,
        )
    return _GIGA_CLIENT


@dataclass
class MatchResult:
    percentage: int
    status: str
    missing_skills: str
    is_match: bool


EXTRACT_PROMPT = """
Ты — старший технический IT и отраслевой HR-рекрутер. Твоя задача — сопоставить стек кандидата и требования вакансии.

РЕЗЮМЕ КАНДИДАТА:
\"\"\"{resume_text}\"\"\"

ВАКАНСИЯ:
\"\"\"{vacancy_text}\"\"\"

ПРАВИЛА АНАЛИЗА:
1. ИЕРАРХИЯ НАВЫКОВ И ВКЛЮЧЕНИЕ ПОНЯТИЙ (СТРОГО):
   - Если у кандидата указана конкретная реляционная СУБД (PostgreSQL, MySQL, SQLite, MS SQL) — это АВТОМАТИЧЕСКИ означает владение "SQL", "основы SQL", "базы данных", "реляционные БД". КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО писать в missing_skills "SQL" или "основы SQL", если кандидат знает PostgreSQL!
   - Если кандидат разрабатывает ботов на Python (aiogram), знает бэкенд или веб-разработку — он понимает принципы работы вебхуков, HTTP-запросов и REST API.
   - Любая технология, упомянутая в любой части резюме кандидата (C++, Python, PostgreSQL, Git, JavaScript, React, HTML, CSS) — СЧИТАЕТСЯ ИЗВЕСТНОЙ кандидату и НЕ МОЖЕТ быть в missing_skills!

2. ПРОВЕРКА ОБЯЗАТЕЛЬНЫХ УСЛОВИЙ (mandatory_passed):
   - Если специальность кардинально чужая (бухгалтер, юрист, повар, строитель) -> mandatory_passed: false, disqualification_reason: "Не совпадает специальность".
   - Если вакансия требует строго профильное высшее образование, а в резюме его нет -> mandatory_passed: false, disqualification_reason: "Требуется высшее образование".
   - Если вакансия требует уровень Senior/Lead или опыт строго от 3-5 лет, а у кандидата только начальный опыт -> mandatory_passed: false, disqualification_reason: "Требуется опыт от 3-5 лет".
   - Иначе -> mandatory_passed: true, disqualification_reason: "".

3. ТЕХНОЛОГИЧЕСКИЙ СТЕК:
   - matched_skills: технологии и требования из вакансии, которые кандидат знает (с учетом иерархии выше).
   - missing_skills: требования из вакансии, которых ДЕЙСТВИТЕЛЬНО НЕТ в резюме (например, "коробочная версия Битрикс24").

ВЕРНИ ТОЛЬКО ЧИСТЫЙ ВАЛИДНЫЙ JSON-ОБЪЕКТ:
{{
  "mandatory_passed": true,
  "disqualification_reason": "",
  "matched_skills": ["навык 1", "навык 2"],
  "missing_skills": ["навык 3"]
}}
"""


def _clean_and_parse_json(raw_text: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        raise ValueError("JSON не найден в ответе")

    json_str = match.group(0)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        fixed_str = json_str.replace("'", '"')
        fixed_str = re.sub(r",\s*([\]}])", r"\1", fixed_str)
        return json.loads(fixed_str)


def _query_llm_for_analysis(resume_text: str, vacancy_text: str) -> dict:
    global _LAST_REQUEST_TIME
    giga = get_giga_client()
    if not giga:
        return {"mandatory_passed": True, "matched_skills": [], "missing_skills": []}

    safe_resume = resume_text.strip() if resume_text.strip() else "РЕЗЮМЕ ПУСТОЕ. ОПЫТА И НАВЫКОВ НЕТ."
    prompt = EXTRACT_PROMPT.format(
        resume_text=safe_resume[:2000],
        vacancy_text=vacancy_text[:2500],
    )

    with _API_LOCK:
        elapsed = time.time() - _LAST_REQUEST_TIME
        if elapsed < 1.2:
            time.sleep(1.2 - elapsed)

        for attempt in range(3):
            try:
                _LAST_REQUEST_TIME = time.time()
                payload = Chat(
                    messages=[
                        Messages(
                            role=MessagesRole.SYSTEM,
                            content="Ты строгий HR-аналитик. Отвечай только валидным JSON без лишних пояснений.",
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.01,
                )
                response = giga.chat(payload)
                raw_content = response.choices[0].message.content.strip()
                return _clean_and_parse_json(raw_content)

            except Exception as e:
                err_str = str(e)
                if "429" in err_str:
                    logger.warning(f"GigaChat 429: ожидание 3 сек (попытка {attempt + 1}/3)...")
                    time.sleep(3.0)
                    continue
                logger.warning(f"Ошибка вызова LLM: {e}")
                break

    return {"error_rate_limit": True}


def calculate_match_solver(analysis: dict, resume_text: str = "") -> MatchResult:
    if analysis.get("error_rate_limit"):
        return MatchResult(
            percentage=-1,
            status="ОШИБКА_API",
            missing_skills="Временная перегрузка API GigaChat",
            is_match=False,
        )

    mandatory_passed = analysis.get("mandatory_passed", True)
    disqualification = str(analysis.get("disqualification_reason", "")).strip()

    # Отсев по обязательным критериям
    if not mandatory_passed:
        reason = disqualification or "Не соблюдены ключевые требования вакансии"
        return MatchResult(
            percentage=0,
            status="НЕ ПОДХОДИТ",
            missing_skills=f"⛔ {reason}",
            is_match=False,
        )

    matched = list(analysis.get("matched_skills", []))
    missing = list(analysis.get("missing_skills", []))

    # ПРОГРАММНЫЙ ПРЕДОХРАНИТЕЛЬ:
    # Если в резюме есть PostgreSQL/MySQL, очищаем ложные требования по SQL из missing
    r_lower = resume_text.lower()
    has_db = any(db in r_lower for db in ["postgres", "postgresql", "mysql", "sqlite", "sql"])

    cleaned_missing = []
    for item in missing:
        item_lower = item.lower()
        if has_db and ("sql" in item_lower or "баз" in item_lower):
            matched.append(item)
            continue
        cleaned_missing.append(item)

    missing = cleaned_missing

    matched_count = len(matched)
    missing_count = len(missing)
    total_skills = matched_count + missing_count

    # Непротиворечивый расчёт процентов
    if total_skills > 0 and matched_count > 0:
        raw_pct = (matched_count / total_skills) * 100.0
        percentage = int(round(raw_pct))
    elif matched_count == 0:
        percentage = 0
    else:
        percentage = 50

    percentage = max(0, min(100, percentage))

    if percentage == 100 or missing_count == 0:
        missing_text = "Полное соответствие стека"
        percentage = 100 if matched_count > 0 else percentage
    elif percentage == 0:
        missing_text = "Не найдено пересечений по стеку"
    else:
        missing_text = f"Не хватает: {', '.join(missing[:4])}"

    is_match = percentage >= config.MATCH_THRESHOLD
    status = "ПОДХОДИТ" if is_match else "НЕ ПОДХОДИТ"

    return MatchResult(
        percentage=percentage,
        status=status,
        missing_skills=missing_text,
        is_match=is_match,
    )


def match_vacancy(resume_text: str, vacancy_text: str) -> MatchResult:
    analysis = _query_llm_for_analysis(resume_text, vacancy_text)
    return calculate_match_solver(analysis, resume_text=resume_text)