-- Схема БД для хранения вакансий (этап 2).
-- Выполняется автоматически при старте программы (см. db/repository.py:init_db()),
-- поэтому вручную запускать не обязательно — но можно, если хочешь посмотреть
-- на неё в pgAdmin/psql до первого запуска main.py.

CREATE TABLE IF NOT EXISTS vacancies (
    id              BIGSERIAL PRIMARY KEY,

    -- Кто нашёл вакансию и её id на сайте-источнике — вместе уникальная пара,
    -- это и есть дедупликация ("уже видели / не видели").
    source          TEXT NOT NULL,
    external_id     TEXT NOT NULL,

    -- Основные поля — заполняются на этапе 1 (парсинг).
    title           TEXT NOT NULL,
    company         TEXT NOT NULL,
    salary          TEXT NOT NULL,
    requirements    TEXT NOT NULL DEFAULT '',
    url             TEXT NOT NULL,
    published_at    TIMESTAMPTZ,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Сравнение с резюме — заполняется через Gemini API (matching/llm_matcher.py).
    match_percentage SMALLINT,
    match_status     TEXT,  -- 'подходит' | 'не хватает навыка'
    missing_skills   TEXT,  -- через запятую: чего не хватает в резюме под эту вакансию

    -- Для этапа 3 (Telegram) — чтобы не отправлять одно и то же уведомление
    -- дважды и отмечать, откликнулся ли пользователь.
    telegram_notified BOOLEAN NOT NULL DEFAULT FALSE,
    responded         BOOLEAN NOT NULL DEFAULT FALSE,

    UNIQUE (source, external_id)
);

-- Таблица могла быть создана до появления этого поля — добавляем безопасно,
-- если его ещё нет (для тех, у кого БД уже была инициализирована раньше).
ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS missing_skills TEXT;

-- Для быстрой выборки "последние вакансии" в боте
CREATE INDEX IF NOT EXISTS idx_vacancies_first_seen_at ON vacancies (first_seen_at DESC);
-- Для будущей выборки "что ещё не отправлено в Telegram"
CREATE INDEX IF NOT EXISTS idx_vacancies_not_notified ON vacancies (telegram_notified) WHERE NOT telegram_notified;