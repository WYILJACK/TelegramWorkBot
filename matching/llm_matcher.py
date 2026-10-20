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
    """Убирает только технические дубликаты номеров страниц из многостраничных PDF."""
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
    """Пре-фильтр отключён: весь анализ и расчёт процента выполняет сама LLM."""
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

ПРАВИЛА ПРОФЕССИОНАЛЬНОГО АНАЛИЗА (СОБЛЮДАТЬ СТРОГО):

1. СТРОГОЕ РАЗДЕЛЕНИЕ ФАКТОВ РЕЗЮМЕ И ТРЕБОВАНИЙ ВАКАНСИИ (БЕЗ ГАЛЛЮЦИНАЦИЙ):
   - Кандидат владеет ТОЛЬКО тем, что прямо написано внутри блока <CANDIDATE_RESUME> (или логически следует из его опыта и образования).
   - Никогда не приписывай кандидату навыки из блока <JOB_VACANCY>, если их нет в <CANDIDATE_RESUME>. Например: если в вакансии требуется знание иностранного языка (английского, корейского, китайского), платформы 1С, PHP, C# или опыт работы бухгалтером, а в <CANDIDATE_RESUME> об этом не написано — считать, что у кандидата этого навыка НЕТ.
   - Если вакансия готова рассматривать кандидатов «без опыта», но её ключевое требование — свободное владение иностранным языком или совершенно чужая специальность, которой нет в <CANDIDATE_RESUME> и которая не соответствует целевой профессии ({user_profession}), такая вакансия НЕ подходит кандидату и должна получить низкий процент.

2. ПРАВИЛЬНЫЙ УЧЁТ ОБРАЗОВАНИЯ (ДЛЯ ЛЮБЫХ СПЕЦИАЛЬНОСТЕЙ):
   - Внимательно проверь раздел образования в <CANDIDATE_RESUME>. Обучение в университете/институте (включая старшие курсы, например «Бакалавр 4 курс») по профильному направлению (инженерному, техническому, ИТ, математическому, экономическому и т.д.) ПОЛНОСТЬЮ ЗАКРЫВАЕТ требования вакансии к наличию высшего, профильного или среднего профессионального образования в этой и смежных сферах.
   - Не выдумывай несуществующих дипломов под узкие прикладные задачи (например, не бывает «высшего образования по ремонту бытовой техники» или «образования по обслуживанию касс») — фундаментальное техническое/профильное образование и практический опыт работы с техникой полностью перекрывают такие требования.

3. УЧЁТ СМЕЖНЫХ И ФУНКЦИОНАЛЬНО ЭКВИВАЛЕНТНЫХ НАВЫКОВ (ВО ВСЕХ ОТРАСЛЯХ):
   - Оценивай навыки не по буквальному совпадению слов, а по сути и функциональному классу инструмента или компетенции!
   - Если кандидат владеет инструментом/методом из того же класса, что требуется в вакансии, засчитывай это как сильное смежное совпадение, а не как полное отсутствие навыка:
     * В работе с данными и ИТ: владение одной реляционной СУБД (например, PostgreSQL или SQLite) означает знание SQL и принципов работы других реляционных СУБД (MySQL, MS SQL); опыт создания клиент-серверных приложений, ботов и REST API означает понимание веб-сервисов и интеграций; опыт администрирования сетей и обслуживания оборудования переносится на задачи системного администрирования, техподдержки и ремонта техники.
     * В инженерии, аналитике, финансах и маркетинге: владение одной профильной системой (САПР, BI, CRM, ЭДО, аналитические библиотеки) переносится на аналогичные системы того же класса.
     * В управлении и бизнесе: опыт руководства командами, управления проектами, запуска продуктов и корпоративных продаж универсален и имеет высокий вес при переходе руководителя в смежный отдел или другую отрасль (например, технический директор / директор института -> коммерческий директор / руководитель департамента).

4. ВЗВЕШЕННЫЙ РАСЧЁТ ПРОЦЕНТА И ОТСУТСТВИЕ НЕОБОСНОВАННЫХ НУЛЕЙ:
   - Не относись к обязательным требованиям категорично: нехватка лет стажа, более высокий грейд вакансии или отсутствие части инструментов не обнуляют оценку, а снижают её пропорционально их весу.
   - Единообразие на коротких вакансиях: даже если описание вакансии состоит всего из одной строки (например, требуется только «Программист 1С» или «PHP-разработчик»), но сама сфера смежна с профилем кандидата (у него есть профильное ИТ-образование, алгоритмическая база и опыт программирования на других языках), НЕ ставь 0% — начисли базовый процент за общую инженерно-программистскую базу и образование (но ниже порога прохождения, так как основной стек чужой).
   - Оценка 0% ставится ТОЛЬКО при полном отсутствии любых точек соприкосновения между резюме и вакансией.
   - Рассчитывай процент индивидуально и точно для каждой вакансии (избегай повторения одного и того же шаблонного числа для разных вакансий).

Сформируй ответ строго по шагам в формате чистого JSON (сначала зафиксируй реальные факты из резюме, затем сопоставь их с вакансией и в самом конце выведи рассчитанный match_percentage):
{{
  "candidate_facts_summary": "перечисли ТОЛЬКО реальные факты из <CANDIDATE_RESUME>: образование, реальный опыт, языки и стек",
  "vacancy_core_summary": "главная суть должности и ключевые требования из <JOB_VACANCY>",
  "matched_strengths": ["реальный навык/образование/смежный опыт из резюме, который подходит к вакансии"],
  "missing_skills": ["чего действительно не хватает кандидату с учётом смежных навыков и образования"],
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
                                "Ты точный и объективный HR-аудитор. Опирайся строго на факты из <CANDIDATE_RESUME>, "
                                "учитывай профильное образование и функциональную эквивалентность смежных навыков, "
                                "и самостоятельно вычисляй взвешенный match_percentage. Отвечай только валидным JSON."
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
    """Берёт готовый процент и списки напрямую из ответа GigaChat без пересчётов в коде."""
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