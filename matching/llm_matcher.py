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
    """Убирает лишние пустые строки и дублирующиеся номера страниц из текста резюме."""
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
    """Пре-фильтр отключён: вся оценка полностью выполняется языковой моделью."""
    return None


DIRECT_MATCH_PROMPT = """
Ты — объективный Senior HR-эксперт и карьерный аналитик. Твоя задача — глубоко проанализировать резюме кандидата и описание вакансии, сопоставить их и самостоятельно рассчитать точный итоговый процент соответствия (match_percentage).

ЦЕЛЕВАЯ ПРОФЕССИЯ, КОТОРУЮ ИЩЕТ КАНДИДАТ: {user_profession}

РЕЗЮМЕ КАНДИДАТА:
\"\"\"{resume_text}\"\"\"

ВАКАНСИЯ:
\"\"\"{vacancy_text}\"\"\"

ПРАВИЛА ПРОФЕССИОНАЛЬНОГО АНАЛИЗА (ВЫПОЛНЯТЬ СТРОГО):

1. СТРОГОЕ РАЗДЕЛЕНИЕ ФАКТОВ РЕЗЮМЕ И ТРЕБОВАНИЙ ВАКАНСИИ (БЕЗ ВЫДУМЫВАНИЯ НАВЫКОВ):
   - Прежде чем делать выводы, зафиксируй в поле `candidate_resume_inventory` только те навыки, языки, опыт и образование, которые реально написаны в блоке «РЕЗЮМЕ КАНДИДАТА».
   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО приписывать кандидату в `matched_strengths` требования из текста вакансии (например: владение иностранными языками, знание узких платформ, опыт на других должностях), если их нет в самом резюме!

2. АДЕКВАТНЫЙ УЧЁТ ОБРАЗОВАНИЯ (ДЛЯ ВСЕХ СПЕЦИАЛЬНОСТЕЙ):
   - Наличие высшего образования в резюме (включая обучение на старших курсах ВУЗа — бакалавриат, специалитет, магистратура) ПОЛНОСТЬЮ закрывает требования вакансии к наличию высшего, профильного или среднего профессионального образования в соответствующей макро-области (технической, инженерной, ИТ, экономической, гуманитарной и т.д.).
   - Помни, что в реальности не существует узких дипломов под бытовые или линейные задачи (например, «образование по ремонту техники» или «образование по настройке касс») — фундаментальное профильное образование (инженерное, техническое, ИТ и др.) перекрывает такие требования с запасом. Никогда не пиши в `missing_skills` отсутствие образования, если в резюме указан профильный ВУЗ.

3. УЧЁТ СМЕЖНЫХ НАВЫКОВ И ФУНКЦИОНАЛЬНОЙ ЭКВИВАЛЕНТНОСТИ (ДЛЯ ВСЕХ ОТРАСЛЕЙ):
   - Не сравнивай навыки механически по буквальному совпадению слов — оценивай их по функциональному классу и переносимости компетенций!
   - Если в вакансии указан один инструмент, технология или метод, а кандидат владеет аналогом из того же функционального класса (например: одна реляционная СУБД вместо другой; один фреймворк или САПР вместо аналогичного; одна учётная/CRM-система вместо другой; опыт настройки сетей и обслуживания аппаратного оборудования для задач системного администрирования или сервиса; опыт управления командами и проектами в одной сфере для руководящей позиции в другой сфере), засчитывай этот навык в `matched_strengths` как смежный эквивалент, закрывающий существенную часть требования.

4. КАЛИБРОВКА ИТОГОВОГО ПРОЦЕНТА (match_percentage):
   - Оценивай вклад каждого требования по его реальному весу для выполнения работы, не относясь к обязательным требованиям категорично (нехватка стажа или отдельных инструментов должна пропорционально снижать процент, а не обнулять его).
   - Если вакансия относится к совершенно чужой профессии, не связанной ни с целевым запросом кандидата ({user_profession}), ни с его резюме (например, требуется переводчик, специалист поддержки со свободным владением иностранным языком, бухгалтер или врач, а кандидат — профильный технический специалист/разработчик без этих компетенций), ключевое ядро вакансии не закрыто: итоговый процент должен быть низким, чтобы такая вакансия не предлагалась кандидату как подходящая.
   - Если вакансия относится к той же макро-сфере (даже если описание вакансии очень короткое, а основная платформа отличается — например, разработка на другой платформе вроде 1С/PHP/C# или смежная инженерная роль), НИКОГДА не ставь 0%: обязательно начисли заслуженный базовый процент за профильное образование, общую инженерную/алгоритмическую подготовку и пересекающиеся смежные навыки (работу с БД, API, кодом, документацией или техникой).
   - Оценка 0% ставится исключительно при полном отсутствии любых точек соприкосновения в навыках, образовании и ролях.
   - Избегай шаблонных округлённых чисел для разных вакансий: рассчитывай индивидуальный, точный процент на основе баланса сильных сторон и недостающих требований каждой конкретной вакансии.

Соблюдай строгий порядок полей в JSON: сначала инвентаризация резюме и разбор требований, и только в самом последнем поле — вычисленный тобой `match_percentage`.
ВЕРНИ ОТВЕТ СТРОГО В ФОРМАТЕ ЧИСТОГО ВАЛИДНОГО JSON (без markdown-обёрток и лишнего текста):
{{
  "candidate_resume_inventory": "краткий перечень реального образования, опыта и навыков строго из резюме кандидата",
  "vacancy_core_analysis": "суть должности вакансии и её ключевые требования с их весом",
  "matched_strengths": ["реальный навык или образование из резюме (включая смежные эквиваленты) и что именно он закрывает в вакансии"],
  "missing_skills": ["чего объективно не хватает кандидату с учётом смежных навыков и образования"],
  "weighing_explanation": "пошаговое обоснование того, как взвешены совпадения и пробелы при расчёте итогового процента",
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
            "weighing_explanation": "Оценка рассчитана языковой моделью",
        }

    raise ValueError(f"Не удалось распарсить JSON из ответа LLM: {raw_text[:200]}")


def _query_llm_direct_match(resume_text: str, vacancy_text: str, user_profession: str = "") -> dict:
    global _LAST_REQUEST_TIME
    giga = get_giga_client()
    if not giga:
        return {
            "match_percentage": 0,
            "matched_strengths": [],
            "missing_skills": ["Клиент GigaChat не настроен"],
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
                                "Ты экспертная система HR-оценки. Ты самостоятельно анализируешь резюме и вакансию, "
                                "учитываешь образование и функциональную эквивалентность смежных навыков, не приписываешь "
                                "кандидату отсутствующих в резюме компетенций и выдаёшь точный процент совпадения в JSON."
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
    """Берёт готовый процент и списки напрямую из ответа LLM без программных переопределений."""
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
    explanation = str(data.get("weighing_explanation") or "").strip()

    if percentage >= 90 and not missing:
        details_text = "Полное соответствие требованиям и компетенциям"
    elif missing and matched:
        details_text = f"Не хватает: {', '.join(missing[:3])} | Учтено: {', '.join(matched[:3])}"
    elif missing:
        details_text = f"Не хватает: {', '.join(missing[:4])}"
    elif matched:
        details_text = f"Учтено: {', '.join(matched[:4])}"
    elif explanation:
        details_text = explanation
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
    """Полностью делегирует оценку совместимости языковой модели GigaChat."""
    llm_data = _query_llm_direct_match(
        resume_text=resume_text,
        vacancy_text=vacancy_text,
        user_profession=user_profession,
    )
    return format_llm_match_result(llm_data)