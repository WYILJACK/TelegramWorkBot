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


FOREIGN_LANG_PATTERNS = [
    (r"корейск\w*|korean", "Требуется корейский язык"),
    (r"китайск\w*|chinese", "Требуется китайский язык"),
    (r"японск\w*|japanese", "Требуется японский язык"),
    (
        r"английск\w*\s+язык|знани\w*\s+английск\w*|in\s+english|english\s+(?:b2|c1|c2|upper|advanced|fluent)",
        "Требуется знание английского языка",
    ),
    (
        r"(?:не\s+ниже|уров\w*)\s+(?:b2|c1|c2|upper-intermediate|advanced)",
        "Требуется иностранный язык B2+",
    ),
]


# ==============================================================================
# ЭТАП 3 (ПУНКТ 2): УНИВЕРСАЛЬНАЯ ОНТОЛОГИЯ ИЕРАРХИИ НАВЫКОВ
# Правило "Частное закрывает общее": если в резюме есть хотя бы один маркер из
# triggers, то любые требования в missing_skills, содержащие подстроки из covers,
# считаются выполненными и автоматически переносятся в matched_hard_skills.
# ==============================================================================
SKILL_IMPLICATION_ONTOLOGY = [
    {
        "name": "Реляционные и NoSQL СУБД -> Базы данных и SQL",
        "triggers": ["postgres", "postgresql", "mysql", "sqlite", "oracle", "ms sql", "clickhouse", "mongodb", "redis", "firebird", "pl/sql"],
        "covers": ["sql", "баз данных", "базы данных", "реляционн", "субд", "написание запросов", "хранение данных"],
    },
    {
        "name": "Frontend-фреймворки и препроцессоры -> Вёрстка и базовый Web",
        "triggers": ["react", "vue", "angular", "next.js", "nuxt", "pug", "sass", "scss", "html5", "css3", "d3", "javascript"],
        "covers": ["html", "css", "верстк", "вёрстк", "javascript", "js", "адаптивн", "кроссбраузерн", "dom", "фронтенд", "frontend", "веб-интерфейс"],
    },
    {
        "name": "Python Web / Bot фреймворки -> API, HTTP, Вебхуки и Асинхронность",
        "triggers": ["django", "fastapi", "flask", "aiogram", "aiohttp", "asyncio", "rest api", "drf"],
        "covers": ["python", "питон", "rest", "api", "вебхук", "webhook", "http", "json", "асинхронн", "asyncio", "клиент-сервер", "интеграц", "ботов"],
    },
    {
        "name": "Языки программирования -> ООП, Алгоритмы и Разработка ПО",
        "triggers": ["python", "c++", "с++", "javascript", "typescript", "c#", "java", "kotlin", "golang", "rust", "php"],
        "covers": ["ооп", "объектно-ориентирован", "алгоритм", "структуры данных", "программирован", "написание кода", "разработка по", "исходный код"],
    },
    {
        "name": "Data Science и Библиотеки аналитики -> Анализ данных, Статистика и Таблицы",
        "triggers": ["pandas", "numpy", "scipy", "scikit-learn", "pytorch", "tensorflow", "matplotlib", "plotly", "d3", "power bi", "tableau"],
        "covers": ["анализ данных", "обработка данных", "визуализац", "статистик", "математик", "аналитик", "большие данные", "структурирован", "выгрузк"],
    },
    {
        "name": "Системы контроля версий -> Командная разработка и Git",
        "triggers": ["git", "github", "gitlab", "bitbucket"],
        "covers": ["git", "контроля версий", "контроль версий", "vcs", "репозитор", "совместная разработка"],
    },
    {
        "name": "Контейнеризация и Linux -> Серверы, Деплой и Терминал",
        "triggers": ["docker", "kubernetes", "k8s", "linux", "ubuntu", "debian", "nginx", "bash", "ci/cd"],
        "covers": ["docker", "контейнеризац", "linux", "ос", "командная строка", "терминал", "развертыван", "развёртыван", "деплой", "серверн", "окружени"],
    },
    {
        "name": "Сетевая инфраструктура -> Администрирование, Сети и Оборудование",
        "triggers": ["маршрутизац", "коммутац", "подсет", "cisco", "packet tracer", "mikrotik", "сетевой инфраструктуры", "сетевых устройств"],
        "covers": ["сет", "lan", "wan", "tcp/ip", "настройка оборудования", "сетевое оборудование", "диагностик", "администрирован", "техническая поддержка", "пк", "оргтехник"],
    },
    {
        "name": "САПР и Инженерное ПО -> Чертежи, ЕСКД и Проектирование",
        "triggers": ["autocad", "автокад", "solidworks", "компас", "revit", "archicad", "t-flex", "scad", "лира", "inventor", "3ds max"],
        "covers": ["сапр", "cad", "чертеж", "чертёж", "ескд", "спдс", "проектирован", "3d", "моделирован", "конструкторск", "проектная документация", "рабочая документация", "чтение схем"],
    },
    {
        "name": "Промышленная автоматизация и Электроника -> АСУ ТП, КИПиА и Эксплуатация",
        "triggers": ["плк", "plc", "scada", "codesys", "tia portal", "step 7", "siemens", "кипиа", "асутп", "асу тп", "слаботочн", "скуд", "опс", "мультимедийн", "аудиооборудован"],
        "covers": ["автоматизац", "контроллер", "эксплуатац", "пусконалад", "пнр", "ремонт оборудования", "техническое обслуживание", "слаботочн", "электроник", "монтаж"],
    },
    {
        "name": "Офисные пакеты, CRM и Учёт -> Документооборот и ПК",
        "triggers": ["word", "excel", "powerpoint", "1с", "1c", "sap", "битрикс", "bitrix", "amocrm", "directum"],
        "covers": ["уверенный пользователь пк", "пользователь пк", "ms office", "офисные программы", "word", "excel", "электронные таблицы", "документооборот", "работа с документами"],
    },
]


