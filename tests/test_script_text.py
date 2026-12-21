"""User scripts: sentence splitting (adapted from MoneyPrinterTurbo) and the custom script provider."""

import pytest

from video_studio.providers.base import ProviderError
from video_studio.script_text import (
    MAX_SENTENCE_CHARS,
    MAX_SENTENCES,
    CustomScriptProvider,
    split_sentences,
    validate_script,
)


def test_splits_on_sentence_marks_and_keeps_them():
    assert split_sentences("Tides rise. Why? Because the moon pulls!") == [
        "Tides rise.",
        "Why?",
        "Because the moon pulls!",
    ]


def test_numbers_are_not_breaks():
    assert split_sentences("Fees are 2.5 percent. That is 1,000 dollars a year.") == [
        "Fees are 2.5 percent.",
        "That is 1,000 dollars a year.",
    ]


def test_newlines_ellipsis_and_closing_quotes():
    text = 'She said "stop." Then waited...\nNothing happened'
    assert split_sentences(text) == ['She said "stop."', "Then waited...", "Nothing happened"]


def test_cjk_and_arabic_marks():
    assert split_sentences("月亮很近。潮水上涨！") == ["月亮很近。", "潮水上涨！"]
    assert split_sentences("هل تعلم؟ نعم") == ["هل تعلم؟", "نعم"]


def test_punctuation_only_lines_are_dropped():
    assert split_sentences("...\n!!\nReal line.") == ["Real line."]


def test_long_sentence_is_cut_at_clauses_then_spaces():
    clause = "word " * 40
    long = f"{clause.strip()}, {clause.strip()}."
    parts = split_sentences(long)
    assert len(parts) == 2 and all(len(p) <= MAX_SENTENCE_CHARS for p in parts)
    run_on = ("x" * 9 + " ") * 80
    wrapped = split_sentences(run_on)
    assert len(wrapped) > 1 and all(len(p) <= MAX_SENTENCE_CHARS for p in wrapped)
    assert " ".join(wrapped) == run_on.strip()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("too short", "at least"),
        ("a" * 5001, "at most"),
        ("... !!! ??? ... !!! ??? ...", "no sentences"),
        ("Go. " * (MAX_SENTENCES + 1), "limit"),
    ],
)
def test_validate_rejects(text, message):
    with pytest.raises(ValueError, match=message):
        validate_script(text)


def test_custom_provider_uses_topic_as_title_and_search_term():
    s = CustomScriptProvider("The moon pulls the sea. Twice a day the tide turns.").generate("  How  tides work ")
    assert s.title == "How tides work"
    assert s.sentences == ["The moon pulls the sea.", "Twice a day the tide turns."]
    assert s.search_terms == ["How tides work"]


def test_custom_provider_invalid_script_is_not_retryable():
    with pytest.raises(ProviderError) as exc:
        CustomScriptProvider("short").generate("topic")
    assert exc.value.retryable is False
