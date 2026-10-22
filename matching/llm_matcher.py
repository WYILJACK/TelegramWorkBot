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

# Кэш очищенного текста резюме и кэш результатов оценки для одинаковых вакансий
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
    """Убирает технические дубликаты номеров страниц из многостраничных документов (с кэшированием)."""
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
Ты — объективный и доброжелательный межотраслевой HR-эксперт и карьерный аудитор. Твоя задача — проанализировать резюме кандидата и описание вакансии, оценить их совместимость и самостоятельно рассчитать точный итоговый процент совпадения (match_percentage от 0 до 100).

ЦЕЛЕВАЯ ПРОФЕССИЯ КАНДИДАТА: {user_profession}

<CANDIDATE_RESUME>
{resume_text}
</CANDIDATE_RESUME>

<JOB_VACANCY>
{vacancy_text}
</JOB_VACANCY>

УНИВЕРСАЛЬНЫЕ ПРАВИЛА ПРОФЕССИОНАЛЬНОГО АНАЛИЗА (ДЛЯ ВСЕХ ОТРАСЛЕЙ И ПРОФЕССИЙ):

1. ОПОРА СТРОГО НА ФАКТЫ И КРАТКОСТЬ СПИСКОВ:
   - Оценивай кандидата только по фактам, навыкам, стажу и образованию из <CANDIDATE_RESUME>. Не приписывай кандидату навыки или разговорные иностранные языки, которых нет в резюме.
   - Включай в `missing_skills` только те предметные требования и стаж, которые явно присутствуют в названии или тексте <JOB_VACANCY>, но отсутствуют у кандидата. Не додумывай от себя дополнительные инструменты или знание внутренней специфики компании работодателя.
   - Пиши пункты в `matched_strengths` и `missing_skills` МАКСИМАЛЬНО КРАТКО и ёмко (по 2–5 слов на пункт, без вводных слов «Отсутствует опыт работы с...» или «Нет знаний...» — просто называй сам навык, инструмент или требуемый стаж).
   - В `matched_strengths` записывай ТОЛЬКО реальные совпадения и сильные стороны кандидата (фразы с отрицанием запрещены).
   - Списки `matched_strengths` и `missing_skills` взаимоисключающие: то, что зачтено в `matched_strengths`, не может упоминаться в `missing_skills`.

2. БЕЗУСЛОВНЫЙ ЗАЧЁТ ВЫСШЕГО ОБРАЗОВАНИЯ НАД СРЕДНИМ ПРОФЕССИОНАЛЬНЫМ (СПО / ССО):
   - Ступени образования по возрастанию: Среднее общее -> Среднее профессиональное (средне-специальное, колледж, техникум) -> Неоконченное высшее (обучение в ВУЗе) -> Высшее образование (бакалавриат, специалитет, магистратура).
   - Высшее образование (или обучение в ВУЗе) в <CANDIDATE_RESUME> ВСЕГДА и БЕЗУСЛОВНО перекрывает требование «среднего профессионального», «средне-специального» или «технического» образования в <JOB_VACANCY>, независимо от узкой специализации вакансии.
   - АБСОЛЮТНЫЙ ЗАПРЕТ: если у кандидата в резюме указано высшее образование (бакалавр, специалист, магистр или студент ВУЗа), КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО писать в `missing_skills` фразы про «среднее профессиональное образование» или «средне-специальное образование». Всегда записывай высшее образование кандидата только в `matched_strengths`.

3. ИЕРАРХИЯ НАВЫКОВ, СМЕЖНЫЙ ОПЫТ И ФУНКЦИОНАЛЬНАЯ ЭКВИВАЛЕНТНОСТЬ:
   - Конкретный навык в резюме закрывает общее требование вакансии: если в <JOB_VACANCY> требуется общий класс технологий, систем или методов (например: реляционные БД, системы контроля версий, написание скриптов, работа с документацией), а в <CANDIDATE_RESUME> есть конкретный инструмент из этого класса, требование считается полностью выполненным и заносится в `matched_strengths`.
   - Инструментальная близость: владение одним профессиональным инструментом или языком внутри своей сферы даёт частичное смежное совпадение при оценке других инструментов того же класса (при этом сам отсутствующий основной инструмент вакансии укажи в `missing_skills`).
   - Краткие описания: если в <JOB_VACANCY> указано только название должности или краткие обязанности без списка требований, оценивай кандидата по сути названия должности, засчитывая в `matched_strengths` профильное образование и базовые компетенции.

