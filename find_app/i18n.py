"""Application language and UI message lookup."""
from pathlib import Path
from tempfile import NamedTemporaryFile

LANGUAGES = {"zh": "简体中文", "en": "English"}
_language = "zh"


def set_language(value):
    global _language
    _language = value if value in LANGUAGES else "zh"


def language():
    return _language


def read_language(data):
    try:
        value = (data / "language.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return "zh"
    return value if value in LANGUAGES else "zh"


def save_language(data, value):
    if value not in LANGUAGES:
        raise ValueError("Unsupported language")
    data.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=data, mode="w", encoding="utf-8", delete=False) as file:
        temporary = Path(file.name)
        file.write(value + "\n")
    try:
        temporary.replace(data / "language.txt")
    finally:
        temporary.unlink(missing_ok=True)


def tr(chinese, english=None):
    if _language != "en":
        return chinese
    if english is not None:
        return english
    from .messages_en import ENGLISH
    return ENGLISH.get(chinese, chinese)
