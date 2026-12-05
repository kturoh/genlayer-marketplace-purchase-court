"""Direct-mode tests for MarketplacePurchaseCourt (genlayer-test 0.30.1).

Toolchain notes — read before touching the harness (see also
``tests/direct/conftest.py``):

- genlayer-test 0.30.1 targets the GenVM v0.3 SDK layout; the v0.6 std
  moved modules under ``genlayer.py.*``. ``conftest.py`` rebinds the
  loader's helpers and its contract allocator to the v0.6 layout.
- The v0.6 std snapshots ``gl.message`` once, at contract import time,
  and the loader only injects the message then. ``_sync_message()``
  rebuilds that snapshot from the VM before every call, so sender /
  value / warp changes made by a test are actually seen by the contract.
- The loader never captures the ``run_nondet_unsafe`` validator in this
  version (its patch targets ``genlayer.vm``, which does not exist in the
  v0.6 std, and only covers ``run_nondet`` anyway).
  ``_install_nondet_shim()`` aliases ``genlayer.vm`` to
  ``genlayer.gl.vm`` and replaces ``run_nondet_unsafe`` with a direct
  executor that records the validator for ``vm.run_validator()``.
- ``emit_transfer`` is a no-op in direct mode (the mock has no handler
  for the transfer message) and a payable ``value`` is not deducted from
  the sender. These tests therefore assert the contract's own payout
  accounting (``seller_paid`` / ``buyer_paid`` / ``status`` /
  ``outcome``), not balances. Real value movement is only exercised on a
  live network / GenLayer Studio.
- Always run pytest with stdin from ``/dev/null``: the std reads the
  message context from fd 0 at import time, and a bare ``pytest`` run
  inherits a pipe that blocks forever on the first contract import.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

AMOUNT = 10 * 10**18  # 10 GEN purchase escrow, in atto units
T0 = "2026-11-30T00:00:00Z"
T0_EPOCH = int(datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp())
DAY = 86400

SELLER_EVIDENCE = "Shipped via JNE, receipt no. JNE1234567890, item packed with bubble wrap."
TRACKING_URL = "https://example.com/track/JNE1234567890"
TRACKING_PAGE = "Tracking: package delivered to buyer address, signed by recipient."
DELIVERY_EVIDENCE = "Delivered: buyer signed for the package, item in hand."
BUYER_CLAIM = "Item never arrived; tracking shows no delivery."
BUYER_EVIDENCE = "No package at my address; courier has no delivery record."


# --------------------------------------------------------------------------
# harness helpers
# --------------------------------------------------------------------------


def _sync_message(vm):
    """Rebuild the v0.6 std's ``gl.message`` snapshot from the VM state.

    The std builds ``gl.message`` once at import from the dict decoded
    off fd 0; later ``vm.sender`` / ``vm.value`` / ``vm.warp`` changes
    are invisible to the contract unless this runs first.
    """
    import genlayer.gl as gl_mod
    import genlayer._internal.msg as msg_mod
    from genlayer.py.types import Address, u256

    raw = vm.get_message_raw()

    def _addr(a):
        return a if isinstance(a, Address) else Address(a)

    message_raw = msg_mod.message_raw
    message_raw.clear()
    message_raw.update(
        {
            "contract_address": _addr(raw["contract_address"]),
            "sender_address": _addr(raw["sender_address"]),
            "origin_address": _addr(raw["origin_address"]),
            "stack": raw["stack"],
            "value": u256(raw["value"]),
            "datetime": raw["datetime"],
            "is_init": raw["is_init"],
            "chain_id": u256(raw["chain_id"]),
            "create2": raw["create2"],
            "entry_kind": raw["entry_kind"],
            "entry_data": raw["entry_data"],
            "entry_stage_data": raw["entry_stage_data"],
        }
    )
    gl_mod.message = gl_mod.MessageType(
        contract_address=message_raw["contract_address"],
        sender_address=message_raw["sender_address"],
        origin_address=message_raw["origin_address"],
        value=u256(message_raw["value"]),
        chain_id=u256(message_raw["chain_id"]),
    )


def _install_nondet_shim(vm):
    """Make ``run_nondet_unsafe`` testable in direct mode.

    Aliases ``genlayer.vm`` (missing in the v0.6 std) to
    ``genlayer.gl.vm`` so ``vm.run_validator()`` can import it, and
    replaces ``run_nondet_unsafe`` with a direct executor that runs the
    leader immediately and records ``(result, leader, validator)`` for
    ``vm.run_validator()``.
    """
    import sys

    import genlayer.gl.vm as gl_vm
    from gltest.direct import wasi_mock

    sys.modules.setdefault("genlayer.vm", gl_vm)
    if getattr(gl_vm, "_direct_test_patched", False):
        return

    def _direct_run_nondet_unsafe(leader_fn, validator_fn, /):
        _vm = wasi_mock.get_vm()
        _vm._in_nondet = True
        try:
            result = leader_fn()
        finally:
            _vm._in_nondet = False
        _vm._captured_validators.append((result, leader_fn, validator_fn))
        return result

    gl_vm.run_nondet_unsafe = _direct_run_nondet_unsafe
    gl_vm._direct_test_patched = True


def _hex(addr) -> str:
    """Canonical checksummed-hex string for a test address."""
    from genlayer.py.types import Address

    return Address(addr).as_hex if not isinstance(addr, Address) else addr.as_hex


@pytest.fixture
def env(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/marketplace_purchase.py")
    _install_nondet_shim(direct_vm)
    direct_vm.warp(T0)
    _sync_message(direct_vm)
    return SimpleNamespace(
        vm=direct_vm, contract=contract, buyer=direct_alice, seller=direct_bob
    )


def _as(env, addr):
    """Act as ``addr`` for the next call(s)."""
    env.vm.sender = addr
    _sync_message(env.vm)


def _warp(env, iso):
    env.vm.warp(iso)
    _sync_message(env.vm)


def _create(env, amount=AMOUNT, ship_days=10, dispute_days=7, seller=None):
    env.vm.deal(env.buyer, 100 * AMOUNT)
    _as(env, env.buyer)
    env.vm.value = amount
    _sync_message(env.vm)
    purchase_id = env.contract.create_purchase(
        seller if seller is not None else env.seller,
        "Vintage mechanical keyboard",
        "Cherry MX Brown, fully working, includes keycap set and USB-C cable.",
        ship_days,
        dispute_days,
    )
    env.vm.value = 0
    _sync_message(env.vm)
    return purchase_id


def _record(env, purchase_id):
    return json.loads(env.contract.get_purchase(purchase_id))


def _ship(env, purchase_id, evidence=SELLER_EVIDENCE, url=""):
    _as(env, env.seller)
    env.contract.mark_shipped(purchase_id, evidence, url)


def _deliver(env, purchase_id, evidence=DELIVERY_EVIDENCE):
    _as(env, env.seller)
    env.contract.mark_delivered(purchase_id, evidence)


def _confirm(env, purchase_id):
    _as(env, env.buyer)
    env.contract.confirm_receipt(purchase_id)


def _dispute(env, purchase_id, claim=BUYER_CLAIM, evidence=BUYER_EVIDENCE):
    _as(env, env.buyer)
    env.contract.open_dispute(purchase_id, claim, evidence)


def _disputed(env, with_url=False):
    purchase_id = _create(env)
    _ship(env, purchase_id, url=TRACKING_URL if with_url else "")
    _deliver(env, purchase_id)
    _dispute(env, purchase_id)
    return purchase_id


def _mock_verdict(vm, verdict, seller_bps=0, confidence=80, reasoning="Judged."):
    vm.mock_llm(
        "adjudicator",
        json.dumps(
            {
                "verdict": verdict,
                "seller_bps": seller_bps,
                "confidence": confidence,
                "reasoning": reasoning,
            }
        ),
    )


def _mock_page(vm, body=TRACKING_PAGE):
    vm.mock_web("example.com", {"body": body})


def _adjudicate(env, purchase_id):
    _as(env, env.buyer)
    env.contract.adjudicate(purchase_id)


# --------------------------------------------------------------------------
# creation
# --------------------------------------------------------------------------


def test_create_and_read_fields(env):
    purchase_id = _create(env)
    assert purchase_id == 0
    rec = _record(env, 0)
    assert rec["buyer"] == _hex(env.buyer)
    assert rec["seller"] == _hex(env.seller)
    assert rec["amount"] == AMOUNT
    assert rec["title"] == "Vintage mechanical keyboard"
    assert rec["status"] == "FUNDED"
    assert rec["created_at"] == T0_EPOCH
    assert rec["ship_deadline"] == T0_EPOCH + 10 * DAY
    assert rec["delivery_deadline"] == 0
    assert rec["dispute_deadline"] == 0
    assert rec["shipment_evidence"] == ""
    assert rec["seller_paid"] == 0
    assert rec["buyer_paid"] == 0


def test_total_purchases_counts(env):
    _create(env)
    _create(env)
    assert env.contract.total_purchases() == 2


def test_create_rejects_zero_value(env):
    with env.vm.expect_revert("Purchase amount must be positive"):
        _create(env, amount=0)


def test_create_rejects_same_buyer_and_seller(env):
    with env.vm.expect_revert("Buyer and seller must differ"):
        _create(env, seller=env.buyer)


def test_create_rejects_zero_address_seller(env):
    zero = bytes(20)
    with env.vm.expect_revert("Seller address must be set"):
        _create(env, seller=zero)


@pytest.mark.parametrize("title", ["", "x" * 201])
def test_create_rejects_bad_title(env, title):
    env.vm.deal(env.buyer, 100 * AMOUNT)
    _as(env, env.buyer)
    env.vm.value = AMOUNT
    _sync_message(env.vm)
    with env.vm.expect_revert("Title must be"):
        env.contract.create_purchase(env.seller, title, "desc", 10, 7)


def test_create_rejects_empty_description(env):
    env.vm.deal(env.buyer, 100 * AMOUNT)
    _as(env, env.buyer)
    env.vm.value = AMOUNT
    _sync_message(env.vm)
    with env.vm.expect_revert("Description must be"):
        env.contract.create_purchase(env.seller, "title", "", 10, 7)


@pytest.mark.parametrize("ship_days,dispute_days", [(0, 7), (31, 7), (10, 0), (10, 31)])
def test_create_rejects_bad_windows(env, ship_days, dispute_days):
    with env.vm.expect_revert("window must be"):
        _create(env, ship_days=ship_days, dispute_days=dispute_days)


def test_unknown_purchase_id_rejected(env):
    with env.vm.expect_revert("Unknown purchase id"):
        env.contract.get_purchase(99)


# --------------------------------------------------------------------------
# happy path + role / state guards
# --------------------------------------------------------------------------


def test_happy_path_confirm_pays_seller_in_full(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _confirm(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "CONFIRMED"
    assert rec["outcome"] == "release"
    assert rec["seller_bps"] == 10000
    assert rec["seller_paid"] == AMOUNT
    assert rec["buyer_paid"] == 0


def test_mark_shipped_sets_delivery_deadline(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "SHIPPED"
    assert rec["shipment_evidence"] == SELLER_EVIDENCE
    assert rec["delivery_deadline"] == T0_EPOCH + 10 * DAY


def test_only_seller_can_mark_shipped(env):
    purchase_id = _create(env)
    _as(env, env.buyer)
    with env.vm.expect_revert("Only the seller can do this"):
        env.contract.mark_shipped(purchase_id, SELLER_EVIDENCE, "")


def test_only_seller_can_mark_delivered(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _as(env, env.buyer)
    with env.vm.expect_revert("Only the seller can do this"):
        env.contract.mark_delivered(purchase_id, DELIVERY_EVIDENCE)


def test_only_buyer_can_confirm(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _as(env, env.seller)
    with env.vm.expect_revert("Only the buyer can do this"):
        env.contract.confirm_receipt(purchase_id)


def test_confirm_requires_delivered_state(env):
    purchase_id = _create(env)
    _as(env, env.buyer)
    with env.vm.expect_revert("Only a delivered purchase can be confirmed"):
        env.contract.confirm_receipt(purchase_id)


def test_mark_shipped_twice_rejected(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _as(env, env.seller)
    with env.vm.expect_revert("Only a funded purchase can be shipped"):
        env.contract.mark_shipped(purchase_id, SELLER_EVIDENCE, "")


def test_mark_shipped_rejects_empty_evidence_and_bad_url(env):
    purchase_id = _create(env)
    _as(env, env.seller)
    with env.vm.expect_revert("Shipment evidence must be"):
        env.contract.mark_shipped(purchase_id, "", "")
    with env.vm.expect_revert("Tracking URL must be an http(s) URL"):
        env.contract.mark_shipped(purchase_id, SELLER_EVIDENCE, "ftp://example.com/x")


def test_mark_shipped_after_deadline_rejected(env):
    purchase_id = _create(env)
    _warp(env, "2026-12-10T00:00:01Z")  # past 2026-12-10 shipment deadline
    _as(env, env.seller)
    with env.vm.expect_revert("Shipment deadline has passed"):
        env.contract.mark_shipped(purchase_id, SELLER_EVIDENCE, "")


def test_mark_delivered_requires_shipped_state(env):
    purchase_id = _create(env)
    _as(env, env.seller)
    with env.vm.expect_revert("Only a shipped purchase can be delivered"):
        env.contract.mark_delivered(purchase_id, DELIVERY_EVIDENCE)


def test_mark_delivered_after_delivery_deadline_rejected(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)  # delivery deadline = T0 + 10 days
    _warp(env, "2026-12-10T00:00:01Z")  # past 2026-12-10 delivery deadline
    _as(env, env.seller)
    with env.vm.expect_revert("Delivery deadline has passed"):
        env.contract.mark_delivered(purchase_id, DELIVERY_EVIDENCE)


def test_mark_delivered_rejects_empty_evidence(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _as(env, env.seller)
    with env.vm.expect_revert("Delivery evidence must be"):
        env.contract.mark_delivered(purchase_id, "")


def test_double_confirm_rejected(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _confirm(env, purchase_id)
    _as(env, env.buyer)
    with env.vm.expect_revert("Only a delivered purchase can be confirmed"):
        env.contract.confirm_receipt(purchase_id)


def test_dispute_requires_delivered_state(env):
    purchase_id = _create(env)
    _as(env, env.buyer)
    with env.vm.expect_revert("Only a delivered purchase can be disputed"):
        env.contract.open_dispute(purchase_id, BUYER_CLAIM, BUYER_EVIDENCE)


# --------------------------------------------------------------------------
# timeouts
# --------------------------------------------------------------------------


def test_shipment_timeout_refund_after_deadline(env):
    purchase_id = _create(env)
    _warp(env, "2026-12-10T00:00:01Z")  # past 2026-12-10 shipment deadline
    _as(env, env.buyer)
    env.contract.claim_shipment_timeout_refund(purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "REFUNDED"
    assert rec["outcome"] == "refund"
    assert rec["buyer_paid"] == AMOUNT
    assert rec["seller_paid"] == 0


def test_shipment_timeout_refund_before_deadline_rejected(env):
    purchase_id = _create(env)
    _as(env, env.buyer)
    with env.vm.expect_revert("Shipment deadline has not passed yet"):
        env.contract.claim_shipment_timeout_refund(purchase_id)


def test_delivery_timeout_refund_after_deadline(env):
    purchase_id = _create(env)
    _warp(env, "2026-12-09T00:00:00Z")  # ship on day 9: delivery deadline = day 19
    _ship(env, purchase_id)
    _warp(env, "2026-12-19T00:00:01Z")  # past 2026-12-19 delivery deadline
    _as(env, env.buyer)
    env.contract.claim_delivery_timeout_refund(purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "REFUNDED"
    assert rec["outcome"] == "refund"
    assert rec["buyer_paid"] == AMOUNT
    assert rec["seller_paid"] == 0


def test_delivery_timeout_refund_before_deadline_rejected(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _as(env, env.buyer)
    with env.vm.expect_revert("Delivery deadline has not passed yet"):
        env.contract.claim_delivery_timeout_refund(purchase_id)


def test_refunded_purchase_is_final(env):
    purchase_id = _create(env)
    _warp(env, "2026-12-10T00:00:01Z")
    _as(env, env.buyer)
    env.contract.claim_shipment_timeout_refund(purchase_id)
    with env.vm.expect_revert("Only a funded, unshipped purchase can be refunded"):
        env.contract.claim_shipment_timeout_refund(purchase_id)
    _as(env, env.seller)
    with env.vm.expect_revert("Only a funded purchase can be shipped"):
        env.contract.mark_shipped(purchase_id, SELLER_EVIDENCE, "")


def test_silent_buyer_collect_after_dispute_window(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)  # dispute deadline = T0 + 7 days
    _warp(env, "2026-12-07T00:00:01Z")  # past 2026-12-07 dispute deadline
    _as(env, env.seller)
    env.contract.claim_after_window(purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "CONFIRMED"
    assert rec["outcome"] == "release"
    assert rec["seller_paid"] == AMOUNT
    assert rec["buyer_paid"] == 0


def test_collect_before_window_and_confirm_after_window_rejected(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _as(env, env.seller)
    with env.vm.expect_revert("Dispute window has not closed yet"):
        env.contract.claim_after_window(purchase_id)
    _warp(env, "2026-12-07T00:00:01Z")
    _as(env, env.buyer)
    with env.vm.expect_revert("Dispute window has closed"):
        env.contract.confirm_receipt(purchase_id)


# --------------------------------------------------------------------------
# disputes
# --------------------------------------------------------------------------


def test_dispute_flow_and_second_dispute_rejected(env):
    purchase_id = _disputed(env)
    rec = _record(env, purchase_id)
    assert rec["status"] == "DISPUTED"
    assert rec["disputer"] == "buyer"
    assert rec["dispute_claim"] == BUYER_CLAIM
    _as(env, env.buyer)
    with env.vm.expect_revert("Only a delivered purchase can be disputed"):
        env.contract.open_dispute(purchase_id, "again", "again")


def test_only_buyer_can_dispute(env, direct_charlie):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _as(env, direct_charlie)
    with env.vm.expect_revert("Only the buyer can do this"):
        env.contract.open_dispute(purchase_id, BUYER_CLAIM, BUYER_EVIDENCE)


def test_dispute_rejects_empty_claim_or_evidence(env):
    purchase_id = _create(env)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _as(env, env.buyer)
    with env.vm.expect_revert("Dispute claim must be"):
        env.contract.open_dispute(purchase_id, "", BUYER_EVIDENCE)
    with env.vm.expect_revert("Dispute evidence must be"):
        env.contract.open_dispute(purchase_id, BUYER_CLAIM, "")


# --------------------------------------------------------------------------
# adjudication
# --------------------------------------------------------------------------


def test_adjudicate_release_pays_seller_in_full(env):
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "release", seller_bps=10000, confidence=90)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "release"
    assert rec["seller_bps"] == 10000
    assert rec["seller_paid"] == AMOUNT
    assert rec["buyer_paid"] == 0
    assert rec["confidence"] == 90
    assert env.vm.run_validator() is True


def test_adjudicate_refund(env):
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "refund", seller_bps=0, confidence=85)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "refund"
    assert rec["seller_paid"] == 0
    assert rec["buyer_paid"] == AMOUNT
    assert env.vm.run_validator() is True


def test_adjudicate_split(env):
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "split", seller_bps=6000, confidence=70)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "split"
    assert rec["seller_bps"] == 6000
    assert rec["seller_paid"] == 6 * 10**18
    assert rec["buyer_paid"] == 4 * 10**18
    assert env.vm.run_validator() is True


def test_adjudicate_with_tracking_url_uses_fetched_page(env):
    purchase_id = _disputed(env, with_url=True)
    _mock_page(env.vm)
    _mock_verdict(env.vm, "release", seller_bps=10000, confidence=95)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["outcome"] == "release"
    assert rec["seller_paid"] == AMOUNT


def test_adjudicate_tolerates_dead_tracking_url(env):
    # No web mock registered: the fetch fails, the text evidence alone
    # is still judged and adjudication must not block.
    purchase_id = _disputed(env, with_url=True)
    _mock_verdict(env.vm, "release", seller_bps=10000, confidence=60)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "release"


def test_adjudicate_rejects_unparsable_llm(env):
    purchase_id = _disputed(env)
    env.vm.mock_llm("adjudicator", "not json at all")
    with env.vm.expect_revert("[LLM_ERROR]"):
        _adjudicate(env, purchase_id)


def test_adjudicate_requires_disputed_state(env):
    purchase_id = _create(env)
    _mock_verdict(env.vm, "release", seller_bps=10000)
    with env.vm.expect_revert("Only a disputed purchase can be adjudicated"):
        _adjudicate(env, purchase_id)
    _ship(env, purchase_id)
    _deliver(env, purchase_id)
    _dispute(env, purchase_id)
    _adjudicate(env, purchase_id)
    with env.vm.expect_revert("Only a disputed purchase can be adjudicated"):
        _adjudicate(env, purchase_id)


def test_validator_disagrees_when_llm_changes(env):
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "release", seller_bps=10000, confidence=90)
    _adjudicate(env, purchase_id)
    # The validator re-runs the adjudication against the CURRENT mocks:
    # with a different verdict now, it must disagree.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "refund", seller_bps=0, confidence=90)
    assert env.vm.run_validator() is False


def test_validator_rejects_leader_error(env):
    import genlayer.gl.vm as gl_vm

    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "release", seller_bps=10000, confidence=90)
    _adjudicate(env, purchase_id)
    # Leader errored, validator re-running the same work succeeds:
    # canonical handling says disagree (a new leader must be picked).
    assert (
        env.vm.run_validator(
            leader_error=gl_vm.UserError("[EXPECTED] simulated leader failure")
        )
        is False
    )


# --------------------------------------------------------------------------
# exact consensus (DESIGN FIX, 5 Dec 2026)
#
# Consensus now binds the exact payout: validators must return the
# IDENTICAL seller_bps (zero tolerance). In direct mode the leader's
# adjudication already ran, so a validator disagreement is observed as
# ``run_validator() is False`` — on a live network that means consensus
# rejects the outcome and no settlement is accepted.
# --------------------------------------------------------------------------


def test_exact_consensus_split_2500_pays_exactly(env):
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "split", seller_bps=2500, confidence=80)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["status"] == "ADJUDICATED"
    assert rec["outcome"] == "split"
    assert rec["seller_bps"] == 2500
    # 10 GEN at 2500 bps pays the seller exactly 2.5 GEN, buyer 7.5 GEN.
    assert rec["seller_paid"] == 25 * 10**17
    assert rec["buyer_paid"] == 75 * 10**17
    assert rec["seller_paid"] + rec["buyer_paid"] == AMOUNT
    assert env.vm.run_validator() is True


@pytest.mark.parametrize("validator_bps", [4500, 5500])
def test_validator_rejects_split_within_500_bps(env, validator_bps):
    # The old ±500 tolerance accepted these; the fix must reject them.
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "split", seller_bps=5000, confidence=80)
    _adjudicate(env, purchase_id)
    # The validator re-runs against the CURRENT mocks: same verdict and
    # confidence, but a seller share 500 bps away — consensus rejects.
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", seller_bps=validator_bps, confidence=80)
    assert env.vm.run_validator() is False


def test_validator_rejects_split_off_by_one_bps(env):
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "split", seller_bps=5000, confidence=80)
    _adjudicate(env, purchase_id)
    env.vm.clear_mocks()
    _mock_verdict(env.vm, "split", seller_bps=5001, confidence=80)
    assert env.vm.run_validator() is False


def test_exact_consensus_release_pays_exactly(env):
    # Release (10000): seller gets exactly the full amount.
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "release", seller_bps=10000, confidence=90)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["seller_bps"] == 10000
    assert rec["seller_paid"] == AMOUNT
    assert rec["buyer_paid"] == 0
    assert env.vm.run_validator() is True


def test_exact_consensus_refund_pays_exactly(env):
    # Refund (0): buyer gets exactly the full amount.
    purchase_id = _disputed(env)
    _mock_verdict(env.vm, "refund", seller_bps=0, confidence=85)
    _adjudicate(env, purchase_id)
    rec = _record(env, purchase_id)
    assert rec["seller_bps"] == 0
    assert rec["seller_paid"] == 0
    assert rec["buyer_paid"] == AMOUNT
    assert env.vm.run_validator() is True
