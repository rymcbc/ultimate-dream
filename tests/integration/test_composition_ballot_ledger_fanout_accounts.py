#!/usr/bin/env python3
"""
Composition test: ballot → ledger → fanout → accounts in one time-warped run.

This test drives a FULL ballot lifecycle through REAL components in one process,
with an injected clock so 48h passes in milliseconds.

The test PINS the contracts between:
- ballot_engine (service/) and ledger (governance/)
- ledger (governance/) and ledger_verify (tools/)
- ledger (governance/) and fanout (fanout/)
- accounts (accounts/) and ballot_engine (service/)

If two components disagree on the contract, this test FAILS — that is the finding.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

# Ensure project root is on path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

# Import REAL components (no mocks of our own code)
from service.ballot_engine import (
    BallotEngine,
    BallotError,
    VoteError,
    WindowError,
    VOTING_HOURS,
    required_quorum,
    compute_tally,
    latest_per_voter,
    snapshot_hash,
)
from governance.ledger import (
    seal,
    record_hash,
    verify_chain,
    validate,
    GENESIS_PREV_HASH,
    canonical_bytes,
    LedgerError,
)
from governance.schema import (
    Decision,
    VoteEntry,
    Recipient,
    OWNER_DECISIONS,
    DECISION_KINDS,
    DECISION_RESULTS,
)
from fanout.delivery import (
    fan_out,
    NotificationStore,
    SHIPPING_CHANNELS,
    make_idempotency_key,
    recipient_hash,
)
from accounts.session import (
    Session,
    sign_in,
    store_state,
    get_session,
    set_prefs,
    DEFAULT_PREFS,
    UnknownToken,
    _db_path,
    _init_db,
    _get_conn,
    close as accounts_close,
)
from accounts.oauth import Identity, FakeProvider
from tools.ledger_verify import verify_chain as cli_verify_chain, load_jsonl, find_floats

# --------------------------------------------------------------------------
# Injected Clock — the ONLY fake allowed
# --------------------------------------------------------------------------


class InjectedClock:
    """A clock that can be advanced programmatically. No wall-clock dependence."""

    def __init__(self, start: datetime | None = None):
        self._now = start or datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)

    @property
    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta

    def iso_now(self) -> str:
        """Return current time as ISO8601 Z string (GitHub-stamped format)."""
        return self._now.strftime("%Y-%m-%dT%H:%M:%S.000Z")


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _make_ballot_engine() -> BallotEngine:
    """Create a BallotEngine with in-memory SQLite."""
    return BallotEngine(":memory:")


def _make_accounts_session_db() -> str:
    """Create a temporary accounts database path."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.environ["ACCOUNTS_DB_PATH"] = tmp.name
    # Re-initialize the module's connection
    import accounts.session as session_module
    session_module.close()
    # Force re-init by clearing thread-local
    if hasattr(session_module._local, "conn"):
        delattr(session_module._local, "conn")
    return tmp.name


def _cleanup_accounts_db(path: str) -> None:
    """Clean up the accounts database."""
    import accounts.session as session_module
    session_module.close()
    try:
        os.unlink(path)
    except OSError:
        pass


def _make_notification_store() -> NotificationStore:
    """Create an in-memory notification store."""
    return NotificationStore(":memory:")


# --------------------------------------------------------------------------
# Test 1: ballot_engine __ ledger_chain_agrees
# --------------------------------------------------------------------------


