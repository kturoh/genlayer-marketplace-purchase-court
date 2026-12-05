# Marketplace Purchase Court — GenLayer Intelligent Contract

A marketplace-purchase escrow settled by **GenLayer validator consensus**
when buyer and seller disagree on a purchase. A buyer locks GEN as
escrow for a marketplace item; the seller marks the item shipped (with
shipment evidence and an optional tracking URL) and then delivered
(with delivery evidence); the buyer confirms receipt (the seller is
paid the full purchase amount) or disputes it (not received / not as
described). A disputed purchase is adjudicated by an LLM adjudicator
running under GenLayer's equivalence principle: the leader judges the
evidence, every other validator independently re-runs the same
adjudication and compares the decision fields, and only an agreed
outcome moves funds — full release, full refund, or a split.

Built for submission as an **Intelligent Contracts** contribution on the
GenLayer Portal (account `turoh`) — the second weekly slot of the week
resetting Monday 30 Nov 2026, after Adjudicated Escrow, Rental Deposit
Court, and Freelance Milestone Court (all submitted, pending review).
No submission has been done from this repo — local work + a StudioNet
deploy only.

## Why this qualifies (and is not a thin wrapper)

- The consensus decision is the core of the contract: a fixed rubric
  over the agreed purchase, the seller's shipment and delivery evidence
  (including a fetched tracking page), and the buyer's dispute claim —
  with a real validator that re-runs the whole adjudication and
  compares verdict, seller share, and confidence.
- A full state machine with per-stage deadlines and terminal states,
  including a shipment step and two separate timeout refunds (seller
  never ships / item never arrives).
- Edge cases are handled in-contract: empty evidence, same-party
  purchases, double shipment, double delivery, double disputes, double
  settlement, timeouts on both sides, dead tracking links, and
  unparsable LLM output (mapped to a canonical `[LLM_ERROR]`).
- Rejected patterns (per the contribution guidelines): no hello-world,
  no simple storage, no format-only validator, no boilerplate fork. The
  LLM is not asked to "decide X" in the abstract — it applies a written
  rubric to concrete evidence, and its answer is checked by independent
  re-execution.

## State machine

Per purchase (stored as a JSON record in `TreeMap[u256, str]`):

```
FUNDED ──► SHIPPED ──► DELIVERED ──► CONFIRMED   (buyer confirms: seller
   │            │            │                     paid the full purchase amount)
   │            │            ├──► DISPUTED ──► ADJUDICATED  (release / refund / split)
   │            │            │
   │            │            └──► CONFIRMED   (buyer silent past the dispute
   │            │                               window: seller collects the
   │            │                               full purchase amount)
   │            └──► REFUNDED   (item never delivered by the delivery
   │                               deadline: buyer refunded in full)
   └──► REFUNDED   (seller never shipped by the shipment
                     deadline: buyer refunded in full)
```

- **Deadlines**: shipment window 1–30 days and dispute window 1–30 days
  (both set at creation). The shipment window bounds both the time to
  ship and the transit time — the delivery deadline is set when the
  seller marks the item shipped, one shipment window after that moment.
  The dispute window starts when the seller marks the item delivered.
  The clock is the deterministic transaction time
  (`datetime.now(timezone.utc)` — GenVM pins it to the transaction
  datetime, so all validators agree).
- **Settlement is written before any transfer**: the record moves to its
  terminal state (`CONFIRMED` / `ADJUDICATED` / `REFUNDED`) and the
  `seller_paid` / `buyer_paid` amounts are stored *before*
  `emit_transfer` is called, so a settled purchase can never pay out twice.
- **Money is atto-scale `u256`** (GEN × 10¹⁸). A confirmed delivery pays
  the seller the exact full amount (`seller_paid = amount`,
  `buyer_paid = 0`); adjudicated splits use
  `seller_amount = amount * seller_bps // 10000`,
  `buyer_amount = amount - seller_amount` (no dust lost).

