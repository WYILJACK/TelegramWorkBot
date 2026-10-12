import json
import logging
from dataclasses import dataclass
from typing import Optional, Dict
import psycopg
from psycopg.rows import dict_row

import config

logger = logging.getLogger(__name__)


@dataclass
class RawVacancy:
    source: str
    external_id: str
    title: str
    url: str
    company: str = ""
    salary: str = ""
    requirements: str = ""
    city: str = ""


class VacancyRepository:
    def __init__(self):
        self.db_url = config.DATABASE_URL

    def save_raw_vacancy(self, v: RawVacancy) -> tuple[int, bool]:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO vacancies (source, external_id, title, company, salary, requirements, url, city, first_seen_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (source, external_id) DO UPDATE 
                    SET title = EXCLUDED.title
                    RETURNING id, (xmax = 0) AS is_new;
                    """,
                    (
                        v.source,
                        v.external_id,
                        v.title,
                        v.company or "Не указана",
                        v.salary or "Не указана",
                        v.requirements or "",
                        v.url,
                        v.city or "",
                    ),
                )
                row = cur.fetchone()
                conn.commit()
                return row[0], row[1]

    def has_user_evaluated_by_external(self, user_id: int, source: str, external_id: str) -> bool:
        """Проверяет, оценивал ли данный пользователь вакансию по внешнему ID источника."""
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                    FROM user_vacancies uv
                             JOIN vacancies v ON v.id = uv.vacancy_id
                    WHERE uv.user_id = %s
                      AND LOWER(v.source) = LOWER(%s)
                      AND v.external_id = %s LIMIT 1;
                    """,
                    (user_id, source, str(external_id)),
                )
                return cur.fetchone() is not None

    def update_details(self, v: RawVacancy):
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE vacancies 
                    SET company = COALESCE(NULLIF(%s, ''), company),
                        salary = COALESCE(NULLIF(%s, ''), salary),
                        requirements = COALESCE(NULLIF(%s, ''), requirements),
                        city = COALESCE(NULLIF(%s, ''), city)
                    WHERE source = %s AND external_id = %s
                    """,
                    (v.company, v.salary, v.requirements, v.city, v.source, v.external_id),
                )
                conn.commit()

    def has_user_evaluated(self, user_id: int, vacancy_id: int) -> bool:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM user_vacancies WHERE user_id = %s AND vacancy_id = %s",
                    (user_id, vacancy_id),
                )
                return cur.fetchone() is not None

    def save_user_match(
        self,
        user_id: int,
        vacancy_id: int,
        percentage: int,
        status: str,
        missing_skills: str,
    ):
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_vacancies (user_id, vacancy_id, match_percentage, match_status, missing_skills, created_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (user_id, vacancy_id) DO UPDATE 
                    SET match_percentage = EXCLUDED.match_percentage,
                        match_status = EXCLUDED.match_status,
                        missing_skills = EXCLUDED.missing_skills;
                    """,
                    (user_id, vacancy_id, percentage, status, missing_skills),
                )
                conn.commit()

    # --- Сессии HeadHunter ---

    def save_hh_session(self, user_id: int, cookies: Dict[str, str], user_name: str = ""):
        cookies_json = json.dumps(cookies, ensure_ascii=False)
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_hh_sessions (user_id, cookies_json, user_name, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE 
                    SET cookies_json = EXCLUDED.cookies_json,
                        user_name = COALESCE(NULLIF(EXCLUDED.user_name, ''), user_hh_sessions.user_name),
                        updated_at = NOW();
                    """,
                    (user_id, cookies_json, user_name),
                )
                conn.commit()

    def get_hh_session(self, user_id: int) -> Optional[Dict[str, str]]:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT cookies_json FROM user_hh_sessions WHERE user_id = %s LIMIT 1",
                    (user_id,),
                )
                row = cur.fetchone()
                if row and row[0]:
                    try:
                        return json.loads(row[0])
                    except Exception as err:
                        logger.error("Ошибка десериализации cookies HH для user_id=%s: %s", user_id, err)
        return None

    def delete_hh_session(self, user_id: int):
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM user_hh_sessions WHERE user_id = %s", (user_id,))
                conn.commit()

    # --- Сессии Farpost ---

    def save_farpost_session(self, user_id: int, cookies: Dict[str, str], user_name: str = ""):
        cookies_json = json.dumps(cookies, ensure_ascii=False)
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_farpost_sessions (user_id, cookies_json, user_name, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE 
                    SET cookies_json = EXCLUDED.cookies_json,
                        user_name = COALESCE(NULLIF(EXCLUDED.user_name, ''), user_farpost_sessions.user_name),
                        updated_at = NOW();
                    """,
                    (user_id, cookies_json, user_name),
                )
                conn.commit()

    def get_farpost_session(self, user_id: int) -> Optional[Dict[str, str]]:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT cookies_json FROM user_farpost_sessions WHERE user_id = %s LIMIT 1",
                    (user_id,),
                )
                row = cur.fetchone()
                if row and row[0]:
                    try:
                        return json.loads(row[0])
                    except Exception as err:
                        logger.error("Ошибка десериализации cookies Farpost для user_id=%s: %s", user_id, err)
        return None

    def delete_farpost_session(self, user_id: int):
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM user_farpost_sessions WHERE user_id = %s", (user_id,))
                conn.commit()

    # --- Очередь (стек) откликов ---

    def push_to_apply_queue(self, user_id: int, vacancy_id: int) -> bool:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO application_queue (user_id, vacancy_id, status, created_at)
                    VALUES (%s, %s, 'pending', NOW())
                    ON CONFLICT (user_id, vacancy_id) DO UPDATE 
                    SET status = 'pending', attempts = 0, error_message = NULL;
                    """,
                    (user_id, vacancy_id),
                )
                conn.commit()
                return True

    def get_next_pending_application(self) -> Optional[dict]:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    UPDATE application_queue
                    SET status = 'processing'
                    WHERE id = (
                        SELECT id
                        FROM application_queue
                        WHERE status = 'pending' AND attempts < 3
                        ORDER BY created_at ASC
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING id AS queue_id, user_id, vacancy_id, attempts;
                    """
                )
                task = cur.fetchone()
                conn.commit()

                if not task:
                    return None

                cur.execute(
                    """
                    SELECT v.url, v.title, v.company, v.requirements, v.source,
                           p.resume_text
                    FROM vacancies v
                    LEFT JOIN user_profiles p ON p.chat_id = %s
                    WHERE v.id = %s
                    LIMIT 1;
                    """,
                    (task["user_id"], task["vacancy_id"]),
                )
                details = cur.fetchone()
                if details:
                    task.update(details)
                return task

    def set_application_status(self, queue_id: int, status: str, error_message: str = ""):
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE application_queue
                    SET status = %s,
                        attempts = attempts + 1,
                        error_message = %s,
                        processed_at = NOW()
                    WHERE id = %s;
                    """,
                    (status, error_message, queue_id),
                )
                conn.commit()

    def is_in_queue_or_applied(self, user_id: int, vacancy_id: int) -> tuple[bool, str]:
        with psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM application_queue WHERE user_id = %s AND vacancy_id = %s",
                    (user_id, vacancy_id),
                )
                row = cur.fetchone()
                if row:
                    return True, row[0]
        return False, ""


def init_db():
    with psycopg.connect(config.DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_profiles (
                    chat_id BIGINT PRIMARY KEY,
                    city TEXT,
                    profession TEXT,
                    search_queries TEXT[],
                    min_salary INT DEFAULT 0,
                    resume_text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS vacancies (
                    id SERIAL PRIMARY KEY,
                    source VARCHAR(50) NOT NULL,
                    external_id VARCHAR(255) NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT,
                    salary TEXT,
                    requirements TEXT,
                    url TEXT NOT NULL,
                    city TEXT,
                    first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT uq_source_external UNIQUE (source, external_id)
                );

                CREATE TABLE IF NOT EXISTS user_vacancies (
                    user_id BIGINT NOT NULL,
                    vacancy_id INT NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
                    match_percentage INT DEFAULT 0,
                    match_status VARCHAR(50) DEFAULT 'НЕ ОЦЕНЕНО',
                    missing_skills TEXT,
                    is_viewed BOOLEAN DEFAULT FALSE,
                    is_favorite BOOLEAN DEFAULT FALSE,
                    is_applied BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, vacancy_id)
                );

                CREATE TABLE IF NOT EXISTS user_hh_sessions (
                    user_id BIGINT PRIMARY KEY,
                    cookies_json TEXT NOT NULL,
                    user_name TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS user_farpost_sessions (
                    user_id BIGINT PRIMARY KEY,
                    cookies_json TEXT NOT NULL,
                    user_name TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS application_queue (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    vacancy_id INT NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
                    status VARCHAR(50) DEFAULT 'pending',
                    attempts INT DEFAULT 0,
                    error_message TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    processed_at TIMESTAMP,
                    CONSTRAINT uq_user_vacancy_queue UNIQUE (user_id, vacancy_id)
                );

                CREATE INDEX IF NOT EXISTS idx_uv_filter 
                ON user_vacancies(user_id, is_viewed, is_favorite);

                CREATE INDEX IF NOT EXISTS idx_queue_pending 
                ON application_queue(created_at ASC) 
                WHERE status = 'pending' AND attempts < 3;
                """
            )
            conn.commit()
    logger.info("БД инициализирована (user_profiles, vacancies, user_vacancies, user_hh_sessions, user_farpost_sessions, application_queue готовы)")