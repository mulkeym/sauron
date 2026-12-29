import random
import re

import pytest
from src.ingestion.chunker import chunk_text, Chunk


def test_short_text_single_chunk():
    chunks = chunk_text("Hello world.", chunk_size=100, chunk_overlap=20)
    assert len(chunks) == 1
    assert chunks[0].text == "Hello world."
    assert chunks[0].start_char == 0


def test_long_text_multiple_chunks():
    text = "Word " * 200
    chunks = chunk_text(text, chunk_size=200, chunk_overlap=40)
    assert len(chunks) > 1
    for i in range(len(chunks) - 1):
        end_of_current = chunks[i].text[-40:]
        assert end_of_current in chunks[i + 1].text


def test_respects_paragraph_boundaries():
    text = "First paragraph with some content.\n\nSecond paragraph with different content.\n\nThird paragraph here."
    chunks = chunk_text(text, chunk_size=60, chunk_overlap=10)
    for chunk in chunks:
        stripped = chunk.text.strip()
        assert not stripped.startswith(" ")


def test_chunk_metadata():
    text = "Some text here.\n\nMore text below."
    chunks = chunk_text(text, chunk_size=500, chunk_overlap=50)
    assert chunks[0].index == 0
    assert chunks[0].start_char == 0


def test_empty_text():
    chunks = chunk_text("", chunk_size=100, chunk_overlap=20)
    assert len(chunks) == 0


# --- a list stays with the sentence that introduces it --------------------------

INTRO = "To replace a pump, work in this order:"
STEPS = ["1. Close both valves.", "2. Drain the housing.", "3. Undo the four bolts.", "4. Fit the new pump."]


def story(length):
    line = "The pump house has a log book in which every visit is noted. "
    return (line * (length // len(line) + 1))[:length].rsplit(" ", 1)[0] + "."


def whole(passages, first=INTRO, last=STEPS[-1]):
    return [p.text for p in passages if first in p.text and last in p.text]


@pytest.mark.parametrize("before", range(300, 420, 20))  # the cut falls before, in and after the list
@pytest.mark.parametrize("between", ["\n", "\n\n", "\nFigure 3: The pump house\n"])
@pytest.mark.parametrize("joint", ["\n", "\n\n"])
def test_a_list_stays_with_its_introduction(before, between, joint):
    text = story(before) + joint + INTRO + between + joint.join(STEPS) + joint + story(700)
    passages = chunk_text(text, 400, 40)
    assert whole(passages)
    assert all(len(p.text) <= 442 for p in passages)


@pytest.mark.parametrize("items", [
    ["• a torch", "• a rag", "• a 10 mm key"], ["a) a torch", "b) a rag", "c) a 10 mm key"],
    ["Step 1 Close the valve", "Step 2 Drain it", "Step 3 Lock it"], ["- a torch", "- a rag", "- a 10 mm key"]])
def test_other_kinds_of_lists_stay_together_too(items):
    text = story(350) + "\nBring the following tools\n" + "\n".join(items) + "\n" + story(600)
    assert whole(chunk_text(text, 400, 40), "Bring the following tools", items[-1])


def test_an_introduction_over_two_lines_stays_whole():
    text = story(330) + "\nFrom the operator's point of view, a pump is replaced in the\nfollowing order:\n" + "\n".join(STEPS) + "\n" + story(600)
    assert whole(chunk_text(text, 400, 40), "From the operator's point of view")


@pytest.mark.parametrize("before", range(200, 420, 10))
def test_the_last_item_keeps_its_second_line(before):
    steps = [*STEPS[:3], "4. Fit the new pump and then", "open both valves again."]
    text = story(before) + "\n" + INTRO + "\n" + "\n".join(steps) + "\n" + story(600)
    assert whole(chunk_text(text, 400, 40), last="\n".join(steps[3:]))


def test_no_passage_ends_with_an_introduction_when_the_list_is_too_long():
    steps = [f"{n}. Turn valve {n} until it is closed, then note the time." for n in range(1, 30)]
    text = story(355) + "\n" + INTRO + "\n" + "\n".join(steps)
    passages = chunk_text(text, 400, 40)
    assert not [p.text for p in passages if p.text.rstrip().endswith(":")]
    assert INTRO + "\n" + steps[0] in "\n".join(p.text for p in passages)


@pytest.mark.parametrize("joint", ["\n", "\n\n"])
@pytest.mark.parametrize("before", range(300, 350, 3))
def test_no_passage_ends_where_something_is_introduced(before, joint):
    """Also if it isn't a list, such as an address."""
    text = story(before) + joint + "On working days the desk of the plant is reached through:" + joint + "The pump house, north gate" + joint + story(500)
    passages = chunk_text(text, 400, 40)
    assert not [p.text for p in passages if p.text.endswith(":")]
    if joint == "\n\n":
        assert whole(passages, "On working days", "north gate")


def test_nothing_is_lost_or_moved_whatever_the_text():
    r = random.Random(7)
    lines = [INTRO, "Note:", "Figure 2: Valves", "74", *STEPS, "• a torch", "a) a rag", "Overview", story(90), story(260), "x" * 300, "", ""]
    for _ in range(400):
        text = "".join(r.choice(lines) + r.choice(["\n", "\n", "\n\n", " "]) for _ in range(r.randint(1, 40)))
        whole_text = "\n\n".join(p.strip() for p in text.split("\n\n") if p.strip())
        size = r.choice([120, 250, 400])
        reached = 0
        for p in chunk_text(text, size, 30):
            at = whole_text.find(p.text, max(0, reached - 31))
            assert at >= 0 and not whole_text[reached:at].strip(), "a passage goes on where the one before it ended"
            assert text.startswith(p.text.split("\n")[0], p.start_char)
            reached = max(reached, at + len(p.text))
        assert not whole_text[reached:].strip()


def test_long_texts_with_many_lists_are_cut_quickly():
    import time
    text = "\n".join([INTRO, *STEPS, story(200)] * 6000)
    start = time.monotonic()
    chunk_text(text, 1024, 100)
    assert time.monotonic() - start < 5
