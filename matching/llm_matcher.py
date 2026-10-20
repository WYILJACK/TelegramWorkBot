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
Ты — объективный межотраслевой HR-эксперт и карьерный аудитор. Твоя задача — проанализировать резюме кандидата и описание вакансии, оценить их совместимость и самостоятельно рассчитать точный итоговый процент совпадения (match_percentage от 0 до 100).

ЦЕЛЕВАЯ ПРОФЕССИЯ, КОТОРУЮ ИЩЕТ КАНДИДАТ: {user_profession}

<CANDIDATE_RESUME>
{resume_text}
</CANDIDATE_RESUME>

<JOB_VACANCY>
{vacancy_text}
</JOB_VACANCY>

УНИВЕРСАЛЬНЫЕ ПРАВИЛА ПРОФЕССИОНАЛЬНОГО АНАЛИЗА (ДЛЯ ВСЕХ ОТРАСЛЕЙ И ПРОФЕССИЙ):

1. СТРОГОЕ РАЗДЕЛЕНИЕ ФАКТОВ РЕЗЮМЕ И ТРЕБОВАНИЙ ВАКАНСИИ (БЕЗ ГАЛЛЮЦИНАЦИЙ):
   - Оценивай кандидата исключительно по тем фактам, навыкам и опыту, которые прямо указаны внутри блока <CANDIDATE_RESUME> или логически следуют из его профессиональной деятельности и образования. Категорически запрещено приписывать кандидату квалификации, допуски или опыт из текста <JOB_VACANCY>, если их нет в резюме.
   - Проверка иностранных языков: наличие в резюме профессиональных терминов, международных стандартов, латинских аббревиатур или названий профильного инструментария НЕ означает владение разговорным или письменным иностранным языком. Если знание конкретного иностранного языка явно не указано в <CANDIDATE_RESUME>, считай, что кандидат им не владеет.
   - Отсев нецелевых профессий: если основная суть вакансии (например, работа, построенная вокруг свободного владения иностранным языком, или деятельность в совершенно иной профессиональной сфере) кардинально расходится с целевой профессией кандидата («{user_profession}») и содержанием <CANDIDATE_RESUME>, такая вакансия является нецелевой и должна получить низкую оценку (не выше 10–20%), даже если работодатель готов рассматривать соискателей без опыта работы.

2. УНИВЕРСАЛЬНЫЙ УЧЁТ ОБРАЗОВАНИЯ И ФУНДАМЕНТАЛЬНОЙ ПОДГОТОВКИ:
   - Наличие высшего образования или обучение на старших/выпускных курсах ВУЗа (бакалавриат, специалитет, магистратура), а также профильное среднее профессиональное образование полностью закрывают общие требования вакансии к уровню образования в соответствующей и смежных сферах.
   - Учитывай реальную структуру образовательных программ: для многих узких прикладных задач не существует отдельных университетских специальностей. Фундаментальное профильное образование в сочетании с практическим опытом полностью перекрывает требования к образовательной базе для прикладных специальностей того же профиля.

3. ФУНКЦИОНАЛЬНАЯ ЭКВИВАЛЕНТНОСТЬ И СМЕЖНЫЕ КОМПЕТЕНЦИИ:
   - Оценивай навыки не по буквальному совпадению названий или брендов, а по их функциональному классу и сути выполняемых задач:
     * Инструментальная эквивалентность: уверенное владение одной профессиональной системой, программой, технологией, оборудованием или методикой внутри определённого функционального класса означает понимание общих принципов работы всего класса и позволяет быстро адаптироваться к аналогичному инструменту той же категории (засчитывай это как весомое смежное совпадение, а не как полное отсутствие навыка).
     * Иерархия компетенций: владение сложным специализированным навыком или опыт решения комплексных профессиональных задач автоматически подтверждает владение базовыми операциями, стандартами и основами данной дисциплины.
     * Межотраслевой перенос опыта: управленческие, организационные, аналитические, проектные и коммерческие компетенции (руководство коллективом, организация процессов, планирование, контроль показателей, запуск и развитие продуктов, взаимодействие с заказчиками, работа с документацией) универсальны и сохраняют высокий вес при переходе специалиста или руководителя в смежное направление либо другую отрасль.

4. ВЗВЕШЕННЫЙ РАСЧЁТ ПРОЦЕНТА И ОТСУТСТВИЕ НЕОБОСНОВАННЫХ НУЛЕЙ:
   - Не относись к обязательным требованиям категорично: недостаток требуемого стажа, более высокий должностной уровень вакансии или отсутствие части инструментов не обнуляют оценку, а снижают её пропорционально их значимости для работы.
   - Различие узкой специализации внутри одной макро-профессии: если вакансия относится к той же общей профессиональной области, что и профиль кандидата, но её ядро требует работы в совершенно иной узкоспециализированной системе, среде или узком профиле, которых нет в <CANDIDATE_RESUME>, начисляй умеренный базовый процент за профильное образование и общую фундаментальную подготовку (в диапазоне 25–45%), оставляя оценку ниже порога прохождения (60%).
   - Единообразие на кратких описаниях: даже если описание вакансии предельно короткое, учитывай совпадение по направлению деятельности, образованию и базовым компетенциям кандидата, не выставляя необоснованный 0%. Оценка 0% ставится только при полном отсутствии любых профессиональных, образовательных и функциональных точек соприкосновения.
   - Рассчитывай процент индивидуально и точно для каждой конкретной вакансии.

Сформируй ответ строго в формате чистого JSON:
{{
  "foreign_languages_in_resume": "какие разговорные иностранные языки явно указаны в <CANDIDATE_RESUME> (или 'не указаны')",
  "candidate_facts_summary": "кратко реальное образование, опыт и ключевые компетенции ТОЛЬКО из <CANDIDATE_RESUME>",
  "vacancy_core_summary": "главная суть должности и ключевые требования из <JOB_VACANCY>",
  "matched_strengths": ["реальный навык, образование или смежный опыт из резюме, применимый к вакансии"],
  "missing_skills": ["чего действительно не хватает кандидату с учётом функциональной эквивалентности навыков и образования"],
  "scoring_rationale": "краткое взвешенное обоснование итогового процента",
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