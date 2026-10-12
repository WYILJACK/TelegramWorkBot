import html
import logging
import requests
import config

logger = logging.getLogger(__name__)


def send_telegram_notification(vacancy, match_result) -> bool:
    """Отправляет карточку подходящей вакансии в Telegram через прокси Happ."""
    token = config.TELEGRAM_BOT_TOKEN
    chat_id = config.TELEGRAM_CHAT_ID

    if not token or not chat_id:
        logger.warning("Telegram токен или Chat ID не заданы в конфигурации.")
        return False

    title = html.escape(vacancy.title or "Без названия")
    company = html.escape(vacancy.company or "Не указана")
    salary = html.escape(vacancy.salary or "Не указана")
    url = vacancy.url or ""
    score = match_result.percentage
    comment = html.escape(match_result.comment or "Комментарий отсутствует")

    missing_block = ""
    if match_result.missing_skills:
        skills_str = ", ".join(match_result.missing_skills)
        missing_block = f"\n⚠️ <b>Не хватает:</b> {html.escape(skills_str)}"

    text = (
        f"🎯 <b>Найдена подходящая вакансия! ({score}%)</b>\n\n"
        f"📌 <b>Должность:</b> {title}\n"
        f"🏢 <b>Компания:</b> {company}\n"
        f"💰 <b>Зарплата:</b> {salary}\n"
        f"📝 <b>Оценка LLM:</b> {comment}"
        f"{missing_block}\n\n"
        f"🔗 <a href='{url}'>Перейти к вакансии</a>"
    )

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    session = requests.Session()
    session.trust_env = False  # Игнорируем внешние переменные среды

    # Подключаем прокси Happ точечно только для Telegram
    proxy_url = getattr(config, "TELEGRAM_PROXY", None)
    if proxy_url:
        session.proxies = {
            "http": proxy_url,
            "https": proxy_url,
        }

    try:
        response = session.post(api_url, json=payload, timeout=20)
        response.raise_for_status()
        logger.info(f"Уведомление по вакансии '{title}' успешно отправлено в Telegram.")
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Ошибка при отправке в Telegram: {e}")
        return False


if __name__ == "__main__":
    from collections import namedtuple

    logging.basicConfig(level=logging.INFO)
    TestVacancy = namedtuple("TestVacancy", ["title", "company", "salary", "url"])
    TestResult = namedtuple("TestResult", ["percentage", "comment", "missing_skills"])

    v = TestVacancy(
        title="Тестовый Python разработчик",
        company="Тест Компания",
        salary="150 000 ₽",
        url="https://hh.ru",
    )
    r = TestResult(
        percentage=85,
        comment="Отличный стек, вакансия полностью подходит под резюме.",
        missing_skills=["Docker", "PostgreSQL"],
    )

    print("Проверка отправки тестового сообщения через Happ...")
    send_telegram_notification(v, r)