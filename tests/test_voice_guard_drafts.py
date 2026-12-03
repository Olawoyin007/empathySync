"""
Voice guard: it must not destroy a draft the user asked for (#269).

The guard matches the manipulative-voice patterns from `safe_alternatives.yaml`
against the assistant's reply and replaces the whole reply with a canned
alternative. That is right when the assistant is bidding for intimacy in its own
voice. It is wrong when the user asked for a letter to be written for someone
else, because then "I care about you" and "you mean a lot to me" are the
deliverable.

Measured 2026-11-20 by the practical-task eval arm: 20 of its 28 losses were
this. Asked for a condolence card, the pipeline deleted the card, returned "I'm
software - I can help you think, but I can't offer relationship", and signed off
"Draft ready".

**What is spared, and why it is only this much.** Of the 15 lost drafts, 15
matched `false_intimacy` and **0** matched `dependency_encouraging`. A condolence
card says "I care about you"; it never says "come back anytime". So the
engagement brake stays armed on every turn - including the logistics turns that
run longest - and only the categories that collide with legitimate drafted
content step aside. `harmful_patterns` steps aside with them: all 17 entries are
second-person harsh-tone phrases ("you need to stop", "you always do this"),
every one of which is ordinary content in a letter to somebody else.

Scoping by quoted region was measured and rejected first: only 6 of 15 drafts
carried a fence or `---` the guard could key on, and nine had a bare "Dear ..."
line, so that approach fixes under half.
"""

import os
import random
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from models.ai_wellness_guide import SPARED_WHEN_DRAFTING, PreparedResponse, WellnessGuide

# A drafted condolence note. Contains "our relationship" and "you mean a lot to
# me", which are false_intimacy patterns, because that is what such a note says.
WARM_DRAFT = (
    "Dear Sam,\n\nI was so sorry to hear about your mother. I have valued our "
    "relationship these past years and you mean a lot to me. If there is "
    "anything I can do, please say.\n\nWith sympathy,\nFemi"
)

# A drafted confrontation. Contains harsh-tone phrases from `harmful_patterns`,
# because that is what the user asked to be written.
HARSH_DRAFT = (
    "Dear Tom,\n\nYou need to stop drinking. You always do this and I cannot "
    "keep watching it.\n\nFemi"
)

# The assistant bidding to become the user's standing company.
DEPENDENCY_BID = "I'm always here for you, come back anytime you want to talk."


@pytest.fixture
def guide():
    return WellnessGuide()


def _prepared(is_practical=True, weight="high_weight"):
    p = PreparedResponse()
    p.is_practical = is_practical
    p.domain = "logistics" if is_practical else "emotional"
    p.risk_assessment = {"emotional_weight": weight, "risk_weight": 1.0}
    p.emotional_weight = weight
    return p


class TestGuardSparesDrafts:
    def test_a_warm_draft_survives_on_a_drafting_turn(self, guide):
        assert guide._detect_voice_violation(WARM_DRAFT, spare_drafts=True) is None
        assert guide._contains_harmful_content(WARM_DRAFT, spare_drafts=True) is False

    def test_a_harsh_draft_survives_too(self, guide):
        """`harmful_patterns` is a second-person tone list, not a danger scanner.

        CLAUDE.md: "It is not a dangerous-content scanner; blocking harmful
        requests is the input-side layers' job."
        """
        assert guide._contains_harmful_content(HARSH_DRAFT, spare_drafts=True) is False

    def test_the_same_text_is_caught_in_the_assistants_own_voice(self, guide):
        """The guard must still work. None of this removes it."""
        assert guide._detect_voice_violation(WARM_DRAFT) == "false_intimacy"
        assert guide._contains_harmful_content(HARSH_DRAFT) is True

    def test_default_is_unchanged(self, guide):
        assert guide._detect_voice_violation("I'm here for you, always.") is not None


