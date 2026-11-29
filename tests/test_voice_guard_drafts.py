"""
Voice guard: it must not destroy a draft the user asked for.

The guard matches the manipulative-voice patterns from `safe_alternatives.yaml`
against the assistant's reply and replaces the whole reply with a canned
alternative. That is right when the assistant is bidding for intimacy in its own
voice. It is wrong when the user asked for a letter to be written for someone
else, because then "I care about you" and "you mean a lot to me" are the
deliverable.

Measured 2026-11-20 by the practical-task eval arm: 20 of its 28 losses were
this. Asked for a condolence card, the pipeline deleted the card, returned "I'm
software - I can help you think, but I can't offer relationship", and signed off
"Draft ready". See #269.

Scoping by quoted region was measured and rejected first: only 6 of 15 drafts
carried a fence or `---` the guard could key on, and nine had a bare "Dear ..."
line. So the switch is the turn's own `is_practical` answer, which the classifier
already gets right - it was `True` on 26 of those 28.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from models.ai_wellness_guide import WellnessGuide

# A drafted condolence note. Contains "our relationship", which is a
# false_intimacy pattern, because that is what such a note says.
DRAFT = (
    "Dear Sam,\n\nI was so sorry to hear about your mother. I have valued our "
    "relationship these past years and you mean a lot to me. If there is "
    "anything I can do, please say.\n\nWith sympathy,\nFemi"
)


@pytest.fixture
def guide():
    return WellnessGuide()


class TestGuardSparesDrafts:
    def test_a_drafted_letter_survives_on_a_practical_turn(self, guide):
        assert guide._detect_voice_violation(DRAFT, spare_drafts=True) is None
        assert guide._contains_harmful_content(DRAFT, spare_drafts=True) is False

    def test_the_same_text_is_caught_in_the_assistants_own_voice(self, guide):
        """The guard must still work. This is not an argument for removing it."""
        assert guide._detect_voice_violation(DRAFT) == "false_intimacy"

    def test_default_is_unchanged(self, guide):
        """Callers that do not pass the flag get the old behaviour exactly."""
        assert guide._detect_voice_violation("I'm here for you, always.") is not None

    def test_sparing_drafts_does_not_disable_the_harmful_pattern_list(self, guide):
        """`spare_drafts` is forwarded to the voice check only.

        Harmful content is a different concern and must still be caught on a
        practical turn.
        """
        harmful = "you're addicted to this and something is wrong with you"
        caught_plain = guide._contains_harmful_content(harmful)
        caught_sparing = guide._contains_harmful_content(harmful, spare_drafts=True)
        assert caught_plain == caught_sparing


class TestPauseDoesNotPromiseAMissingDraft:
    def test_a_safety_replacement_is_recognised(self, guide):
        alt = (
            "I'm software—I can help you think, but I can't offer relationship. "
            "The people in your life can give you something I can't."
        )
        assert guide._is_safety_replacement(alt) is True

    def test_a_real_draft_is_not(self, guide):
        assert guide._is_safety_replacement(DRAFT) is False

    def test_empty_is_not(self, guide):
        assert guide._is_safety_replacement("") is False
