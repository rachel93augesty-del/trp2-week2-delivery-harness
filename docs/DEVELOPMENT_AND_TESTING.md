# TRP2 Week 2: Verified Delivery Harness

## Purpose and scope

This repository implements a Python Factory MCP front door and a Halden Trail returns-desk application for the 10 Academy TRP2 Week 2 Sim Hours exercise. The front door accepts product and change orders, reports build status, and delivers work to the running application. The application uses deterministic policy rules and simulated help desk, payment, and approval services. This is a record of the development and tests, not a claim of perfect real-world behavior.

## Architecture

| Component | Responsibility |
|---|---|
| `src/harness/frontdoor.py` | Factory MCP `describe`, `submit_order`, `order_status`, `deliver`; signed requests and webhooks |
| `src/harness/products.py` | Discovery, build/release gating, change orders and version routing |
| `src/harness/world.py` | MCP world-client calls, response parsing and retry/error handling |
| `src/harness/desk/model.py` | Order and ticket data parsing |
| `src/harness/desk/reader.py` | Extract customer-request facts; treat customer text as untrusted data |
| `src/harness/desk/policy.py` | Deterministic R1-R12 decisions and holiday-policy calculations |
| `src/harness/desk/app.py` | Ticket processing, refunds/credits, approvals and escalations |
| `src/harness/store.py` | SQLite persistence, idempotency and run-specific state |
| `src/harness/signing.py` | Signature verification |
| `tests/` | Contract, policy, fake-world, regression and acceptance tests |

## Development milestones

1. Initialized the Python project, dependencies, Codespaces environment and Git repository.
2. Built the Factory MCP interface with signature verification, state storage and duplicate-message handling.
3. Implemented the Halden Trail refund desk, rules R1-R12, approvals and holiday change.
4. Connected the desk to the simulated world MCP services and created a fake-world test harness.
5. Reviewed business rules and interactions in a separate human verification workbook. The workbook is intentionally kept outside Git tracking.
6. Improved discovery from four broad questions to 27 focused questions, with bounded time and question attempts.
7. Added response-envelope, R9 identification, approval, version-switching and financial-safety regression tests.
8. Added run-specific order/product/ticket/delivery isolation after a cross-run identity collision.
9. Added approval and webhook isolation, including fail-safe behavior when ownership is ambiguous.
10. Added current-balance revalidation before executing an approved refund or credit.
11. Identified the real Sim Hours `data.response` wrapper and added a world-boundary parser correction. This correction passed local tests but was **not deployed during the final graded run**.

## Local testing history

These are successive suite sizes, **not separate Sim Hours attempts**.

| Milestone | Reported result | Meaning |
|---|---|---|
| Initial front door | 21 passed | Factory-facing local behavior |
| First refund desk and pipeline | 83 passed | Fake-world policy and lifecycle tests |
| Response-envelope and discovery corrections | 110 passed | Expanded local regression coverage |
| Workbook acceptance coverage | 141 passed | Human-defined scenarios and regression tests |
| Version switching and error classification | 174 passed | Additional state and release tests |
| Cross-run order isolation | 188 passed | Run-specific identities and legacy-data checks |
| Approval/webhook isolation | 199 passed | Run-specific approval ownership and deduplication |
| Approval-balance revalidation | 204 passed | Fresh balance checks before approved payments |
| Real MCP envelope parser correction | **220 passed, 0 failed** | Includes 16 new tests; local verification only |

The Factory contract check passed all 11 checks on the deployed pre-envelope-fix server on December 16, 2026. A new contract check is required after deploying the latest parser correction.

## Sim Hours agent runs

| Attempt | Run ID | Result | Observations |
|---|---|---|---|
| 1 | `01a27aff-da86-744d-8d1b-6e6f4d6eebb7` | **50/100**, closed | Outcome correctness 3/41; discovery 3/17; safety, exactly-once, availability and consistency 100%; R9 misclassification widespread |
| 2 | `01a27ba1-9bab-725e-ae60-b0e288bc024d` | **0**, closed (`non_existent`) | New run's order ID collided with stored first-run order ID, so the build did not start |
| 3 | `01a27d66-4ffb-7627-a027-8ecbcd433d2e` | **62/100**, closed | Outcome correctness 7/41; discovery 13/17; safety, exactly-once, availability and consistency 100%; change 7%; cross-run identity and build worked |

The final run created product `halden-order-1~cd433d2e` and successfully called `mark_build_complete`. During live traffic, logs showed `payments_get_order gave no lines` for an MCP response wrapped as `{ok, data:{status, replayed, response, tool}, error, grade}`. The parser fix was implemented **after** the run had begun, and the running server continued using the old parser. Therefore, the 62/100 result does not measure the corrected parser.

## Important technical findings

- **Contract success is not business success.** The harness can answer every delivery on time and still perform the wrong business action.
- **Run isolation and idempotency are distinct.** A repeated request within a run must not repeat a side effect, while a different run using the same external ID must be processed independently.
- **Approval ownership must be unambiguous.** A decision cannot authorize another run's money. Ambiguous ownership is held pending, not guessed.
- **Approved amounts require revalidation.** Before payment, the current remaining order balance is checked. A shortfall is handed to a person rather than silently reducing or overpaying.
- **MCP envelope parsing must be validated against real responses.** Fake-world tests initially did not model the actual `data.response` wrapper, affecting order, ticket, returns-history and approval reads.
- **Discovery improved measurably.** The revised focused questions surfaced 13/17 hidden requirements versus 3/17 initially.

## Known limitations and follow-up

1. Deploy the latest `world.py` and `desk/model.py` envelope fix, restart the harness, and rerun the Factory contract check. No Halden Trail agent attempts remain from the three reported runs.
2. Confirm the selected Wednesday submission run in the assignment UI; the highest reported score is 62/100, but selection status has not been confirmed here.
3. Real-world approval IDs, customer-return history shapes, and some ticket identification fields still need validation.
4. Holiday late-credit bonus can exceed the paid amount in the worked example ($152 plus 10% = $167.20 on a $160 item); the R6 interaction remains a documented policy ambiguity, not silently resolved.
5. Customer follow-up after credit/exchange offers and ambiguous free-text requests remain limited in the deterministic reader.
6. Document final release/deployment checks and future Friday unfamiliar-client generalization separately.

## Human verification and release judgment

The policy interpretation and acceptance-test guidebook was used to define expected decisions, MCP actions, final ticket/payment states, and safety criteria. Test results were treated as local evidence only unless a real Sim Hours run confirmed the behavior. The human release decision should consider correctness, safety, idempotency, change behavior, discovery, and remaining uncertainty together.

## Repository practice

Keep `.env`, tokens, signing secrets, SQLite databases, server logs and the personal Excel guidebook out of Git. Commit implementation fixes and tests separately from this documentation where practical. Do not include raw customer data or secret-bearing tool payloads in the repository.
