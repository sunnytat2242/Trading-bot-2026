from monitoring.telegram_text import sanitize_telegram_text


def test_sanitize_telegram_text_repairs_surrogate_pairs():
    text = "\ud83d\udcca Running pre-market intelligence..."

    safe_text = sanitize_telegram_text(text)

    assert safe_text == "📊 Running pre-market intelligence..."


def test_sanitize_telegram_text_replaces_invalid_surrogates():
    text = "\ud83d invalid"

    safe_text = sanitize_telegram_text(text)

    assert safe_text != text
    assert "invalid" in safe_text