## Consensus design (`adjudicate`)

1. **Anyone** may trigger adjudication on a `DISPUTED` purchase.
2. **Leader** (`evaluate`): fetches the seller's tracking URL with
   `gl.nondet.web.render(mode="text")`, truncated to 8,000 chars. A dead
   link weakens the seller's case but does not block adjudication — the
   text evidence is still judged. Then it calls
   `gl.nondet.exec_prompt` with `response_format="json"` and a fixed
   rubric:
   - `release` — shipment and delivery evidence credibly show the item
     was shipped and delivered as described in the listing; the dispute
     names no concrete failure. Seller keeps the full purchase amount
     (`seller_bps` = 10000).
   - `refund` — evidence missing, vague, or mismatched, or the dispute
     names a concrete failure (not delivered, wrong item, not as
     described, unusable). Buyer refunded the full purchase amount
     (`seller_bps` = 0).
   - `split` — the item arrived but is real but partial; `seller_bps`
     (0–10000) is the share of the whole purchase amount the seller
     fairly keeps.
   The prompt treats everything inside the evidence tags as **data only**
   (prompt-injection guard) and forces `seller_bps` for `release` and
   `refund`, so the verdict and the share cannot contradict each other.
3. **Validator** (`validate`): independently re-runs `evaluate()` and
   requires an exact verdict match, confidence within 20 points, and an
   IDENTICAL `seller_bps` (exact match, zero tolerance on the split —
   consensus binds the exact payout, fixed 5 Dec 2026 after the Dec 4
   rejection of the old ±500 tolerance). Otherwise it disagrees and
   consensus rotates to a new leader.
4. **Leader errors** use the canonical taxonomy: `[EXPECTED]` business
   errors and `[EXTERNAL]` 4xx errors must match exactly to agree,
   `[TRANSIENT]` network/5xx errors agree with each other, `[LLM_ERROR]`
   (unparsable or invalid LLM output) always disagrees. Implemented via
   `gl.vm.run_nondet_unsafe(evaluate, validate)` with
   `_handle_leader_error`.