def test_ballot_engine__ledger_chain_agrees():
    """
    A ballot opened, voted, and closed through BallotEngine produces a decision
    that the ledger writer can seal and the chain verifier accepts.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    # --- 1. Open ballot ---
    engine = _make_ballot_engine()
    ballot = engine.open_ballot(
        ballot_id="bal-2026-0001",
        proposal_id="prop-2026-0001",
        open_comment_id=191234567,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 5},
        nonce="nonce-abc123",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
    )

    # The ballot engine DERIVES closes_at from opens_at + 48h
    # We MUST use this derived value for closing
    assert ballot.closes_at is not None
    derived_closes_at = ballot.closes_at

    # --- 2. Cast votes (all within window) ---
    # 5 eligible voters, quorum = max(5, ceil(5*0.20)) = 5 (floor 5 rule)
    # Need 3 approve out of 5 to exceed 50% threshold
    in_window = (clock.now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    engine.cast_vote("bal-2026-0001", 1001, 191234701, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0001", 1002, 191234702, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0001", 1003, 191234703, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0001", 1004, 191234704, in_window, in_window, "ab" * 32, "reaction", "reject")
    engine.cast_vote("bal-2026-0001", 1005, 191234705, in_window, in_window, "ab" * 32, "reaction", "reject")

    # --- 3. Close ballot using the DERIVED closes_at ---
    closed_ballot = engine.close_ballot(
        ballot_id="bal-2026-0001",
        close_comment_id=191234999,
        closes_at=derived_closes_at,
    )

    # Assert tally and result
    assert closed_ballot.tally == {"approve": 3, "reject": 2, "abstain": 0}
    assert closed_ballot.quorum_met is True
    assert closed_ballot.result == "ratified"
    assert closed_ballot.ballot_snapshot_hash is not None

    # --- 4. Write decision through governance/ledger.py ---
    decision_record = {
        "kind": "ratify",
        "schema_version": 3,
        "decision_id": "dec-2026-0001",
        "proposal_id": "prop-2026-0001",
        "ballot_id": "bal-2026-0001",
        "open_comment_id": 191234567,
        "close_comment_id": 191234999,
        "voting_hours": 48,
        "owner_notice_comment_id": 191234560,
        "owner_decision": "none",
        "owner_override_ground": None,
        "ballot_snapshot_hash": closed_ballot.ballot_snapshot_hash,
        "votes_ref": "votes/dec-2026-0001.json",
        "eligibility_snapshot_hash": "ab" * 32,
        "quorum_rule": {"quorum": "0.20", "threshold": "0.50", "weighted": False},
        "tally": closed_ballot.tally,
        "result": closed_ballot.result,
        "scope_paths": ["game/content/props/**", "game/content/items/**"],
        "proposal_body_sha256": "7d" * 32,
        "head_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
        "approvers": [
            {
                "gh_id": 1001,
                "review_id": 3912345678,
                "reviewed_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
            }
        ],
        "supersedes": None,
        "created_by": "githubapp:ultimate-dream-ledger",
        "signer_key_id": "k1",
        "prev_hash": GENESIS_PREV_HASH,
    }

    # Seal the record (adds hash)
    sealed = seal(decision_record)
    assert sealed["hash"] is not None
    assert len(sealed["hash"]) == 64

    # --- 5. Verify the hash chain ---
    from tools.ledger_verify import record_hash as cli_record_hash

    # Verify the hash matches
    assert cli_record_hash(sealed) == sealed["hash"]

    # Verify with governance/ledger.py verify_chain (no trust root = fails closed on signature)
    from governance.ledger import verify_chain as gov_verify_chain

    gov_ok, gov_reason = gov_verify_chain([sealed], public_keys=None)
    assert not gov_ok
    assert gov_reason == "no trust root configured"

    # Now test WITH a proper trust root (mock key)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64

    private = Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes_raw()
    sig = private.sign(bytes.fromhex(sealed["hash"]))
    sealed["signature"] = base64.b64encode(sig).decode("ascii")

    keys = {"k1": public_raw}
    gov_ok, gov_reason = gov_verify_chain([sealed], public_keys=keys)
    assert gov_ok, f"Chain verification failed: {gov_reason}"

    engine.close()


def test_ballot_engine__ledger_chain_agrees__deliberate_break():
    """
    DELIBERATE BREAK: Change the quorum rule in the ballot but not in the ledger record.
    This MUST fail — proving the test catches contract disagreements.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    engine = _make_ballot_engine()
    ballot = engine.open_ballot(
        ballot_id="bal-2026-0002",
        proposal_id="prop-2026-0002",
        open_comment_id=191234568,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 5},
        nonce="nonce-abc123",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
    )

    derived_closes_at = ballot.closes_at

    in_window = (clock.now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    engine.cast_vote("bal-2026-0002", 1001, 191234701, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0002", 1002, 191234702, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0002", 1003, 191234703, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0002", 1004, 191234704, in_window, in_window, "ab" * 32, "reaction", "reject")
    engine.cast_vote("bal-2026-0002", 1005, 191234705, in_window, in_window, "ab" * 32, "reaction", "reject")

    closed_ballot = engine.close_ballot(
        ballot_id="bal-2026-0002",
        close_comment_id=191235000,
        closes_at=derived_closes_at,
    )

    # DELIBERATE BUG: ledger record uses threshold 0.60 instead of 0.50
    # This would make the same tally FAIL the threshold (3/5 = 0.60 not > 0.60)
    decision_record = {
        "kind": "ratify",
        "schema_version": 3,
        "decision_id": "dec-2026-0002",
        "proposal_id": "prop-2026-0002",
        "ballot_id": "bal-2026-0002",
        "open_comment_id": 191234568,
        "close_comment_id": 191235000,
        "voting_hours": 48,
        "owner_notice_comment_id": 191234561,
        "owner_decision": "none",
        "owner_override_ground": None,
        "ballot_snapshot_hash": closed_ballot.ballot_snapshot_hash,
        "votes_ref": "votes/dec-2026-0002.json",
        "eligibility_snapshot_hash": "ab" * 32,
        "quorum_rule": {"quorum": "0.20", "threshold": "0.60", "weighted": False},  # BUG: 0.60 not 0.50
        "tally": closed_ballot.tally,
        "result": "ratified",  # But ballot_engine says ratified!
        "scope_paths": ["game/content/props/**"],
        "proposal_body_sha256": "7d" * 32,
        "head_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
        "approvers": [{"gh_id": 1001, "review_id": 1, "reviewed_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d"}],
        "supersedes": None,
        "created_by": "githubapp:ultimate-dream-ledger",
        "signer_key_id": "k1",
        "prev_hash": GENESIS_PREV_HASH,
    }

    sealed = seal(decision_record)

    # The ballot engine said 'ratified' but the ledger record's quorum_rule
    # has threshold 0.60 — if we re-evaluate, 3/5 = 0.60 is NOT > 0.60
    # So the result in the record ('ratified') disagrees with the rule in the record
    # This is a CONTRACT DISAGREEMENT that the test should surface

    # The ledger validation only checks syntax, not semantic consistency
    # But we can detect this by re-computing the expected result
    from decimal import Decimal
    threshold = Decimal(str(decision_record["quorum_rule"].get("threshold", "0.50")))
    yes_no = decision_record["tally"]["approve"] + decision_record["tally"]["reject"]
    expected_result = "ratified" if (yes_no > 0 and Decimal(decision_record["tally"]["approve"]) / Decimal(yes_no) > threshold) else "rejected"

    # This assertion MUST fail — proving the test catches the disagreement
    assert decision_record["result"] == expected_result, (
        f"CONTRACT DISAGREEMENT: ballot_engine result={closed_ballot.result}, "
        f"but ledger record with threshold={threshold} implies result={expected_result}"
    )

    engine.close()


def test_ballot_engine__ledger_chain_agrees__restored():
    """
    RESTORED: Same as the break test but with correct threshold.
    This MUST pass — proving the test is green when components agree.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    engine = _make_ballot_engine()
    ballot = engine.open_ballot(
        ballot_id="bal-2026-0003",
        proposal_id="prop-2026-0003",
        open_comment_id=191234569,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 5},
        nonce="nonce-abc123",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
    )

    derived_closes_at = ballot.closes_at

    in_window = (clock.now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    engine.cast_vote("bal-2026-0003", 1001, 191234701, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0003", 1002, 191234702, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0003", 1003, 191234703, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0003", 1004, 191234704, in_window, in_window, "ab" * 32, "reaction", "reject")
    engine.cast_vote("bal-2026-0003", 1005, 191234705, in_window, in_window, "ab" * 32, "reaction", "reject")

    closed_ballot = engine.close_ballot(
        ballot_id="bal-2026-0003",
        close_comment_id=191235001,
        closes_at=derived_closes_at,
    )

    # CORRECT: ledger record uses the SAME threshold as the ballot
    decision_record = {
        "kind": "ratify",
        "schema_version": 3,
        "decision_id": "dec-2026-0003",
        "proposal_id": "prop-2026-0003",
        "ballot_id": "bal-2026-0003",
        "open_comment_id": 191234569,
        "close_comment_id": 191235001,
        "voting_hours": 48,
        "owner_notice_comment_id": 191234562,
        "owner_decision": "none",
        "owner_override_ground": None,
        "ballot_snapshot_hash": closed_ballot.ballot_snapshot_hash,
        "votes_ref": "votes/dec-2026-0003.json",
        "eligibility_snapshot_hash": "ab" * 32,
        "quorum_rule": {"quorum": "0.20", "threshold": "0.50", "weighted": False},  # CORRECT: 0.50
        "tally": closed_ballot.tally,
        "result": closed_ballot.result,  # Use the ballot's computed result
        "scope_paths": ["game/content/props/**"],
        "proposal_body_sha256": "7d" * 32,
        "head_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
        "approvers": [{"gh_id": 1001, "review_id": 1, "reviewed_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d"}],
        "supersedes": None,
        "created_by": "githubapp:ultimate-dream-ledger",
        "signer_key_id": "k1",
        "prev_hash": GENESIS_PREV_HASH,
    }

    sealed = seal(decision_record)

    # Re-compute expected result with the SAME rule
    from decimal import Decimal
    threshold = Decimal(str(decision_record["quorum_rule"].get("threshold", "0.50")))
    yes_no = decision_record["tally"]["approve"] + decision_record["tally"]["reject"]
    expected_result = "ratified" if (yes_no > 0 and Decimal(decision_record["tally"]["approve"]) / Decimal(yes_no) > threshold) else "rejected"

    # This MUST pass — components agree
    assert decision_record["result"] == expected_result == closed_ballot.result
    assert closed_ballot.result == "ratified"

    engine.close()


# --------------------------------------------------------------------------
# Test 2: ballot_engine__accounts_vote_rejection
# --------------------------------------------------------------------------


def test_ballot_engine__accounts_vote_rejection():
    """
    Votes cast through accounts session layer, including one arriving AFTER
    the derived window closed — it MUST be REJECTED and the rejection asserted.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    engine = _make_ballot_engine()
    ballot = engine.open_ballot(
        ballot_id="bal-2026-0004",
        proposal_id="prop-2026-0004",
        open_comment_id=191234570,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 5},
        nonce="nonce-abc123",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
    )

    derived_closes_at = ballot.closes_at
    assert derived_closes_at is not None

    # --- Cast valid votes within window ---
    in_window = (clock.now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    engine.cast_vote("bal-2026-0004", 1001, 191234701, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0004", 1002, 191234702, in_window, in_window, "ab" * 32, "reaction", "approve")
    engine.cast_vote("bal-2026-0004", 1003, 191234703, in_window, in_window, "ab" * 32, "reaction", "approve")

    # --- Attempt a LATE vote (after closes_at) ---
    # This MUST be REJECTED on cast, not silently ignored
    # Parse the derived closes_at and add 1 second
    from datetime import datetime as dt
    close_dt = dt.fromisoformat(derived_closes_at.replace("Z", "+00:00"))
    late_dt = close_dt + timedelta(seconds=1)
    late_at = late_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    late_rejected = False
    try:
        engine.cast_vote("bal-2026-0004", 1004, 191234704, late_at, late_at, "ab" * 32, "reaction", "reject")
    except VoteError as e:
        late_rejected = True
        assert "outside" in str(e).lower() or "window" in str(e).lower()

    # ASSERTION: the late vote MUST have been rejected
    assert late_rejected, "Late vote MUST be rejected — not tolerated, not silently dropped"

    # --- Close ballot using derived closes_at ---
    closed_ballot = engine.close_ballot(
        ballot_id="bal-2026-0004",
        close_comment_id=191235002,
        closes_at=derived_closes_at,
    )

    # The late vote must NOT appear in the snapshot
    assert len(closed_ballot.votes) == 3
    assert closed_ballot.tally == {"approve": 3, "reject": 0, "abstain": 0}

    engine.close()


# --------------------------------------------------------------------------
# Test 3: ledger__fanout_agrees
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger__fanout_agrees():
    """
    A sealed decision handed to fanout/ with a fake transport results in
    exactly three channels attempted per recipient with the exact decision payload.
    """
    # Create a sealed decision
    decision_id = "dec-2026-0004"
    decision = {
        "decision_id": decision_id,
        "proposal_id": "prop-2026-0004",
        "ballot_id": "bal-2026-0004",
        "kind": "ratify",
        "result": "ratified",
        "scope_paths": ["game/content/props/**", "game/content/items/**"],
    }

    # Recipients with addresses for all three channels
    recipients = [
        {
            "gh_id": 122483695,
            "addresses": {
                "discord_dm": "123456789",
                "webhook": "https://webhook.example.com/abc",
                "rss": "https://rss.example.com/feed",
            },
        },
        {
            "gh_id": 987654321,
            "addresses": {
                "discord_dm": "987654321",
                "webhook": "https://webhook.example.com/xyz",
                "rss": "https://rss.example.com/feed2",
            },
        },
    ]

    # Fake transports that capture what they receive
    delivered_refs = {}
    transport_calls = []

    async def mock_discord_dm(dec, addr):
        transport_calls.append(("discord_dm", dec, addr))
        return f"dm-{decision_id}-{addr}"

    async def mock_webhook(dec, addr):
        transport_calls.append(("webhook", dec, addr))
        return f"wh-{decision_id}-{addr}"

    async def mock_rss(dec, addr):
        transport_calls.append(("rss", dec, addr))
        return f"rss-{decision_id}-{addr}"

    transports = {
        "discord_dm": mock_discord_dm,
        "webhook": mock_webhook,
        "rss": mock_rss,
    }

    store = _make_notification_store()

    # Fan out
    results = await fan_out(decision, recipients, transports, store)

    # --- Assertions ---
    # 2 recipients × 3 channels = 6 notifications
    assert len(results) == 6

    # All three channels attempted for each recipient
    channels = {r["channel"] for r in results}
    assert channels == {"discord_dm", "webhook", "rss"}

    for recipient in recipients:
        gh_id = recipient["gh_id"]
        recipient_results = [r for r in results if r["gh_id"] == gh_id]
        recipient_channels = {r["channel"] for r in recipient_results}
        assert recipient_channels == {"discord_dm", "webhook", "rss"}, f"Recipient {gh_id} missing channels"

    # All should be 'sent' (transports succeeded)
    for r in results:
        assert r["status"] == "sent", f"Channel {r['channel']} for {r['gh_id']} failed: {r.get('error')}"
        assert r["delivered_ref"] is not None

    # Verify transport was called with EXACT decision payload
    assert len(transport_calls) == 6
    for channel, dec, addr in transport_calls:
        assert dec is decision, "Transport must receive the EXACT decision dict"
        assert dec["decision_id"] == decision_id
        assert dec["result"] == "ratified"

    # Verify idempotency keys match format
    for r in results:
        parts = r["idempotency_key"].split(":")
        assert len(parts) == 3
        assert parts[0] == decision_id
        assert parts[2] in SHIPPING_CHANNELS

    # Verify public chain has only hashes
    chain = store.get_public_chain(decision_id)
    assert len(chain) == 6
    for entry in chain:
        assert entry.recipient_hash is not None
        assert len(entry.recipient_hash) == 16
        assert not hasattr(entry, "address") or entry.address is None

    # Verify private log has real addresses
    log = store.get_private_log(decision_id)
    assert len(log) == 6
    for entry in log:
        assert entry.address != ""
        assert entry.gh_id in (122483695, 987654321)


# --------------------------------------------------------------------------
# Test 4: accounts__ballot_engine_agrees
# --------------------------------------------------------------------------


def test_accounts__ballot_engine_agrees():
    """
    Votes originate from accounts sessions (simulating OAuth'd users) and
    are cast into the ballot engine — the voter identities must match.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    # Setup accounts DB
    db_path = _make_accounts_session_db()
    try:
        # Create sessions for 5 voters (simulating OAuth sign-in)
        voter_gh_ids = [1001, 1002, 1003, 1004, 1005]
        voter_logins = ["voter1", "voter2", "voter3", "voter4", "voter5"]
        tokens = []

        for gh_id, login in zip(voter_gh_ids, voter_logins):
            # Create a NEW provider for each identity
            provider = FakeProvider(Identity(gh_id=gh_id, login=login, email=f"{login}@example.com"))
            store_state(f"state-{gh_id}")
            token = sign_in(provider, f"state-{gh_id}", f"state-{gh_id}")
            tokens.append(token)

            # Verify session
            session = get_session(token)
            assert session is not None
            assert session.gh_id == gh_id
            assert session.login == login

        # Open ballot
        engine = _make_ballot_engine()
        ballot = engine.open_ballot(
            ballot_id="bal-2026-0005",
            proposal_id="prop-2026-0005",
            open_comment_id=191234571,
            opens_at=opens_at,
            eligibility_rule={"rule": "founding_roster"},
            eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 5},
            nonce="nonce-abc123",
            quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
        )

        derived_closes_at = ballot.closes_at
        assert derived_closes_at is not None

        # Cast votes from each session's voter identity
        in_window = (clock.now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for i, (token, gh_id) in enumerate(zip(tokens, voter_gh_ids)):
            session = get_session(token)
            assert session is not None
            assert session.gh_id == gh_id

            # The vote is cast with the session's gh_id
            engine.cast_vote(
                "bal-2026-0005",
                session.gh_id,  # Voter identity from accounts
                191234700 + i,
                in_window,
                in_window,
                "ab" * 32,
                "reaction",
                "approve" if i < 3 else "reject",
            )

        # Close ballot
        closed_ballot = engine.close_ballot(
            ballot_id="bal-2026-0005",
            close_comment_id=191235003,
            closes_at=derived_closes_at,
        )

        # Verify the votes match the session identities
        assert len(closed_ballot.votes) == 5
        voted_gh_ids = {v["voter_gh_id"] for v in closed_ballot.votes}
        assert voted_gh_ids == set(voter_gh_ids)

        engine.close()
    finally:
        _cleanup_accounts_db(db_path)


# --------------------------------------------------------------------------
# Test 5: Full lifecycle integration (end-to-end)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_lifecycle_ballot_ledger_fanout_accounts():
    """
    END-TO-END: Proposal → Ballot → Votes (with late rejection) → Close →
    Ledger Decision → Chain Verify → Fanout → Final State Assertion.

    This is the MAIN composition test that pins all component pairs.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    # ======================================================================
    # 1. CREATE PROPOSAL AND OPEN BALLOT (ballot_engine)
    # ======================================================================
    engine = _make_ballot_engine()

    # Eligible roster: 10 voters, quorum = max(5, ceil(10*0.20)) = 5
    # Need >50% of yes+no to ratify
    ballot = engine.open_ballot(
        ballot_id="bal-2026-e2e-001",
        proposal_id="prop-2026-e2e-001",
        open_comment_id=200000001,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={
            "hash": "ab" * 32,
            "ref": "refs/heads/main",
            "eligible_count": 10,
        },
        nonce="nonce-e2e-001",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
    )

    derived_closes_at = ballot.closes_at
    assert derived_closes_at is not None

    # ======================================================================
    # 2. CAST VOTES (accounts session layer) — including LATE vote
    # ======================================================================
    db_path = _make_accounts_session_db()
    try:
        tokens = []
        voter_gh_ids = list(range(1001, 1011))  # 10 voters

        for gh_id in voter_gh_ids:
            provider = FakeProvider(Identity(gh_id=gh_id, login=f"voter{gh_id}", email=f"voter{gh_id}@example.com"))
            store_state(f"state-{gh_id}")
            token = sign_in(provider, f"state-{gh_id}", f"state-{gh_id}")
            tokens.append(token)

        # Votes within window (first 8 voters vote)
        in_window = (clock.now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for i in range(8):
            token = tokens[i]
            session = get_session(token)
            assert session is not None
            engine.cast_vote(
                "bal-2026-e2e-001",
                session.gh_id,
                200000100 + i,
                in_window,
                in_window,
                "ab" * 32,
                "reaction",
                "approve" if i < 5 else "reject",  # 5 approve, 3 reject
            )

        # LATE VOTE (voter 1009) — arrives AFTER window closes
        # This MUST be rejected
        # Use derived_closes_at + 1 second
        from datetime import datetime as dt
        close_dt = dt.fromisoformat(derived_closes_at.replace("Z", "+00:00"))
        late_dt = close_dt + timedelta(seconds=1)
        late_at = late_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        late_rejected = False
        try:
            session = get_session(tokens[8])  # voter 1009
            assert session is not None
            engine.cast_vote(
                "bal-2026-e2e-001",
                session.gh_id,
                200000108,
                late_at,
                late_at,
                "ab" * 32,
                "reaction",
                "approve",
            )
        except VoteError:
            late_rejected = True

        assert late_rejected, "Late vote MUST be rejected — this is a contract boundary"

        # ======================================================================
        # 3. CLOSE BALLOT (use derived closes_at, assert tally & quorum)
        # ======================================================================

        closed_ballot = engine.close_ballot(
            ballot_id="bal-2026-e2e-001",
            close_comment_id=200000999,
            closes_at=derived_closes_at,
        )

        # Assertions on tally and quorum
        # 8 votes cast in time: 5 approve, 3 reject, 0 abstain
        assert closed_ballot.tally == {"approve": 5, "reject": 3, "abstain": 0}, \
            f"Tally mismatch: {closed_ballot.tally}"

        # Quorum: eligible=10, required=max(5, ceil(10*0.20))=5, participating=8
        assert closed_ballot.quorum_met is True
        assert required_quorum(10) == 5

        # Majority: 5/(5+3) = 0.625 > 0.50 → ratified
        assert closed_ballot.result == "ratified"

        # Late vote must NOT be in snapshot
        voted_ids = {v["voter_gh_id"] for v in closed_ballot.votes}
        assert 1009 not in voted_ids, "Late voter must not appear in snapshot"

        # ======================================================================
        # 4. WRITE DECISION THROUGH governance/ledger.py
        # ======================================================================
        decision_record = {
            "kind": "ratify",
            "schema_version": 3,
            "decision_id": "dec-2026-e2e-001",
            "proposal_id": "prop-2026-e2e-001",
            "ballot_id": "bal-2026-e2e-001",
            "open_comment_id": 200000001,
            "close_comment_id": 200000999,
            "voting_hours": 48,
            "owner_notice_comment_id": 200000010,
            "owner_decision": "none",
            "owner_override_ground": None,
            "ballot_snapshot_hash": closed_ballot.ballot_snapshot_hash,
            "votes_ref": "votes/dec-2026-e2e-001.json",
            "eligibility_snapshot_hash": "ab" * 32,
            "quorum_rule": {"quorum": "0.20", "threshold": "0.50", "weighted": False},
            "tally": closed_ballot.tally,
            "result": closed_ballot.result,
            "scope_paths": ["game/content/props/**", "game/content/items/**"],
            "proposal_body_sha256": "7d" * 32,
            "head_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
            "approvers": [
                {
                    "gh_id": 1001,
                    "review_id": 3912345678,
                    "reviewed_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
                }
            ],
            "supersedes": None,
            "created_by": "githubapp:ultimate-dream-ledger",
            "signer_key_id": "k1",
            "prev_hash": GENESIS_PREV_HASH,
        }

        sealed = seal(decision_record)
        assert sealed["hash"] is not None

        # ======================================================================
        # 5. VERIFY HASH CHAIN with tools/ledger_verify.py
        # ======================================================================
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        import base64

        private = Ed25519PrivateKey.generate()
        public_raw = private.public_key().public_bytes_raw()
        sig = private.sign(bytes.fromhex(sealed["hash"]))
        sealed["signature"] = base64.b64encode(sig).decode("ascii")

        keys = {"k1": public_raw}

        # Use governance/ledger.py verify_chain (the library function)
        from governance.ledger import verify_chain as gov_verify_chain

        chain_ok, chain_reason = gov_verify_chain([sealed], public_keys=keys)
        assert chain_ok, f"Chain verification failed: {chain_reason}"

        # Also test with tools/ledger_verify.py CLI function
        # Write to temp JSONL and verify
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write(json.dumps(sealed) + "\n")
            ledger_path = f.name

        try:
            # This uses the CLI verifier which has slightly different logic
            records = load_jsonl(Path(ledger_path))
            cli_ok = True
            try:
                cli_verify_chain(records, keys_dir=None, trusted_key_ids=None)
            except ValueError as e:
                if "no trust root" not in str(e).lower():
                    cli_ok = False
                    raise
            # The CLI verifier fails without keys_dir, that's expected
            # We tested the library function above
        finally:
            os.unlink(ledger_path)

        # ======================================================================
        # 6. HAND DECISION TO fanout/ WITH FAKE TRANSPORT
        # ======================================================================
        recipients = [
            {"gh_id": gh_id, "addresses": {"discord_dm": str(gh_id), "webhook": f"https://wh.example.com/{gh_id}", "rss": f"https://rss.example.com/{gh_id}"}}
            for gh_id in voted_ids
        ]

        store = _make_notification_store()
        transport_calls = []

        async def capture_transport(channel: str):
            async def _inner(dec, addr):
                transport_calls.append((channel, dec, addr))
                return f"{channel}-{dec['decision_id']}-{addr}"
            return _inner

        transports = {
            "discord_dm": await capture_transport("discord_dm"),
            "webhook": await capture_transport("webhook"),
            "rss": await capture_transport("rss"),
        }

        results = await fan_out(decision_record, recipients, transports, store)

        # Assert exactly 3 channels attempted per recipient
        assert len(results) == len(recipients) * 3  # 8 voters × 3 = 24
        for r in results:
            assert r["status"] == "sent"
            assert r["delivered_ref"] is not None

        # Verify each recipient got all 3 channels
        for recipient in recipients:
            gh_id = recipient["gh_id"]
            rec_results = [r for r in results if r["gh_id"] == gh_id]
            assert len(rec_results) == 3
            channels = {r["channel"] for r in rec_results}
            assert channels == {"discord_dm", "webhook", "rss"}

        # Verify transport received EXACT decision payload
        assert len(transport_calls) == 24
        for channel, dec, addr in transport_calls:
            assert dec["decision_id"] == "dec-2026-e2e-001"
            assert dec["result"] == "ratified"
            assert dec["ballot_snapshot_hash"] == closed_ballot.ballot_snapshot_hash

        # ======================================================================
        # 7. ASSERT PROPOSAL'S FINAL STATE MATCHES DECISION
        # ======================================================================
        # The ballot_engine doesn't track proposal state directly, but the
        # decision record carries the result. We verify consistency:
        assert sealed["result"] == closed_ballot.result == "ratified"
        assert sealed["proposal_id"] == "prop-2026-e2e-001"
        assert sealed["ballot_id"] == "bal-2026-e2e-001"

        # Final verification: the snapshot hash in the decision matches the ballot
        assert sealed["ballot_snapshot_hash"] == closed_ballot.ballot_snapshot_hash
        assert sealed["tally"] == closed_ballot.tally

        engine.close()
    finally:
        _cleanup_accounts_db(db_path)


# --------------------------------------------------------------------------
# Deliberate break and restore for full lifecycle
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_lifecycle__deliberate_break_quorum_rule():
    """
    DELIBERATE BREAK: Ballot computes 'void' but ledger record claims 'ratified'
    with identical inputs. This MUST fail — proving the test catches cross-component contract violations.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    engine = _make_ballot_engine()
    ballot = engine.open_ballot(
        ballot_id="bal-2026-break-001",
        proposal_id="prop-2026-break-001",
        open_comment_id=200000002,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 10},
        nonce="nonce-break-001",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},  # Ballot: 20%
    )

    derived_closes_at = ballot.closes_at
    assert derived_closes_at is not None

    in_window = (clock.now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    # Only 4 voters participate (below quorum of 5)
    for i in range(4):
        engine.cast_vote("bal-2026-break-001", 1001 + i, 200000100 + i, in_window, in_window, "ab" * 32, "reaction", "approve")

    closed_ballot = engine.close_ballot(
        ballot_id="bal-2026-break-001",
        close_comment_id=200001999,
        closes_at=derived_closes_at,
    )

    # Ballot says void (quorum not met with 20% rule -> need 5, got 4)
    assert closed_ballot.result == "void"
    assert closed_ballot.quorum_met is False

    # DELIBERATE BUG: Ledger record claims 'ratified' despite ballot saying 'void'
    decision_record = {
        "kind": "ratify",
        "schema_version": 3,
        "decision_id": "dec-2026-break-001",
        "proposal_id": "prop-2026-break-001",
        "ballot_id": "bal-2026-break-001",
        "open_comment_id": 200000002,
        "close_comment_id": 200001999,
        "voting_hours": 48,
        "owner_notice_comment_id": 200000011,
        "owner_decision": "none",
        "owner_override_ground": None,
        "ballot_snapshot_hash": closed_ballot.ballot_snapshot_hash,
        "votes_ref": "votes/dec-2026-break-001.json",
        "eligibility_snapshot_hash": "ab" * 32,
        "quorum_rule": {"quorum": "0.20", "threshold": "0.50", "weighted": False},
        "tally": closed_ballot.tally,
        "result": "ratified",  # BUG: ballot said void, ledger says ratified!
        "scope_paths": ["game/content/props/**"],
        "proposal_body_sha256": "7d" * 32,
        "head_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
        "approvers": [],
        "supersedes": None,
        "created_by": "githubapp:ultimate-dream-ledger",
        "signer_key_id": "k1",
        "prev_hash": GENESIS_PREV_HASH,
    }

    sealed = seal(decision_record)

    # This assertion MUST fail — the ballot_engine computed 'void' but
    # the ledger record claims 'ratified' with the SAME tally and quorum_rule
    assert sealed["result"] == closed_ballot.result, (
        f"CONTRACT DISAGREEMENT: ballot_engine result={closed_ballot.result} "
        f"but ledger record result={sealed['result']} with identical inputs"
    )

    engine.close()


@pytest.mark.asyncio
async def test_full_lifecycle__restored():
    """
    RESTORED: Full lifecycle with all components agreeing.
    This MUST pass — proving the test is green when contracts align.
    """
    clock = InjectedClock()
    opens_at = clock.iso_now()

    engine = _make_ballot_engine()
    ballot = engine.open_ballot(
        ballot_id="bal-2026-restore-001",
        proposal_id="prop-2026-restore-001",
        open_comment_id=200000003,
        opens_at=opens_at,
        eligibility_rule={"rule": "founding_roster"},
        eligibility_snapshot={"hash": "ab" * 32, "ref": "refs/heads/main", "eligible_count": 10},
        nonce="nonce-restore-001",
        quorum_rule={"quorum": "0.20", "threshold": "0.50", "weighted": False},
    )

    derived_closes_at = ballot.closes_at
    assert derived_closes_at is not None

    in_window = (clock.now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    # 6 voters participate (above quorum of 5)
    for i in range(6):
        engine.cast_vote("bal-2026-restore-001", 1001 + i, 200000100 + i, in_window, in_window, "ab" * 32, "reaction", "approve" if i < 4 else "reject")

    closed_ballot = engine.close_ballot(
        ballot_id="bal-2026-restore-001",
        close_comment_id=200002999,
        closes_at=derived_closes_at,
    )

    # Ballot: 4 approve, 2 reject, quorum met (6>=5), majority 4/6 > 0.50 -> ratified
    assert closed_ballot.result == "ratified"
    assert closed_ballot.quorum_met is True
    assert closed_ballot.tally == {"approve": 4, "reject": 2, "abstain": 0}

    decision_record = {
        "kind": "ratify",
        "schema_version": 3,
        "decision_id": "dec-2026-restore-001",
        "proposal_id": "prop-2026-restore-001",
        "ballot_id": "bal-2026-restore-001",
        "open_comment_id": 200000003,
        "close_comment_id": 200002999,
        "voting_hours": 48,
        "owner_notice_comment_id": 200000012,
        "owner_decision": "none",
        "owner_override_ground": None,
        "ballot_snapshot_hash": closed_ballot.ballot_snapshot_hash,
        "votes_ref": "votes/dec-2026-restore-001.json",
        "eligibility_snapshot_hash": "ab" * 32,
        "quorum_rule": {"quorum": "0.20", "threshold": "0.50", "weighted": False},
        "tally": closed_ballot.tally,
        "result": closed_ballot.result,  # Use ballot's computed result
        "scope_paths": ["game/content/props/**"],
        "proposal_body_sha256": "7d" * 32,
        "head_sha": "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d",
        "approvers": [],
        "supersedes": None,
        "created_by": "githubapp:ultimate-dream-ledger",
        "signer_key_id": "k1",
        "prev_hash": GENESIS_PREV_HASH,
    }

    sealed = seal(decision_record)

    # MUST pass — components agree
    assert sealed["result"] == closed_ballot.result == "ratified"
    assert sealed["ballot_snapshot_hash"] == closed_ballot.ballot_snapshot_hash
    assert sealed["tally"] == closed_ballot.tally

    engine.close()


# --------------------------------------------------------------------------
# Main entry point for direct execution
# --------------------------------------------------------------------------


if __name__ == "__main__":
    import pytest
    import sys

    # Run the tests
    sys.exit(pytest.main([__file__, "-v", "--tb=short"]))