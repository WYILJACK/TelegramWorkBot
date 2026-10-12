"""
Извлечение текста резюме из файла (.pdf или .docx), чтобы дальше сравнивать
его с требованиями вакансий через LLM (см. matching/llm_matcher.py).

Файл читается один раз при старте main.py и держится в памяти как обычная
строка на всё время работы программы — резюме не меняется на лету, повторно
читать файл на каждую вакансию не нужно.
"""
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def extract_resume_text(path: str) -> str:
    """Определяет формат файла по расширению и вызывает нужный извлекатель.
    Бросает исключение, если файл не найден или формат не поддерживается —
    так main.py сразу узнает о проблеме при старте, а не через 5 минут на
    первой вакансии."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(
            f"Файл резюме не найден: {path}. Проверь config.RESUME_FILE_PATH."
        )

    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        text = _extract_from_pdf(file_path)
    elif suffix == ".docx":
        text = _extract_from_docx(file_path)
    else:
        raise ValueError(
            f"Неподдерживаемый формат резюме: {suffix!r}. "
            f"Поддерживаются только .pdf и .docx (не старый .doc)."
        )

    text = text.strip()
    if not text:
        raise ValueError(
            f"Из файла {path} не удалось извлечь текст — возможно, это "
            f"скан-картинка без текстового слоя, а не обычный PDF."
        )

    logger.info("Резюме прочитано: %s (%d символов)", path, len(text))
    return text


def _extract_from_pdf(file_path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(file_path))
    pages_text = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(pages_text)


def _extract_from_docx(file_path: Path) -> str:
    import docx

    document = docx.Document(str(file_path))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    # Резюме иногда оформляют таблицами (колонки "Навык" / "Уровень" и т.п.) —
    # заберём и их, иначе часть текста потеряется.
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text.strip():
                    parts.append(cell.text)
    return "\n".join(parts)


if __name__ == "__main__":
    # Быстрая проверка: python -m resume.reader путь/к/резюме.pdf
    import sys
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if len(sys.argv) < 2:
        print("Использование: python -m resume.reader путь/к/файлу.pdf")
        sys.exit(1)
    text = extract_resume_text(sys.argv[1])
    print(f"\n--- Первые 500 символов ---\n{text[:500]}")
