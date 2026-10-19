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
            timeout=30,
        )
    return _GIGA_CLIENT


@dataclass
class MatchResult:
    percentage: int
    status: str
    missing_skills: str
    is_match: bool


def _preprocess_resume_text(resume_text: str) -> str:
    """
    Очищает текст резюме от повторяющихся колонтитулов многостраничных PDF,
    чтобы в контекст языковой модели помещался весь опыт и раздел «Обо мне».
    """
    if not resume_text:
        return ""
    lines = [line.strip() for line in resume_text.splitlines() if line.strip()]
    seen_boilerplate = set()
    cleaned_lines = []

    for line in lines:
        low = line.lower()
        if re.match(r"^страница\s+\d+\s+из\s+\d+$", low):
            continue
        if len(low) < 40 and low in seen_boilerplate and any(
            k in low for k in ["телефон", "email", "ключевые навыки", "языки общения", "образование", "+7"]
        ):
            continue
        seen_boilerplate.add(low)
        cleaned_lines.append(line)

    return "\n".join(cleaned_lines)


def quick_pre_filter(
    resume_text: str,
    vacancy_title: str,
    vacancy_requirements: str = "",
    user_profession: str = "",
) -> MatchResult | None:
    """
    Отключён по новой архитектуре: возвращаем None, чтобы абсолютно все вакансии
    оценивались напрямую языковой моделью без категоричного отсева по шаблонам.
    """
    return None


DIRECT_MATCH_PROMPT = """
Ты — опытный HR-директор и карьерный эксперт. Твоя задача — целостно проанализировать резюме кандидата и описание вакансии, сопоставить их и выставить точный процент соответствия (match_percentage от 0 до 100).

ЦЕЛЕВОЕ НАПРАВЛЕНИЕ ПОИСКА КАНДИДАТА: {user_profession}

РЕЗЮМЕ КАНДИДАТА:
\"\"\"{resume_text}\"\"\"

ВАКАНСИЯ:
\"\"\"{vacancy_text}\"\"\"

ПРИНЦИПЫ ОЦЕНКИ (ОБЯЗАТЕЛЬНО К ИСПОЛНЕНИЮ):
1. ЦЕЛОСТНЫЙ АНАЛИЗ РЕЗЮМЕ:
   - Изучай не только блок «Навыки», но и разделы «Обо мне», «Опыт работы», «Проекты» и «Образование».
   - Понимай иерархию навыков: владение конкретным инструментом автоматически закрывает более общее требование (например, знание PostgreSQL/SQLite означает владение SQL и базами данных; опыт с React/Pug закрывает вёрстку и Frontend; опыт запуска продуктов и корпоративных продаж закрывает коммерческие компетенции B2B).

2. УЧЁТ СМЕЖНЫХ СПЕЦИАЛЬНОСТЕЙ И ПЕРЕНОСИМОГО ОПЫТА:
   - Если вакансия относится к смежной специальности или другой сфере бизнеса, оценивай переносимые компетенции (transferable skills).
   - Например: руководитель ИТ-отдела или технический директор обладает сильным управленческим, стратегическим и продуктовым опытом, поэтому на позицию коммерческого директора, директора по развитию или руководителя смежного департамента он должен получить достойный процент за управленческий и бизнес-опыт (например, 55–75%), а не 0%.
   - То же касается смежных технических, аналитических и инженерных ролей (например, разработчик <-> аналитик данных <-> инженер <-> системный администратор).

3. ВЗВЕШЕННОЕ ОТНОШЕНИЕ К ОБЯЗАТЕЛЬНЫМ ТРЕБОВАНИЯМ (БЕЗ КАТЕГОРИЧНОСТИ):
   - НЕ ставь 0% из-за несовпадения одного или нескольких обязательных требований (например, нехватки лет опыта, другого грейда, отсутствия профильного диплома, незнания конкретного фреймворка или иностранного языка).
   - Оценивай каждое требование по его реальному весу: если кандидат не проходит по какому-то обязательному критерию, пропорционально снизь итоговый процент (например, на 10–30% в зависимости от критичности), но обязательно начисли баллы за те навыки и опыт, которые у него есть.
   - Оценка 0–10% ставится ТОЛЬКО при полном отсутствии любых точек соприкосновения (например, IT-специалист на вакансию повара, хирурга или водителя спецтехники).

ВЕРНИ ОТВЕТ СТРОГО В ФОРМАТЕ ЧИСТОГО JSON:
{{
  "match_percentage": 75,
  "matched_strengths": ["совпавший или смежный навык 1", "навык 2"],
  "missing_skills": ["недостающее требование 1", "недостающее требование 2"],
  "summary": "Краткое пояснение в одно предложение, за счёт чего выставлен такой процент"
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

    # Резервное извлечение процента регулярным выражением, если модель нарушила синтаксис JSON
    pct_match = re.search(r'"?match_percentage"?\s*:\s*(\d{1,3})', cleaned)
    if pct_match:
        return {
            "match_percentage": int(pct_match.group(1)),
            "matched_strengths": [],
            "missing_skills": [],
            "summary": "Оценка рассчитана моделью",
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
            "summary": "Клиент GigaChat не настроен",
        }

    cleaned_resume = _preprocess_resume_text(resume_text)
    safe_resume = cleaned_resume if cleaned_resume else "РЕЗЮМЕ ПУСТОЕ. ОПЫТА И НАВЫКОВ НЕТ."

    prompt = DIRECT_MATCH_PROMPT.format(
        user_profession=user_profession or "Не указано (определи по резюме)",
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
                                "Ты объективный HR-аналитик, оценивающий резюме с учётом смежных специальностей "
                                "и веса требований. Отвечай исключительно валидным JSON."
                            ),
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.1,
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
    """Форматирует прямой ответ языковой модели в объект MatchResult для бота и БД."""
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
    summary = str(data.get("summary", "")).strip()

    # Формируем информативное поле анализа навыков для карточки вакансии
    if percentage >= 90 and not missing:
        details_text = "Полное соответствие требованиям и компетенциям"
    elif missing and matched:
        details_text = f"Не хватает: {', '.join(missing[:4])} | Учтено: {', '.join(matched[:3])}"
    elif missing:
        details_text = f"Не хватает: {', '.join(missing[:4])}"
    elif matched:
        details_text = f"Учтён опыт: {', '.join(matched[:4])}"
    elif summary:
        details_text = summary
    else:
        details_text = "Оценка сформирована ИИ на основе анализа резюме"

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
    """
    Полностью передаёт анализ вакансии и резюме языковой модели
    и возвращает рассчитанный моделью процент соответствия.
    """
    llm_data = _query_llm_direct_match(
        resume_text=resume_text,
        vacancy_text=vacancy_text,
        user_profession=user_profession,
    )
    return format_llm_match_result(llm_data)