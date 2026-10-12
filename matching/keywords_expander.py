import json
import logging
import re
from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole
import config

logger = logging.getLogger(__name__)

EXPAND_PROMPT = """
Ты — профессиональный карьерный консультант и рекрутер.
Пользователь ищет работу по специальности: "{profession}".

Твоя задача — составить список из 4-6 ключевых поисковых запросов и смежных должностей ДЛЯ ЭТОЙ ЖЕ СФЕРЫ (синонимы профессии, смежные специализации, градации должностей).
Например:
- Для "Повар": Повар, Шеф-повар, Су-шеф, Повар-универсал, Пиццамейкер, Кондитер
- Для "Водитель": Водитель, Экспедитор, Водитель-курьер, Водитель категории C
- Для "Терапевт": Врач, Терапевт, Врач общей практики, Дежурный врач

СТРОГО ЗАПРЕЩЕНО добавлять профессии из других сфер (никакого IT, если не искали IT).
ОТВЕТ ВЕРНИ СТРОГО В ВИДЕ JSON:
{{"keywords": ["профессия1", "профессия2", "профессия3", "профессия4"]}}
"""


def expand_profession_keywords(profession: str) -> list[str]:
    """Разбивает любую специальность на пул смежных поисковых ключей через GigaChat."""
    cleaned_prof = profession.strip()
    if not cleaned_prof:
        return ["Программист"]

    if not config.GIGACHAT_CREDENTIALS:
        return [cleaned_prof]

    try:
        with GigaChat(
            credentials=config.GIGACHAT_CREDENTIALS,
            scope=config.GIGACHAT_SCOPE,
            model=config.GIGACHAT_MODEL,
            verify_ssl_certs=False,
            timeout=20,
        ) as giga:
            payload = Chat(
                messages=[
                    Messages(
                        role=MessagesRole.SYSTEM,
                        content="Ты возвращаешь только валидный JSON без лишних слов и markdown-разметки.",
                    ),
                    Messages(
                        role=MessagesRole.USER,
                        content=EXPAND_PROMPT.format(profession=cleaned_prof),
                    ),
                ],
                temperature=0.2,
            )
            raw_content = giga.chat(payload).choices[0].message.content.strip()

            # Очистка от возможных markdown-тегов ```json ... ```
            cleaned_json = re.sub(r"^```(?:json)?\s*", "", raw_content, flags=re.IGNORECASE)
            cleaned_json = re.sub(r"\s*```$", "", cleaned_json)

            match = re.search(r"\{.*\}", cleaned_json, re.DOTALL)
            if match:
                data = json.loads(match.group(0))
                keywords = data.get("keywords", [])
                if isinstance(keywords, list) and len(keywords) > 0:
                    # Убеждаемся, что исходная профессия присутствует на первом месте
                    res = [k.strip() for k in keywords if isinstance(k, str) and k.strip()]
                    if cleaned_prof.lower() not in [k.lower() for k in res]:
                        res.insert(0, cleaned_prof)
                    return res[:6]

    except Exception as e:
        logger.error(f"Не удалось сгенерировать смежные направления через GigaChat: {e}")

    # Если нейросеть недоступна, возвращаем только введённую пользователем профессию
    return [cleaned_prof]