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
            timeout=35,
        )
    return _GIGA_CLIENT


@dataclass
class MatchResult:
    percentage: int
    status: str
    missing_skills: str
    is_match: bool


def _preprocess_resume_text(resume_text: str) -> str:
    """Убирает технические дубликаты номеров страниц из многостраничных документов."""
    if not resume_text:
        return ""
    lines = [line.strip() for line in resume_text.splitlines() if line.strip()]
    cleaned_lines = [
        line for line in lines
        if not re.match(r"^страница\s+\d+\s+из\s+\d+$", line.lower())
    ]
    return "\n".join(cleaned_lines)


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

1. ОПОРА СТРОГО НА ФАКТЫ И ЧИСТОТА СПИСКОВ:
   - Оценивай кандидата только по фактам, навыкам, стажу и образованию из <CANDIDATE_RESUME>. Не приписывай кандидату навыки или разговорные иностранные языки, которых нет в резюме.
   - Включай в `missing_skills` только те предметные требования и стаж, которые явно присутствуют в названии или тексте <JOB_VACANCY>, но отсутствуют у кандидата. Не додумывай от себя дополнительные инструменты или знание внутренней специфики компании работодателя.
   - В `matched_strengths` записывай ТОЛЬКО реальные совпадения и сильные стороны кандидата. Запрещено писать в `matched_strengths` фразы с отрицанием (вроде «Нет прямого соответствия...»).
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
   - Если в <JOB_VACANCY> требуется профильный стаж (например, 1–3 года или 3–5 лет), которого не хватает в <CANDIDATE_RESUME>, укажи нехватку требуемого стажа в `missing_skills`, снижая балл только в рамках критерия стажа, но не обнуляя общую оценку.

5. ФОРМУЛА ТОЧНОГО НЕКРУГЛОГО РАСЧЁТА `match_percentage` (БЕЗ ЧИСЕЛ, КРАТНЫХ 5 И 10):
   - Оценка 0% ставится ТОЛЬКО для совершенно чужих отраслей, где у кандидата 0 баллов по всем критериям. Если вакансия относится к той же макро-отрасли (например, любая роль внутри ИТ для ИТ-специалиста), оценка НЕ МОЖЕТ быть равна 0%.
   - Рассчитывай `match_percentage` путём сложения баллов по 4 независимым критериям с некруглыми максимумами (в сумме до 100 баллов):
     1) Образование и соответствие базовой сфере: от 0 до 19 баллов (при совпадении сферы и наличии высшего образования ставь 16–19 баллов).
     2) Ключевые профильные технологии и прямые задачи вакансии: от 0 до 43 баллов (пропорционально доле совпавших главных навыков вакансии; если ядро вакансии строится на совершенно другой основной системе, которой нет в резюме, ставь от 0 до 9 баллов).
     3) Смежные навыки, общие инструменты и потенциал адаптации: от 0 до 21 балла.
     4) Соответствие требуемому стажу работы: от 0 до 17 баллов (если «Без опыта» или стаж подходит — 17 баллов; при нехватке 1–3 лет — от 6 до 11 баллов; при нехватке 3–5+ лет — от 0 до 4 баллов).
   - ВАЖНО: итоговое число `match_percentage` НЕ ДОЛЖНО быть кратным 5 или 10 (запрещены числа 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95). Выбирай точные баллы внутри каждого из 4 критериев так, чтобы сумма была некруглым числом (оканчивалась на 1, 2, 3, 4, 6, 7, 8 или 9). Оценка 100 ставится только при полном совпадении профессии, всех навыков и требуемого стажа.

ВАЖНО ДЛЯ JSON: внутри текстовых значений используй только кавычки-ёлочки («...») или одинарные кавычки ('...'), без двойных кавычек (") внутри текста. Пиши лаконичные формулировки без слов '(учтено)' в конце.

Сформируй ответ строго в формате чистого JSON:
{{
  "foreign_languages_in_resume": "какие разговорные иностранные языки явно указаны в <CANDIDATE_RESUME> (или 'не указаны')",
  "candidate_facts_summary": "кратко реальное образование, стаж и ключевые компетенции из <CANDIDATE_RESUME>",
  "vacancy_core_summary": "суть должности, требуемый стаж и ключевые предметные требования из <JOB_VACANCY>",
  "matched_strengths": ["лаконичный утвердительный список реальных навыков, высшего/профильного образования и смежного опыта из резюме, применимых к вакансии"],
  "missing_skills": ["лаконичный список только реально недостающих предметных навыков и стажа из вакансии (строго без упоминания среднего профессионального / средне-специального образования)"],
  "scoring_rationale": "расчёт по 4 критериям: Образование (X/19) + Ключевые навыки (Y/43) + Смежная база (Z/21) + Стаж (W/17) = Итог%",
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
            "scoring_rationale": "Оценка рассчитана моделью",
        }

    raise ValueError(f"Не удалось распарсить JSON из ответа LLM: {raw_text[:200]}")


def _query_llm_direct_match(resume_text: str, vacancy_text: str, user_profession: str = "") -> dict:
    global _LAST_REQUEST_TIME
    giga = get_giga_client()
    if not giga:
        return {
            "match_percentage": 50,
            "matched_strengths": [],
            "missing_skills": [],
            "scoring_rationale": "Клиент GigaChat не настроен",
        }

    cleaned_resume = _preprocess_resume_text(resume_text)
    safe_resume = cleaned_resume if cleaned_resume else "РЕЗЮМЕ ПУСТОЕ. ОПЫТА И НАВЫКОВ НЕТ."

    prompt = DIRECT_MATCH_PROMPT.format(
        user_profession=user_profession or "Определи по резюме кандидата",
        resume_text=safe_resume[:4500],
        vacancy_text=vacancy_text[:3500],
    )

    with _API_LOCK:
        elapsed = time.time() - _LAST_REQUEST_TIME
        if elapsed < 0.6:
            time.sleep(0.6 - elapsed)

        for attempt in range(3):
            try:
                _LAST_REQUEST_TIME = time.time()
                payload = Chat(
                    messages=[
                        Messages(
                            role=MessagesRole.SYSTEM,
                            content=(
                                "Ты объективный межотраслевой HR-аудитор. Опирайся строго на факты из <CANDIDATE_RESUME>, "
                                "учитывай профильное образование и функциональную эквивалентность смежных компетенций "
                                "в любой профессии, и самостоятельно вычисляй взвешенный match_percentage. "
                                "Отвечай только валидным JSON."
                            ),
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.2,
                )
                response = giga.chat(payload)
                raw_content = response.choices[0].message.content.strip()
                return _clean_and_parse_json(raw_content)

            except Exception as e:
                err_str = str(e)
                if "429" in err_str:
                    logger.warning(f"GigaChat 429: ожидание 2.5 сек (попытка {attempt + 1}/3)...")
                    time.sleep(2.5)
                    continue
                logger.warning(f"Ошибка вызова LLM (попытка {attempt + 1}/3): {e}")
                time.sleep(1.0)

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
    rationale = str(data.get("scoring_rationale") or "").strip()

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
        user_profession=user_profession,
    )
    return format_llm_match_result(llm_data)