import logging
import sys
import psycopg

import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("db_cleaner")


def clean_database_for_farpost():
    try:
        with psycopg.connect(config.DATABASE_URL) as conn:
            with conn.cursor() as cur:
                # 1. Очищаем очередь откликов
                cur.execute("TRUNCATE TABLE application_queue;")
                logger.info("Таблица очереди откликов (application_queue) очищена.")

                # 2. Очищаем историю оценок пользователей
                cur.execute("TRUNCATE TABLE user_vacancies CASCADE;")
                logger.info("Таблица пользовательских оценок (user_vacancies) очищена.")

                # 3. Удаляем вакансии с HH из общего каталога
                cur.execute("DELETE FROM vacancies WHERE LOWER(source) = 'hh';")
                logger.info("Вакансии с источником 'hh' удалены из каталога vacancies.")

                conn.commit()
                logger.info(" База данных успешно подготовлена для тестирования Farpost!")

    except Exception as e:
        logger.error("Ошибка при очистке БД: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    clean_database_for_farpost()