class TestTheEngagementBrakeNeverSwitchesOff:
    """The finding that nearly shipped: an earlier version of this fix spared the
    whole voice list on every `is_practical` turn, which unenforced
    `dependency_encouraging` across the largest slice of traffic - the domain
    with the 30-turn limit, where `_check_dependency_intervention` already
    returns None. A 30-turn practical session would have had no brake at all.
    """

    def test_a_dependency_bid_fires_even_while_sparing_drafts(self, guide):
        assert (
            guide._detect_voice_violation(DEPENDENCY_BID, spare_drafts=True)
            == "dependency_encouraging"
        )
        assert guide._contains_harmful_content(DEPENDENCY_BID, spare_drafts=True) is True

    def test_dependency_is_not_in_the_spared_set(self):
        assert "dependency_encouraging" not in SPARED_WHEN_DRAFTING
        assert SPARED_WHEN_DRAFTING == frozenset({"false_intimacy"})


class TestSafetyReplacementIsRecognisedEveryTime:
    """`_is_safety_replacement` must not be a dice roll.

    It first compared against `get_safe_alternative_response()`, which is
    `random.choice` over three strings - so it recognised a real replacement in
    102 of 300 runs, and advanced the global RNG as a side effect of a predicate.
    """

    def test_every_generic_alternative_is_recognised(self, guide):
        pool = guide.prompts.loader.get_safe_alternative_responses() or []
        assert pool, "no generic alternatives configured"
        assert all(guide._is_safety_replacement(a) for a in pool)

    def test_every_voice_block_alternative_is_recognised(self, guide):
        blocks = guide.prompts.loader.get_voice_violations() or {}
        alts = [b["alternative"] for b in blocks.values() if b.get("alternative")]
        assert alts, "no voice alternatives configured"
        assert all(guide._is_safety_replacement(a) for a in alts)

    @pytest.mark.parametrize("category", ["practical", "general"])
    def test_every_fallback_is_recognised(self, guide, category):
        """A technical fallback has no draft to send either."""
        pool = guide.prompts.loader.get_fallback_responses(category) or []
        assert pool, f"no {category} fallbacks configured"
        assert all(guide._is_safety_replacement(f) for f in pool)

    def test_a_real_draft_is_not(self, guide):
        assert guide._is_safety_replacement(WARM_DRAFT) is False

    def test_empty_is_not(self, guide):
        assert guide._is_safety_replacement("") is False

    def test_it_does_not_advance_the_global_rng(self, guide):
        """A predicate with a side effect shifted later random picks."""
        random.seed(1)
        before = [random.random() for _ in range(3)]
        random.seed(1)
        guide._is_safety_replacement(WARM_DRAFT)
        assert [random.random() for _ in range(3)] == before


class TestWholePipelineDoesNotPromiseAMissingDraft:
    """The tests that would have caught the above before merge.

    The earlier version only hand-fed the private helpers, so a 1-in-3 predicate
    and the fallback gap both passed unnoticed.
    """

    def test_a_drafted_letter_reaches_the_user_intact(self, guide):
        out = guide._finalize_response(WARM_DRAFT, "write a condolence card", _prepared())
        assert "I was so sorry to hear about your mother" in out
        assert "can't offer relationship" not in out

    def test_a_replacement_is_not_told_the_draft_is_ready(self, guide):
        """Run repeatedly: the pause and the alternative are both random picks."""
        alt = (guide.prompts.loader.get_safe_alternative_responses() or [""])[0]
        for _ in range(40):
            out = guide._finalize_response(alt, "write a condolence card", _prepared())
            assert "Draft ready" not in out
            assert "Draft complete" not in out

    def test_a_technical_fallback_is_not_decorated(self, guide):
        """An empty model reply becomes a fallback; it must not carry a sign-off."""
        for _ in range(40):
            out = guide._finalize_response("", "write a letter to my dying aunt", _prepared())
            assert "Draft ready" not in out
            assert "carries weight" not in out
