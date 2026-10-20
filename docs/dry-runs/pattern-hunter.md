# Dry run: Pattern Hunter against the domain-state spec

**Date:** 2026-09-26. **Spec:** `docs/spec.md` (tested at v0.2, revised to v0.3 from this run). Companion: `docs/dry-runs/bid-buddy-onlyalix.md` (bid-buddy, onlyalix blog).
**Sources:** ADR-0049 and the merged contract `src/interfaces/api/routers/hunts/models.py` on mdrag `main` (read via `gh`), issue #1697, PR #1735, and three read-only surveys.
**Caveat that changes how to read this.** Two of the three surveys read the local mdrag checkout, which is stale (HEAD 2026-09-14). I cross-checked `main`'s file tree: `capabilities/hunts/` holds only `progress.py`, and `routers/hunts/` holds only `models.py`. No `HuntService`, `HuntStore` or routes exist on `main` yet, and PR #1735 (Hunt API 02) is open and blocked. So the "current implementation" findings below are very likely still true, but I did not verify every line against `main`. Items marked *uncertain* need a check.

## Two things are being tested

1. **The design**: ADR-0049 and its Pydantic contract (accepted 2026-09-25, nothing built behind it yet).
2. **The implementation today**: the Redis-blob pipeline that Hunt API slices 02-17 will replace.

## Headline

**ADR-0049 is a second, independent derivation of our spec, and in several places it is better than the spec.** The contract already has granular id-addressed operations, no whole-object write, `op_id` idempotency, actor set by the server from the credential, dismissal as data, a typed frame union, a delta read with `since_version`, an opaque 403/404, scope from the path, and a hunt-scoped expiring token for the orchestrator. Against v0.2 it fails or is silent on ten things, and v0.2 was missing eight ideas that PH invented. Both sides are fixed in v0.3 and in the amendments below.

**The implementation today is the anti-pattern the spec exists to prevent.** One whole-object blob in Redis, last-writer-wins, no version, mixed id schemes, no actor, a browser copy of the verdicts, and two agent tools that take any job id.

## Part 1. Contract (ADR-0049) against the spec

