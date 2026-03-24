from __future__ import annotations


def sanitize_telegram_text(text: str) -> str:
    """
    Normalize text before handing it to Telegram's HTTP layer.

    Some callers still build strings with UTF-16 surrogate pairs like
    "\\ud83d\\udcca". Repair those into real code points when possible so
    Telegram sends do not fail with UnicodeEncodeError.
    """
    try:
        return text.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")
