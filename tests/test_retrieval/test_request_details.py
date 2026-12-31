"""What someone named earlier in the chat chooses the edition of a document."""
import pytest

from src.agent.profiles import CLARIFICATION_QUESTIONS
from src.retrieval.editions import request_context

ASKED = [{"role": "user", "content": "How do I turn on telemetry?"},
         {"role": "assistant", "content": "To choose the applicable documentation:\n\n- " + CLARIFICATION_QUESTIONS["software_version"]}]


@pytest.mark.parametrize("reply, version", [("17.12", "17.12"), ("we use 17.12.1a", "17.12.1a"), ("version 20.12", "20.12"), ("v17", "17"), ("no idea, we have 2 sites", "")])
def test_the_answer_to_which_version_needs_no_keyword(reply, version):
    assert request_context(reply, ASKED)["software_version"] == version
    later = ASKED + [{"role": "user", "content": reply}, {"role": "assistant", "content": "Done."}]
    assert request_context("And how do I turn it off?", later)["software_version"] == version


def test_a_number_nobody_asked_for_is_no_version():
    assert request_context("ping 10.1", ASKED[:1])["software_version"] == ""
    assert request_context("ping 10.1", [*ASKED[:1], {"role": "assistant", "content": "It is 17.12."}])["software_version"] == ""


def test_a_version_named_later_wins():
    later = ASKED + [{"role": "user", "content": "17.12"}, {"role": "assistant", "content": "Done."}]
    assert request_context("and in release 20.15?", later)["software_version"] == "20.15"


def test_only_recent_messages_choose_the_edition():
    """This can exclude documents, so a version or a "test" mentioned long ago must not. The note about the chat still has it."""
    chat = [{"role": "user", "content": "What changed in version 17.9? How do I test the Oslo tunnel?"}]
    for number in range(4):
        chat += [{"role": "assistant", "content": f"Answer {number}."}, {"role": "user", "content": f"Question {number}?"}]
    recent, old = request_context("How do I add a user?", chat[:7]), request_context("How do I add a user?", chat)
    assert (recent["software_version"], recent["environment"], "Oslo" in recent["text"]) == ("17.9", "test", True)
    assert (old["software_version"], old["environment"], "Oslo" in old["text"]) == ("", "", False)
