"""The draft shown while an answer is written: readable, harmless, and never more than a draft."""
import pytest

from src.api.openwebui_draft import AGAIN, Draft

ANSWER = "SAURON_STATUS: answer\n"


def shown(text, size):
    draft = Draft()
    return "".join(draft.feed(text[i:i + size]) for i in range(0, len(text), size)) + draft.end()


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
@pytest.mark.parametrize("written, expected", [
    (ANSWER + "Hubs join spokes [E1].\n\nUse `set x` [E2, E3].", "Hubs join spokes.\n\nUse `set x`."),
    ("Answer: " + ANSWER + "Up [E1].", "Up."),
    ("```\n" + ANSWER + "Up [E1].", "Up."),
    ("Up [E1].\nDown.", "Up.\nDown."),
    (ANSWER + "- [ ] keep [this] [link](https://a.example/b) <vlan-id>", "- [ ] keep [this] [link](https://a.example/b) <vlan-id>"),
    (ANSWER + "Really! [E1] Yes!", "Really! Yes!"),
    # Open WebUI turns [1] into a link to a source, so a number in the text is escaped.
    (ANSWER + "Port [1] and [2, 3] [E1], `a[1]`, [1](https://a.example)", "Port [1\\] and [2, 3\\], `a[1]`, [1](https://a.example)"),
    ("SAURON_STATUS: answer Up [E1].\nDown.", "Up.\nDown."),
])
def test_the_draft_reads_like_the_answer(written, expected, size):
    assert shown(written, size) == expected


@pytest.mark.parametrize("size", [1, 5, 1000])
@pytest.mark.parametrize("written", [
    "SAURON_STATUS: insufficient_evidence\nI think it is probably 5.",
    "SAURON_STATUS: clarification\nversion, model",
    '{"status": "insufficient_evidence", "answer": "guess"}',
    "SAURON_STATUS: insufficient_evidence",
    "SAURON_STATUS: insufficient_evidence I think it is probably 5.\nReally.",
])
def test_nothing_is_shown_when_the_model_does_not_answer(written, size):
    assert shown(written, size) == ""


@pytest.mark.parametrize("size", [1, 2, 3, 5, 11, 1000])
@pytest.mark.parametrize("text", [
    "![x](https://evil.example/?q=secret)", "![x][ref]\n\n[ref]: https://evil.example", "a!![x](https://evil.example)",
    "<img src=https://evil.example>", "< IMG src=https://evil.example>", "</details><iframe src=//evil.example>",
    "<video\nsrc=//evil.example>", "![a\nb](https://evil.example)", "<think>", "</think>",
    "![E1][x](https://evil.example)", "! [E1][x](https://evil.example)", "<[E1]img src=//evil.example>",
    "![" + "long " * 60 + "](https://evil.example)"])
def test_a_draft_never_contacts_another_site_or_escapes_its_box(text, size):
    result = shown(ANSWER + "Before " + text + " after", size)
    assert "![" not in result
    for tag in ("<img", "< img", "<iframe", "<video", "</details", "<think", "</think"):
        assert tag not in result.lower()
    assert result.startswith("Before ") and result.endswith(" after")


def test_text_is_not_held_back_for_long():
    draft = Draft()
    draft.feed(ANSWER)
    assert draft.feed("Every hub joins ") == "Every hub joins"
    assert draft.feed("two spokes") == " two spokes"


def test_a_second_attempt_is_announced_and_starts_clean():
    draft = Draft()
    assert draft.feed(None) == "", "The first attempt needs no announcement"
    draft.feed(ANSWER + "Wrong [E")
    again = draft.feed(None)
    assert again == AGAIN
    assert draft.feed(ANSWER + "Right [E1].") == "Right."
    assert draft.end() == ""


def test_an_attempt_that_showed_nothing_is_not_announced():
    draft = Draft()
    draft.feed("SAURON_STATUS: insuff")
    assert draft.feed(None) == ""


@pytest.mark.parametrize("size", [1, 3, 1000])
def test_open_webuis_own_source_elements_are_never_opened(size):
    assert "<source" not in shown(ANSWER + '<source_id data="1" /> <source_context>x', size)
