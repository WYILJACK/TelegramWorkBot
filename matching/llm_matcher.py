import hashlib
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

# Кэш очищенного резюме и кэш уже оценённых идентичных текстов вакансий
_RESUME_CACHE: dict[int, str] = {}
_MATCH_CACHE: dict[str, dict] = {}
_MAX_CACHE_SIZE = 500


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


def _preprocess_resume_text(resume_text: str) -> str:
    """Убирает технические дубликаты номеров страниц (с кэшированием в памяти)."""
    if not resume_text:
        return ""
    key = hash(resume_text)
    if key in _RESUME_CACHE:
        return _RESUME_CACHE[key]

    lines = [line.strip() for line in resume_text.splitlines() if line.strip()]
    cleaned_lines = [
        line for line in lines
        if not re.match(r"^страница\s+\d+\s+из\s+\d+$", line.lower())
    ]
    result = "\n".join(cleaned_lines)
    _RESUME_CACHE[key] = result
    return result


def quick_pre_filter(
    resume_text: str,
    vacancy_title: str,
    vacancy_requirements: str = "",
    user_profession: str = "",
) -> MatchResult | None:
    """Пре-фильтр отключён: весь анализ и расчёт процента выполняет языковая модель."""
    return None


DIRECT_MATCH_PROMPT = """
Ты — объективный и доброжелательный межотраслевой HR-эксперт. Оцени совместимость резюме и вакансии и рассчитай точный процент совпадения (match_percentage от 0 до 100).

ЦЕЛЕВАЯ ПРОФЕССИЯ КАНДИДАТА: {user_profession}

<CANDIDATE_RESUME>
{resume_text}
</CANDIDATE_RESUME>

<JOB_VACANCY>
{vacancy_text}
</JOB_VACANCY>

ПРАВИЛА АНАЛИЗА (ДЛЯ ВСЕХ ОТРАСЛЕЙ):

1. ФАКТЫ И КРАТКОСТЬ СПИСКОВ:
   - Опирайся строго на факты из <CANDIDATE_RESUME> и <JOB_VACANCY>. Не приписывай кандидату отсутствующие навыки или иностранные языки. Не додумывай требования, которых нет в вакансии.
   - Пиши пункты в `matched_strengths` и `missing_skills` МАКСИМАЛЬНО КРАТКО (по 2–5 слов на пункт, без вводных слов «Отсутствует опыт работы с...» или «Нет знаний...» — просто называй сам навык или требование).
   - Списки взаимоисключающие: то, что вошло в `matched_strengths`, не может быть в `missing_skills`. В `matched_strengths` запрещены отрицания.

2. ВЫСШЕЕ ОБРАЗОВАНИЕ ЗАКРЫВАЕТ СРЕДНЕЕ ПРОФЕССИОНАЛЬНОЕ (СПО):
   - Градация: Среднее общее -> Среднее профессиональное (СПО, колледж, техникум) -> Неоконченное высшее (ВУЗ) -> Высшее (бакалавр, специалист, магистр).
   - Высшее образование или учёба в ВУЗе в <CANDIDATE_RESUME> ВСЕГДА на 100% закрывает требование СПО, средне-специального или технического образования в <JOB_VACANCY>. Запрещено писать в `missing_skills` про среднее профессиональное образование, если у кандидата есть ВУЗ — всегда записывай его образование в `matched_strengths`.

3. ИЕРАРХИЯ НАВЫКОВ И СМЕЖНЫЙ ОПЫТ:
   - Конкретный инструмент в резюме полностью закрывает общую категорию в вакансии (например: PostgreSQL закрывает реляционные БД/SQL; Git — системы контроля версий; Python — написание скриптов/автоматизацию).
   - Владение инструментом того же класса даёт частичное смежное совпадение, но отсутствующий главный профильный инструмент вакансии укажи в `missing_skills`.
   - Если в вакансии только название должности или краткие обязанности без требований, оценивай по совпадению профессии и образования.

4. СТАЖ РАБОТЫ:
   - При пометке «Без опыта» стаж в `missing_skills` не указывай.
   - При нехватке требуемого профильного стажа (1–3 года, 3–5 лет) кратко укажи требуемый стаж в `missing_skills`, снижая балл только за критерий стажа.

5. ФОРМУЛА НЕКРУГЛОГО РАСЧЁТА `match_percentage` (4 КРИТЕРИЯ):
   - 0% ставится ТОЛЬКО для совершенно чужих отраслей без единой точки соприкосновения. Для вакансий внутри той же макро-отрасли (например, любая ИТ-вакансия для ИТ-специалиста) оценка всегда больше 0%.
   - Сложи 4 числа в поле `calc`:
     1) Образование и сфера: 0..19 баллов (при совпадении сферы и ВУЗе: 16..19).
     2) Главные профильные навыки вакансии: 0..43 балла (если ядро вакансии на другой системе, которой нет в резюме: 0..9).
     3) Смежная база и общие инструменты: 0..21 балла.
     4) Стаж: 0..17 баллов («Без опыта» или стаж подходит: 17; не хватает 1–3 лет: 6..11; не хватает 3–5+ лет: 0..4).
   - Итоговый `match_percentage` НЕ ДОЛЖЕН быть кратным 5 или 10 (запрещены 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95). Подбирай баллы так, чтобы сумма оканчивалась на 1, 2, 3, 4, 6, 7, 8 или 9. 100 ставится только при идеальном совпадении всех навыков и стажа.

Верни ТОЛЬКО валидный JSON (без двойных кавычек внутри строк, максимум по 3 кратких пункта в списках):
{{
  "edu_ok": true,
  "matched_strengths": ["кратко навык или образование (2-5 слов)"],
  "missing_skills": ["кратко чего не хватает (2-5 слов, без СПО при наличии ВУЗа)"],
  "calc": "X+Y+Z+W=Итог",
  "match_percentage": <некруглое_целое_число_от_0_до_100>
}}
"""


