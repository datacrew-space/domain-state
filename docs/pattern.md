# Pattern: Domain state that agents maintain through an API

**Terms.** **Domain state** is the durable, editable, API-owned data an agent and a human both work on. A **domain object** is one instance of it (an Estimate, a research report in progress). CONTEXT.md already defines **Artifact** as read-only generated content (an mdrag Document with `role: "artifact"`), so "domain artifact" is avoided. A domain object can be *rendered* into an Artifact for reading. The domain object stays the source.

**Status:** Proposed. Written 2026-09-26 from a survey of bid-buddy, mdrag and the web; the placement decisions are in ADR-060 and ADR-061 (both Proposed, 2026-09-29).
**Reference implementation:** the [`domain-state`](https://github.com/datacrew-space/domain-state) library (private, pre-release): a pydantic-only core, a FastAPI router factory, stores, a conformance harness and `skillgen`. No production app conforms yet. Partial precedents: bid-buddy `Estimate` (versioned, revisioned, soft-delete) and mdrag `Annotation_Support` (citations with polarity). The STORM research object is the first intended full instance.
**Governing ADRs:** where the standard lives and where its APIs run: [ADR-060](https://github.com/jaewilson07/infra-baseline/blob/main/.agents/adrs/ADR-060-domain-state-standard-lives-in-a-private-library-repo-and-app-apis-run-on-bonker.md). Skill placement: [ADR-061](https://github.com/jaewilson07/infra-baseline/blob/main/.agents/adrs/ADR-061-domain-state-skills-live-in-the-umbrella-and-per-domain-skills-live-in-the-domain-repo.md). The three decisions marked **[ADR]** below are normative in the spec as R9, R15 and R18.

## Map: where everything lives

Start here. Each row is the next thing to open for that job.

| Step | What | Where |
|---|---|---|
| 1. Why | This pattern doc (the questions the standard answers) | this file |
| 2. Terms | **Domain state**, **Domain object** | `CONTEXT.md` |
| 3. The standard | Normative spec (R-numbers) and design | [`docs/spec.md`](spec.md), [`docs/design.md`](design.md). The older umbrella draft (`docs/specs/domain-state-backend-spec.md`) was not carried over; this repo's spec wins (ADR-060) |
| 4. Evidence | Dry runs of the spec against bid-buddy, the onlyalix blog and Pattern Hunter | [`docs/dry-runs/bid-buddy-onlyalix.md`](dry-runs/bid-buddy-onlyalix.md), [`docs/dry-runs/pattern-hunter.md`](dry-runs/pattern-hunter.md) |
| 5. Decisions | Placement of the standard, the APIs and the skills | ADR-060, ADR-061 (linked above) |
| 6. Skills | New domain: [`define-domain-state`](../.agents/skills/define-domain-state/SKILL.md). Existing API: [`conform-to-domain-state`](../.agents/skills/conform-to-domain-state/SKILL.md). Consuming one as an agent: [`use-domain-state-api`](../.agents/skills/use-domain-state-api/SKILL.md). Each conforming app also owns a generated per-domain skill (`skillgen`) in its own repo | this repo `.agents/skills/` |
| 7. Template | Copy-and-rename FastAPI server on bonker (Postgres, Caddy, `dc_` token auth, conformance smoke test) | [`apps/_template-domain-state`](https://github.com/jaewilson07/infra-bonker/tree/main/apps/_template-domain-state) in `jaewilson07/infra-bonker` (private); see [#868](https://github.com/jaewilson07/simpleDiscordBot/issues/868) |
| 8. Adoption | Per-app conformance tracking | GitHub project 11, [Domain State Conformance](https://github.com/users/jaewilson07/projects/11) |
| 9. Plugin builders | Registering an mdrag knowledge app: the standard is the registration contract (declared level, R13, R21, R22, R30c, R32; harness as release gate) | mdrag ADR 0056 `docs/adr/0056-knowledge-apps-are-plugins.md` (mdrag PR #1887), manifest in [mdrag#1871](https://github.com/jaewilson07/mdrag/issues/1871), board [project 13](https://github.com/users/jaewilson07/projects/13) |

Decision point for project-start skills (`start-project`, `agent-backed-app`, `build-web-app`, `microservices-api-first`): if the thing being built has durable state that both humans and agents edit, this pattern applies. Use `define-domain-state` for a new domain, `conform-to-domain-state` for an existing one, and `use-domain-state-api` when consuming one.

## The problem this solves

An agent's output is prose unless something holds the shape. Pydantic models give a run its shape, but they live inside that run. When the run ends, the object is gone. The next agent, the human and the UI each see something different.

Two facts get mixed up under the word "state":

| Kind | Lives in | Lifetime | Owner | Example |
|---|---|---|---|---|
| **Run state** | pydantic-graph / Temporal / DBOS | one workflow run | the orchestrator | which STORM stage is running |
| **Agent memory** | Letta memory blocks | one agent | the agent | what Emma remembers about Jae |
| **Domain state** | an API + database | until deleted | the API | the Estimate, the research artifact |

This pattern is about the third row. Run state and agent memory can hold a *pointer* to a domain object (its id and last-seen version). They never hold a copy of it.

## Shape

```
human UI ──┐
           ├──► FastAPI: operations on ONE aggregate ──► state row (current, versioned)
agent  ────┘        │  authz · version check ·            └► append-only op log (who, what, why)
 (per-turn token)   │  field ownership · idempotency
                    └──► derived views: outline, gaps, progress, history
```

There is one write path. The browser and the agent call the same endpoints (see `agent-backed-app` rule 4).

## The questions this pattern has to answer

### 1. What is the unit of state? An aggregate with server-minted ids

One **aggregate root** (Estimate, ResearchArtifact) that owns typed **items** (LineItem, Claim, Source). The root carries `id`, `schema_version`, `version` (integer, bumped per accepted write) and `status`. Every item gets a server-minted id. Agents refer to items by id and never by list position.

### 2. How do agents change it? Domain operations, not whole-object writes

| Do | Don't |
|---|---|
| `POST /{id}/claims`, `PATCH /{id}/claims/{cid}`, `POST /{id}/claims/{cid}/archive` | `PUT /{id}` with the full object |
| A `Patch` model where omitted means unchanged and explicit `null` means clear (`extra="forbid"`) | Asking the agent to re-emit fields it wasn't touching |
| An optional atomic batch of operations for multi-step edits | RFC 6902 JSON Patch paths as the agent's tool interface |

Why: whole-object round-trip deletes whatever the agent forgets to emit. bid-buddy lost every decision and archive record in one chat turn this way (memory: agent-whole-object-roundtrip-deletes-omitted-fields). Research also finds that LLMs write JSON-Patch paths badly, so give them domain verbs. RFC 6902 is still the right format on the *outbound* side, for streaming state deltas to a UI (AG-UI's `STATE_DELTA` does this).

### 3. Which fields can the agent write? Declared per field, enforced by the server **[ADR]**

Every field on the model is one of:

- **agent-writable** (a claim's text)
- **human-only** (a locked decision, an approval)
- **server-derived** (progress, counts, `version`)

Enforce it in the write path from the caller's role, never in the prompt. bid-buddy's `preserve_decisions` is the working precedent. Roles matter beyond agent-vs-human: an antagonistic reviewer agent gets the right to *add* challenges against a claim and no right to *edit* the claim.

### 4. How do concurrent writers not clobber each other? Mandatory `base_version` **[ADR]**

- Reads return the version (as `ETag`, and in the body).
- Every mutation must carry it (`If-Match` or `base_version`). A missing version is a 428, not last-write-wins. bid-buddy's opt-in `base_version` is the gap to avoid.
- On mismatch return 409 with the **typed error and the current state of the touched item**, so the agent can retry without another read.
- Every successful mutation returns the new `version` and the changed item.
- Creates take an `Idempotency-Key`. Agents retry, and a retried create must not duplicate.

### 5. How is history kept? Revision row per write, in the same transaction **[ADR]**

Not full event sourcing. Keep the current-state row (cheap reads, easy queries) and append one op-log row per accepted write in the same transaction:

`(object_id, version, op, item_id, actor_id, actor_kind human|agent|system, agent_role, reason, before/after diff, created_at)`

`UNIQUE(object_id, version)` plus retry on conflict is bid-buddy's working mechanism. Missing there: `actor_kind` (agent writes are currently stamped `provenance="human"`) and a `reason` field. Deletes are archives (`archived_at/by/reason`), never row removal. Restore is a new write, not a rewind.

mdrag Annotations have no revision history (re-POST overwrites). So the app DB is the source of truth. Mirror to mdrag afterwards for discoverability (question 8).

### 6. What must never be stored? Anything derivable

Progress, completeness and "what's left" are computed by a `GET /{id}/gaps` or `/summary` endpoint. Two stored counters disagree eventually. Judgement about *what should be there* stays in the agent and its blueprints (`agent-backed-app` rules 3 and 6). The API validates shape and permission only.

### 7. How does the agent learn the shape? Generated from the model, never restated in a prompt

Pydantic model → `response_model` → OpenAPI → agent tool schemas. The hand-written JSON string in bid-buddy's `prompts/estimate.txt` drifts silently from the typed model (memory: llm-prompt-schema-drifts-from-typed-models). Rules:

- The prompt names the operations and points at the schema. It never copies field lists.
- Provide a compact **outline view** (`GET /{id}/outline`: ids, titles, statuses) so an agent doesn't need the whole object in context. Full item reads are by id.
- Errors use one envelope: `{code, message, field, hint, current_version}`. Errors are for the agent to act on: retry, change a parameter or stop. ADR-056 (fail loudly, typed errors) already covers the spirit.
- Support `?dry_run=true` on mutations so an agent can check a change before committing it.

### 8. How do state objects link to source documents? By reference, mirrored as Annotations

An item that makes a claim about a source stores a **source reference**, shaped like mdrag's `Annotation_Support`: `document_id` (the Mongo `id`, not `document_uid`; see mdrag-annotation-ingest-traps), `quotation`, `locator`, `content_hash`, `polarity` (supports | invalidates).

**Cite only what is ingested.** A citation quotes text from a Document that already lives in an mdrag collection, so any agent can open the whole source from the reference. Web pages found during research are saved to a collection first (`save_url_to_knowledge`), then cited. A bare URL is never a citation. A domain-state citation is `Annotation_Support` used as-is, or a subclass only if a domain needs an extra field.

`content_hash` gives a drift signal: if the source changed, the claim is flagged for review. Mirror each reference into mdrag as an Annotation keyed by an idempotency key, so `query_rag` can find the artifact from the source and back. The mirror is a projection. If it fails, the state write still stands and a retry job repairs it.

## Applying it to a STORM research object (illustration, not scope)

| Piece | Role in the pattern |
|---|---|
| `ResearchArtifact` | aggregate root: topic, status, outline tree |
| `Section`, `Claim` | items; `Claim.citations[]` are source refs |
| `Source` | reference to an mdrag Document plus retrieval metadata |
| `Perspective`, `InterviewTurn` | append-only items (never edited, only added) |
| `Challenge` | item added by the reviewer role against a `Claim`, with `polarity=invalidates` |
| `gaps` view | claims with no citation, stale `content_hash`, unanswered challenges |

Co-STORM's shared mind map is the same idea: a single object that human and agents both read and extend. The current trigger.dev STORM task and mdrag's staged pipeline become *writers* to this object, which also fixes the "two implementations" problem.

## The invariant that took an incident to learn

Any field the agent doesn't re-emit is at risk unless the server pins it. Test through a real agent turn, not only a model round-trip. Unit tests passed while production lost data.

## When to reach for this

- Humans and agents both work on the same durable thing over many sessions.
- You want to talk *about* the artifact ("the third claim in section 2") and have an agent find it.
- You need review, comparison or audit of what an agent changed.

Skip it for one-shot outputs (a summary, an answer). A Pydantic `output_type` is enough there.

## Known gaps in the nearest precedent (bid-buddy)

- Estimate models are dataclasses with `dict` request bodies and no `response_model`, so `~/GitHub/infra-baseline/docs/agents/api-contracts.md` is not met.
- Two write paths: whole-document PUT writes `estimate_revisions`. The granular PATCH/POST routes write mdrag annotations with no version check and no revision row, so the two stores can diverge.
- Concurrency is opt-in, and the 409 `detail` is a dict where other errors are strings.
- Revisions have no author column, and agent writes are stamped `provenance="human"`.
- Agent tools are a hand-written harness mod outside the repo, not generated from OpenAPI.

## Files

- `bid-buddy/backend/src/bid_buddy/estimator.py` (`_persist_estimate` ~846, PUT with `base_version` ~2192, granular routes ~1308-1776)
- `bid-buddy/lib/estimate_model.py` (`LineItem` status/archive ~235-243, `preserve_decisions` ~753)
- `~/GitHub/mdrag/src/capabilities/second_brain/models.py` (`Annotation_Support` ~130-260)
- `~/GitHub/mdrag/docs/adr/0017-annotations-are-authored-documents.md`
- `~/GitHub/infra-baseline/docs/agents/api-contracts.md`

## Verify it end to end (once a reference implementation exists)

1. Two clients read version N, both PATCH with `base_version=N`: one succeeds, the other gets 409 carrying current state.
2. An agent turn that touches one field leaves every other field, archive record and decision intact.
3. Replaying a create with the same `Idempotency-Key` returns the original item.
4. The op log names the agent and its role for every agent write.
5. Renaming a model field changes the generated tool schema with no prompt edit.