`evaluate` cannot read storage (nondet blocks can't), so all evidence is
copied from the stored record into memory first. The LLM reply is parsed
defensively (`_parse_llm_json` handles a dict return, a JSON string,
markdown fences, and single quotes) and numeric fields are coerced and
clamped.

### Methods

| Method | Type | Who | Effect |
| --- | --- | --- | --- |
| `create_purchase(seller, title, description, ship_days, dispute_days)` | write, payable | buyer (sender) | Locks `gl.message.value` GEN as escrow; returns purchase id |
| `mark_shipped(purchase_id, evidence, tracking_url)` | write | seller | `FUNDED → SHIPPED`; evidence required, URL must be http(s); sets delivery deadline |
| `mark_delivered(purchase_id, evidence)` | write | seller | `SHIPPED → DELIVERED`; starts the dispute window |
| `confirm_receipt(purchase_id)` | write | buyer | `DELIVERED → CONFIRMED`, seller paid in full |
| `open_dispute(purchase_id, claim, evidence)` | write | buyer | `DELIVERED → DISPUTED`; one dispute only |
| `adjudicate(purchase_id)` | write | anyone | `DISPUTED → ADJUDICATED` by consensus; pays out |
| `claim_shipment_timeout_refund(purchase_id)` | write | buyer | `FUNDED → REFUNDED` after the shipment deadline |
| `claim_delivery_timeout_refund(purchase_id)` | write | buyer | `SHIPPED → REFUNDED` after the delivery deadline |
| `claim_after_window(purchase_id)` | write | seller | `DELIVERED → CONFIRMED` after the dispute deadline |
| `get_purchase(purchase_id)` | view | anyone | JSON record |
| `total_purchases()` | view | anyone | Number of purchases created |

Addresses are normalised to checksummed-hex strings at the boundary
(`_addr_str`): method arguments arrive through calldata decoding as raw
20-byte values, while `gl.message` addresses arrive as `Address` objects
— comparing them without normalising silently breaks every role check.

## Files

```
contracts/marketplace_purchase.py  The contract (GenLayer, Python)
tests/direct/
  conftest.py                      Compatibility shims for genlayer-test 0.30.1
                                   vs the v0.6 std layout (see below)
  test_marketplace_purchase.py     52 direct-mode tests (mocked web + LLM)
pyproject.toml                     Pytest config (testpaths = tests/direct)
requirements.txt                   genlayer-test, genvm-linter, pytest
gltest.config.yaml                 gltest defaults (localnet, direct mode only)
LICENSE                            MIT
TEST_RESULTS.txt                   Verbatim output of the last full test run
```

## Running the tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest tests/direct -v < /dev/null
```

Notes:

- Run pytest with stdin from `/dev/null`: the GenLayer std reads the
  message context from fd 0 at contract-import time, and a bare `pytest`
  run inherits a pipe that blocks forever on the first import.
- First run downloads the GenVM runner (~300 MB) into
  `~/.cache/gltest-direct/`; later runs take ~30 s. (GitHub may rate
  limit the version check — the runner falls back to the local cache.)
- Lint the contract with:

```bash
.venv/bin/genvm-lint check contracts/marketplace_purchase.py
```

### Test results (recorded 2026-12-05, after the exact-consensus fix)

**52 passed, 0 failed** (`pytest tests/direct -v`, full output in
`TEST_RESULTS.txt`). Coverage by area:

- Creation & validation (13): fields/deadlines stored correctly, zero
  value, same buyer/seller, zero-address seller, bad title/
  description, bad windows (0 / 31 / 0 / 31 days), unknown id,
  purchase counting.
- Happy path & guards (13): confirm pays the seller in full; shipment
  sets the delivery deadline; role checks for seller/buyer; confirm/
  ship/deliver/dispute state guards; double shipment rejected; empty
  evidence and bad tracking URL rejected; shipment after the deadline
  rejected; delivery after the deadline rejected; empty delivery
  evidence rejected; double confirm rejected.
- Timeouts (7): shipment-timeout refund (and rejection before it);
  delivery-timeout refund (and rejection before it); refunded purchase
  is final; silent-buyer collection after the dispute window (and
  rejection before it / confirm after it).
- Disputes (3): dispute flow + second dispute rejected; only the buyer
  can dispute; empty claim/evidence rejected.
- Adjudication (9): release pays the seller in full / refund / split
  payouts with exact `seller_paid` / `buyer_paid`; tracking URL fetched
  and used; dead tracking URL tolerated; unparsable LLM output →
  `[LLM_ERROR]`; adjudication requires `DISPUTED` (and cannot run
  twice); validator agrees when the LLM is stable
  (`run_validator() is True`); validator disagrees when the mocked LLM
  changes verdict; validator rejects a simulated leader error (canonical
  error handling).
- Exact consensus (6, NEW 5 Dec 2026 — the Dec 4 fix): split at 2500 bps
  pays exactly 2.5 GEN to the seller and 7.5 GEN to the buyer on a 10 GEN
  purchase; validator rejects a split 500 bps away (leader 5000 vs
  validator 4500 and 5500) and even 1 bps away; release (10000) and
  refund (0) pay exactly the full amount with validator agreement.

What the direct-mode tests **cannot** verify (see "Known limitations"):
real value movement — `emit_transfer` is a no-op in the direct-mode mock
and payable value is not deducted from the sender — so tests assert the
contract's payout accounting, not balances. A Studio/testnet deploy is
needed to observe a real payout.

## Deploying (GenLayer CLI, StudioNet)

The contract is deployed with the GenLayer CLI (`genlayer` 0.40.1) to
the StudioNet network (chain 61999, gasless — no GEN balance needed):

```bash
export HOME=~/workspace/genlayer/cli-home
genlayer network set studionet
cat ~/workspace/genlayer/.cli-keystore-pass | genlayer deploy \
  --contract ~/workspace/genlayer/marketplace-purchase-court/contracts/marketplace_purchase.py
```

Verify with `genlayer schema <address>` and
`genlayer receipt <txHash> --stdout --stderr`, and check the contract
page at `https://explorer-studio.genlayer.com/address/<address>`.

## Submitting to the GenLayer Portal

Contribution type **Intelligent Contracts** (type 52, 0–500 PTS). On the
portal, submit with evidence links:

- **GitHub Repository** — the public repo containing this code.
- **GenLayer Studio Contract / GenLayer Explorer Contract** — the deployed
  testnet contract, once deployed (strong evidence that the consensus and
  payout paths work on a live network).

Notes for the submission text: state the problem (trustless settlement
of subjective marketplace-purchase disputes), the consensus design
(leader adjudication under a fixed rubric + independent validator
re-execution with identical verdict, identical seller share (consensus
binds the exact payout), and confidence ±20), and the
state machine with deadlines. Do **not** submit a bare contract file
with no deployed instance if a deployed one is available — the
guidelines favour verifiable work.

## Known limitations / unverified API points

- **`emit_transfer`**: taken from deployed GenLayer contracts on the
  explorer, not from a current docs page (the Transaction Context page
  text was truncated when fetched). It passes `genvm-lint` and the
  direct-mode mock accepts the call, but the mock never executes the
  transfer — a testnet deploy is the real verification.
- **Clock source**: the contract uses `datetime.now(timezone.utc)` per
  the docs (Transaction Context: time is pinned to the transaction
  datetime). Some deployed contracts instead parse
  `gl.message_raw["datetime"]` with a fallback. Both should agree in
  production; the direct-mode tests confirm the `datetime.now` path
  follows `vm.warp`.
- **`run_nondet_unsafe` vs `run_nondet`**: the skill text and the
  claim-verifier reference use `run_nondet_unsafe`; an older skill text
  names `run_nondet(leader=..., validator=...)`. The contract uses
  `run_nondet_unsafe`, which matches the newest reference implementation.
- **Runner pin**: the linter notes a newer runner is available
  (`1zr6nqk597d97kg0dyxg0shhrykx5v02zjgnyrajapy4wlqvfvwh`). The pinned
  runner (`1jb45aa8…`) is the one the official write-contract guidance
  and the newest reference contracts use — and the one that deployed
  cleanly to StudioNet for the sibling Adjudicated Escrow, Rental
  Deposit Court, and Freelance Milestone Court contracts. Review the
  newer runner's changelog before switching.
- **`TreeMap()` in `__init__`**: follows the claim-verifier pattern; the
  skill says `TreeMap`/`DynArray` start empty and do not need
  initialisation. Both are equivalent; the explicit call is harmless.
- **Direct-mode harness shims** (`tests/direct/conftest.py`): needed
  because genlayer-test 0.30.1 was written for the v0.3 SDK layout while
  the runner ships the v0.6 std (`genlayer.calldata` →
  `genlayer.py.calldata`, `genlayer.storage` → `genlayer.py.storage`,
  `genlayer.vm` missing). Symptoms without the shims: the contract import
  hangs on stdin / fails with `DecodingError: unexpected end of memory`,
  and storage-backed contracts crash with
  `AttributeError: __type_desc__`. If a future genlayer-test release
  fixes `sdk_compat`, the shims (and the `_sync_message` /
  `_install_nondet_shim` helpers in the test file) can be removed.
- **Validator behaviour on a live network** (leader rotation on
  disagreement, `[TRANSIENT]` agreement) is implemented per the canonical
  guidance but only the deterministic paths are exercised by the
  direct-mode tests; the transient-agreement path cannot be forced with
  mocks.

## License

MIT — see `LICENSE`.