def _clean_and_parse_json(raw_text: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        json_str = match.group(0)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            fixed_str = json_str.replace("'", '"')
            fixed_str = re.sub(r",\s*([\]}])", r"\1", fixed_str)
            try:
                return json.loads(fixed_str)
            except json.JSONDecodeError:
                pass

    pct_match = re.search(r'"?match_percentage"?\s*:\s*(\d{1,3})', cleaned)
    if pct_match:
        return {
            "match_percentage": int(pct_match.group(1)),
            "matched_strengths": [],
            "missing_skills": [],
            "calc": "Оценка рассчитана моделью",
        }

    raise ValueError(f"Не удалось распарсить JSON из ответа LLM: {raw_text[:200]}")


def _query_llm_direct_match(
    resume_text: str,
    vacancy_text: str,
    vacancy_title: str = "",
    user_profession: str = "",
) -> dict:
    global _LAST_REQUEST_TIME
    giga = get_giga_client()
    if not giga:
        return {
            "match_percentage": 50,
            "matched_strengths": [],
            "missing_skills": [],
            "calc": "Клиент GigaChat не настроен",
        }

    cleaned_resume = _preprocess_resume_text(resume_text)
    safe_resume = cleaned_resume if cleaned_resume else "РЕЗЮМЕ ПУСТОЕ. ОПЫТА И НАВЫКОВ НЕТ."

    full_vacancy_text = vacancy_text.strip()
    if vacancy_title and vacancy_title.lower() not in full_vacancy_text[:150].lower():
        full_vacancy_text = f"Должность: {vacancy_title}\n\n{full_vacancy_text}"

    # Проверяем кэш на случай дублирующихся вакансий в выдаче
    cache_key = hashlib.md5(
        f"{user_profession}|{safe_resume[:2000]}|{full_vacancy_text[:1500]}".encode("utf-8", errors="ignore")
    ).hexdigest()
    if cache_key in _MATCH_CACHE:
        return _MATCH_CACHE[cache_key]

    prompt = DIRECT_MATCH_PROMPT.format(
        user_profession=user_profession or "Определи по резюме кандидата",
        resume_text=safe_resume[:4000],
        vacancy_text=full_vacancy_text[:3000],
    )

    with _API_LOCK:
        # Минимальная пауза 0.1 сек вместо 0.6 сек для ускорения очереди
        elapsed = time.time() - _LAST_REQUEST_TIME
        if elapsed < 0.1:
            time.sleep(0.1 - elapsed)

        for attempt in range(3):
            try:
                payload = Chat(
                    messages=[
                        Messages(
                            role=MessagesRole.SYSTEM,
                            content=(
                                "Ты объективный межотраслевой HR-аудитор. Отвечай строго компактным валидным JSON "
                                "без лишнего текста."
                            ),
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.2,
                    max_tokens=200,
                )
                response = giga.chat(payload)
                _LAST_REQUEST_TIME = time.time()
                raw_content = response.choices[0].message.content.strip()
                parsed = _clean_and_parse_json(raw_content)

                if len(_MATCH_CACHE) >= _MAX_CACHE_SIZE:
                    _MATCH_CACHE.clear()
                _MATCH_CACHE[cache_key] = parsed
                return parsed

            except Exception as e:
                _LAST_REQUEST_TIME = time.time()
                err_str = str(e)
                if "429" in err_str:
                    logger.warning(f"GigaChat 429: ожидание 2.0 сек (попытка {attempt + 1}/3)...")
                    time.sleep(2.0)
                    continue
                logger.warning(f"Ошибка вызова LLM (попытка {attempt + 1}/3): {e}")
                time.sleep(0.8)

    return {"error_rate_limit": True}


def format_llm_match_result(data: dict) -> MatchResult:
    """Берёт готовый процент и аналитические списки напрямую из ответа GigaChat."""
    if data.get("error_rate_limit"):
        return MatchResult(
            percentage=-1,
            status="ОШИБКА_API",
            missing_skills="Временная перегрузка API GigaChat",
            is_match=False,
        )

    try:
        raw_pct = float(data.get("match_percentage", 0))
    except (ValueError, TypeError):
        raw_pct = 0.0

    percentage = max(0, min(100, int(round(raw_pct))))

    matched = [str(x).strip() for x in data.get("matched_strengths", []) if str(x).strip()]
    missing = [str(x).strip() for x in data.get("missing_skills", []) if str(x).strip()]
    rationale = str(data.get("calc") or data.get("scoring_rationale") or "").strip()

    if percentage >= 90 and not missing:
        details_text = "Полное соответствие требованиям и компетенциям"
    elif missing and matched:
        details_text = f"Не хватает: {', '.join(missing[:3])} | Учтено: {', '.join(matched[:3])}"
    elif missing:
        details_text = f"Не хватает: {', '.join(missing[:4])}"
    elif matched:
        details_text = f"Учтено: {', '.join(matched[:4])}"
    elif rationale:
        details_text = rationale
    else:
        details_text = "Оценка рассчитана языковой моделью"

    is_match = percentage >= config.MATCH_THRESHOLD
    status = "ПОДХОДИТ" if is_match else "НЕ ПОДХОДИТ"

    return MatchResult(
        percentage=percentage,
        status=status,
        missing_skills=details_text,
        is_match=is_match,
    )


def match_vacancy(
    resume_text: str,
    vacancy_text: str,
    vacancy_title: str = "",
    user_profession: str = "",
) -> MatchResult:
    """Полностью делегирует анализ и расчёт процента совпадения модели GigaChat."""
    llm_data = _query_llm_direct_match(
        resume_text=resume_text,
        vacancy_text=vacancy_text,
        vacancy_title=vacancy_title,
        user_profession=user_profession,
    )
    return format_llm_match_result(llm_data)