| Spec | Contract | Result |
|---|---|---|
| R0c one system of record | Hunt Record is its own versioned Mongo document; Redis demoted to a stage cache; finding Annotation is a projection holding a uid | **Met** |
| R1 aggregate | `hunt_id`, one Collection, one Conversation | Met |
| R2 ids on everything | Every element has an id. Brief is a singleton with id `"brief"` | Met (singleton pattern now allowed, v0.3) |
| R2c server-minted ids | Yes; no create request takes an id | Met |
| R3 ordering | `Hypothesis.rank` is an integer; "omitted means after the last". No rule for ties or renumbering on patch | **Gap.** Ranking is content, not order. Now R3 note (v0.3) |
| R4b refs and hard delete | `source_ids`, `hypothesis_id`, `citations[].source_id`; hard delete only for an unreferenced element, by the operator | **Met.** Adopted as the spec's rule |
| R6 lifecycle, R6b validators | `StageRunStatus`, `CheckpointStatus`; validators enforce "answered iff answer", "finished needs duration" | Met. Now R6b |
| R6c run records | `StageRun` is an element with status, timings, `error_code`, steering ids; a rerun is a new run | **New idea from PH.** Now R6c |
| R6d deferred materialisation | Finding is `pending_source` until ingest completes, then materialised, never dropped | **New idea from PH.** Replaces "reject if dependency unavailable". Now R6d |
| R6e decision requests | `Checkpoint` with recommended answer, options, blocking flag, 30-minute timeout answered by `orchestrator_timeout` | **New idea from PH.** Now R6e |
| R9 field classes | `created_by`, `ai_assisted`, `set_by` are server-set. `timed_out` on a checkpoint answer is refused from anyone but the orchestrator. `Report` is regenerate-only | Met |
| R10 roles | Authority derives from Collection read/write, plus operator / orchestrator / system | Met. Scope-derived authority now allowed |
| R11 operations | 13 primitives: create, patch brief, append steering, add/patch hypothesis, attach source (upsert), create finding (composite), record critique, set verdict (`PUT` a state), request stage run, generate report, open/answer checkpoint, stream | Met. `set_verdict` as an idempotent `PUT` is better than the spec's archive/restore; adopted |
| R12 no whole-object write | "Deliberately absent: no whole-hunt PUT" | **Met.** The one exception today is `claim`, which uploads a whole report; it is idempotent on `run_id` |
| R13 `op_id` | `OpId` is **optional** (`str \| None`); "natural keys also dedupe" | **Gap.** Make it required. Callers always have one |
| R13 `base_version` | No version field on any request. ADR says `If-Match` is "optional" | **Gap.** See amendment A2 |
| R13 `dry_run`, `reason` | Neither on requests, apart from `reason` on verdict and attach | Partial. Not needed for L1 |
| R13b guards | Story 61 wants an entity-match check before recording a finding (same-name companies, #1683) | Planned. This is a guard; use `guard_failed` |
| R14 response | `HuntMutationResponse{hunt_id, version}` plus the touched element, "so a caller never needs a second read" | **Met.** Matches R14 word for word |
| R15-R16 conflicts | No 409 body defined. Concurrency is a per-Conversation turn lock plus optional `If-Match` | **Gap.** Now per-op concurrency classes and R17b |
| R17 idempotency | `hunt_ops` store, unique `(hunt_id, op_id)`, replay returns the stored result | Met, if `op_id` is required |
| R18 op log | Frames carry `version` and a whole-element snapshot. No `actor` on the frame, no `op_id`, no `before`. `_ElementBase` has `created_by` but no `updated_by` | **Gap.** Who patched the brief? See A3 |
| R19 named versions | None. Reports accumulate as `Report` elements | Not needed; R19 is optional |
| R20 change feed | `get_hunt(since_version)` returns `HuntDelta` (frames), full view when frames are gone or an element was hard-deleted; SSE with keepalive; one reducer | **Met, and better than spec.** Adopted as the R20 design |
| R21 truthful attribution | `Actor` from the credential, pattern-checked | Met **except** the id is an email (see A4) |
| R22 credentials | Hunt-scoped, expiring, revocable orchestrator token; agent tools bind the hunt from the Conversation, never from the model | **Met, better than bid-buddy** |
| R23 not-yours | Opaque 403/404, same as unknown | Met |
| R24 route-table test | `test_route_allowlist_*` exists for auth; the hunts routes must join it | To do |
| R25 error envelope | `HuntErrorCode` registry exists for run failures (`ErrorFrame`). Request errors are FastAPI `{detail}` | **Gap.** Define the request envelope. No `retryable` or `hint` |
| R26 reads | `get_hunt` returns the whole `HuntView` with every element. No outline, no single-element read | **Gap.** Context cost for the Letta agent. See A6 |
| R27 derived views | `HuntProgress` is a fold of frames (counts, stage rows, verdict feed) | Met |
| R28b materialised derivations | `Pattern` / `Gap` are stored with `derived_from`; `regenerable` flag marks them out of date | **New idea from PH.** Now R28b |
| R28c deterministic operations | "No primitive calls an LLM; one that starts non-deterministic work only enqueues it" | **New idea from PH.** Now R28c |
| R29 citations | `FindingCitation` = quotation, locator, polarity, `source_id`; becomes an `Annotation_Support` | Met in shape |
| R29 quotation required | `quotation: str = ""` and `locator: str = ""` are **optional**; the survey says no producer populates them today | **Gap, and the one that matters most for you.** See A5 |
| R30 cite-only-ingested | `pending_source` handles the race; today's `capture_finding` skips silently when the Document isn't there yet | Contract fixes it; implementation must not regress |
| R30c document id naming | `HuntSource.document_uid`; `attach_source(document_uid=...)`; the finding key uses `document_uid`. In mdrag `Annotation_Support.document_uid` holds the Mongo `_id` while a Document's own `document_uid` changes when content changes | **Gap.** Ambiguous. See A7 |
| R32 mirror | Finding Annotation is the KB-visible projection; hunt holds its uid; an ingest-completion hook materialises it | **Met** |
| R33 generated tools | Story 75: tool schemas and TS types generated from the contract. Today: two handwritten copies (MCP and Letta) | Planned. Retiring the MCP tools is #1718 |
| R36 storage | "Its own versioned Mongo document" | **Open.** See A8 |
| Conformance tests | None for versions, idempotency, guarded fields or attribution | Gap. Section 12 of the spec now lists them |

### Amendments I recommend to the Hunt contract, before more slices land

Each is small now and expensive once routes, stores and generated clients exist.

- **A1. Make `op_id` required** on every mutation request (`OpId` today defaults to `None`). Tool-call id, `{hunt_id}:{step}:{n}` and a click UUID are always available. Replay safety (story 57) should not depend on a natural key existing.
- **A2. Declare a concurrency class per primitive.** `strict` (needs `base_version`): `update_brief`, `patch_hypothesis`. `commutative` (no version needed): `add_steering`, `add_hypothesis`, `attach_source`, `create_finding`, `record_critique`, `set_verdict`, `open/answer_checkpoint`. Add an optional `base_version` to the two strict requests. A UI edit of a hypothesis racing an orchestrator edit of the same field is the case the turn lock does not cover, because the lock only serialises Conversation turns.
- **A3. Put `actor` and `op_id` on `_FrameBase`.** Story 46 ("tell my edits from the agent's") needs it for updates, not only creates. Without it an `element_updated` frame cannot say who changed the brief.
- **A4. Store a stable principal id in `Actor`, not an email.** `operator:<email>` breaks when an anonymous visitor (`anon_<n>@datacrew.space`) claims an account and the identity is renamed or merged. History would then name a principal that no longer exists. Keep the email as a display value resolved on read.
- **A5. Require `quotation` on `FindingCitation`** (non-empty), and add a guard that the quotation occurs in the cited Document's text at write, or at materialisation for a `pending_source` finding. Store `content_hash`. This is what makes a finding traceable to quoted text in a Document, which is what you asked `Annotation_Support` to give agents. Today no code path sets it.
- **A6. Add a compact read.** `GET /hunts/{id}/outline` (ids, kinds, titles, verdicts, counts) and `GET /hunts/{id}/elements/{id}`. `HuntView` carries every source, finding and critique in full; the Letta agent should not load that on every turn. The orchestrator's `since_version` delta already covers its own case.
- **A7. Name the id `document_id`** everywhere in the contract and say it is the Mongo `_id`. Decide this in #1707 together with the finding key.
- **A8. Decide the storage transaction boundary.** A hunt with hundreds of sources and its frame log will not fit "one Mongo document". Put elements and frames in their own collections, write state, frame and `hunt_ops` row in one multi-document transaction (the replica set exists), and set a frame retention window. The delta's "full view if frames are gone" rule already assumes retention.
- **A9. Define the request error envelope** (`code, message, field?, item_id?, hint?, retryable`) and fold `HuntErrorCode` into the same registry. This is what fixes #1681, where a permanent refusal was shown as "retry".
- **A10. Check that hard delete has a route.** Story 33 and ADR §2 describe it. I did not see it among the 13 primitives in the part of the contract I read (*uncertain*).

## Part 2. Implementation today against the spec

*Uncertain in places; see the caveat above.*

| Spec | Today | Result |
|---|---|---|
| R0c one system of record | `ResearchContext` blob in Redis (`research:job:{id}`), finding Annotations in Mongo (copies), report as a Conversation artifact whose `document_uid` is `pattern-hunter-report:{job_id}` (the job id is recovered by parsing that prefix), outline verdicts in browser localStorage, interview state in Trigger.dev | **Fail.** At least four stores, reconciled on read in the frontend (`hunt-state.ts`) |
| R1 aggregate | No `Hunt` class. `job_id` is minted by the caller. `Conversation` carries `pattern_hunter_run_id` | Fail |
| R2 stable ids | Steering and hypotheses: uuid4. **Evidence: `ev-{i}` (index-based).** Patterns, gaps, ledger entries, artifact refs: no id. Some code keys on `hypothesis_rank` | **Fail.** Verdicts keyed `ev-3` can mis-key after an evidence-regenerating rerun (*uncertain*, not reproduced) |
| R6 lifecycle | Shared `ResearchJobStatus` enum with the legacy Letta flow; per-stage state is only the `completed_stages` list; no PH-specific transitions | Fail |
| R9 field classes | A dismissed hypothesis stays in `evidence_ids`; Patterns and Gaps are stored partitions that only update when the patterns stage reruns | Partial. `regenerable` flag exists (a good start) |
| R12 no whole-object write | Redis write is a read-modify-write of the whole result dict; `claim` uploads a whole report from the browser | Fail |
| R15 version | No version on the hunt. `CONTEXT_VERSION` is a schema version. Source comment: a lost update "is currently unreachable" and a concurrent surface "must serialize per job" | **Fail.** Deferred, not solved |
| R17 idempotency | Deterministic finding uid (`uuid5(job_id, source_url, lens)`) upserts; anonymous hunt idempotent per visitor; claim idempotent on `run_id`; `rerun_stage` restores an immutable snapshot | **Partial, and good.** These are ad hoc `op_id`s |
| R18 op log | `steering_log`, `step_ledger`, `turning_points`, `item_verdicts` (never popped), pre-stage snapshots capped at 12. No before/after, no actor on ledger or verdicts | Partial. Closest thing to a log |
| R21 attribution | `SteeringEntry.source ∈ {operator, system}` only. Verdicts, ledger, artifacts have no actor. Finding annotator is the constant `staged_research_capture` | **Fail** |
| R22 credentials | `mat_` anonymous token, `dc_` JWT, admin flag, MCP scope. **`list_pattern_hunter_targets_tool` and `rerun_pattern_hunter_stage_tool` take any `job_id` with no ownership check** (#1604). Any `dc_` caller can PATCH `default_collection_id` (#1647) | **Fail.** A security hole, not only a conformance gap |
| R23 not-yours | 403 on a research job; deliberately uniform 403 on the anonymous poll; 404 only for unknown; unowned jobs open to everyone | Inconsistent |
| R25 errors | FastAPI `{detail}`; MCP tools return prose; `error_code` lost in transit (#1530) | Fail |
| R27 derived views | `dismissed_count` and `filter_dismissed` are derived. No progress view. Anonymous job stays `RUNNING` with TTL -1 after a 142 KB result (#1723) | Partial. #1728 (Hunt API 04, merged) adds `hunts/progress.py` |
| R28c deterministic ops | `add_context` only appends and marks regenerable; `regenerate_pattern_hunter` rebuilds | Partial |
| R29-R30 citations | `capture_finding` writes `Annotation_Support(document_uid=str(_id))` with **no quotation and no locator**, and returns `None` **silently** when the Document isn't ingested yet. In-state citations are bare URLs | **Fail.** Findings can't point to quoted text, and races lose findings without a trace |
| R33 generated tools | Two handwritten schema sets (MCP tool docstrings, `PATTERN_HUNTER_TOOL_SCHEMAS`) for the same two verbs | Fail |
| Failure atomicity | `_BufferedStore` makes a rerun all-or-nothing | **Strength** (keep it; #986) |
| Carry-forward | `HuntRecord.carry_forward` is the single field-list owner after #975 and #1124 each dropped fields | **Strength**, and a direct precedent for R9 |

### What the bugs and issues map to

| Symptom | Spec requirement that removes it |
|---|---|
| #1697 "hunt lost on restart" (`_JOBS` in process memory) | R0c, R36: durable record |
| #1723 job stuck `RUNNING` | R27: status derived from run records, not a stored flag |
| #1604 rerun ownership, #1647 default collection PATCH | R22-R24, plus the route-table test |
| #1530 lost `error_code`, #1681 "retry" on a permanent refusal | R25 envelope with `retryable` |
| #1599 Sources/Outline fixtures shown as real | R26/R27: views read the record; an error is a frame, never sample data |
| #1683 same-name company | R13b guard |
| #1124 rerun discarded verdicts | R9, R12, and conformance test 4 |
| #1684 outage unnoticed for two weeks | conformance test as a canary on `create_hunt` (already story 74) |
| #1184 one Document, one hunt | R4: `HuntSource` association row (already in ADR-0049) |

## Part 3. Finishing Pattern Hunter, gated on the spec

Slices come from #1697. "Level" is the spec level (L0 operations, L1 history, L2 guarded, L3 grounded) that the domain reaches once the slice merges.

| Slice | Delivers | Spec work it must include |
|---|---|---|
| **Contract amendments A1-A9** (new, before 02 merges) | edits to `hunts/models.py` and a pointer addendum on ADR-0049 | This is the cheapest moment; nothing consumes the models yet |
| 02 create hunt (PR #1735, blocked) | `create_hunt`, workspace handoff | R2c, R14, R17 (`op_id` required); route joins the authz route table |
| 03 durable headless run | Stage Runs off the in-memory registry | R6c run records; R36 transaction boundary (A8) |
| 04 live progress (done) | `HuntProgress` reducer | R27 |
| 05-08 element primitives | add/patch/attach/finding/critique/verdict | R9, R12, R13b (entity-match guard, quotation guard), R6d (`pending_source`), R30b |
| 09 scoped token | hunt-scoped orchestrator credential | R22; actor with stable principal id (A4) |
| 10, 14 checkpoints | open/answer, timeout | R6e |
| 11 orchestrator, 12 Letta tools | orchestrator loop, generated tools | R33; A6 outline read |
| 13 steered chat | chat calls primitives | R17b turn lock |
| 15 SSE | event stream | R20 (delta, keepalive, retention) |
| 16 migrate old hunts | `--dry-run`, resumable | R17 replay safety; keep read-only fallback |
| 17 retire legacy paths (#1718) | remove MCP rerun/list tools, Trigger.dev interview | closes R22 hole for good |

**Suggested rule for "done":** Pattern Hunter is finished when the generated conformance suite (spec section 12, items 1-13) passes against `/api/v1/hunts` at level L2, plus #1600's live validation and the #1684 canary green. Level L3 (generated tools, quoted-and-verified citations) is the stretch that makes it a reference implementation.

### Strategic point

PH's `HuntService` (authorization, idempotency, version bump, frame publishing, delta) is the generic kernel the mdrag spec needs. Bid-buddy and the blog need the same seams. I would not generalise it now, because that risks delaying the finish. I would keep those generic parts behind ports (`HuntStore`, `EventSink` are already named in the ADR) and in modules that don't import hunt-specific types, so extraction into the shared library is a move, not a rewrite. PH then becomes the first conforming domain and the origin of the library, instead of a fourth thing to reconcile later.

## Spec changes from this run (v0.2 → v0.3)

| # | Change | Direction |
|---|---|---|
| 1 | R0a/R6c: run *records* are domain items; execution machinery is not | from PH |
| 2 | R6b: state validators on the model | from PH |
| 3 | R6d: deferred materialisation replaces reject-on-unreachable | from PH |
| 4 | R6e: decision requests (HITL checkpoints) as a standard item kind | from PH |
| 5 | R10: authority may derive from the owning scope | from PH |
| 6 | R11: `set_verdict` as an idempotent `PUT` of a state; hard delete only when unreferenced | from PH |
| 7 | R13: `op_id` required on every mutation | PH gap |
| 8 | R15: per-operation `strict` / `commutative`; R17b turn lock | PH design + gap |
| 9 | R18: `after` required, `before` SHOULD; `ai_assisted`, `op_id` on the log | PH design |
| 10 | R20: closed typed frame union, delta with full-view fallback, retention, keepalive | from PH |
| 11 | R21: stable principal ids, not emails | PH gap |
| 12 | R28b/R28c: materialised derivations; operations are deterministic | from PH |
| 13 | R30b: quotation required and verified against the source; R30c: `document_id` naming | PH gap |
| 14 | R3: ranking is content, not order | PH |
| 15 | Conformance tests 9-13 | all |

## Still open

1. Does `main` already have hard-delete and `base_version` somewhere I didn't read (A2, A10)? The last ~150 lines of `models.py` (the `HUNT_PRIMITIVES` table) were not read in full.
2. Is `HuntSource.document_uid` meant to be the Mongo `_id`? (A7)
3. Should Trigger.dev keep hosting the orchestrator's loop while the spec says operations are deterministic? It fits (R28c: the loop calls primitives), but the loop itself is outside the spec.
4. Whether to also run this against the Domo pro-code direction (#1296). The ADR says it stays clean-slate and doesn't consume this API.
