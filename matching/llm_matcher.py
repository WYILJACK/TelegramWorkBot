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
    сохраняя максимум полезной информации об опыте, проектах и навыках.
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
    Отключён: вся оценка выполняется языковой моделью.
    """
    return None


DIRECT_MATCH_PROMPT = """
Ты — строгий, объективный Senior HR-аудитор и технический эксперт. Твоя задача — детально сопоставить резюме кандидата с вакансией и вычислить точный, нешаблонный процент соответствия.

ЦЕЛЕВОЕ НАПРАВЛЕНИЕ ПОИСКА КАНДИДАТА: {user_profession}

РЕЗЮМЕ КАНДИДАТА:
\"\"\"{resume_text}\"\"\"

ВАКАНСИЯ:
\"\"\"{vacancy_text}\"\"\"

АЛГОРИТМ И ПРАВИЛА ОЦЕНКИ:
1. ОПРЕДЕЛИ ЯДРО ВАКАНСИИ (Core Requirements, вес 60% от оценки) И ВТОРОСТЕПЕННЫЕ ТРЕБОВАНИЯ (вес 40%):
   - Ядро вакансии — это главная технология, платформа или функция, без которой работа невозможна.
   - Иерархия навыков: конкретный инструмент закрывает общее понятие (знание PostgreSQL/SQLite автоматически означает владение SQL и реляционными БД; опыт с React/HTML/CSS/Pug закрывает веб-вёрстку и фронтенд; опыт руководства людьми и запуска продуктов закрывает общие управленческие требования).

2. ПРАВИЛО СМЕЖНЫХ СПЕЦИАЛЬНОСТЕЙ И ЧУЖИХ ТЕХНИЧЕСКИХ ЭКОСИСТЕМ (КРИТИЧЕСКИ ВАЖНО):
   - УПРАВЛЕНИЕ И БИЗНЕС: Управленческий опыт (Директор, CTO, Руководитель отдела, Team Lead), продуктовый опыт и B2B-продажи универсальны. Если руководитель из ИТ претендует на роль Коммерческого директора, Директора по развитию или Руководителя смежного отдела — его управленческие и коммерческие навыки переносятся напрямую (оценка в диапазоне 55–80% в зависимости от деталей).
   - СМЕЖНЫЕ РОЛИ В ОДНОМ СТЕКЕ: Если кандидат знает Python, SQL, Linux и сети, то вакансии Python-разработчика, Инженера-программиста, Сетевого/Сервисного инженера, Системного администратора или Аналитика данных на Python являются для него близкими или смежными (оценка 55–95% по числу совпавших требований).
   - ЧУЖАЯ ТЕХНОЛОГИЧЕСКАЯ ПЛАТФОРМА (1С, Битрикс, C#/.NET, PHP, Java, Swift, Бухгалтерия): Если ядро вакансии — это разработка или администрирование на узкой платформе, которой ВООБЩЕ НЕТ в резюме кандидата (например, вакансия «Программист 1С», «Консультант 1С», «Интегратор Битрикс24», «C#/.NET-разработчик», «PHP-разработчик», а кандидат пишет только на Python/C++/JS/React), то общие навыки программирования и БД дают ТОЛЬКО базовый смежный процент за алгоритмическую базу — СТРОГО ОТ 15% ДО 38%! Запрещено ставить вакансиям 1С, C# или PHP оценку выше 40%, если этих технологий нет в резюме кандидата!

3. ВЗВЕШЕННЫЙ УЧЁТ ОБЯЗАТЕЛЬНЫХ ТРЕБОВАНИЙ И ГРЕЙДА:
   - Не ставь 0%, если есть хотя бы минимальные переносимые навыки (0–10% ставится только для абсолютно несвязанных профессий вроде врача, повара или водителя).
   - Если стек совпадает, но кандидату не хватает коммерческого стажа (например, кандидат Junior с опытом 1 год, а вакансия ищет Middle/Ведущего со стажем от 3 лет) или не хватает 1–2 фреймворков из списка — вычти пропорциональный вес (например, 15–30 баллов), но не обнуляй оценку.
   - ЗАПРЕЩЕНО выдавать одинаковые шаблонные числа (вроде 75 или 25 для всех подряд). Рассчитывай точное число (например: 18, 27, 34, 46, 63, 72, 84, 93) строго по доле выполненных требований конкретной вакансии!

СНАЧАЛА заполни аналитические списки и рассуждение, и ТОЛЬКО В САМОМ КОНЦЕ выведи итоговое число match_percentage.
ВЕРНИ ОТВЕТ СТРОГО В ФОРМАТЕ ЧИСТОГО JSON (без комментариев и без markdown-разметки):
{{
  "vacancy_core_domain": "краткое описание ядра вакансии",
  "matched_strengths": ["конкретный совпавший или переносимый навык 1", "навык 2"],
  "missing_skills": ["чего конкретно не хватает кандидату 1", "требование 2"],
  "reasoning_and_weights": "краткий расчёт: насколько закрыто ядро вакансии и за что снижены или начислены баллы",
  "match_percentage": <целое_число_от_0_до_100>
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
            "reasoning_and_weights": "Оценка рассчитана моделью",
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
            "reasoning_and_weights": "Клиент GigaChat не настроен",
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
                                "Ты объективный технический и HR-аудитор. "
                                "Сначала выпиши совпавшие и недостающие требования, взвесь ядро вакансии, "
                                "и только в конце вычисли точный нешаблонный match_percentage. "
                                "Отвечай исключительно валидным JSON."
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
    """Форматирует ответ языковой модели в объект MatchResult."""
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
    reasoning = str(data.get("reasoning_and_weights") or data.get("summary") or "").strip()

    if percentage >= 90 and not missing:
        details_text = "Полное соответствие требованиям и компетенциям"
    elif missing and matched:
        details_text = f"Не хватает: {', '.join(missing[:4])} | Учтено: {', '.join(matched[:3])}"
    elif missing:
        details_text = f"Не хватает: {', '.join(missing[:4])}"
    elif matched:
        details_text = f"Учтён опыт: {', '.join(matched[:4])}"
    elif reasoning:
        details_text = reasoning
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
    Передаёт анализ вакансии и резюме языковой модели (Chain-of-Thought в JSON)
    и возвращает рассчитанный моделью процент соответствия.
    """
    llm_data = _query_llm_direct_match(
        resume_text=resume_text,
        vacancy_text=vacancy_text,
        user_profession=user_profession,
    )
    return format_llm_match_result(llm_data)