# ==============================================================================
# ЭТАП 3 (ПУНКТ 3): МАТРИЦА МЕЖПРОФЕССИОНАЛЬНЫХ МОСТОВ (CROSS-FUNCTIONAL BRIDGES)
# Определяет переносимые компетенции между смежными ролями и отраслями,
# защищая кандидата от радикальных 0% при смене домена.
# ==============================================================================
CROSS_FUNCTIONAL_BRIDGES = [
    {
        "id": "executive_management",
        "name": "Управленческий и лидерский мост",
        "resume_markers": ["директор", "руководител", "начальник", "управлен", "лидерств", "формирование команд", "развитие команд", "стратегическ", "cto", "ceo", "head", "lead"],
        "min_resume_hits": 2,
        "vacancy_markers": ["директор", "руководител", "начальник", "управляющ", "head", "lead", "председател", "заведующ", "координатор", "менеджер проекта", "project manager"],
        "transferable_skill": "Управленческий опыт, формирование команд и контроль процессов",
        "min_floor": 48.0,
        "upgrade_role_to": "adjacent",
    },
    {
        "id": "commercial_product",
        "name": "Продуктово-коммерческий и B2B мост",
        "resume_markers": ["продаж", "коммерческ", "внедрен", "заказчик", "b2b", "продукт", "запустивш", "запуск", "развитие бизнеса", "переговор", "клиент"],
        "min_resume_hits": 2,
        "vacancy_markers": ["коммерческ", "продаж", "сбыт", "развити", "маркетинг", "клиент", "b2b", "product", "продукт", "аккаунт", "партнер"],
        "transferable_skill": "Запуск продуктов, B2B-взаимодействие и внедрение решений заказчикам",
        "min_floor": 55.0,
        "upgrade_role_to": "exact",
    },
    {
        "id": "software_data_qa",
        "name": "Программно-аналитический и IT-мост",
        "resume_markers": ["python", "c++", "javascript", "react", "postgresql", "sqlite", "pandas", "numpy", "aiogram", "git", "парсинг", "алгоритм"],
        "min_resume_hits": 3,
        "vacancy_markers": ["разработчик", "программист", "developer", "engineer", "аналитик", "analyst", "data", "тестировщ", "qa", "баз данных", "sql", "bi", "преподаватель", "интегратор", "it", "ит-"],
        "transferable_skill": "Разработка ПО, алгоритмическая база и работа с данными/СУБД",
        "min_floor": 38.0,
        "upgrade_role_to": "adjacent",
    },
    {
        "id": "network_hardware_service",
        "name": "Сетевой, инфраструктурный и сервисно-инженерный мост",
        "resume_markers": ["сетев", "маршрутизац", "коммутац", "подсет", "cisco", "оборудован", "администрирован", "linux", "инженер"],
        "min_resume_hits": 2,
        "vacancy_markers": ["сетев", "системный администратор", "сисадмин", "инженер", "сервисн", "техническ", "поддержк", "связ", "телеком", "слаботочн", "видеонаблюден", "скуд", "оборудован", "механик", "электронщ", "кипиа"],
        "transferable_skill": "Администрирование сетей и техническое обслуживание оборудования",
        "min_floor": 42.0,
        "upgrade_role_to": "adjacent",
    },
    {
        "id": "engineering_construction_production",
        "name": "Инженерно-проектный и производственно-технический мост",
        "resume_markers": ["проектиров", "конструктор", "технолог", "пто", "чертеж", "autocad", "компас", "solidworks", "ремонт", "эксплуатац", "монтаж", "электро"],
        "min_resume_hits": 2,
        "vacancy_markers": ["инженер", "конструктор", "проектировщ", "технолог", "пто", "сметчик", "эксплуатац", "налад", "испытан", "мастер", "производств", "строител", " снабжен", "качества"],
        "transferable_skill": "Инженерно-техническая подготовка и работа с технической документацией",
        "min_floor": 40.0,
        "upgrade_role_to": "adjacent",
    },
    {
        "id": "analytics_math_finance",
        "name": "Аналитическо-математический и экономический мост",
        "resume_markers": ["математик", "информатик", "pandas", "numpy", "excel", "аналитик", "статистик", "программная инженерия", "бд", "postgresql"],
        "min_resume_hits": 2,
        "vacancy_markers": ["аналитик", "планирован", "экономист", "финанс", "отчетност", "бизнес-процесс", "маркетолог", "исследовател", "прогнозирован", "расчет", "калькулятор"],
        "transferable_skill": "Математическая подготовка, системный анализ и обработка массивов данных",
        "min_floor": 35.0,
        "upgrade_role_to": "adjacent",
    },
    {
        "id": "web_digital_content",
        "name": "Web, Frontend и Digital мост",
        "resume_markers": ["html", "css", "javascript", "react", "pug", "верстк", "вёрстк", "веб", "сайт", "интерфейс"],
        "min_resume_hits": 2,
        "vacancy_markers": ["веб", "web", "frontend", "фронтенд", "сайт", "контент", "верстал", "дизайн", "маркетинг", "smm", "seo", "битрикс", "cms", "crm"],
        "transferable_skill": "Веб-технологии, вёрстка интерфейсов и работа с клиентской частью",
        "min_floor": 40.0,
        "upgrade_role_to": "adjacent",
    },
]


