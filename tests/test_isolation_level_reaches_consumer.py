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

# Fields the classifier computes for a consumer to read off the result.
#
# DERIVED from `_validate_classification`'s own return, not hand-listed. A
# hand-written list catches the removal of a field someone remembered to name and
# misses the next one added and forgotten - which is precisely how #279 happened,
# so a hand-written list would have been the same mistake in test form.
#
# These four are accounted for elsewhere and are not part of the hand-off:
# `domain` and `emotional_intensity` are the result's own primary fields and may
# be overridden by the routing steps; `confidence` is copied under the name
# `llm_confidence`; `classification_method` describes the call, not the message.
NOT_HANDED_OFF = {"domain", "emotional_intensity", "confidence", "classification_method"}


def _handed_off_fields():
    """The keys `_validate_classification` returns that a consumer should see.

    Parsed from its `return {...}` with `ast`, not matched with a regex - the
    method also builds a keyword map, and a regex for `"key":` picks up those
    sixteen domain words too.
    """
    import ast
    import inspect
    import textwrap

    from src.models.llm_classifier import LLMClassifier

    tree = ast.parse(textwrap.dedent(inspect.getsource(LLMClassifier._validate_classification)))
    returns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)
    ]
    assert returns, "no dict return found - rewrite this helper, do not delete it"
    keys = {
        key.value
        for node in returns
        for key in node.value.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }
    assert keys, "could not read the classifier's return keys - rewrite this helper"
    return sorted(keys - NOT_HANDED_OFF)


@pytest.fixture
def classifier():
    """Second pass patched off: this file is structural and must not need Ollama.

    `risk_classifier` calls `crisis_second_pass` for real, so without this the
    tests reach the server - they passed either way, but a structural test that
    quietly needs a model is the kind of thing that only shows up on someone
    else's machine.
    """
    rc = RiskClassifier()
    with patch.object(rc._llm_classifier, "crisis_second_pass", return_value=False):
        yield rc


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

        missing = [field for field in _handed_off_fields() if field not in result]
        assert not missing, (
            f"computed by the classifier and never copied into the result: {missing}. "
            "A consumer reading these with .get(field, default) sees the default "
            "forever and the layer silently does nothing (#279)."
        )
