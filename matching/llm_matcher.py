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

_RESUME_CACHE: dict[int, str] = {}
_MATCH_CACHE: dict[str, dict] = {}
_MAX_CACHE_SIZE = 500


def get_giga_client() -> GigaChat | None:
    global _GIGA_CLIENT
    credentials = getattr(config, "GIGACHAT_CREDENTIALS", None)
    if not credentials:
        return None

    if _GIGA_CLIENT is None:
        model_name = str(getattr(config, "GIGACHAT_MODEL", "GigaChat") or "GigaChat").strip(' "\'')
        timeout_val = int(getattr(config, "REQUEST_TIMEOUT", 35) or 35)
        if "max" in model_name.lower() or "pro" in model_name.lower():
            timeout_val = max(timeout_val, 40)

        _GIGA_CLIENT = GigaChat(
            credentials=credentials,
            scope=getattr(config, "GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            model=model_name,
            verify_ssl_certs=False,
            timeout=timeout_val,
        )
    return _GIGA_CLIENT


@dataclass
class MatchResult:
    percentage: int
    status: str
    missing_skills: str
    is_match: bool


def _preprocess_resume_text(resume_text: str) -> str:
    """Нормализует текст резюме с сохранением структуры разделов."""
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
    return None


DIRECT_MATCH_PROMPT = """
Ты — объективный, высококвалифицированный и здравомыслящий межотраслевой HR-аудитор. Твоя задача — провести квалификационный аудит совместимости резюме соискателя и требований вакансии в ЛЮБОЙ сфере деятельности и рассчитать точный итоговый процент совпадения (match_percentage от 0 до 100).

ЦЕЛЕВАЯ ПРОФЕССИЯ: {user_profession}

<CANDIDATE_RESUME>
{resume_text}
</CANDIDATE_RESUME>

<JOB_VACANCY>
{vacancy_text}
</JOB_VACANCY>

УНИВЕРСАЛЬНЫЕ ПРАВИЛА АУДИТА (ДЛЯ ВСЕХ ОТРАСЛЕЙ):

1. ЕДИНОЕ ПРОСТРАНСТВО РЕЗЮМЕ И ПРЕЗУМПЦИЯ БЛАГОНАДЁЖНОСТИ:
   - Резюме анализируется как единый документ: любой навык, технология или квалификация, указанные в ЛЮБОМ месте резюме (в списке навыков, в блоке образования, в описании проектов или опыте), признаются подтверждёнными у кандидата.
   - ПРЕЗУМПЦИЯ БЛАГОНАДЁЖНОСТИ: кандидат априори считается дееспособным, законопослушным и не имеющим судимостей. Формальные требования вакансии («отсутствие судимости», «гражданство РФ/страны поиска») по умолчанию считаются выполненными и КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ к выносу в `missing_skills`.

2. ПРОФЕССИОНАЛЬНЫЙ ЗДРАВЫЙ СМЫСЛ И ПОГЛОЩЕНИЕ ЭЛЕМЕНТАРНЫХ ОПЕРАЦИЙ:
   - Кандидат, ищущий работу по определённой профессии логически и имплицитно владеет базовыми операциями своей сферы:
     * Инженер / разработчик / IT-специалист по умолчанию умеет устанавливать ПО, пользоваться ОС, настраивать рабочее место и диагностировать типовые неполадки ПК;
     * Врач по умолчанию умеет проводить базовый осмотр и заполнять медкарту;
     * Бухгалтер умеет пользоваться оргтехникой и калькулятором;
     * Водитель умеет ориентироваться по навигатору и заправлять авто.
   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО объявлять недостающим навыком элементарные вспомогательные действия (например: «установка ПО», «пользование компьютером», «работа с оргтехникой»), если соискатель имеет профильное инженерное или высшее образование либо релевантный технический опыт.

3. ПРЕДМЕТНЫЕ КЛАССЫ И ЭКВИВАЛЕНТНОСТЬ (ОБЩЕЕ <-> ЧАСТНОЕ):
   - Если вакансия называется по классу технологий или задач, а в резюме указан конкретный промышленный инструмент этого класса:
     * Модель ОБЯЗАНА занести данный конкретный инструмент из резюме в `matched_strengths` как прямое предметное совпадение.
     * Запрещено игнорировать этот инструмент только из-за того, что в вакансии перечислены другие СУБД или смежные языки. Начисляй за него полновесный профильный балл.

4. РАЗГРАНИЧЕНИЕ ВХОДНОГО ЦЕНЗА И ВНУТРЕННИХ ПРОЦЕДУР РАБОТОДАТЕЛЯ:
   - Входной ценз соискателя: то, что кандидат обязан предоставить на входе (профильные навыки, стаж, служба в ВС / военный билет, категория прав, личный автомобиль для разъездов).
   - Внутренние процедуры работодателя: то, что организация оформляет или предоставляет сама (оформление допуска к гос. тайне, обучение за счёт работодателя, медосмотр, предоставление спецодежды). Если в вакансии написано «оформляется...», «обучаем...», «предоставляется...», это НЕ дефицит кандидата и в `missing_skills` не заносится.

5. ИЕРАРХИЯ ОБРАЗОВАНИЯ:
   - Высшее образование или обучение в ВУЗе в резюме автоматически и полностью закрывает требование к среднему профессиональному (СПО, техникум, колледж). Упоминать СПО в `missing_skills` запрещено.

6. СТАЖ:
   - Если указано «Без опыта» или стаж не упомянут — требование к стажу закрыто, в `missing_skills` не включать.
   - При нехватке опыта снижай балл только в рамках критерия стажа, не обнуляя совпавшие ключевые навыки.

7. КОНТЕКСТНАЯ ПОЛНОТА ФОРМУЛИРОВОК:
   - Каждый пункт должен быть осмысленным (от 3 до 7 слов). Никаких одиночных слов-обрывков («Windows», «ПК», «Сеть», «Документы»). Указывай характер задачи: «Администрирование серверных ОС Windows», «Настройка сетевого оборудования».

8. ТОЧНЫЙ НЕКРУГЛОЙ РАСЧЁТ `match_percentage`:
   - Сложи 4 числа в поле `calc` (в сумме до 100 баллов):
     1) Базовая подготовка, сфера и профильное образование: от 0 до 19 баллов.
     2) Ключевые предметные обязанности и целевые навыки должности (включая соответствие инструментов классу вакансии): от 0 до 43 баллов.
     3) Сопутствующие профессиональные компетенции и подтверждённые условия: от 0 до 21 балла.
     4) Соответствие требуемому стажу работы: от 0 до 17 баллов.
   - Итоговое число `match_percentage` ОБЯЗАНО равняться точной сумме этих 4 чисел.
   - Запрещено использовать шаблонные круглые числа (10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95). Подбирай слагаемые так, чтобы сумма заканчивалась на 1, 2, 3, 4, 6, 7, 8 или 9. 0 ставится только при абсолютно чужой отрасли.

ВАЖНО ДЛЯ JSON: используй только кавычки-ёлочки «...» или одинарные кавычки внутри строк текста, двойные кавычки (") запрещены. Списки `matched_strengths` и `missing_skills` взаимоисключающие.

Сформируй ответ:
{{
  "matched_strengths": ["осмысленно: закрытое требование или компетенция с контекстом задачи из резюме (3-7 слов)"],
  "missing_skills": ["осмысленно: действительно отсутствующее входное требование с контекстом задачи (3-7 слов)"],
  "calc": "A+B+C+D",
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
            data = json.loads(json_str)
        except json.JSONDecodeError:
            fixed_str = json_str.replace("'", '"')
            fixed_str = re.sub(r",\s*([\]}])", r"\1", fixed_str)
            try:
                data = json.loads(fixed_str)
            except json.JSONDecodeError:
                data = None

        if data and isinstance(data, dict):
            calc_str = str(data.get("calc") or "")
            calc_nums = [int(n) for n in re.findall(r"\b\d{1,2}\b", calc_str)]
            if len(calc_nums) == 4:
                sum_calc = sum(calc_nums)
                if 0 <= sum_calc <= 100:
                    data["match_percentage"] = sum_calc

            pct = int(data.get("match_percentage") or 0)
            if pct in (10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95):
                data["match_percentage"] = max(1, min(99, pct + 2))
            return data

    pct_match = re.search(r'"?match_percentage"?\s*:\s*(\d{1,3})', cleaned)
    if pct_match:
        pct_val = int(pct_match.group(1))
        if pct_val in (10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95):
            pct_val = max(1, min(99, pct_val + 2))
        return {
            "match_percentage": pct_val,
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
        f"{user_profession}|{safe_resume[:2500]}|{full_vacancy_text[:2500]}".encode("utf-8", errors="ignore")
    ).hexdigest()
    if cache_key in _MATCH_CACHE:
        return _MATCH_CACHE[cache_key]

    prompt = DIRECT_MATCH_PROMPT.format(
        user_profession=user_profession or "Определи по резюме кандидата",
        resume_text=safe_resume[:4500],
        vacancy_text=full_vacancy_text[:4000],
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
                                "Ты профессиональный межотраслевой HR-аудитор. Применяй профессиональный здравый смысл, "
                                "презумпцию благонадёжности соискателя и обязательно учитывай соответствие конкретных навыков "
                                "предметному классу вакансии. Отвечай строго валидным JSON."
                            ),
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.1,
                    max_tokens=650,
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
    """Берёт проверенный моделью JSON и преобразует его в объект MatchResult."""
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
        missing_str = ", ".join(missing[:5])
    else:
        missing_str = "не выявлено"

    matched_str = ", ".join(matched[:5]) if matched else "нет прямых пересечений с требованиями"

    details_text = f"Не хватает: {missing_str} | Учтено: {matched_str}"

    threshold = int(getattr(config, "MATCH_THRESHOLD", 60) or 60)
    is_match = percentage >= threshold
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
    """Полностью делегирует анализ и скоринг языковой модели."""
    llm_data = _query_llm_direct_match(
        resume_text=resume_text,
        vacancy_text=vacancy_text,
        vacancy_title=vacancy_title,
        user_profession=user_profession,
    )
    return format_llm_match_result(llm_data)