4. ГИБКИЙ УЧЁТ СТАЖА И ПРАВИЛО «БЕЗ ОПЫТА»:
   - Если в <JOB_VACANCY> указано «Без опыта» (или стаж не требуется), требование к стажу полностью выполнено — не включай стаж в `missing_skills`.
   - Если в <JOB_VACANCY> требуется профильный стаж (например, 1–3 года или 3–5 лет), которого не хватает в <CANDIDATE_RESUME>, кратко укажи требуемый стаж в `missing_skills`, снижая балл только в рамках критерия стажа, но не обнуляя общую оценку.

5. ФОРМУЛА ТОЧНОГО НЕКРУГЛОГО РАСЧЁТА `match_percentage` (БЕЗ ЧИСЕЛ, КРАТНЫХ 5 И 10):
   - Оценка 0% ставится ТОЛЬКО для совершенно чужих отраслей, где у кандидата 0 баллов по всем критериям. Если вакансия относится к той же макро-отрасли (например, любая роль внутри ИТ для ИТ-специалиста), оценка НЕ МОЖЕТ быть равна 0%.
   - Рассчитывай `match_percentage` в поле `calc` путём сложения баллов по 4 независимым критериям с некруглыми максимумами (в сумме до 100 баллов):
     1) Образование и соответствие базовой сфере: от 0 до 19 баллов (при совпадении сферы и наличии ВУЗа ставь 16–19 баллов).
     2) Ключевые профильные технологии и прямые задачи вакансии: от 0 до 43 баллов (пропорционально доле совпавших главных навыков; если ядро вакансии строится на совершенно другой основной системе, которой нет в резюме, ставь от 0 до 9 баллов).
     3) Смежные навыки, общие инструменты и потенциал адаптации: от 0 до 21 балла.
     4) Соответствие требуемому стажу работы: от 0 до 17 баллов (если «Без опыта» или стаж подходит — 17 баллов; при нехватке 1–3 лет — от 6 до 11 баллов; при нехватке 3–5+ лет — от 0 до 4 баллов).
   - ВАЖНО: итоговое число `match_percentage` НЕ ДОЛЖНО быть кратным 5 или 10 (запрещены числа 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95). Выбирай точные баллы внутри каждого из 4 критериев так, чтобы сумма была некруглым числом (оканчивалась на 1, 2, 3, 4, 6, 7, 8 или 9). Оценка 100 ставится только при полном совпадении профессии, всех навыков и требуемого стажа.

ВАЖНО ДЛЯ JSON: внутри текстовых значений используй только кавычки-ёлочки («...») или одинарные кавычки ('...'), без двойных кавычек (") внутри текста. Не пиши слова '(учтено)' или '(частично учтено)'.

Сформируй ответ строго в формате компактного чистого JSON (максимум по 3–4 кратких пункта в списках):
{{
  "edu_ok": true,
  "matched_strengths": ["кратко: конкретный навык или высшее образование из резюме (2-5 слов)"],
  "missing_skills": ["кратко: недостающий навык или требуемый стаж из вакансии (2-5 слов, без СПО при наличии ВУЗа)"],
  "calc": "X+Y+Z+W=Итог",
  "match_percentage": <точное_некруглое_целое_число_от_0_до_100>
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
                                "Ты объективный межотраслевой HR-аудитор. Опирайся строго на факты из <CANDIDATE_RESUME>, "
                                "учитывай градацию образования и функциональную эквивалентность компетенций. "
                                "Отвечай только компактным валидным JSON."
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
    """Берёт готовый процент и формирует двухстрочный анализ навыков: 1) Недостающие, 2) Учтённые."""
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

    if percentage >= 90 and not missing:
        missing_str = "критических пробелов не выявлено"
    elif missing:
        missing_str = ", ".join(missing[:4])
    else:
        missing_str = "не выявлено"

    matched_str = ", ".join(matched[:4]) if matched else "нет прямых пересечений с требованиями"

    details_text = f"Не хватает: {missing_str} | Учтено: {matched_str}"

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