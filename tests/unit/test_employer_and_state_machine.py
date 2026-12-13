"""Unit tests for employer_entity normalization, URL canonicalization, and 21-state machine."""

from __future__ import annotations

from uuid import uuid4

import pytest

from src.core.schemas.domain import JobState
from src.intelligence.dedup import compute_content_hash, cosine_similarity
from src.queue.employer import canonicalize_url, extract_employer_entity, normalize_role_title
from src.queue.state_machine import (
    TERMINAL_STATES,
    VALID_TRANSITIONS,
    InvalidStateTransitionError,
    compute_backoff_seconds,
    is_valid_transition,
)


def test_extract_employer_entity_ats_and_domains() -> None:
    """Normalizes Greenhouse/Lever/Ashby slugs and strips careers subdomains and legal suffixes."""
    assert (
        extract_employer_entity("Acme Inc.", "https://boards.greenhouse.io/acme-corp/jobs/12345")
        == "acmecorp"
    )
    assert (
        extract_employer_entity("Stripe, Inc.", "https://jobs.lever.co/stripe/abc-123") == "stripe"
    )
    assert (
        extract_employer_entity("Linear Ltd", "https://jobs.ashbyhq.com/linear-app/xyz")
        == "linearapp"
    )
    assert (
        extract_employer_entity("Monzo Bank Ltd", "https://careers.monzo.co.uk/roles/backend")
        == "monzo.co.uk"
    )
    assert (
        extract_employer_entity("Paystack Payments Inc.", "https://jobs.paystack.com/eng/1")
        == "paystack.com"
    )


def test_canonicalize_url_and_normalize_role_title() -> None:
    """Strips tracking params, normalizes host/trailing slash, and normalizes role titles."""
    url = "HTTPS://Boards.Greenhouse.IO/acme/jobs/42/?utm_source=linkedin&ref=abc&team=core"
    assert canonicalize_url(url) == "https://boards.greenhouse.io/acme/jobs/42?team=core"
    assert normalize_role_title("Senior Backend Engineer (Python / Go)!") == (
        "senior backend engineer python go"
    )


def test_state_machine_covers_all_21_states_and_terminal_invariants() -> None:
    """Every JobState is represented in VALID_TRANSITIONS and terminal states have no exits."""
    assert set(VALID_TRANSITIONS.keys()) == set(JobState)
    for state in TERMINAL_STATES:
        assert VALID_TRANSITIONS[state] == frozenset()

    assert is_valid_transition(JobState.DISCOVERED, JobState.DEDUPED)
    assert is_valid_transition(JobState.SUBMITTING, JobState.SUBMIT_UNKNOWN)
    assert is_valid_transition(JobState.SENDING, JobState.SUBMITTED)
    assert not is_valid_transition(JobState.DISCOVERED, JobState.CONFIRMED)
    assert not is_valid_transition(JobState.CONFIRMED, JobState.RETRY)

    err = InvalidStateTransitionError(uuid4(), JobState.DISCOVERED, JobState.CONFIRMED)
    assert "DISCOVERED -> CONFIRMED" in str(err)


def test_backoff_and_similarity_helpers() -> None:
    """Exponential backoff caps cleanly and cosine/content hash helpers are deterministic."""
    assert compute_backoff_seconds(0, base_seconds=30, cap_seconds=900) == 30
    assert compute_backoff_seconds(1, base_seconds=30, cap_seconds=900) == 60
    assert compute_backoff_seconds(10, base_seconds=30, cap_seconds=900) == 900

    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert compute_content_hash("Hello   World") == compute_content_hash("hello world")
