# Spec: Domain-state backend (draft v0.3)

**Status:** Draft v0.3, 2026-09-26. Revised after dry runs against bid-buddy, the onlyalix blog and Pattern Hunter's ADR-0049 Hunt contract (`docs/specs/domain-state-dry-runs.md`); changes are tagged (v0.2) and (v0.3). Destined for the mdrag repo as a wire contract, a Python reference implementation and a conformance harness. Each domain (BidBuddy, STORM, blog) implements it in its own API.
**Pattern doc (the why):** `docs/patterns/stateful-objects-agents-manipulate.md`
**Terms:** *domain state* = durable, editable, API-owned data that humans and agents both work on. *Domain object* = one aggregate instance. *Artifact* keeps its CONTEXT.md meaning (read-only generated content) and may be rendered from a domain object.
**Keywords:** MUST, SHOULD, MAY per RFC 2119.

## 0. Scope (v0.2)

**R0a. What counts as domain state.** Apply this test to each table, file or record:

| Kind | Test | In this spec? |
|---|---|---|
| Domain state | A human and an agent both edit it, and it must outlive any run | Yes |
| Run state | Exists to drive one workflow or conversation (grill session, turn lock, Letta conversation id, Redis stage cache, Trigger run ids) | No. The user-visible *record* of a run (status, duration, error code) is a domain item, see R6c (v0.3) |
| Cache / projection | Rebuildable from something else (translation cache, mdrag annotation mirror) | No |
| Identity / infra | Users, sessions, tokens, entitlements | No, but it feeds R22 |

**R0b. The contract is the wire, not the language.** This spec is an HTTP contract (OpenAPI + JSON Schema plus the conformance harness in section 12). The mdrag repo ships a Python reference implementation (Pydantic, FastAPI router factory). A domain in another language (the blog is TypeScript/zod) conforms by passing the black-box harness against its own OpenAPI.

**R0c. One system of record.** Each aggregate has exactly one system of record. Every other copy (mdrag annotations, search indexes, rendered markdown) is a projection written from it (R32). A read never merges two stores.

## 1. Model

**R1. Aggregate.** A domain is a set of *aggregate types*. An aggregate instance (domain object) is the unit of versioning, locking, history and authorization. Nothing is transacted across aggregates. An aggregate has an immutable `id` and MAY have a unique human `handle` (the blog slug), which can be renamed without changing `id`. (v0.2)

**R2. Items.** An aggregate owns typed *item collections* (e.g. `rooms`, `line_items`, `claims`, `sections`). Every item has a server-minted, immutable `id`. Items MAY nest to a declared depth (a line item inside a room). Agents and UIs address items by `id`, never by list index. Every addressable thing gets an id, including paragraph-level blocks. Content matched by text is not an address. (v0.2)

