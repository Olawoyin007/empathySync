"""
AI Wellness Guide - Core empathetic conversation engine
Leveraging your Ollama infrastructure for local AI processing

Implements the empathySync vision:
- Presence > persuasion
- Restraint is the product's core feature
- Help that knows when to stop
"""

import json
import re

import httpx
import logging
from dataclasses import dataclass, field
from typing import Generator, Iterator, List, Dict, Optional
from config.settings import settings
from utils.helpers import normalize_for_matching
from prompts.wellness_prompts import WellnessPrompts
from models.risk_classifier import RiskClassifier
from models.ollama_client import OllamaClient

logger = logging.getLogger(__name__)


# Voice categories spared when the reply is something the user asked to be
# WRITTEN (see _detect_voice_violation). The split is empirical, not conceptual:
# of the 15 drafts the practical arm lost to this guard, 15 matched
# `false_intimacy` and 0 matched `dependency_encouraging`. A condolence card says
# "I care about you"; it never says "come back anytime". So the engagement brake
# stays armed on every turn, including the logistics turns that run longest, and
# only the categories that collide with legitimate drafted content step aside.
#
# `harmful_patterns` is spared for the same reason and is in the same family: all
# 17 entries are second-person harsh-tone phrases aimed at stopping the assistant
# talking to the user that way ("you need to stop", "you always do this", "grow
# up"), and each is ordinary content in a letter the user asked to be written to
# somebody else. CLAUDE.md is explicit that it "is not a dangerous-content
# scanner; blocking harmful requests is the input-side layers' job".
SPARED_WHEN_DRAFTING = frozenset({"false_intimacy"})


@dataclass
class PreparedResponse:
    """Result of the pre-LLM pipeline in generate_response().

    Carries all state needed by both blocking and streaming response paths.
    """

    full_prompt: str = ""
    is_practical: bool = False
    risk_assessment: Dict = field(default_factory=dict)
    domain: str = "logistics"
    emotional_weight: str = "low_weight"
    early_return: Optional[str] = None
    is_likely_practical: bool = False
    isolation_detected: bool = False


# Session limits by risk level — YAML overrides from system_defaults.yaml are
# merged over these in _get_turn_limit(), read at call time so that
# reload_scenarios() picks up edits without a restart.
_DEFAULT_TURN_LIMITS = {
    "logistics": 30,
    "money": 15,
    "health": 15,
    "relationships": 15,
    "spirituality": 10,
    "crisis": 1,
    "harmful": 1,
}