def _preprocess_resume_text(resume_text: str) -> str:
    """
    Очищает текст резюме после PDF-экстрактора от повторяющихся колонтитулов
    на разных страницах и сохраняет максимум полезного текста.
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
            k in low for k in ["телефон", "email", "ключевые навыки", "языки общения", "образование", "двгу", "+7"]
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
    Мягкий предварительный фильтр.
    Отсекает в 0% ТОЛЬКО объективно невыполнимые языковые барьеры (например, свободный корейский/китайский/японский/английский язык,
    если этого языка нет в резюме). Все остальные вакансии идут в гибкий расчёт.
    """
    r_low = (resume_text or "").lower()
    t_low = (vacancy_title or "").lower()
    req_low = (vacancy_requirements or "").lower()
    full_vac_low = f"{t_low} {req_low}"

    for pattern, reason in FOREIGN_LANG_PATTERNS:
        if re.search(pattern, full_vac_low):
            lang_word = pattern.split("|")[0].replace(r"\w*", "")[:6]
            if lang_word not in r_low and "english" not in r_low and "английск" not in r_low:
                return MatchResult(0, "НЕ ПОДХОДИТ", f"⛔ {reason}", False)

    return None


EXTRACT_PROMPT = """
Ты — старший HR-эксперт и карьерный консультант. Твоя задача — глубоко и гибко сопоставить резюме кандидата и вакансию.
Ты НЕ выставляешь итоговый процент — ты только структурируешь данные для математического солвера.

РЕЗЮМЕ КАНДИДАТА:
\"\"\"{resume_text}\"\"\"

ВАКАНСИЯ:
\"\"\"{vacancy_text}\"\"\"

ПРАВИЛА ГИБКОГО АНАЛИЗА:
1. ВНИМАТЕЛЬНО ИЗУЧИ ВЕСЬ ТЕКСТ РЕЗЮМЕ (ВКЛЮЧАЯ "ОБО МНЕ", "ОПЫТ", "ПРОЕКТЫ" И "ОБРАЗОВАНИЕ"):
   - Не ограничивайся разделом "Навыки"! Извлекай компетенции из описания должностей, проектов и достижений.

2. ОЦЕНКА РОЛИ И ФУНКЦИЙ (role_match_level):
   - "exact": прямое совпадение должности ИЛИ оба являются руководителями/директорами.
   - "adjacent": смежная роль, переход руководителя в другое направление (например, Технический директор -> Коммерческий директор / Руководитель отдела продаж), переход между смежными инженерными или IT-специальностями (например, Разработчик <-> Аналитик <-> Сетевой/Сервисный инженер).
   - "different": разные профессии, но есть частичное пересечение базовых компетенций (работа с техникой, документацией, расчётами, БД, клиентами).
   - "none": абсолютно несовместимый труд без единой точки соприкосновения (например, Программист/Директор -> Водитель погрузчика / Повар / Врач).

3. ОЦЕНКА СФЕРЫ (domain_match_level):
   - "same": та же профессиональная область.
   - "related": смежная отрасль или кросс-функциональная позиция.
   - "different": другая отрасль, но навыки кандидата частично переносимы.

4. ОЦЕНКА РАЗРЫВА В ОПЫТЕ (experience_gap):
   - "none": опыта достаточно (или разница до 1 года; у опытных специалистов/руководителей со стажем 5+ лет всегда "none").
   - "moderate": вакансия требует на 1-3 года больше опыта.
   - "severe": вакансия требует 5+ лет узкого стажа, а кандидат — новичок без опыта.

5. КАТЕГОРИИ НАВЫКОВ:
   - matched_hard_skills: все совпавшие профессиональные, технические, инженерные, управленческие или коммерческие навыки из резюме.
   - transferable_skills: смежные и переносимые сильные стороны кандидата из его опыта и образования, которые применимы на этой вакансии.
   - missing_skills: только те специфические требования вакансии, которых действительно нет в резюме.

ВЕРНИ ТОЛЬКО ВАЛИДНЫЙ JSON-ОБЪЕКТ (значения полей строго из разрешённых):
{{
  "role_match_level": "exact",
  "domain_match_level": "related",
  "experience_gap": "none",
  "matched_hard_skills": ["навык 1", "навык 2"],
  "transferable_skills": ["переносимый навык 1", "переносимый навык 2"],
  "missing_skills": ["недостающий навык 1"]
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
        return {
            "role_match_level": "adjacent",
            "domain_match_level": "related",
            "experience_gap": "none",
            "matched_hard_skills": ["Профильные компетенции"],
            "transferable_skills": [],
            "missing_skills": [],
        }

    cleaned_resume = _preprocess_resume_text(resume_text)
    safe_resume = cleaned_resume if cleaned_resume else "РЕЗЮМЕ ПУСТОЕ. ОПЫТА И НАВЫКОВ НЕТ."

    prompt = EXTRACT_PROMPT.format(
        resume_text=safe_resume[:4000],
        vacancy_text=vacancy_text[:3000],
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
                            content="Ты объективный HR-аналитик. Отвечай исключительно валидным JSON.",
                        ),
                        Messages(role=MessagesRole.USER, content=prompt),
                    ],
                    temperature=0.05,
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
                logger.warning(f"Ошибка вызова LLM: {e}")
                break

    return {"error_rate_limit": True}


def _apply_skill_implications(
    resume_lower: str,
    raw_hard: list[str],
    raw_missing: list[str],
) -> tuple[list[str], list[str]]:
    """
    Этап 3 (Пункт 2): Проверяет все 11 категорий из SKILL_IMPLICATION_ONTOLOGY.
    Если в резюме есть частный инструмент (например, React, PostgreSQL, Cisco, AutoCAD, Aiogram),
    то любые покрываемые им общие навыки автоматически удаляются из missing и переносятся в matched.
    Также проверяет прямое вхождение названия навыка в текст резюме.
    """
    active_covered_terms = set()
    for rule in SKILL_IMPLICATION_ONTOLOGY:
        if any(trigger in resume_lower for trigger in rule["triggers"]):
            active_covered_terms.update(rule["covers"])

    updated_hard = list(raw_hard)
    cleaned_missing = []

    for item in raw_missing:
        item_low = item.lower().strip()
        if not item_low:
            continue

        # 1. Прямое упоминание навыка в тексте резюме (например, C++, Python, Git, Excel)
        if len(item_low) >= 2 and re.search(rf"(?<!\w){re.escape(item_low)}(?!\w)", resume_lower):
            if item not in updated_hard:
                updated_hard.append(item)
            continue

        # 2. Покрытие через иерархию онтологии (частное в резюме закрывает общее в вакансии)
        if any(cov in item_low for cov in active_covered_terms):
            if item not in updated_hard:
                updated_hard.append(item)
            continue

        cleaned_missing.append(item)

    return updated_hard, cleaned_missing


def _detect_universal_domain_bridges(
    resume_lower: str,
    vacancy_title: str,
    vacancy_text: str,
) -> tuple[str | None, float, list[str]]:
    """
    Этап 3 (Пункт 3): Универсальный детектор межпрофессиональных мостов.
    Проверяет 7 кросс-функциональных кластеров (управление, коммерция/продукт,
    разработка/аналитика, сети/сервис, инженерия/производство, математика/финансы, веб/digital).
    Возвращает: (recommended_role_upgrade, max_floor_score, bridged_transferable_skills)
    """
    v_full_low = f"{vacancy_title} {vacancy_text}".lower()

    best_role_upgrade = None
    max_floor = 0.0
    bridged_skills = []

    role_rank = {"none": 0, "different": 1, "adjacent": 2, "exact": 3}

    for bridge in CROSS_FUNCTIONAL_BRIDGES:
        r_hits = sum(1 for m in bridge["resume_markers"] if m in resume_lower)
        if r_hits < bridge["min_resume_hits"]:
            continue

        v_hits = sum(1 for m in bridge["vacancy_markers"] if m in v_full_low)
        if v_hits >= 1:
            skill_label = bridge["transferable_skill"]
            if skill_label not in bridged_skills:
                bridged_skills.append(skill_label)

            if bridge["min_floor"] > max_floor:
                max_floor = bridge["min_floor"]

            target_up = bridge["upgrade_role_to"]
            if best_role_upgrade is None or role_rank.get(target_up, 0) > role_rank.get(best_role_upgrade, 0):
                best_role_upgrade = target_up

    # Если сработали одновременно и Управленческий, и Продуктово-коммерческий мост (кейс Директора -> Коммерческого директора)
    if len(bridged_skills) >= 2 and max_floor >= 48.0:
        max_floor = max(max_floor, 62.0)

    return best_role_upgrade, max_floor, bridged_skills


def calculate_match_solver(
    analysis: dict,
    resume_text: str = "",
    vacancy_title: str = "",
    vacancy_text: str = "",
    user_profession: str = "",
) -> MatchResult:
    """
    Этап 4: Отдельный математический солвер.
    Гибко вычисляет итоговый процент соответствия на основе:
    - Ролевой близости (RolePoints)
    - Отраслевой близости (DomainPoints)
    - Взвешенного соотношения прямых и переносимых навыков (SkillPoints)
    - Универсальной онтологии навыков и кросс-функциональных мостов
    """
    if analysis.get("error_rate_limit"):
        return MatchResult(
            percentage=-1,
            status="ОШИБКА_API",
            missing_skills="Временная перегрузка API GigaChat",
            is_match=False,
        )

    role_level = str(analysis.get("role_match_level", "different")).lower().strip()
    if role_level not in ("exact", "adjacent", "different", "none"):
        role_level = "adjacent"

    domain_level = str(analysis.get("domain_match_level", "different")).lower().strip()
    if domain_level not in ("same", "related", "different"):
        domain_level = "related"

    exp_gap = str(analysis.get("experience_gap", "none")).lower().strip()
    if exp_gap not in ("none", "moderate", "severe"):
        exp_gap = "none"

    raw_hard = [str(x).strip() for x in analysis.get("matched_hard_skills", []) if str(x).strip()]
    raw_trans = [str(x).strip() for x in analysis.get("transferable_skills", []) if str(x).strip()]
    raw_missing = [str(x).strip() for x in analysis.get("missing_skills", []) if str(x).strip()]

    r_lower = (resume_text or "").lower()

    # 1. Применяем универсальную онтологию иерархии навыков (Пункт 2)
    raw_hard, missing = _apply_skill_implications(r_lower, raw_hard, raw_missing)

    # 2. Проверяем универсальные межпрофессиональные мосты (Пункт 3)
    role_upgrade, bridge_floor, bridged_skills = _detect_universal_domain_bridges(
        r_lower, vacancy_title, vacancy_text
    )

    role_rank = {"none": 0, "different": 1, "adjacent": 2, "exact": 3}
    if role_upgrade and role_rank.get(role_upgrade, 0) > role_rank.get(role_level, 0):
        role_level = role_upgrade
        if domain_level == "different":
            domain_level = "related"

    for b_skill in bridged_skills:
        if b_skill not in raw_trans and b_skill not in raw_hard:
            raw_trans.append(b_skill)

    hard_count = len(raw_hard)
    trans_count = len(raw_trans)
    missing_count = len(missing)

    # 0% ставится ТОЛЬКО тогда, когда нет вообще никаких пересечений ни по LLM, ни по мостам
    if role_level == "none" and hard_count == 0 and trans_count == 0 and bridge_floor == 0.0:
        return MatchResult(
            percentage=0,
            status="НЕ ПОДХОДИТ",
            missing_skills="⛔ Полное несоответствие профиля и навыков",
            is_match=False,
        )

    # 3. Математический расчёт компонентов оценки:
    # А) Баллы за роль (до 30 баллов)
    role_points_map = {
        "exact": 30.0,
        "adjacent": 22.0,
        "different": 10.0,
        "none": 0.0,
    }
    role_points = role_points_map.get(role_level, 10.0)

    # Б) Баллы за отрасль (до 15 баллов)
    domain_points_map = {
        "same": 15.0,
        "related": 11.0,
        "different": 6.0,
    }
    domain_points = domain_points_map.get(domain_level, 6.0)

    # В) Баллы за баланс навыков (до 55 баллов)
    effective_matched = (hard_count * 1.0) + (trans_count * 0.75)
    total_weighted_pool = effective_matched + (missing_count * 0.85)

    if total_weighted_pool > 0:
        skill_ratio = effective_matched / total_weighted_pool
        skill_points = skill_ratio * 55.0
    else:
        skill_points = 35.0 if role_level in ("exact", "adjacent") else 15.0

    raw_score = role_points + domain_points + skill_points

    # Г) Мягкая корректировка на разрыв в опыте
    if exp_gap == "moderate":
        raw_score -= 10.0
    elif exp_gap == "severe":
        raw_score -= 22.0

    # Применяем гарантированный порог межпрофессионального моста (если мост сработал)
    if bridge_floor > 0:
        # Если у вакансии много узких недостающих навыков, слегка корректируем порог, но не обнуляем
        adjusted_floor = bridge_floor - min(15.0, missing_count * 3.0)
        raw_score = max(raw_score, adjusted_floor)

    percentage = int(round(raw_score))

    if missing_count > 0 and percentage >= 100:
        percentage = 95
    if missing_count == 0 and hard_count > 0 and role_level == "exact" and exp_gap == "none":
        percentage = 100

    percentage = max(0, min(100, percentage))

    # 4. Формирование прозрачного описания для карточки в Telegram
    if percentage == 100 or (missing_count == 0 and percentage >= 85):
        missing_text = "Полное соответствие стека и компетенций"
    elif percentage == 0:
        missing_text = "Полное несоответствие профиля"
    elif missing:
        prefix = f"Не хватает: {', '.join(missing[:4])}"
        if trans_count > 0:
            prefix += f" (Зачтено: {', '.join((raw_hard + raw_trans)[:2])})"
        missing_text = prefix
    else:
        if raw_hard or raw_trans:
            missing_text = f"Зачтён опыт: {', '.join((raw_hard + raw_trans)[:3])}"
        else:
            missing_text = "Частичное соответствие (смежный профиль)"

    is_match = percentage >= config.MATCH_THRESHOLD
    status = "ПОДХОДИТ" if is_match else "НЕ ПОДХОДИТ"

    return MatchResult(
        percentage=percentage,
        status=status,
        missing_skills=missing_text,
        is_match=is_match,
    )


def match_vacancy(
    resume_text: str,
    vacancy_text: str,
    vacancy_title: str = "",
    user_profession: str = "",
) -> MatchResult:
    # 1. Проверка только на жёсткие языковые барьеры
    pre_res = quick_pre_filter(resume_text, vacancy_title, vacancy_text, user_profession)
    if pre_res is not None:
        return pre_res

    # 2. Структурный анализ в GigaChat + расчёт в универсальном математическом солвере
    analysis = _query_llm_for_analysis(resume_text, vacancy_text)
    return calculate_match_solver(
        analysis,
        resume_text=resume_text,
        vacancy_title=vacancy_title,
        vacancy_text=vacancy_text,
        user_profession=user_profession,
    )