**R2b. Value objects.** A structure with no identity of its own (cost breakdown, room measurement, a party's contact block) is a *value object*, embedded in its owner. It is patched by field (`cost.install_labor_cost`) through the owner's `update`, and it has no id or endpoints. (v0.2)

**R2c. Ids are server-minted.** Callers do not supply ids. Retry safety comes from `Idempotency-Key` (R17). Inside a `batch`, a caller MAY name new items with local aliases (`$room1`) that later ops in the same batch refer to (R11). (v0.2)

**R3. Ordering.** Ordered collections carry an explicit order key. Ordering changes are the `move` operation (`after_id` or `before_id`). Positional insertion by index is not offered. A *ranking* (a hypothesis's `rank` as judged priority) is content, not order: it is an `open` field with a declared policy for ties and renumbering, and it is never the address. (v0.3)

**R4. References.** Cross-aggregate and cross-service links are *weak refs* (`{type, id}`), validated on write when the target is reachable, and never joined inside a transaction. Global entities (vendor catalogue, tag lists) are their own aggregate types.

**R4b. Internal and item-level refs.** A reference from one item to another inside the same aggregate (`line_item.phase_id`) is validated on write. A reference to an item in another aggregate (a comment targeting a post's image block) is `{type, aggregate_id, item_id}`. Each ref declares what happens when its target is archived: `restrict` (reject), `keep` (dangle deliberately, show as tombstone) or `nullify`. Failure is `ref_broken`. (v0.2)

**R4c. Child aggregates.** Content authored by a different kind of actor at a different rate (reader comments on a post) is its own append-only aggregate type with its own version and a ref to its parent, so it does not contend with the parent's version. (v0.2)

**R5. Assets.** Binary content (images) is stored outside the aggregate. An item holds an `asset_ref` `{asset_id, content_hash, mime, bytes}`. Adding or removing an image is an ordinary operation on the item.

**R6. Lifecycle.** An aggregate type MAY declare a state machine (`draft → in_review → published`). Transitions are named operations with guards and allowed roles. `status` is never set through a generic update. An item type MAY declare its own state field the same way (a line item's `ordinary | undecided | not_needed | locked`). Fields that must change together (`not_needed` plus its archive reason) are set by one named verb, so callers never coordinate them. A domain with no lifecycle (the blog publishes on write today) declares none. (v0.2)

**R6b. State validators.** Invariants between a status and its payload live on the model, so an invalid combination cannot be constructed (an answered checkpoint has an answer, and only then; a finished run has a duration). (v0.3)

**R6c. Run records.** When work is done by a run (a pipeline stage, an orchestrator step), the aggregate holds an append-only *run record* item: id, kind, status, actor, timings, `error_code`, the steering it ran under. A rerun is a new record, never an edit. The execution machinery (queues, caches, workflow ids) stays outside the aggregate. (v0.3)

**R6d. Deferred materialisation.** An item that depends on something not ready (a finding citing a source still ingesting) is accepted in a `pending_<dependency>` status and completed by a hook when the dependency finishes. It is never dropped and never rejected for being early. (v0.3)

**R6e. Decision requests.** A question the system needs a human to answer is a standard item kind: `question`, `recommended_answer`, `options`, `blocking`, `status open|answered|cancelled`, and an answer that records who answered (`operator`, `agent`, or `timeout`). An unanswered blocking request MAY time out to its recommendation, marked as a timeout. An operator-initiated operation is never blocked by an open request. (v0.3)

**R7. Schema version.** Aggregates and items carry `schema_version`. Reading an older version MUST upcast on read. Migrations are written once, in the domain module.

## 2. Domain definition (one authored node)

**R8.** A domain is declared once, as Pydantic models plus a declaration of operations. Everything else is generated from it: OpenAPI, agent tool schemas, the field-ownership table, the op-log payload types and the conformance tests. No field list is restated in a prompt, a TypeScript type or a test fixture without generation.

**R9. Field classes.** Every field is exactly one of:

| Class | Meaning | Writable by |
|---|---|---|
| `open` | ordinary content | roles listed on the field (default: all writers) |
| `guarded` | decisions, approvals, locks | named roles only (typically human) |
| `derived` | computed by the server | nobody |
| `immutable` | set at creation | nobody |

An operation that would change a field the caller's role may not write MUST be rejected, not silently dropped (R25). A server-side pin (as bid-buddy's `preserve_decisions`) is a fallback for legacy whole-object paths, not the mechanism.

**R10. Roles.** Roles are declared per domain (`owner`, `editor`, `agent:author`, `agent:reviewer`, `viewer`). An actor has one acting role per request. Roles gate operations and fields. An aggregate MAY derive read and write authority from the scope that owns it (a Collection, a Property) instead of its own role list; the operation layer still checks role-gated fields. (v0.3)

## 3. Operations

**R11. Operation kinds.** The spec defines these, and a domain adds named verbs on top:

| Kind | Notes |
|---|---|
| `create` | for aggregates and items; takes `Idempotency-Key` |
| `update` | a patch model per item type: omitted = unchanged, explicit `null` = clear, unknown key = 422 |
| `set_verdict` (archive / restore) | a `PUT` of a state (`kept` \| `dismissed`) with `reason`, so it is idempotent. The item stays readable, flagged. Hard delete exists only for an item nothing references, by the owner (v0.3) |
| `update_root` | patch the aggregate's own fields (header, tax rate, blog frontmatter). Same patch rules as `update`. (v0.2) |
| `move` | R3, within one parent |
| `reparent` | move an item to another parent (a line item from a room to job-wide). (v0.2) |
| `transition` | R6, for aggregates and items |
| `batch` | ordered list of operations applied atomically under one version bump. New items may take local aliases that later ops reference. (v0.2) |
| domain verbs | `apply_blueprint`, `add_citation`, `challenge_claim`. A verb expands server-side to one or more primitive ops, all logged (R18) |

**R12. Whole-object replace MUST NOT exist on the agent surface.** A domain MAY keep one for a human import path, gated by role and requiring `base_version`.

**R13. Request envelope.** Every mutation carries:

- `base_version` (required or not per operation, R15)
- `op_id` (same thing as an `Idempotency-Key` header; REQUIRED on every mutation, v0.3). Callers always have one: the tool-call id, `{aggregate}:{step}:{n}` from an orchestrator, a UUID per UI click. Natural keys (normalised URL) dedupe as a second line of defence, not a substitute.
- `reason` (optional free text, stored in the op log)
- `dry_run` (optional; validates and returns the would-be result without writing)

**R13b. Guards.** A domain declares *guards*: validators that run before commit and can refuse an op (secrets scan, missing-asset check, "post must keep at least one block"). A refusal is `guard_failed` with the guard name and detail. Guards check; they never rewrite. (v0.2)

**R14. Response.** Every successful mutation returns `{version, changed: [item...], warnings: [...], derived_stale: [...]}`. The agent never needs a follow-up read to learn the new version.

## 4. Concurrency

**R15.** Reads return the aggregate `version` (also as `ETag`). Each operation declares its concurrency class (v0.3): `strict` (read-modify-write of existing content: `update`, `update_root`, `transition`; MUST send `base_version`, missing → `428 version_required`), or `commutative` (appends, verdicts and creates that cannot overwrite another writer's content; `base_version` optional). A domain that cannot tell which is which declares everything `strict`. Stale → `409 version_conflict` whose body carries the *current state of every item the operation touched*, so the caller can rebase without another read.

**R16. Rebase hint.** A 409 SHOULD say whether the touched items changed since `base_version` (`touched_items_changed: true|false`). If false, the caller can retry with the new version safely.

**R17. Idempotency.** A repeated `Idempotency-Key` on the same aggregate returns the original response for the retention window (default 24 h) and writes nothing.

**R17b. Turn lock.** Where an agent conversation and other writers share an aggregate, the API MAY hold a per-aggregate (or per-conversation) turn lock so an agent turn and an orchestrator turn never interleave. A second turn gets `409 turn_in_progress`. The lock complements `strict` version checks and does not replace them for non-agent writers. (v0.3)

## 5. History

**R18. Op log.** Each accepted mutation appends one row per primitive op, in the same transaction as the state write:
`(aggregate_id, version, seq, op, op_id, item_id, actor_id, actor_kind human|agent|system, actor_role, on_behalf_of, ai_assisted, agent_run_id, reason, before, after, created_at)`. `after` (a whole-item snapshot) is required. `before` SHOULD be kept, since diff and undo need it; a domain that keeps only snapshots (Pattern Hunter's frames) can show what changed and who, but not the prior value. (v0.3)
`UNIQUE(aggregate_id, version, seq)`. The state write and the log write commit or fail together.

**R19. Named versions.** `POST /versions` snapshots the aggregate under a label. `restore` writes a new version whose content equals the snapshot. History is never rewound.

**R20. Change feed.** `GET /{id}/changes?since_version=N` returns ops after N. It is how an agent resynchronises after a 409 or a long pause, and the source for UI deltas (SSE emitting RFC 6902 patches is a SHOULD, for UIs only). (v0.3) The feed is a *closed union of typed frames* discriminated on `type`, each carrying the aggregate `version` after it, the `actor`, the `op_id` and a whole-item snapshot, constructed at the emit site. One pure reducer folds frames into any progress view, so polling and streaming differ only in transport. A delta holds only frames after `since_version`. The server answers with a full view instead when it no longer holds every frame (retention) or when an item was hard-deleted (the frame set has no removal frame). A long-lived stream has no terminal frame and sends keepalives.

**R21. Attribution is truthful.** `actor_kind`, `actor_id` and `ai_assisted` come from the credential, never from a request field. `actor_id` is a stable principal id, not an email: identities get renamed and merged (an anonymous visitor claims a real account), and stored history must survive that. Display names are resolved at read time. **Principal and actor are recorded separately** (v0.1.0): for an agent acting with a delegated token, `actor_id` stays the agent (`actor_kind=agent`) and `on_behalf_of` carries the delegating user's stable principal id, taken from the credential like the rest. A direct write has no `on_behalf_of`; the actor is its own principal. A row or frame stored before `on_behalf_of` existed reads as a direct write: its principal is its `actor_id`. Role and scope are the user's grant narrowed by the token scope. `on_behalf_of` is a stable id too, so it survives rename and merge (conformance test 11). (v0.3)

## 6. Authorization and errors

**R22. Credential.** The agent acts with a per-turn token scoped to one user and one aggregate scope (`agent-backed-app` rule 5). The token yields `actor_kind=agent`, `actor_role`, and `agent_run_id`. Other actor kinds: `human`, `reader` (authenticated audience writing comments), `link` (a capability link such as bid-buddy's no-login product share, limited to the ops the link grants), `system`. A single shared admin token that cannot tell actors apart fails this requirement. (v0.2)

**R23. Not-yours is 404.** An aggregate the caller cannot see does not exist for them.

**R24. Ownership and role checks live in the operation layer**, once, covered by a route-table test that fails when a new route lacks one.

**R25. One error envelope**, on every route:
`{error: {code, message, field?, item_id?, hint?, current_version?, retryable}}`
Codes are a closed registry: `validation_failed`, `field_not_writable`, `version_required`, `version_conflict`, `not_found`, `transition_not_allowed`, `idempotency_mismatch`, `turn_in_progress`, `dependency_unavailable`, `guard_failed`, `ref_broken` (v0.2). `hint` says what to do next, in a sentence an agent can act on.

## 7. Reads and derived views

**R26. Required reads:** `GET /{id}` (full), `GET /{id}/outline` (ids, titles, statuses, counts; small enough to always fit in context), `GET /{id}/items/{type}/{item_id}`, `GET /{id}/history`, `GET /{id}/changes`.

**R27. Derived views** are declared, computed on read, never stored: `GET /{id}/views/{name}` (`totals`, `gaps`, `progress`). Progress and completeness MUST be derived. A mutation response lists the views it invalidated (`derived_stale`).

**R28. Judgement stays out of the backend.** The backend validates shape, permission and lifecycle. Deciding *what should be present* is the agent's job (blueprints, prompts). A derived view that reports gaps compares against declared structure or agent-authored checklists stored as items. It does not encode domain rules of taste.

**R28b. Materialised derivations.** A derived item that is expensive or judgement-made (an LLM-produced pattern or gap) is stored, not computed on read. It carries `derived_from: [item ids]` and is flagged `regenerable` when any source item changes or is dismissed. Regenerable is a flag set by the write path, never a silent deletion, and the item is not called stale. (v0.3)

**R28c. Operations are deterministic.** No operation calls an LLM. An operation that starts non-deterministic work (a stage run, a report) only enqueues it and returns a run record (R6c). Agents and UIs get the same guarantee about what a call does. (v0.3)

## 8. Provenance and citations

**R29. Citation model.** Where a domain makes claims about sources, items carry `citations`, an unordered set of `Support` (reordering is not a change, and no read or write depends on order), with `Support` = mdrag `Annotation_Support`: `document_id` (the Mongo `id`, not `document_uid`), `collection_id`, `quotation`, `locator`, `polarity`, `content_hash`.

**R30. Cite only ingested sources.** A citation MUST resolve to a Document in an mdrag collection. If the Document is still ingesting, the citing item is stored `pending_source` and completed by a hook (R6d). It is never dropped. Bare URLs are not citations.

**R30b. Quoted, and the quote is checked.** For a claim that cites a source, `quotation` is required and non-empty. At write, or at materialisation for a pending item, a guard (R13b) verifies the quotation occurs in the Document's text (whitespace-normalised) and stores `content_hash`. Failure is `guard_failed` with guard `quotation_not_in_source`. `locator` is best-effort. (v0.3)

**R30c. One name for the document id.** The field that points at a Document holds the Mongo `_id`, and is named `document_id`. mdrag's `Annotation_Support.document_uid` already holds the `_id` while a Document's own `document_uid` is content-volatile, so a domain model MUST NOT reuse the name `document_uid` for either. (v0.3)

**R31. Drift.** The `gaps` view flags citations whose Document `content_hash` has changed.

**R32. Mirror.** Each citation MAY be mirrored into mdrag as an Annotation, keyed `(aggregate_id, item_id, citation_id)`, so `query_rag` finds domain objects from sources. `citation_id` is derived from what the citation claims (`document_id`, `polarity`, whitespace-normalised `quotation`), never from its position, so replays upsert and nothing depends on order. A citation that was mirrored and is later removed or edited is withdrawn under its old key. The mirror is a projection driven by an outbox; failure never fails the domain write, and a repair job replays the outbox. The key scheme is a wire contract: changing it orphans existing Annotations. (v0.3)

## 9. Agent surface

**R33.** Agent tools are generated from the OpenAPI produced by R8, one tool per operation, named `<domain>_<verb>_<item>`. Handwritten tool wrappers are a conformance failure.

**R34.** The agent prompt lists operations and points at the outline and schema. It never restates field lists.

**R35.** The `outline` and `changes` reads are the agent's orientation loop: read outline, act, use the returned `version`, and on 409 read `changes` or the embedded current items.

## 10. Storage

**R36.** Storage is unspecified beyond: a transactional store where the state write, op-log write and outbox write commit atomically (R18, R32). Items MAY be stored as JSON inside the aggregate row or in item tables. The API shape is the same either way.

**R37. File- or git-backed stores (v0.2).** A file-backed adapter conforms only if it provides: a per-aggregate mutex; write-temp-then-rename for every file; the version counter and op log persisted in the same commit as the content; and, if git is the history, one commit per accepted version with the actor in the commit trailer. Markdown or JSON files on disk are a valid system of record under these rules, and a rendered export is a valid projection.

## 11. Conformance levels

| Level | Requires |
|---|---|
| **L0 Operations** | R1–R3, R11–R15, R25 (ids, item operations, mandatory version, error envelope) |
| **L1 History** | L0 + R17–R21, archive/restore, truthful attribution |
| **L2 Guarded** | L1 + R6, R9–R10, R22–R24, dry_run, batch |
| **L3 Grounded** | L2 + R4–R5, R26–R35 as they apply (assets, views, citations, generated tools) |

A brownfield domain declares its current level and the gap list to the next.

## 12. Conformance tests (generated from the domain definition)

1. Two writers, same `base_version`: one succeeds, the other gets 409 with touched items.
2. Missing version → 428.
3. A `guarded` field written by an agent role → `field_not_writable`, nothing changed.
4. An agent turn that edits one field leaves every other field, archive record and guarded value intact (runs a real agent turn in CI where affordable).
5. Replayed `Idempotency-Key` returns the original response and writes nothing.
6. Every op-log row names actor_kind and role; forging the field in a request has no effect.
7. Renaming a field changes the generated tool schema with no other edit.
8. Every route appears in the authz route table.
9. Replaying a batch or a whole agent step after a crash converges on the same aggregate with no duplicates (`op_id` replay).
10. A `strict` operation with a stale version fails, a `commutative` one with a stale version succeeds, and the declared class matches the route.
11. After an identity rename or merge, history still resolves the same principal (R21).
12. A finding whose quotation is not in its source is refused, and one citing a still-ingesting source is kept as pending and completes (R6d, R30b).
13. Frames folded from `since_version` equal the full view (R20).

## 13. Non-goals

Not a workflow engine (run state belongs to pydantic-graph, Temporal or trigger.dev). Not a CRDT or live co-editing system: writers are turn-based, and version checks are enough. Not a rules engine (R28). Not agent memory (Letta blocks).

## 14. Open questions

See `docs/specs/domain-state-dry-runs.md`, section "Still open".