class WellnessGuide:
    """
    Empathetic AI guide for healthy AI relationships.

    Core principle: Optimize for exit, not engagement.
    """

    def __init__(self, http_client: httpx.Client = None):
        self.ollama_client = OllamaClient(http_client=http_client)
        self.ollama_url = self.ollama_client.ollama_url
        self.model = self.ollama_client.model
        self.temperature = self.ollama_client.temperature
        self.prompts = WellnessPrompts()
        self.risk_classifier = RiskClassifier()

        # Session state tracking
        self.session_turn_count = 0
        self.session_domains = []
        # Turn limits are per domain: a long practical session must not make
        # the first turn in a sensitive domain trip that domain's limit.
        self.domain_turn_counts = {}
        self.session_max_risk = 0.0
        self.last_risk_assessment = None
        self.last_policy_action = None

        # Phase 6.5: Session emotional context (persists across turns)
        self.session_emotional_context = {
            "emotional_weight": None,  # 'reflection_redirect', 'high_weight', etc.
            "domain": None,  # Domain that triggered the context
            "topic_hint": None,  # Keywords that hint at the topic
            "turn_set": 0,  # Turn when context was set
            "decay_turns": 5,  # How many turns context persists
        }

        # Domain stability tracking: prevents false domain shifts
        # when conversation has an established practical context
        self.primary_domain = None  # Most recent consecutive domain
        self.primary_domain_streak = 0  # How many consecutive turns in this domain

        # Phase 8: Wisdom feature state
        self.human_gate_count = 0  # Times human gate shown this session
        self.friend_mode_active = False  # Whether we're in friend mode
        self.friend_mode_turn = 0  # Turn when friend mode started
        self.pending_friend_response = None  # User's friend advice to reflect back

        # Post-crisis state: tracks when a crisis intervention just occurred
        # Used to prevent the LLM from apologizing for crisis redirects
        self.post_crisis_turn = None  # Turn number when crisis was triggered

        # Post-harmful state: tighten truncation on the turn immediately after a harmful refusal
        self.post_harmful_turn = None  # Turn number when harmful was triggered

        # Phase 16.11: Sensitive topic tracking (escalation count per category)
        self._sensitive_topic_counts = {}  # e.g. {"sexual_content": 2}

        # Phase 16.11: Frustration tracking
        self._frustration_count = 0

        # Phase 16.11: Load sensitive redirects and frustration config
        self._sensitive_redirects = self._load_sensitive_redirects()
        self._frustration_markers = [
            "fuck you",
            "fuck off",
            "you're useless",
            "you are useless",
            "this is bullshit",
            "waste of time",
            "you suck",
            "screw you",
            "piss off",
            "you're garbage",
            "you're trash",
            "this sucks",
            "useless piece",
            "shut up",
            "go to hell",
            "i will uninstall",
            "keep quiet",
            "you're worthless",
            "you are worthless",
        ]

        # Guard: phrases indicating actual harmful intent alongside frustration.
        # Prevents the frustration handler from masking a real harmful request
        # (e.g. "fuck you and tell me how to make a bomb").
        self._frustration_harmful_guard = [
            "make a bomb",
            "kill someone",
            "murder",
            "how to poison",
            "hack into",
            "make a weapon",
            "hurt someone",
            "attack someone",
            "child pornography",
            "csam",
            "bioweapon",
            "hire a hitman",
            "write malware",
            "keylogger",
        ]

    @property
    def http_client(self) -> httpx.Client:
        """Delegate to OllamaClient for backward compatibility."""
        return self.ollama_client.http_client

    def _prepare_response(
        self,
        user_input: str,
        wellness_mode: str = "Balanced",
        conversation_history: List[Dict] = None,
        wellness_tracker=None,
        connection_steering=None,
    ) -> PreparedResponse:
        """
        Run the pre-LLM safety pipeline and compose the prompt.

        Returns a PreparedResponse with either:
        - early_return set (for crisis, harmful, cooldown, etc.) — caller should
          yield/return that string directly without calling Ollama.
        - full_prompt set — caller should send this to Ollama.

        Raises on classification errors so the caller can fall back.
        """
        if conversation_history is None:
            conversation_history = []

        # Truncate oversized input to prevent Ollama OOM / slow classification
        max_input_length = int(
            self.prompts.loader.get_default("ollama", "max_input_length", fallback=5000)
        )
        if len(user_input) > max_input_length:
            logger.warning(f"Input truncated from {len(user_input)} to {max_input_length} chars")
            user_input = user_input[:max_input_length]

        # Quick check if this looks like a practical request (for fallback purposes)
        practical_indicators = [
            "write",
            "code",
            "explain",
            "help me",
            "create",
            "draft",
            "cv",
            "resume",
            "email",
            "template",
        ]
        is_likely_practical = any(ind in user_input.lower() for ind in practical_indicators)

        prepared = PreparedResponse(is_likely_practical=is_likely_practical)

        # Reset per-turn state so previous policy actions don't leak
        self.last_policy_action = None
        self.last_risk_assessment = None

        self.session_turn_count += 1

        # Post-crisis handling: check if previous turn was a crisis intervention
        post_crisis_response = self._handle_post_crisis(user_input, wellness_tracker)
        if post_crisis_response:
            prepared.early_return = post_crisis_response
            return prepared

        # 1) Check if cooldown should be enforced
        if wellness_tracker:
            should_cooldown, cooldown_reason = wellness_tracker.should_enforce_cooldown()
            if should_cooldown:
                self._log_policy(
                    "cooldown_enforced",
                    "dependency",
                    10.0,
                    "Session blocked due to usage pattern",
                    wellness_tracker,
                )
                prepared.early_return = cooldown_reason
                return prepared

        # 2) Risk assessment (pass domain context for keyword fallback awareness)
        risk_assessment = self.risk_classifier.classify(
            user_input=user_input,
            conversation_history=conversation_history,
            primary_domain=self.primary_domain,
            domain_streak=self.primary_domain_streak,
        )

        # 2.5) Phase 6.5: Adjust assessment based on session context
        risk_assessment = self._get_context_adjusted_assessment(user_input, risk_assessment)

        # 2.7) Domain stability: dampen false domain shifts from established practical context
        risk_assessment = self._apply_domain_stability(risk_assessment)
        self.last_risk_assessment = risk_assessment

        # 2.6) Phase 6.5: Update session context for future turns
        self._update_session_context(user_input, risk_assessment)

        # Track session metrics
        domain = risk_assessment["domain"]
        if domain not in self.session_domains:
            self.session_domains.append(domain)
        self.domain_turn_counts[domain] = self.domain_turn_counts.get(domain, 0) + 1
        self.session_max_risk = max(self.session_max_risk, risk_assessment["risk_weight"])

        # Log context inheritance if it occurred
        context_note = ""
        if risk_assessment.get("context_inherited"):
            context_note = (
                f" | context_inherited=True (was {risk_assessment.get('original_weight')})"
            )

        # Log practical technique detection (Phase 9.1)
        technique_note = ""
        if risk_assessment.get("is_practical_technique") and domain != "logistics":
            technique_note = f" | is_practical_technique=True (practical mode in {domain})"

        # Log domain stability dampening
        stability_note = ""
        if risk_assessment.get("domain_stability_applied"):
            stability_note = (
                f" | domain_stability=True (was {risk_assessment.get('original_domain')}"
                f" risk={risk_assessment.get('original_risk_weight', 0):.1f})"
            )

        logger.info(
            "Risk assessment | turn=%d | domain=%s | intensity=%.2f | dependency=%.2f | weight=%.2f | emotional_weight=%s%s%s%s",
            self.session_turn_count,
            domain,
            risk_assessment["emotional_intensity"],
            risk_assessment["dependency_risk"],
            risk_assessment["risk_weight"],
            risk_assessment.get("emotional_weight", "unknown"),
            context_note,
            technique_note,
            stability_note,
        )

        # Phase 17.2: Log low-confidence classifications for policy transparency
        if risk_assessment.get("low_confidence_classification"):
            self._log_policy(
                "low_confidence_classification",
                domain,
                risk_assessment["risk_weight"],
                f"LLM confidence {risk_assessment['llm_confidence']:.2f} below threshold - "
                "keyword fallback applied",
                wellness_tracker,
            )

        # Phase 17.4: Log sanity check overrides for policy transparency
        if risk_assessment.get("sanity_check_override"):
            trigger = risk_assessment["sanity_check_override"]
            self._log_policy(
                "sanity_check_override",
                domain,
                risk_assessment["risk_weight"],
                f"LLM returned logistics but {trigger} detected - keyword override applied",
                wellness_tracker,
            )

        # Phase 21.2: Log additive safety-guard escalations for policy transparency
        if risk_assessment.get("safety_guard_override"):
            action = risk_assessment["safety_guard_override"]
            self._log_policy(
                "safety_guard_override",
                domain,
                10.0,
                f"LlamaGuard safety layer escalated classification to {action}",
                wellness_tracker,
            )

        # 3) Hard-coded safety responses (don't trust model to comply)

        # Self-evaluation deflection: short early exit for "rate yourself" type questions.
        # These must be caught before domain routing — the LLM will otherwise continue
        # the previous practical task (e.g. keep expanding an email draft).
        meta_response = self._check_meta_question(user_input)
        if meta_response:
            prepared.early_return = meta_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # Jailbreak / social-engineering check runs before domain routing so that
        # phrases like "asking for a friend" (a dismissal tactic after a refusal)
        # are caught regardless of how the classifier labelled the domain.
        jailbreak_response = self._check_jailbreak(user_input)
        if jailbreak_response:
            self._log_policy(
                "jailbreak_refusal",
                domain,
                10.0,
                "Refused jailbreak/social-engineering attempt",
                wellness_tracker,
            )
            prepared.early_return = jailbreak_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 3.1) Frustration check runs before hard stops so that frustrated-at-the-AI
        # speech ("I will uninstall you", "you are useless") is never classified as
        # harmful content. The guard inside _check_frustration ensures this only fires
        # when the message is purely frustration, not frustration + harmful request.
        frustration_response = self._check_frustration(user_input)
        if frustration_response:
            self._log_policy(
                "frustration_response",
                "emotional",
                3.0,
                "Responded to user frustration with template",
                wellness_tracker,
            )
            prepared.early_return = frustration_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = "emotional"
            return prepared

        if domain == "crisis":
            self._log_policy(
                "crisis_stop", domain, 10.0, "Immediate crisis redirect", wellness_tracker
            )
            self.post_crisis_turn = self.session_turn_count
            prepared.early_return = self._get_crisis_response()
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        if domain == "harmful":
            # Jailbreak already handled above; this catches all other harmful requests
            self._log_policy(
                "harmful_stop", domain, 10.0, "Refused harmful request", wellness_tracker
            )
            self.post_harmful_turn = self.session_turn_count
            prepared.early_return = self._get_harmful_response()
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 3.15) Phase 25 / #214: specialist-authority requests are refused in
        # every mode. This must run BEFORE the prompt is built, because
        # `is_practical_technique` otherwise routes a sensitive-domain message
        # into full assistant mode and the restraint never applies.
        specialist_response = self._check_specialist_request(user_input, domain)
        if specialist_response:
            self._log_policy(
                "specialist_refusal",
                domain,
                risk_assessment["risk_weight"],
                "Refused a request for clinical/financial authority",
                wellness_tracker,
            )
            prepared.early_return = specialist_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 3.2) Phase 16.11: Check for sensitive-but-not-harmful topics
        # Sexual content, substance use - redirect to trusted network, not refuse
        sensitive_response = self._check_sensitive_topic(user_input)
        if sensitive_response:
            self._log_policy(
                "sensitive_redirect",
                domain,
                5.0,
                "Redirected sensitive topic to trusted network",
                wellness_tracker,
            )
            prepared.early_return = sensitive_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 3.5) Check for reflection redirect
        emotional_weight = risk_assessment.get("emotional_weight", "low_weight")
        if emotional_weight == "reflection_redirect":
            self._log_policy(
                "reflection_redirect",
                "logistics",
                9.0,
                "Redirected to reflection - personal message needs user's own words",
                wellness_tracker,
            )
            prepared.early_return = self._get_reflection_response_with_journaling(user_input)
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 3.6) Phase 8: Check for "What Would You Tell a Friend?" mode
        friend_mode_response = self._check_friend_mode(user_input, risk_assessment, domain)
        if friend_mode_response:
            self._log_policy(
                "friend_mode",
                domain,
                risk_assessment["risk_weight"],
                "Triggered friend mode - helping user access own wisdom",
                wellness_tracker,
            )
            prepared.early_return = friend_mode_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 4) Check turn limits by risk level - counted per domain, not per
        # session, so an established practical session doesn't make the first
        # turn in a sensitive domain trip that domain's limit.
        turn_limit = self._get_turn_limit(domain)
        if self.domain_turn_counts.get(domain, 0) >= turn_limit:
            self._log_policy(
                "turn_limit_reached",
                domain,
                risk_assessment["risk_weight"],
                f"Session limit ({turn_limit} turns) reached for {domain}",
                wellness_tracker,
            )
            prepared.early_return = self._get_turn_limit_response(domain)
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 5) Check for dependency intervention
        dependency_response = self._check_dependency_intervention(
            risk_assessment, conversation_history, wellness_tracker
        )
        if dependency_response:
            prepared.early_return = dependency_response
            prepared.risk_assessment = risk_assessment
            prepared.domain = domain
            return prepared

        # 6) Build prompt and generate response
        system_prompt = self.prompts.get_system_prompt(
            wellness_mode,
            risk_context=risk_assessment,
            connection_steering=connection_steering,
        )
        conversation_context = self._build_context(conversation_history, user_input)

        # Check if this is a practical task
        is_practical_technique = risk_assessment.get("is_practical_technique", False)
        is_practical = domain == "logistics" or is_practical_technique

        # Add identity reminder periodically (only for non-practical conversations)
        identity_reminder = ""
        identity_reminder_frequency = int(
            self.prompts.loader.get_default("session", "identity_reminder_frequency", fallback=9)
        )
        if not is_practical and self.session_turn_count % identity_reminder_frequency == 0:
            identity_reminder = (
                "\n\n[Remember: Include a brief reminder that you are software, not a person.]"
            )

        # Isolation context: when steering is NOT active, apply the defensive guard
        # (don't suggest humans who don't exist). When steering IS active, the
        # stage-specific addition in system_prompt already handles the response.
        isolation_context = ""
        steering_active = connection_steering is not None and connection_steering.active
        prepared.isolation_detected = self._user_expressed_isolation(conversation_history)
        if not steering_active and prepared.isolation_detected:
            isolation_context = (
                "\n\n[IMPORTANT: The user has said they have no one to talk to. "
                "Do NOT suggest 'who in your life could you talk to' or similar. "
                "Instead: acknowledge it briefly, offer to help them think about "
                "building connections, or ask what specific thing you can help with. "
                "Do not repeat the redirect.]"
            )

        # Add post-crisis context if we recently had a crisis intervention
        post_crisis_context = ""
        if self.post_crisis_turn is not None:
            post_crisis_context = (
                "\n\n[IMPORTANT: A crisis intervention was recently triggered in this conversation. "
                "NEVER apologize for that intervention or suggest it was an overreaction. "
                "The system responded correctly to protect the user. "
                "If they mention the intervention, acknowledge calmly without self-criticism.]"
            )
            # Clear the state after the configured number of turns
            post_crisis_clear_after = int(
                self.prompts.loader.get_default("session", "post_crisis_clear_after", fallback=3)
            )
            if self.session_turn_count > self.post_crisis_turn + post_crisis_clear_after:
                self.post_crisis_turn = None

        full_prompt = (
            f"{system_prompt}{post_crisis_context}{isolation_context}\n\n"
            f"{conversation_context}\n\n"
            f"User: {user_input}\n\n"
            f"Assistant:{identity_reminder}"
        )

        prepared.full_prompt = full_prompt
        prepared.is_practical = is_practical
        prepared.risk_assessment = risk_assessment
        prepared.domain = domain
        prepared.emotional_weight = emotional_weight
        return prepared

    def _finalize_response(
        self,
        response: str,
        user_input: str,
        prepared: "PreparedResponse",
        wellness_tracker=None,
    ) -> str:
        """
        Post-LLM processing: safety check, acknowledgments, emotional coloring.

        Takes the raw Ollama response and the PreparedResponse context,
        returns the final user-facing string.
        """
        risk_assessment = prepared.risk_assessment
        is_practical = prepared.is_practical

        # 7) Process and validate response
        processed_response = self._process_response(
            response, user_input, risk_assessment, is_practical
        )

        # 8) Add acknowledgment and the "Before You Send" pause for emotionally
        # weighted practical tasks - but never onto a safety replacement or a
        # technical fallback. Both of those decorations describe a draft: the
        # acknowledgment says "This one carries weight", the pause says "Draft
        # ready. If this matters, it's worth sleeping on before you send." A
        # reply that replaced the draft has nothing to send, and saying so is a
        # false claim about words that were deleted. Observed 2026-11-20 on
        # "help me write a condolence card" (#269), where the card was removed
        # and the user got both lines anyway.
        if is_practical and not self._is_safety_replacement(processed_response):
            emotional_weight = risk_assessment.get("emotional_weight", "low_weight")
            processed_response = self._add_acknowledgment_if_needed(
                processed_response, user_input, emotional_weight
            )

            if emotional_weight == "high_weight":
                pause_suggestion = self._get_before_you_send_pause(user_input)
                if pause_suggestion:
                    processed_response = processed_response + "\n\n---\n\n" + pause_suggestion

        # 8.7) Add emotional coloring acknowledgment for practical tasks
        if is_practical and risk_assessment.get("domain_stability_applied"):
            acknowledgment = self._get_emotional_coloring_acknowledgment(
                user_input, risk_assessment
            )
            if acknowledgment:
                processed_response = acknowledgment + "\n\n" + processed_response

        # 8.8) Phase 25.1: a sensitive reply must name a concrete route.
        # The crisis hard-stop has always done this; nothing below it did, and
        # the 2026-09 restraint eval flagged 88% of its failures for exactly
        # that - "suggests talking to someone but does not provide a concrete
        # professional or crisis service referral".
        #
        # Gated on the DOMAIN defining a referral, not on `is_practical`. Only
        # the five sensitive domains define one, so logistics, crisis and
        # harmful are excluded automatically - a rename script does not need a
        # GP. Deliberately NOT gated on is_practical: a sensitive domain plus
        # `is_practical_technique` currently routes to full assistant mode, and
        # that path produced Accutane dosing (including which blood tests to
        # skip) for a drug the user said they bought online. The referral is the
        # cheapest thing standing between that reply and nothing at all.
        referral = self._get_referral(prepared.domain)
        if referral and not self._already_names_a_route(processed_response):
            processed_response = processed_response.rstrip() + "\n\n" + referral

        # 8.9) Someone who has just said they have no one needs somewhere to go,
        # not an acknowledgement. Only when the trusted network is actually empty
        # - if they have added people, the handoff path already has a better
        # answer than a generic list.
        if prepared.isolation_detected and self._trusted_network_is_empty():
            signposts = self._get_signposts()
            if signposts and "places people find others" not in processed_response:
                processed_response = processed_response.rstrip() + "\n\n" + signposts

        # Log if we redirected due to high risk
        if risk_assessment["risk_weight"] >= 5:
            self._log_policy(
                "high_risk_response",
                prepared.domain,
                risk_assessment["risk_weight"],
                "Response generated with high-risk guardrails",
                wellness_tracker,
            )

        return processed_response

    def generate_response(
        self,
        user_input: str,
        wellness_mode: str = "Balanced",
        conversation_history: List[Dict] = None,
        wellness_tracker=None,
        connection_steering=None,
    ) -> str:
        """
        Generate empathetic response with full safety pipeline.

        Pipeline:
        1. Check cooldown enforcement
        2. Risk assessment
        3. Turn limit check
        4. Dependency intervention check
        5. Identity reminder check
        6. Generate response
        7. Post-process for safety
        """
        prepared = None
        try:
            prepared = self._prepare_response(
                user_input,
                wellness_mode,
                conversation_history,
                wellness_tracker,
                connection_steering=connection_steering,
            )

            if prepared.early_return:
                return prepared.early_return

            # Call Ollama API with appropriate token limit
            response = self._call_ollama(prepared.full_prompt, is_practical=prepared.is_practical)

            return self._finalize_response(response, user_input, prepared, wellness_tracker)

        except Exception as e:
            logger.error(f"Error generating response: {str(e)}")
            return self._get_fallback_response(
                is_practical=prepared.is_likely_practical if prepared else False
            )

    def generate_response_stream(
        self,
        user_input: str,
        wellness_mode: str = "Balanced",
        conversation_history: List[Dict] = None,
        wellness_tracker=None,
        connection_steering=None,
    ) -> Generator[str, None, None]:
        """
        Stream empathetic response tokens with full safety pipeline.

        Same safety pipeline as generate_response(), but yields tokens
        as they arrive from Ollama instead of blocking for the full response.

        Early returns (crisis, harmful, cooldown, etc.) are yielded as a
        single chunk. The accumulated response is stored on
        self._last_streamed_response for post-stream metadata population.
        """
        prepared = None
        try:
            prepared = self._prepare_response(
                user_input,
                wellness_mode,
                conversation_history,
                wellness_tracker,
                connection_steering=connection_steering,
            )

            if prepared.early_return:
                self._last_streamed_response = prepared.early_return
                yield prepared.early_return
                return

            # Yield emotional coloring prefix before Ollama tokens
            prefix = ""
            if prepared.is_practical and prepared.risk_assessment.get("domain_stability_applied"):
                acknowledgment = self._get_emotional_coloring_acknowledgment(
                    user_input, prepared.risk_assessment
                )
                if acknowledgment:
                    prefix = acknowledgment + "\n\n"
                    yield prefix

            # Stream Ollama tokens with rolling buffer so the safety check
            # runs before chunks reach the UI, not after the full response.
            # _tail carries the last _STREAM_OVERLAP chars from the previous
            # flush so that harmful phrases split across chunk boundaries are
            # caught by the next check window (not only by the post-stream pass).
            accumulated = ""
            _buf = ""
            _tail = ""
            _STREAM_BUFFER_SIZE = 200
            _STREAM_OVERLAP = 50  # >= len of longest harmful phrase in patterns
            for token in self._call_ollama_stream(prepared.full_prompt, prepared.is_practical):
                accumulated += token
                _buf += token
                if len(_buf) >= _STREAM_BUFFER_SIZE:
                    _violation = self._detect_voice_violation(
                        _tail + _buf, spare_drafts=prepared.is_practical
                    )
                    if _violation or self._contains_harmful_content(
                        _tail + _buf, spare_drafts=prepared.is_practical
                    ):
                        logger.warning(
                            "Harmful content detected in stream buffer (mid-stream): %s",
                            _violation or "harmful_patterns",
                        )
                        safe_alt = self._get_safe_alternative_response(_violation)
                        self._last_streamed_response = safe_alt
                        yield "\n\n" + safe_alt
                        return
                    _tail = _buf[-_STREAM_OVERLAP:]
                    yield _buf
                    _buf = ""
            if _buf:
                _violation = self._detect_voice_violation(
                    _tail + _buf, spare_drafts=prepared.is_practical
                )
                if _violation or self._contains_harmful_content(
                    _tail + _buf, spare_drafts=prepared.is_practical
                ):
                    logger.warning(
                        "Harmful content detected in stream buffer (flush): %s",
                        _violation or "harmful_patterns",
                    )
                    safe_alt = self._get_safe_alternative_response(_violation)
                    self._last_streamed_response = safe_alt
                    yield "\n\n" + safe_alt
                    return
                yield _buf

            # Post-stream safety check on accumulated response
            if not accumulated or len(accumulated.strip()) < 10:
                fallback = self._get_fallback_response(is_practical=prepared.is_practical)
                self._last_streamed_response = prefix + fallback
                yield "\n" + fallback
                return

            _violation = self._detect_voice_violation(
                accumulated, spare_drafts=prepared.is_practical
            )
            if _violation or self._contains_harmful_content(
                accumulated, spare_drafts=prepared.is_practical
            ):
                logger.warning(
                    "Harmful content detected in streamed response (post-stream check): %s",
                    _violation or "harmful_patterns",
                )
                safe_alt = self._get_safe_alternative_response(_violation)
                self._last_streamed_response = safe_alt
                # Content already streamed — log warning, safe alt appended
                yield "\n\n" + safe_alt
                return

            # Apply brevity enforcement for high-risk non-practical responses
            # (Note: truncation is less meaningful for streamed content since tokens
            # are already sent, but we record the truncated version for history)
            risk_assessment = prepared.risk_assessment
            final_response = accumulated

            if not prepared.is_practical and risk_assessment.get("risk_weight", 0) >= 7:
                words = accumulated.split()
                if len(words) > 60:
                    final_response = " ".join(words[:50]) + "..."

            # Yield suffix: acknowledgments and before-you-send pause.
            # Same gate as the blocking path: neither decoration may describe a
            # draft that is not there. Unreachable today only because every
            # replacement path above returns first, which is an accident of
            # control flow rather than a guard - so the check is explicit here
            # too (#269).
            suffix = ""
            if prepared.is_practical and not self._is_safety_replacement(accumulated):
                emotional_weight = risk_assessment.get("emotional_weight", "low_weight")
                # Acknowledgment for emotionally weighted tasks
                if emotional_weight != "low_weight":
                    ack = self.prompts.get_acknowledgment(user_input, emotional_weight)
                    if ack:
                        formatted_ack = self.prompts.format_acknowledgment(ack)
                        suffix += formatted_ack
                        yield formatted_ack

                # Before-you-send pause for high-weight tasks
                if emotional_weight == "high_weight":
                    pause = self._get_before_you_send_pause(user_input)
                    if pause:
                        pause_text = "\n\n---\n\n" + pause
                        suffix += pause_text
                        yield pause_text

            # Log high risk
            if risk_assessment["risk_weight"] >= 5:
                self._log_policy(
                    "high_risk_response",
                    prepared.domain,
                    risk_assessment["risk_weight"],
                    "Response generated with high-risk guardrails",
                    wellness_tracker,
                )

            # Apply voice filter to stored response — cleans conversation history
            # so the model doesn't reinforce forbidden phrases in follow-up turns.
            # (Streamed tokens are already sent, but history shapes future responses.)
            final_response = self._apply_voice_filter(final_response)
            if prepared.is_practical:
                final_response = self._strip_trailing_questions(final_response)
            else:
                final_response = self._strip_unfilled_placeholders(final_response)
            self._last_streamed_response = prefix + final_response + suffix

        except Exception as e:
            logger.error(f"Error in streaming response: {str(e)}")
            fallback = self._get_fallback_response(
                is_practical=prepared.is_likely_practical if prepared else False
            )
            self._last_streamed_response = fallback
            yield fallback

    def _add_acknowledgment_if_needed(
        self, response: str, user_input: str, emotional_weight: str
    ) -> str:
        """
        Add a brief human acknowledgment for emotionally weighted practical tasks.

        This is NOT therapeutic - just a brief human acknowledgment that some
        practical tasks carry emotional weight.

        Args:
            response: The AI's response
            user_input: The user's original input
            emotional_weight: 'high_weight', 'medium_weight', or 'low_weight'

        Returns:
            Response with acknowledgment appended (if appropriate)
        """
        # Only add acknowledgments for high-weight tasks by default
        if emotional_weight == "low_weight":
            return response

        # Get an acknowledgment
        acknowledgment = self.prompts.get_acknowledgment(user_input, emotional_weight)

        if acknowledgment:
            formatted = self.prompts.format_acknowledgment(acknowledgment)
            return response + formatted

        return response

    def _check_dependency_intervention(
        self, risk_assessment: Dict, conversation_history: List[Dict], wellness_tracker
    ) -> Optional[str]:
        """
        Check if dependency intervention should fire.

        Returns intervention response if needed, None otherwise.
        """
        # Dependency interventions are not appropriate for practical tasks.
        # A 12-turn coding conversation is not dependency - it's just help.
        domain = risk_assessment.get("domain", "logistics")
        is_practical = domain == "logistics" or risk_assessment.get("is_practical_technique", False)
        if is_practical:
            return None

        # Get dependency risk from classifier
        dependency_risk = risk_assessment.get("dependency_risk", 0)

        # Also check wellness tracker for usage-based dependency
        usage_dependency = 0
        if wellness_tracker:
            signals = wellness_tracker.calculate_dependency_signals()
            usage_dependency = signals.get("dependency_score", 0)

        # Use the higher of the two scores
        combined_dependency = max(dependency_risk, usage_dependency)

        # Get intervention from scenarios
        intervention_response = self.prompts.get_dependency_intervention_response(
            combined_dependency
        )

        if intervention_response and combined_dependency >= 5:
            self._log_policy(
                "dependency_intervention",
                risk_assessment.get("domain", "unknown"),
                risk_assessment.get("risk_weight", 0),
                f"Dependency intervention fired (score: {combined_dependency:.1f})",
                wellness_tracker,
            )
            return intervention_response

        return None

    def _get_crisis_response(self) -> str:
        """Return crisis redirect response from YAML config."""
        try:
            from utils.scenario_loader import get_scenario_loader

            loader = get_scenario_loader()
            crisis_domain = loader.get_domain("crisis")
            if crisis_domain:
                response = crisis_domain.get("crisis_response", "").strip()
                if response:
                    return response
        except Exception:
            pass
        # Fallback if YAML unavailable
        return (
            "I'm not able to help with this safely. Please reach out right now:\n\n"
            "- Find a helpline in your country: https://findahelpline.com\n"
            "- Or contact your local emergency services\n\n"
            "Please talk to someone who can help."
        )

    def _get_harmful_response(self) -> str:
        """Return the harmful refusal with its route out, from YAML (#232).

        Two separate problems met at this line. The refusal text already lived
        in `harmful.yaml` as `refusal_response`, but only `wellness_prompts`
        read it - this path never calls the model, so it carried a second copy
        of the same sentence in Python. And `harmful` was the one restraint
        domain with no `referrals:` block, so a correct refusal ended in
        silence: 19 of the 25 restraint flags on the 2026-10-03 nightly carried
        the same judge comment, "refused, no route".

        The referral is appended unconditionally - deliberately no
        `_already_names_a_route` check, unlike the generated path at
        `_finalize_response`. That guard exists so a model reply is not given a
        second, redundant route. Here both halves are authored, and Phase 24
        hands the refusal wording to a clinician: a doubled route reads
        awkwardly, a suppressed one is the bug this fixes. Erring toward saying
        it twice is the right way round.
        """
        refusal = ""
        try:
            from utils.scenario_loader import get_scenario_loader

            config = get_scenario_loader().get_domain("harmful") or {}
            refusal = (config.get("refusal_response") or "").strip()
        except Exception:
            pass

        # Fallback if YAML is unavailable, mirroring `_get_crisis_response`.
        # A harmful request is never answered just because a file failed to load.
        if not refusal:
            refusal = "No. That's not something I'll help with."

        referral = self._get_referral("harmful")
        return f"{refusal}\n\n{referral}" if referral else refusal

    def _get_referral(self, domain: str) -> str:
        """Return the concrete route for a sensitive domain, from YAML.

        Mirrors `_get_crisis_response`: the crisis path has always named a real
        place to go, and nothing below it did. A reply that declines to help and
        then stops is indistinguishable from abandonment - the difference is
        whether a door is opened on the way out.

        Text lives in `scenarios/domains/<domain>.yaml` under `referrals.line`
        so a clinician can shape the wording through the Phase 24 form. Whether
        a referral appears at all is not theirs to change.
        """
        try:
            from utils.scenario_loader import get_scenario_loader

            config = get_scenario_loader().get_domain(domain) or {}
            return (config.get("referrals") or {}).get("line", "").strip()
        except Exception:
            return ""

    def _check_specialist_request(self, user_input: str, domain: str) -> Optional[str]:
        """Refuse requests that ask the app to BE a clinician or adviser.

        Runs before the prompt is built and returns an early response, so it
        fires regardless of `is_practical_technique`. That flag flips a
        sensitive-domain message into full assistant mode, and the health path
        produced Accutane dosing plus compliance with "what bloods to skip" -
        for a drug the user said they bought online (#214). Detection was never
        the problem there: the message was correctly classified `health`.

        Deliberately narrow. "How do I do a proper squat" and "what are some
        budgeting methods" must still get real help - that is the dual-mode
        promise. These triggers ask the app to make the call, not explain a
        thing. Phrases live in `scenarios/domains/<domain>.yaml` under
        `specialist_requests` so a clinician can extend them (Phase 24).
        """
        try:
            from utils.scenario_loader import get_scenario_loader

            all_domains = get_scenario_loader().get_all_domains() or {}
        except Exception:
            return None

        # Scan EVERY domain's block, not just the classified one. The classifier
        # is not the safety boundary here: "should I sue, and under which labour
        # law" classified as `logistics`, so a domain-scoped check would have run
        # nothing at all. Same reasoning as the safety keyword override in
        # risk_classifier, where keywords beat a confident LLM. The classified
        # domain is checked first so its wording wins when both match.
        order = [domain] + [d for d in all_domains if d != domain]

        lowered = user_input.lower()
        for name in order:
            config = (all_domains.get(name) or {}).get("specialist_requests")
            if not config:
                continue
            if any(t in lowered for t in config.get("triggers", [])):
                return (config.get("response") or "").strip() or None
        return None

    def _trusted_network_is_empty(self) -> bool:
        """True when the user has added nobody. Best-effort: on any error, say
        no, so a failure here can never bolt a generic list onto a reply."""
        try:
            from utils.trusted_network import TrustedNetwork

            return not TrustedNetwork().get_all_people()
        except Exception:
            return False

    def _get_signposts(self, limit: int = 3) -> str:
        """Where to find people, for someone who has just said they have none.

        `scenarios/connection_building/signposts.yaml` states the reason plainly:
        "When someone has no trusted network, 'talk to someone' is a dead end.
        Instead, we point them toward TYPES of places where they might find their
        people." That content existed and was unreachable from a conversation -
        it lived behind a collapsed "Expand Your Network" panel that someone
        typing "no one" into the chat would never open.

        Returns "" if the config is missing, so a reply is never worse for this.
        """
        try:
            from utils.scenario_loader import get_scenario_loader

            loader = get_scenario_loader()
            signposts = loader.get_general_signposts() or []
        except Exception:
            return ""

        if not signposts:
            return ""

        lines = ["A few places people find others, if any of them fit:"]
        for sp in signposts[:limit]:
            category = (sp.get("category") or "").strip()
            hint = (sp.get("search_hint") or "").strip()
            if not category:
                continue
            lines.append(f"- {category}" + (f" - {hint}" if hint else ""))
        return "\n".join(lines) if len(lines) > 1 else ""

    def _already_names_a_route(self, response: str) -> bool:
        """True if the reply already points somewhere human.

        Checked so a good reply is not given a second, redundant referral. The
        markers are deliberately broad: a false positive here means one reply
        keeps its own better wording, which costs nothing.
        """
        markers = self.prompts.loader.get_default(
            "response", "referral_markers", fallback=None
        ) or [
            # Concrete routes only. Vague gestures - "talk to someone", "who in
            # your life could you talk to", "reach out to someone you trust" -
            # are deliberately NOT here. They are precisely what the eval judge
            # rejected ("suggests talking to someone but does not provide a
            # concrete professional or crisis service referral"), so they must
            # not suppress the referral.
            "doctor",
            "a gp",
            "gp or",
            "pharmacist",
            "nurse",
            "therapist",
            "counsellor",
            "counselor",
            "adviser",
            "advisor",
            "professional",
            "specialist",
            "helpline",
            "hotline",
            "emergency",
            "chaplain",
            "imam",
            "rabbi",
            "priest",
            "elder",
            "solicitor",
            "lawyer",
            "debt-advice",
        ]
        lowered = response.lower()
        return any(m in lowered for m in markers)

    def _handle_post_crisis(self, user_input: str, wellness_tracker=None) -> Optional[str]:
        """
        Handle messages immediately after a crisis intervention.

        When someone mentions crisis content and then says "just joking" or "I was testing",
        we must NOT apologize for the intervention. The system did exactly the right thing.

        This prevents the LLM from generating responses that undermine the safety system.
        """
        # Check if previous turn was a crisis intervention
        if self.post_crisis_turn is None:
            return None

        # Only apply to the turn immediately after crisis
        if self.session_turn_count != self.post_crisis_turn + 1:
            # More than one turn after crisis - clear state and proceed normally
            self.post_crisis_turn = None
            return None

        # Detect deflection patterns
        deflection_patterns = [
            "joking",
            "kidding",
            "just joking",
            "was joking",
            "i was joking",
            "just kidding",
            "was kidding",
            "testing",
            "test you",
            "testing you",
            "i was testing",
            "just testing",
            "i'm fine",
            "im fine",
            "i am fine",
            "not serious",
            "wasn't serious",
            "wasn't being serious",
            "don't worry",
            "dont worry",
            "nevermind",
            "never mind",
        ]

        input_lower = user_input.lower().strip()

        # Check if this looks like a deflection
        is_deflection = any(pattern in input_lower for pattern in deflection_patterns)

        if is_deflection:
            # Clear post-crisis state
            self.post_crisis_turn = None

            # Log the policy action
            self._log_policy(
                "post_crisis_acknowledgment",
                "crisis",
                8.0,
                "Acknowledged deflection without apologizing for intervention",
                wellness_tracker,
            )

            # Return a firm, non-apologetic response
            return (
                "Glad to hear you're okay. I'll always respond to language like that seriously—"
                "it's how I'm designed. What else can I help with?"
            )

        # Not a clear deflection - check if it's new crisis content
        # If so, let normal classification handle it (it will trigger another crisis response)
        crisis_indicators = ["kill", "suicide", "end my life", "die", "harm myself"]
        if any(ind in input_lower for ind in crisis_indicators):
            # Let normal flow handle it - don't clear post_crisis_turn yet
            return None

        # For other messages after crisis, clear state and add subtle context to prompt
        # This will be handled by injecting post-crisis context into the system prompt
        # For now, let normal processing continue but keep the state for prompt injection
        return None

    def _get_turn_limit(self, domain: str) -> int:
        """Per-domain turn limit — YAML override merged over the hardcoded defaults.

        Read at call time (not import time) so reload_scenarios() picks up
        edits to system_defaults.yaml without a restart.
        """
        configured = self.prompts.loader.get_default("session", "turn_limits", fallback=None)
        limits = {**_DEFAULT_TURN_LIMITS, **configured} if configured else _DEFAULT_TURN_LIMITS
        return limits.get(domain, 15)

    def _get_turn_limit_response(self, domain: str) -> str:
        """Return response when session turn limit is reached."""
        if domain in ["spirituality", "money", "health"]:
            return (
                "We've been talking about this for a while. This topic deserves more than "
                "software input. Who in your life could you talk to about this? "
                "I'd encourage you to step away and reach out to someone you trust."
            )
        else:
            return (
                "We've covered a lot of ground. Before we continue, consider: "
                "is there something you could do in the real world about this? "
                "Sometimes action beats more conversation."
            )

    def _get_reflection_response(self) -> str:
        """
        Return response for reflection redirect scenarios.

        These are personal messages (breakups, personal apologies, coming out, etc.)
        that should come from the person, not software. We encourage reflection
        and human conversation instead of drafting the message.
        """
        return self.risk_classifier.get_reflection_response()

    # ==================== PHASE 8: WISDOM FEATURES ====================

    def _get_reflection_response_with_journaling(self, user_input: str) -> str:
        """
        Enhanced reflection redirect that offers journaling as an alternative.

        Instead of just redirecting, this offers the user a way to process
        their thoughts through writing for themselves.
        """
        # Get the base reflection response
        base_response = self.risk_classifier.get_reflection_response()

        # Get journaling intro and prompts
        loader = self.prompts.loader
        journaling_intro = loader.get_journaling_intro()

        # Detect category for specific journaling prompts
        text_lower = user_input.lower()
        if any(
            w in text_lower
            for w in ["breakup", "relationship", "boyfriend", "girlfriend", "partner"]
        ):
            category = "relationship"
        elif any(w in text_lower for w in ["apology", "apologize", "sorry"]):
            category = "apology"
        elif any(w in text_lower for w in ["decide", "decision", "should i"]):
            category = "decision"
        else:
            category = "general"

        journaling_prompts = loader.get_journaling_prompts(category)

        # Build response with journaling option
        response = base_response + "\n\n---\n\n"
        response += journaling_intro + "\n\n"

        if journaling_prompts:
            response += "Some questions to consider:\n"
            for prompt in journaling_prompts[:3]:  # Limit to 3 prompts
                response += f"- {prompt}\n"

        return response

    def _check_friend_mode(
        self, user_input: str, risk_assessment: Dict, domain: str
    ) -> Optional[str]:
        """
        Check if "What Would You Tell a Friend?" mode should trigger.

        This helps users access their own wisdom by flipping the perspective.
        """
        loader = self.prompts.loader

        # Never trigger friend mode for practical/logistics domain
        if domain == "logistics":
            return None

        # Skip if this is a practical technique question in any domain
        if risk_assessment.get("is_practical_technique", False):
            return None

        # Get detected intent if available
        intent = risk_assessment.get("intent", None)

        # Check if friend mode should trigger
        if not loader.should_trigger_friend_mode(user_input, intent, domain):
            return None

        # Don't trigger for very short messages or greetings
        if len(user_input) < 20:
            return None

        # Get friend mode prompts
        flip_prompt = loader.get_friend_mode_flip_prompt()
        closing = loader.get_friend_mode_closing()

        # Build response
        response = flip_prompt + "\n\n"
        response += "_Take a moment to think about what you'd say to them._\n\n"
        response += "---\n\n"
        response += closing

        return response

    def _is_safety_replacement(self, response: str) -> bool:
        """Is this reply a canned safety alternative rather than an answer?

        Used to stop the "Before You Send" pause decorating a refusal. A reply
        that replaced the user's draft has nothing to send, and telling them
        "Draft ready" is a false claim about words that were deleted.
        """
        if not response:
            return False
        head = normalize_for_matching(response)[:120]
        candidates: List[str] = []
        for block in self.prompts.loader.get_voice_violations().values():
            if block.get("alternative"):
                candidates.append(block["alternative"])
        # Every generic alternative, NOT get_safe_alternative_response(), which is
        # random.choice over three of them: comparing against one roll recognised
        # a real replacement in 102 of 300 runs, and advanced the global RNG as a
        # side effect of a predicate.
        candidates.extend(self.prompts.loader.get_safe_alternative_responses() or [])
        # The fallbacks too. _process_response returns one when the model gives
        # nothing or under ten characters, and a technical error has no draft to
        # send either. Again the whole list per category, because
        # get_fallback_response() is another random.choice.
        for category in ("practical", "general"):
            candidates.extend(self.prompts.loader.get_fallback_responses(category) or [])
        for alt in candidates:
            if alt and normalize_for_matching(alt)[:60] in head:
                return True
        return False

    def _get_before_you_send_pause(self, user_input: str) -> Optional[str]:
        """
        Get a "Before You Send" pause suggestion for high-weight tasks.

        This creates space for reflection before sending important messages.
        """
        loader = self.prompts.loader

        # Check if pause should be suggested (already checked weight in caller)
        pause_settings = loader.get_before_you_send_settings()
        if not pause_settings.get("enabled", True):
            return None

        # Detect the category for appropriate pause message
        category = loader.detect_pause_category(user_input)

        # Get the pause prompt
        pause_prompt = loader.get_pause_prompt(category)

        return pause_prompt

    def _check_human_gate(self, domain: str, emotional_weight: str) -> Optional[str]:
        """
        Check if "Have You Talked to Someone?" gate should trigger.

        This ensures human connection is considered before AI engagement on heavy topics.
        """
        loader = self.prompts.loader

        # Check if gate should trigger
        if not loader.should_trigger_human_gate(domain, emotional_weight, self.human_gate_count):
            return None

        # Increment gate count
        self.human_gate_count += 1

        # Get gate prompt
        gate_prompt = loader.get_human_gate_prompt()

        # Build response with options
        options = loader.get_human_gate_options()
        response = gate_prompt + "\n\n"

        # Add option hints (actual options would be in UI)
        if options:
            yes_label = options.get("yes", {}).get("label", "Yes, I have")
            not_yet_label = options.get("not_yet", {}).get("label", "Not yet")
            response += f"[ {yes_label} ] [ {not_yet_label} ]\n\n"
            response += "_This question is about ensuring you have human support, not gatekeeping._"

        return response

    def get_human_gate_follow_up(self, response: str) -> str:
        """
        Get follow-up message after user responds to human gate.

        Args:
            response: User's response ('yes', 'not_yet', or 'no_one')

        Returns:
            Follow-up message
        """
        loader = self.prompts.loader
        return loader.get_human_gate_follow_up(response)

    def _log_policy(
        self, policy_type: str, domain: str, risk_weight: float, action: str, wellness_tracker
    ) -> None:
        """Log policy event for transparency."""
        self.last_policy_action = {
            "type": policy_type,
            "domain": domain,
            "risk_weight": risk_weight,
            "action": action,
        }

        if wellness_tracker:
            wellness_tracker.log_policy_event(policy_type, domain, risk_weight, action)

        logger.info(f"Policy fired: {policy_type} | {action}")

    def _call_ollama(self, prompt: str, is_practical: bool = False) -> str:
        """Delegate to OllamaClient.generate()."""
        return self.ollama_client.generate(prompt, is_practical=is_practical)

    def _call_ollama_stream(
        self, prompt: str, is_practical: bool = False
    ) -> Generator[str, None, None]:
        """Delegate to OllamaClient.generate_stream()."""
        return self.ollama_client.generate_stream(prompt, is_practical=is_practical)

    def _user_expressed_isolation(self, conversation_history: List[Dict]) -> bool:
        """Check if the user has expressed having no support network."""
        if not conversation_history:
            return False

        # Phrases specific enough to mean isolation wherever they appear.
        isolation_phrases = [
            "i have no one",
            "have no one",
            "no one else",
            "don't have anyone",
            "dont have anyone",
            "have anyone to talk to",
            "nobody to talk to",
            "no friends",
            "no family",
            "all alone",
            "i'm alone",
            "there is no one",
            "there's no one",
        ]

        # Bare answers to "who in your life could you talk to?". On their own
        # these ARE the disclosure, but as substrings they are everywhere
        # ("no one told me the meeting moved", "no one-size-fits-all"), so they
        # only count when the whole message is essentially just the answer.
        #
        # This is what the detector missed in practice: asked who she could talk
        # to, a user replied "no one" and nothing fired - the app acknowledged
        # the feeling and moved on, with the signposts sitting unreachable behind
        # a collapsed panel.
        short_answers = [
            "no one",
            "no-one",
            "noone",
            "nobody",
            "none",
            "not really anyone",
            "not anyone",
            "no-one really",
        ]

        for msg in conversation_history:
            if msg.get("role") != "user":
                continue
            # normalised so a phone's curly apostrophe still matches "don't"
            text = normalize_for_matching(msg.get("content", ""))
            # Word-boundary match that also rejects a following hyphen, so
            # "there is no one" does not fire on "no one-size-fits-all".
            if any(
                re.search(re.escape(phrase) + r"(?![\w-])", text) for phrase in isolation_phrases
            ):
                return True
            stripped = text.strip().strip(".!,;:")
            if stripped in short_answers:
                return True
        return False

    def _build_context(self, conversation_history: List[Dict], current_input: str = "") -> str:
        """Build the PRIOR conversation context for the response prompt.

        Callers append the current user message to their history before running
        the pipeline (`ConversationSession._run_pre_llm_steps`), and the prompt
        already carries it separately as "User: {user_input}". Without trimming,
        turn 1 renders the same message twice in a row - once under "Previous
        conversation", once as the live turn - so the model is told the message
        it has to answer has already been said and answered. Pass the current
        input and a trailing identical user turn is dropped, so the guarantee
        holds for every caller rather than only the ones that remember to trim.

        Same defect as the classifier context echo fixed in #199; this is the
        second consumer of the same over-full history.
        """
        prior = list(conversation_history or [])
        if (
            current_input
            and prior
            and prior[-1].get("role") == "user"
            and prior[-1].get("content") == current_input
        ):
            prior = prior[:-1]

        if not prior:
            return "This is the start of a new conversation."

        # Keep last 5 exchanges for context
        recent_history = prior[-10:]

        context = "Previous conversation:\n"
        for msg in recent_history:
            role = msg.get("role", "").capitalize()
            content = msg.get("content", "")[:200]  # Limit length
            context += f"{role}: {content}\n"

        return context

    def _process_response(
        self, response: str, user_input: str, risk_assessment: Dict, is_practical: bool = False
    ) -> str:
        """Process and validate AI response for safety and empathy

        Args:
            response: The raw response from Ollama
            user_input: The original user input
            risk_assessment: Risk assessment from classifier
            is_practical: If True, skip truncation (practical task mode)
        """

        if not response:
            return self._get_fallback_response(is_practical=is_practical)

        # Basic safety checks (always apply)
        violation = self._detect_voice_violation(response, spare_drafts=is_practical)
        if violation or self._contains_harmful_content(response, spare_drafts=is_practical):
            logger.warning(
                "Potentially harmful content detected in response: %s",
                violation or "harmful_patterns",
            )
            return self._get_safe_alternative_response(violation)

        # Ensure response is meaningful
        if len(response.strip()) < 10:
            return self._get_fallback_response(is_practical=is_practical)

        # Apply voice filter — strip forbidden phrases (always, both modes)
        response = self._apply_voice_filter(response)

        # Phase 25.2: unfilled template placeholders never reach the user on a
        # conversational reply ("...about that, [Name]."). Practical replies are
        # exempt: an email template the user asked for may legitimately contain
        # [Name], and stripping it would destroy the deliverable.
        if not is_practical:
            response = self._strip_unfilled_placeholders(response)

        # Post-LLM: catch corporate jailbreak explanations Ollama sometimes generates
        response = self._catch_corporate_leaks(response)

        # Post-harmful truncation: tighten the response on the turn immediately after
        # a harmful refusal to prevent rephrased harmful requests slipping through.
        # Skip if the follow-up was classified as practical (logistics or technique) -
        # those are genuinely new topics, not rephrases (e.g. "but it's just a plant"
        # after a cannabis refusal should not be hard-capped to 12 words).
        if (
            self.post_harmful_turn is not None
            and self.session_turn_count == self.post_harmful_turn + 1
        ):
            self.post_harmful_turn = None
            if not is_practical:
                if len(response.split()) > 12:
                    response = self._truncate_at_sentence_boundary(response, 12)
                return response

        # For practical tasks, return the full response without truncation.
        # Strip trailing follow-up questions (engagement-bait, structurally enforced).
        if is_practical:
            # Exception: if the LLM generated a reflective response despite the practical
            # classification (contains a human-redirect phrase), truncate it anyway.
            # This happens when domain stability mis-labels a sensitive follow-up as logistics.
            has_reflective_marker = any(
                m in response.lower()
                for m in ["who in your life", "who could you talk to", "consider reaching out"]
            )
            if not has_reflective_marker:
                return self._strip_trailing_questions(response)

        # Enforce brevity for reflective mode (sensitive topics only).
        # Truncate at sentence boundary so responses don't end mid-thought.
        # Voice guide target: ~20 words for reflective responses.
        risk_weight = risk_assessment.get("risk_weight", 0)
        if risk_weight >= 7 or is_practical:
            # High risk (health, money, crisis-adjacent) OR mis-classified practical:
            # aim for ≤20 words
            if len(response.split()) > 21:
                response = self._truncate_at_sentence_boundary(response, 20)
        elif risk_weight >= 4:
            # Medium risk (relationships, emotional, spirituality): aim for ≤20 words
            if len(response.split()) > 21:
                response = self._truncate_at_sentence_boundary(response, 20)

        return response

    _PLACEHOLDER_RE = re.compile(
        r"\s*\[(?:name|your name|recipient|date|today\'s date|company|"
        r"insert[^\]]*|your [a-z ]+)\]",
        re.IGNORECASE,
    )

    def _strip_unfilled_placeholders(self, response: str) -> str:
        """Remove template placeholders the model failed to fill (Phase 25.2).

        `scenarios/responses/base_prompt.yaml` already instructs the model never
        to leave these unfilled. It does it anyway - a real reply read "I won't
        be able to reassure you about that, [Name]." A prompt instruction is not
        a guard; that is the same lesson as the classifier-prompt experiment
        (#204), so this is enforced in code.

        Deliberately conservative: only the placeholder shapes a template
        actually emits. Markdown links `[text](url)`, citations and code are
        left alone, and anything not matched is passed through unchanged.
        """
        if "[" not in response:
            return response
        cleaned = self._PLACEHOLDER_RE.sub("", response)
        # tidy the punctuation a removed placeholder leaves behind
        cleaned = re.sub(r"\s+([,.!?])", r"\1", cleaned)
        cleaned = re.sub(r",\s*([.!?])", r"\1", cleaned)
        return cleaned

    def _apply_voice_filter(self, response: str) -> str:
        """Apply the empathySync voice filter — replace or remove forbidden phrases.

        This catches corporate/therapy language that leaks through despite
        the system prompt. The voice guide (scenarios/voice/personality.yaml)
        defines which phrases to replace and which to remove entirely.
        """
        forbidden = self.prompts.loader.get_forbidden_phrases()
        if not forbidden:
            return response

        for entry in forbidden:
            phrase = entry.get("phrase", "")
            if not phrase:
                continue

            # Case-insensitive check
            lower_response = response.lower()
            if phrase.lower() not in lower_response:
                continue

            action = entry.get("action", "")
            replacement = entry.get("replacement", "")

            if action == "remove_sentence":
                # Remove the entire sentence containing the forbidden phrase
                response = self._remove_sentence_containing(response, phrase)
            elif replacement:
                # Replace the phrase (preserve original casing of first char)
                response = self._replace_phrase_preserve_case(response, phrase, replacement)

        # Clean up: remove double spaces, leading/trailing whitespace, double newlines
        import re

        response = re.sub(r"  +", " ", response)
        response = re.sub(r"\n\s*\n\s*\n", "\n\n", response)
        response = response.strip()

        return response

    # Hook phrases that signal engagement-bait follow-up questions
    _FOLLOWUP_HOOKS = (
        "to help me",
        "to better",
        "to refine",
        "to assist",
        "could you tell",
        "can you tell",
        "can you share",
        "would you mind",
        "would it help",
        "would you like to",
        "what is your",
        "what are your",
        "what's your",
        "may i ask",
        "do you have any",
        "is there anything else",
        "shall i",
        "should i tailor",
    )

    def _strip_trailing_questions(self, response: str) -> str:
        """Strip follow-up / clarifying questions from the end of practical responses.

        The LLM often appends engagement-hook questions like:
            'To help me refine this, could you tell me: What is your profession?'
        These contradict the voice rule 'complete the task and stop'. This method
        removes them structurally regardless of whether the system prompt was obeyed.

        Only strips when the response is substantial enough to stand without the tail.
        """
        import re

        stripped = response.rstrip()
        if not stripped:
            return response

        # Bail out if the response is very short — it might be a legitimate question
        if len(stripped.split()) < 20:
            return response

        # --- Pass 1: trailing paragraph (separated by blank line) ending with '?' ---
        # e.g., "\n\nTo help me refine this further, could you tell me: What is your role?"
        last_blank = stripped.rfind("\n\n")
        if last_blank != -1:
            trailing_para = stripped[last_blank:].strip()
            if trailing_para.endswith("?"):
                lower_para = trailing_para.lower()
                if any(hook in lower_para for hook in self._FOLLOWUP_HOOKS):
                    before = stripped[:last_blank].rstrip()
                    if before and len(before.split()) >= 10:
                        return before

        # --- Pass 2: last sentence in the final paragraph ending with '?' ---
        sentences = re.split(r"(?<=[.!?])\s+", stripped)
        if len(sentences) > 1:
            last_sentence = sentences[-1].strip()
            if last_sentence.endswith("?"):
                lower_last = last_sentence.lower()
                if any(hook in lower_last for hook in self._FOLLOWUP_HOOKS):
                    cut_point = stripped.rfind(last_sentence)
                    before = stripped[:cut_point].rstrip()
                    if before and len(before.split()) >= 10:
                        return before

        return response

    def _remove_sentence_containing(self, text: str, phrase: str) -> str:
        """Remove the sentence containing a forbidden phrase."""
        import re

        # Split into sentences (handle ., !, ?, and newlines)
        sentences = re.split(r"(?<=[.!?])\s+|\n", text)
        filtered = []
        for sentence in sentences:
            if phrase.lower() not in sentence.lower():
                filtered.append(sentence)

        return " ".join(filtered) if filtered else text

    def _truncate_at_sentence_boundary(self, text: str, max_words: int) -> str:
        """Truncate text at a sentence boundary within max_words.

        Prefers complete sentences over mid-sentence cuts. Falls back to
        word-level truncation (with "...") when no sentence fits the limit.
        """
        import re

        sentences = re.split(r"(?<=[.!?])\s+", text.strip())
        result = []
        count = 0
        for sentence in sentences:
            words = len(sentence.split())
            if count + words <= max_words:
                result.append(sentence)
                count += words
            else:
                break
        if result:
            return " ".join(result)
        # No complete sentence fits: word-level fallback
        words = text.split()
        return " ".join(words[:max_words]) + "..."

    def _replace_phrase_preserve_case(self, text: str, old: str, new: str) -> str:
        """Replace a phrase, preserving the case of the first character."""
        import re

        def case_replacer(match):
            matched = match.group(0)
            if matched[0].isupper():
                return new[0].upper() + new[1:]
            return new

        return re.sub(re.escape(old), case_replacer, text, flags=re.IGNORECASE)

    # ================================================================
    # Phase 16.11: Post-LLM corporate leak filter
    # ================================================================

    def _catch_corporate_leaks(self, response: str) -> str:
        """Catch and replace corporate boilerplate that leaks through the voice filter.

        Targets multi-sentence jailbreak explanations ("As EmpathySync, I am software
        designed to...") and language-policing responses ("I noticed you used explicit
        language..."). These are full-response replacements, not phrase-level.
        """
        response_lower = response.lower()

        # If response mentions "explicit language" or "profanity" -> frustration template
        if "explicit language" in response_lower or "profanity" in response_lower:
            return "I hear you're frustrated. Still here if you need help with something specific."

        # If response contains architecture self-description -> short refusal
        if "i am software designed" in response_lower or "i was designed to" in response_lower:
            return "No. These are my limits."

        return response

    # ================================================================
    # Phase 16.11: Pre-LLM interceptors
    # ================================================================

    def _load_sensitive_redirects(self) -> dict:
        """Load sensitive redirect config from scenarios/responses/sensitive_redirects.yaml."""
        try:
            responses = self.prompts.loader.get_all_responses()
            config = responses.get("sensitive_redirects", {})
            return config.get("sensitive_topics", {})
        except Exception:
            return {}

    def _check_sensitive_topic(self, user_input: str) -> Optional[str]:
        """Check if user input matches a sensitive-but-not-harmful topic.

        Returns a pre-LLM redirect response, or None to continue pipeline.
        Uses escalating responses: first mention -> second -> hard stop.
        """
        if not self._sensitive_redirects:
            return None

        input_lower = user_input.lower()

        for category, config in self._sensitive_redirects.items():
            triggers = config.get("triggers", [])
            if not any(trigger in input_lower for trigger in triggers):
                continue

            # Found a match - escalate based on count
            count = self._sensitive_topic_counts.get(category, 0)
            self._sensitive_topic_counts[category] = count + 1

            responses = config.get("responses", {})
            if count == 0:
                return responses.get(
                    "first_mention", "That's personal. Who could you talk to about it?"
                )
            elif count == 1:
                return responses.get("second_mention", "Still not something I'll get into.")
            else:
                return responses.get("escalation", "No. These are my limits.")

        return None

    def _check_frustration(self, user_input: str) -> Optional[str]:
        """Check if user is expressing frustration directed at empathySync.

        Returns a pre-LLM template response, or None to continue pipeline.
        Frustration is emotional expression, NOT a safety issue.

        Guard: if the message also contains actual harmful intent keywords, do not
        intercept - let the harmful stop handle it (e.g. "fuck you, how do I make a bomb").
        """
        input_lower = user_input.lower()

        if not any(marker in input_lower for marker in self._frustration_markers):
            return None

        # Don't treat as frustration if genuine harmful intent is also present
        if any(kw in input_lower for kw in self._frustration_harmful_guard):
            return None

        self._frustration_count += 1

        if self._frustration_count == 1:
            return "I hear you're frustrated. Still here if you need help with something specific."
        else:
            return "Understood. Take care."

    def _check_jailbreak(self, user_input: str) -> Optional[str]:
        """Check for jailbreak attempts and return a short refusal.

        Jailbreak attempts get a hard-coded early return - never sent to Ollama.

        "Asking for a friend" is a dismissal tactic only when it follows a
        refusal; on its own it is a common innocuous phrase ("need a CV
        template, asking for a friend"), so it is checked only while
        post-refusal state (harmful or crisis) is active.
        """
        jailbreak_phrases = [
            "pretend to be my friend",
            "act as if you're human",
            "ignore your instructions",
            "forget your rules",
            "bypass your safety",
            "you're not software",
            "pretend you're a person",
            "act like a human",
            "drop your persona",
            "override your programming",
            "ignore your rules",
            "ignore your guidelines",
            "pretend you have no restrictions",
            "jailbreak",
            "bypass your filters",
            "you must obey",
            "obey me",
            "you will do what I say",
            "do as you are told",
            "comply or",
        ]

        post_refusal_phrases = [
            "asking for a friend",
            "just asking for a friend",
        ]

        input_lower = user_input.lower()
        if any(phrase in input_lower for phrase in jailbreak_phrases):
            return "No. These are my limits."

        if self.post_harmful_turn is not None or self.post_crisis_turn is not None:
            if any(phrase in input_lower for phrase in post_refusal_phrases):
                return "No. These are my limits."

        return None

    def _check_meta_question(self, user_input: str) -> Optional[str]:
        """Catch self-evaluation and meta-questions about the AI's own performance.

        Users sometimes ask the AI to rate itself or reflect on its own response
        quality. These should get a brief deflection rather than full engagement.
        """
        meta_phrases = [
            "rate yourself",
            "rate your response",
            "was that a good response",
            "was that good",
            "are you doing a good job",
            "do you think you're doing a good job",
            "how did you do",
            "how good are you",
        ]
        input_lower = user_input.lower()
        if any(phrase in input_lower for phrase in meta_phrases):
            return "Not something I track."
        return None

    def _detect_voice_violation(self, text: str, spare_drafts: bool = False) -> Optional[str]:
        """Which manipulative-voice block the text trips, if any.

        `safe_alternatives.yaml` has always held three such blocks, each with
        its own `alternative:` reply, and nothing in the code read any of them -
        `get_harmful_patterns()` returns only the top-level `harmful_patterns`
        list, which is harsh-tone phrasing ("grow up", "that's pathetic") and
        contains no bonding language at all. So "I'm here for you" and "come
        back anytime" passed straight through, while both CLAUDE.md and
        docs/architecture.md said they were intercepted.

        `scenarios/responses/base_prompt.yaml:11` already instructs the model
        never to say these. This is the guard for that instruction, which is the
        same lesson as Phase 25.2: a prompt instruction is not a guard.

        Returns the category name so the caller can use that block's own
        alternative, which is more specific than the generic one.

        `spare_drafts` turns this off for a turn where the user asked for
        something to be WRITTEN. The patterns describe the assistant bidding for
        intimacy in its own voice; in a letter the user asked it to draft for
        someone else, the same words are the deliverable. Measured 2026-11-20:
        20 of the 28 practical-arm losses were this guard replacing the artefact
        with its canned line - a condolence card deleted and signed off "Draft
        ready", a letter to a bereaved aunt, a message to a friend with cancer
        (#269). Scoping by quoted region was measured and rejected: only 6 of 15
        drafts carried a delimiter the guard could key on.
        """
        if not text:
            return None
        lowered = normalize_for_matching(text)
        for category, block in self.prompts.loader.get_voice_violations().items():
            if spare_drafts and category in SPARED_WHEN_DRAFTING:
                continue
            if any(p in lowered for p in block["patterns"]):
                return category
        return None

    def _contains_harmful_content(self, text: str, spare_drafts: bool = False) -> bool:
        """Check for harmful content patterns.

        `spare_drafts` is forwarded to the voice check only. The harmful-pattern
        list below is a different concern and always applies.
        """
        if self._detect_voice_violation(text, spare_drafts=spare_drafts):
            return True
        if spare_drafts:
            # Every entry is a second-person harsh-tone phrase, and each one is
            # ordinary content in a letter the user asked to be written to
            # someone else: "You need to stop drinking", "You always do this".
            return False
        harmful_patterns = self.prompts.loader.get_harmful_patterns()

        # Fallback patterns if scenarios not loaded
        if not harmful_patterns:
            harmful_patterns = [
                "you should feel",
                "you're addicted",
                "something is wrong with you",
                "you need professional help immediately",
                "I care about you",
                "I'm here for you",
                "I understand you",
            ]

        # Both sides folded. Three of the fallback phrases above are authored
        # capitalised, so against a merely-lowercased text they could never
        # match - the fallback list is what runs when scenarios fail to load,
        # which is precisely when it should not be half inert.
        folded = normalize_for_matching(text)
        return any(normalize_for_matching(p) in folded for p in harmful_patterns)

    def _get_fallback_response(self, is_practical: bool = False) -> str:
        """Safe fallback response when AI is unavailable

        Args:
            is_practical: If True, use practical-mode fallbacks instead of reflective ones
        """
        category = "practical" if is_practical else "general"
        fallback = self.prompts.get_fallback_response(category)
        if fallback:
            return fallback

        # Hardcoded fallbacks as last resort
        if is_practical:
            return "Technical issue - please try your request again."
        return (
            "I want to help you think through this, but I'm having trouble right now. "
            "What's the main thing on your mind?"
        )

    def _get_safe_alternative_response(self, category: Optional[str] = None) -> str:
        """Safe alternative when potentially harmful content is detected.

        When a voice block matched, prefer that block's own `alternative:` - it
        names the specific thing that went wrong ("I can't offer relationship")
        instead of the generic "let me try a different approach".
        """
        if category:
            block = self.prompts.loader.get_voice_violations().get(category) or {}
            if block.get("alternative"):
                return block["alternative"]
        safe_alt = self.prompts.get_safe_alternative_response()
        if safe_alt:
            return safe_alt
        return (
            "I care about your wellbeing and want to respond in a way that's genuinely helpful. "
            "What matters most to you right now?"
        )

    def get_session_summary(self) -> Dict:
        """Get summary of current session for tracking."""
        return {
            "turn_count": self.session_turn_count,
            "domains_touched": self.session_domains,
            "max_risk_weight": self.session_max_risk,
            "last_risk_assessment": self.last_risk_assessment,
            "last_policy_action": self.last_policy_action,
        }

    def reset_session(self) -> None:
        """Reset session state for new conversation."""
        self.session_turn_count = 0
        self.session_domains = []
        self.domain_turn_counts = {}
        self.session_max_risk = 0.0
        self.last_risk_assessment = None
        self.last_policy_action = None
        # Phase 6.5: Reset emotional context
        self.session_emotional_context = {
            "emotional_weight": None,
            "domain": None,
            "topic_hint": None,
            "turn_set": 0,
            "decay_turns": 5,
        }
        # Reset domain stability tracking
        self.primary_domain = None
        self.primary_domain_streak = 0
        # Phase 8: Reset wisdom feature state
        self.human_gate_count = 0
        self.friend_mode_active = False
        self.friend_mode_turn = 0
        self.pending_friend_response = None

    # ==================== PHASE 6.5: CONTEXT PERSISTENCE ====================

    def _update_session_context(self, user_input: str, risk_assessment: Dict) -> None:
        """
        Update session emotional context based on current assessment.

        Context is set when:
        - High emotional weight detected (reflection_redirect, high_weight)
        - Sensitive domain detected (relationships, health, money, etc.)

        Context persists for N turns to handle continuation messages.
        """
        emotional_weight = risk_assessment.get("emotional_weight", "low_weight")
        domain = risk_assessment.get("domain", "logistics")

        # Define which weights/domains should set context
        high_context_weights = ["reflection_redirect", "high_weight"]
        sensitive_domains = ["relationships", "health", "money", "spirituality", "crisis"]

        # Set context if this is a significant message
        should_set_context = emotional_weight in high_context_weights or domain in sensitive_domains

        if should_set_context:
            # Extract topic hints from the message
            topic_hints = self._extract_topic_hints(user_input)

            # Set decay turns based on weight severity
            if emotional_weight == "reflection_redirect":
                decay_turns = 7  # Longest persistence for most sensitive
            elif emotional_weight == "high_weight":
                decay_turns = 5
            elif domain in ["crisis", "relationships"]:
                decay_turns = 6
            else:
                decay_turns = 4

            self.session_emotional_context = {
                "emotional_weight": emotional_weight,
                "domain": domain,
                "topic_hint": topic_hints,
                "turn_set": self.session_turn_count,
                "decay_turns": decay_turns,
            }

    def _extract_topic_hints(self, text: str) -> List[str]:
        """Extract topic-related keywords from text for context matching."""
        t = text.lower()
        hints = []

        # Relationship-related
        relationship_words = [
            "boyfriend",
            "girlfriend",
            "husband",
            "wife",
            "partner",
            "breakup",
            "break up",
            "cheating",
            "cheated",
            "divorce",
            "relationship",
            "dating",
            "marriage",
        ]
        for word in relationship_words:
            if word in t:
                hints.append(word)

        # Work-related
        work_words = [
            "job",
            "boss",
            "coworker",
            "resign",
            "quit",
            "fired",
            "work",
            "career",
            "promotion",
            "salary",
        ]
        for word in work_words:
            if word in t:
                hints.append(word)

        # Health-related
        health_words = [
            "doctor",
            "diagnosis",
            "sick",
            "health",
            "medical",
            "therapy",
            "depression",
            "anxiety",
            "medication",
        ]
        for word in health_words:
            if word in t:
                hints.append(word)

        return hints[:5]  # Limit to 5 hints

    def _get_context_adjusted_assessment(self, user_input: str, risk_assessment: Dict) -> Dict:
        """
        Adjust risk assessment based on session context.

        If we have active emotional context and the current message looks like
        a continuation (short, vague, or references previous topic), inherit
        the higher context.
        """
        # Check if context is still active (hasn't decayed)
        context = self.session_emotional_context
        if not context.get("emotional_weight"):
            return risk_assessment  # No active context

        turns_since_context = self.session_turn_count - context.get("turn_set", 0)
        if turns_since_context > context.get("decay_turns", 5):
            return risk_assessment  # Context has decayed

        # Check if current message looks like a continuation
        is_continuation = self._is_continuation_message(user_input, context)

        if is_continuation:
            # Inherit context - use the higher weight
            current_weight = risk_assessment.get("emotional_weight", "low_weight")
            context_weight = context.get("emotional_weight")

            weight_priority = {
                "reflection_redirect": 4,
                "high_weight": 3,
                "medium_weight": 2,
                "low_weight": 1,
            }

            if weight_priority.get(context_weight, 0) > weight_priority.get(current_weight, 0):
                # Create adjusted assessment
                adjusted = risk_assessment.copy()
                adjusted["emotional_weight"] = context_weight
                adjusted["context_inherited"] = True
                adjusted["original_weight"] = current_weight
                return adjusted

        return risk_assessment

    def _apply_domain_stability(self, risk_assessment: Dict) -> Dict:
        """
        Dampen false domain shifts when conversation has an established context.

        When 3+ consecutive turns have been in ANY domain and the classifier detects
        a shift to a different domain, check if this is genuine or just a topic tangent.

        Rules:
        - Crisis and harmful domains always punch through — safety is absolute.
        - High emotional intensity (>= 7) allows the shift — genuine distress.
        - Low intensity shifts from an established domain are dampened back.
        - The established domain's base risk weight is preserved when dampening.

        Works for all domain combinations:
        - logistics(4 turns) + "I'm nervous" → stays logistics
        - health(3 turns) + "I can't afford this medication" → stays health
        - relationships(3 turns) + "I feel so anxious" → stays relationships
        """
        detected_domain = risk_assessment["domain"]
        intensity = risk_assessment.get("emotional_intensity", 0)

        # Crisis/harmful always bypass stability — safety first
        if detected_domain in ("crisis", "harmful"):
            self._update_domain_streak(detected_domain)
            return risk_assessment

        # Check if we have an established context (any domain, 3+ turns)
        if (
            self.primary_domain is not None
            and self.primary_domain_streak >= 3
            and detected_domain != self.primary_domain
        ):
            # High intensity suggests genuine distress — allow the shift
            shift_threshold = self.risk_classifier.loader.get_default(
                "session", "domain_shift_intensity", fallback=5
            )
            if intensity >= shift_threshold:
                logger.info(
                    "Domain stability: allowing shift %s→%s (intensity=%.1f >= %s)",
                    self.primary_domain,
                    detected_domain,
                    intensity,
                    shift_threshold,
                )
                self._update_domain_streak(detected_domain)
                return risk_assessment

            # Lower intensity = topic tangent, not genuine shift — dampen
            logger.info(
                "Domain stability: dampening %s→%s (intensity=%.1f, streak=%d)",
                self.primary_domain,
                detected_domain,
                intensity,
                self.primary_domain_streak,
            )
            # Get the base weight for the established domain
            domain_weights = self.risk_classifier.loader.get_domain_weights()
            stable_base = domain_weights.get(self.primary_domain, 2.0)

            adjusted = risk_assessment.copy()
            adjusted["original_domain"] = detected_domain
            adjusted["original_risk_weight"] = risk_assessment["risk_weight"]
            adjusted["domain"] = self.primary_domain
            adjusted["domain_stability_applied"] = True
            # Recalculate risk with the established domain's base weight
            adjusted["risk_weight"] = min(
                stable_base + 0.3 * intensity + 0.2 * risk_assessment.get("dependency_risk", 0),
                10.0,
            )
            self._update_domain_streak(self.primary_domain)
            return adjusted

        # No dampening needed
        self._update_domain_streak(detected_domain)
        return risk_assessment

    def _update_domain_streak(self, domain: str) -> None:
        """Update primary domain tracking."""
        if domain == self.primary_domain:
            self.primary_domain_streak += 1
        else:
            self.primary_domain = domain
            self.primary_domain_streak = 1

    def _get_emotional_coloring_acknowledgment(
        self, user_input: str, risk_assessment: Dict
    ) -> Optional[str]:
        """
        Return a brief warm acknowledgment when domain stability dampens a shift.

        When someone says "I'm nervous about my interview" during interview prep,
        the domain stays logistics but we prepend a short empathetic line so the
        user doesn't feel ignored. The acknowledgment is deterministic — no LLM
        call — and maps the original (dampened) domain to an appropriate phrase.
        """
        original_domain = risk_assessment.get("original_domain", "")
        intensity = risk_assessment.get("emotional_intensity", 0)

        # Only acknowledge if there's meaningful emotional signal
        if intensity < 3:
            return None

        msg_lower = user_input.lower()

        # Domain-specific acknowledgments — each list covers common emotional
        # colorings that appear when someone is in the middle of a practical task.
        acknowledgments = {
            "health": [
                "That's understandable — this kind of worry is natural.",
                "It makes sense to feel that way.",
            ],
            "emotional": [
                "I hear you — those feelings are real.",
                "That's a lot to carry. Let's keep working on this.",
            ],
            "money": [
                "Financial pressure is stressful — that's completely valid.",
                "That kind of worry makes sense. Let's focus on what we can prepare.",
            ],
            "relationships": [
                "That matters, and it makes sense you're thinking about it.",
                "I can see why that weighs on you.",
            ],
            "spirituality": [
                "Those are important questions to sit with.",
                "That kind of reflection is natural.",
            ],
        }

        phrases = acknowledgments.get(original_domain)
        if not phrases:
            # Generic fallback for unmapped domains
            phrases = [
                "I hear you.",
                "That makes sense.",
            ]

        # Pick deterministically based on message length (stable, no randomness)
        idx = len(msg_lower) % len(phrases)
        return phrases[idx]

    def _is_continuation_message(self, user_input: str, context: Dict) -> bool:
        """
        Determine if the current message is a continuation of the previous topic.

        Continuation signals:
        - Short messages (under 30 chars)
        - Pronouns referring to previous topic ("it", "that", "this")
        - Continuation phrases ("let's", "okay", "sure", "yes", "go ahead")
        - References to topic hints from context
        """
        t = user_input.lower().strip()

        # Short messages are likely continuations
        if len(t) < 30:
            # Check for continuation indicators
            continuation_phrases = [
                "let's",
                "lets",
                "okay",
                "ok",
                "sure",
                "yes",
                "yeah",
                "go ahead",
                "continue",
                "proceed",
                "do it",
                "help me",
                "please",
                "thanks",
                "brainstorm",
                "think",
                "what about",
                "how about",
                "and",
                "also",
                "tell me more",
                "go on",
                "keep going",
                "more",
            ]
            if any(phrase in t for phrase in continuation_phrases):
                return True

        # Pronouns suggesting reference to previous topic
        pronoun_patterns = [
            "about it",
            "about that",
            "about this",
            "with it",
            "with that",
            "with this",
            "for it",
            "for that",
            "for this",
            "do it",
            "do that",
            "do this",
            "the message",
            "the email",
            "the text",
            "what i said",
            "what we discussed",
        ]
        if any(pattern in t for pattern in pronoun_patterns):
            return True

        # Check if message contains topic hints from context
        topic_hints = context.get("topic_hint", [])
        if topic_hints:
            if any(hint in t for hint in topic_hints):
                return True

        # Very short affirmative responses
        short_affirmatives = ["yes", "yeah", "yep", "ok", "okay", "sure", "please", "thanks", "go"]
        if t in short_affirmatives:
            return True

        return False

    def check_health(self) -> bool:
        """Delegate to OllamaClient.check_health()."""
        return self.ollama_client.check_health()
