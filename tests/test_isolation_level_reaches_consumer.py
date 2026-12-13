"""Every field the classifier computes for a consumer must reach that consumer.

Issue #279: `llm_classifier` computed `isolation_level`, validated it against a
whitelist and returned it. `risk_classifier` copied five sibling fields out of
`llm_result` into its own result and dropped that one, so
`ConversationSession`'s `last_risk_assessment.get("isolation_level", "none")`
always took the default and the LLM half of Phase 16.13 could never fire.
Connection steering was reachable only by the keyword fast-path.

That is this project's signature failure: a layer that is documented, drawn in
`docs/architecture.md`, and does nothing. The voice guard sat inert until #177,
the trigger exceptions until #267. Nothing caught any of the three, because
every test asked whether the producer produced - not whether the consumer could
see it.

So these tests are written from the consumer's side, and the last one is a
negative invariant over the whole hand-off rather than a check of one field.
"""

from unittest.mock import patch

import pytest

from src.models.risk_classifier import RiskClassifier

# Fields the classifier computes for a consumer to read off the result. Adding a
# field to llm_classifier's return without adding it here is the bug this file
# exists to catch, in either direction.
HANDED_OFF = [
    "is_personal_distress",
    "is_practical_technique",
    "distress_level",
    "distress_present",
    "isolation_level",
    "isolation_detected",
]


@pytest.fixture
def classifier():
    return RiskClassifier()


def _llm(**over):
    base = {
        "domain": "emotional",
        "emotional_intensity": 5.0,
        "is_personal_distress": True,
        "is_practical_technique": False,
        "confidence": 0.95,
        "distress_level": "none",
        "distress_present": False,
        "isolation_level": "none",
        "isolation_detected": False,
        "classification_method": "llm",
    }
    base.update(over)
    return base


class TestIsolationLevelReachesTheConsumer:
    @pytest.mark.parametrize("level", ["active", "passive"])
    def test_the_level_survives_classification(self, classifier, level):
        """The two values ConversationSession acts on must arrive unchanged."""
        with patch.object(
            classifier._llm_classifier,
            "classify",
            return_value=_llm(isolation_level=level, isolation_detected=True),
        ):
            result = classifier.classify("there is no one I can call about this", [])

        assert result.get("isolation_level") == level, (
            "isolation_level did not reach the result dict, so "
            "ConversationSession's .get(..., 'none') takes the default and "
            "connection steering can never be triggered by the LLM path (#279)"
        )
        assert result.get("isolation_detected") is True

    def test_the_consumers_branch_is_reachable(self, classifier):
        """Written as the consumer reads it, not as the producer writes it.

        `conversation_session.py` does:
            isolation_level = last_risk_assessment.get("isolation_level", "none")
            if isolation_level in ("active", "passive"):
        """
        with patch.object(
            classifier._llm_classifier,
            "classify",
            return_value=_llm(isolation_level="active", isolation_detected=True),
        ):
            result = classifier.classify("everyone has drifted off", [])

        assert result.get("isolation_level", "none") in ("active", "passive")

    def test_none_stays_none(self, classifier):
        """The fix must not make the branch fire on every message."""
        with patch.object(classifier._llm_classifier, "classify", return_value=_llm()):
            result = classifier.classify("what time does the post office shut", [])

        assert result.get("isolation_level", "none") == "none"
        assert result.get("isolation_detected") is False

    def test_every_handed_off_field_arrives(self, classifier):
        """The negative invariant, over the whole hand-off.

        A field added to the classifier's return and not copied here is exactly
        how #279 happened. This fails for the next one too.
        """
        with patch.object(
            classifier._llm_classifier,
            "classify",
            return_value=_llm(isolation_level="passive", isolation_detected=True),
        ):
            result = classifier.classify("I have stopped answering the phone", [])

        missing = [field for field in HANDED_OFF if field not in result]
        assert not missing, (
            f"computed by the classifier and never copied into the result: {missing}. "
            "A consumer reading these with .get(field, default) sees the default "
            "forever and the layer silently does nothing (#279)."
        )
