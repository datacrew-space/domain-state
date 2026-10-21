# Dry runs: conforming bid-buddy and the onlyalix blog to the domain-state spec

**Date:** 2026-09-26. **Spec:** `docs/spec.md` (v0.1 tested, v0.2 revised from these results).
**Method:** read-only survey of each codebase, then map every entity and mutation to spec requirements (R-numbers). Nothing was run against a live system. Where a survey was unsure, it is marked *uncertain*.

**Third dry run:** Pattern Hunter is in `docs/dry-runs/pattern-hunter.md`. It led to spec v0.3.

## Verdict

The core model held for both: aggregate, id-addressed items, versioned operations, an op log, guarded fields, derived views. Both apps failed the same first requirements (R12, R15, R18, R21, R25), which is the strongest sign those are the right first requirements.

The v0.1 spec was **not comprehensive**. Fourteen gaps surfaced, all fixed in v0.2 (section "Spec changes"). Three matter most:

1. **bid-buddy has two systems of record for one aggregate** (a SQL blob and mdrag annotations, merged on read). v0.1 said nothing about it. Now R0c.
2. **The blog stores state as flat files with no transaction.** v0.1 assumed a transactional store. Now R37 (file/git adapters) and R0b (the contract is the wire, since the blog is TypeScript).
3. **Text blocks in the blog have no ids.** Edits match on text. Now R2.

## bid-buddy

### Current level: below L0, with fragments of L1

| Spec | Today | Result |
|---|---|---|
| R1 aggregate | `Estimate` is the unit, owned by a Property | Met |
| R2 id-addressed items | Rooms, lines, references have ids, unique across buckets | Met |
| R2b value objects | `CostBreakdown`, `RoomMeasurement`, `Party` are embedded dataclasses | Fits (this is why R2b exists) |
| R2c server-minted ids | Agent POSTs a line item with a **required client-supplied id**; the mdrag idempotency key is `collection_id:bare_id` | **Gap.** Client ids double as the idempotency mechanism. Move to server ids plus `Idempotency-Key` |
| R3 ordering | List position is the order. mdrag-only items are appended at the end and cannot be positioned | **Gap.** Needs `move` |
| R4b internal refs | `phase_id` on a line; phases apply to job-wide lines only | **Gap.** No integrity check found |
| R5 assets | `Reference` is link-only. No image hosting | **Gap.** "Add or remove images" needs an asset store |
| R0c one system of record | Whole-Estimate PUT writes `estimates.estimate_json`. Granular routes write **only** mdrag annotations. GET merges the two (`_merge_bucket`) | **Gap, serious.** Two stores, no shared version |
| R6 item lifecycle | `status` on the line: ordinary / undecided / not_needed / locked, plus archive fields | Fits R6 as extended. Cross-field rule (not_needed and archive together) lives in a boundary validator instead of one verb |
| R9 field classes | Totals are stored per line "as quoted"; rollups derived on read. `status`/archive are guarded in effect, by `preserve_decisions` on the legacy path only | **Gap.** Bridged agent turns skip `preserve_decisions`. Field ownership is not enforced by role |
| R11 operations | Only PUT (whole Estimate) can write walls, phases, tax, header, general and labor lines in bulk. Granular routes cover rooms, lines, references | **Gap.** No `update_root`. No `reparent`. No batch. No delete or archive verb (archive is a PATCH that sets fields) |
| R12 no whole-object replace on agent surface | Agent tools "re-send every field" and replace the whole record | **Fail** |
| R15 mandatory version | Opt-in `base_version` on PUT. No check on granular routes | **Fail** |
| R17 idempotency | Upsert by client id only | Partial |
| R18 op log | `estimate_revisions` rows for PUT only. Granular writes leave no revision | **Fail** for granular |
| R19 named versions | `estimate_major_versions`, restore as a new minor save | **Met** (a strength) |
| R20 change feed | None. A `buddy_checked_version` nudge tells the agent to re-read | Partial |
| R21 truthful attribution | `provenance="human"` hard-coded on agent writes; revisions have no author column | **Fail** |
| R22 credentials | Per-turn, per-Contractor token exists; yields `agent_turn` only | Partial. No role, no run id |
| R23 not-yours is 404 | Yes | Met |
| R25 error envelope | String `detail` mostly, a dict on 409 | **Fail** |
| R26 reads | GET estimate, versions. No outline, no history read | Partial |
| R27 derived views | Rollups derived on read. Sweep progress and open items are agent reads against a blueprint, not endpoints | Partial. Matches R28 by design |
| R29/R30 citations | Line `annotates[]` holds Product citations shaped like `Annotation_Support` but with `url, label, document_uid`; no quotation or locator. Products are a global mdrag collection (ADR-007) | Partial. `document_uid` is the id the mdrag trap note warns about |
| R33 generated agent tools | Five hand-written tools in a mod in the infrastructure repo. None for references, phases, walls, tax, delete or versions | **Fail** |
| Roles / `link` actor | `estimate_product_shares` gives a no-login code that can select a shortlist item | **Gap in v0.1.** Now `link` actor kind |

Not domain state under R0a (leave alone): `users`, `sessions`, `agent_turn_tokens` (identity), `conversations`, `grill_sessions`, `translation_*` (run state and cache), `bid_documents` (superseded). `Property` is domain state. `estimate_product_shortlist` is an item collection of the Estimate that happens to live in its own table.

### Conformance path (proposal, in order)

1. **Pick SQL as the system of record for the Estimate.** Route every granular write through the same persist function as PUT, so each bumps `version` and writes a revision. Demote mdrag annotations to a projection (R32). This removes the merge-on-read.
2. Make `base_version` mandatory and add the error envelope. Add `actor_kind`, role and run id to revisions, and stop stamping `provenance="human"`.
3. Add the missing operations: `update_root` (tax, header), walls and phases as item collections with `move`, `archive` / `restore` verbs, `reparent`, `batch` with local aliases (this is the shed-framing case).
4. Turn `preserve_decisions` into the field-class check (R9) and drop it.
5. Add an asset store and `asset_ref` on rooms and lines.
6. Generate the agent tools from OpenAPI and move them out of the hand-written mod. Add `response_model` to the estimator routes.

Steps 1 and 2 reach L1. Step 3 and 4 reach L2. Steps 5 and 6 reach L3.

### Two bugs found on the way (file as issues if you agree)

- ADR-010 says every write has a version check and a revision row. In code that is true only for PUT and the legacy path.
- The agent-facing unit list is {SF, SY, LF, EA, HR, DAY}. SM and LM are missing, which will reject legitimate lines. *Uncertain* whether that is intentional.

## onlyalix.tech/blog

The blog lives in the nested `alix/` repo (`alix_discordbot`), under `alix/web/`. Next.js, TypeScript and zod. No CMS or database: posts are markdown files, live the moment they are written, served from a bind-mounted host checkout.

### Current level: below L0

| Spec | Today | Result |
|---|---|---|
| R0b language-neutral contract | TypeScript and zod, not Pydantic. Has an `openapi` route | New in v0.2. The harness must run over HTTP |
| R1 aggregate | A post; identity is the filename `YYYY-MM-DD-slug`, derived from the title | **Gap.** Needs a stable `id` plus a renamable `handle` |
| R2 id-addressed items | Media blocks have stable ids (in the image title slot). **Text blocks have no ids.** Edits use `match` on text | **Gap** |
| R2b value objects | Frontmatter (`cover_image`, `cover_video`, `tags`) | Fits as root fields under `update_root` |
| R3 ordering | Block order = file order. `insert-before` / `insert-after` a matched block | Partial. Needs id-based `move` |
| R5 assets | Files under `public/blog/<creator>/<slug>/`, uploaded by an endpoint. `findMissingAssets` rejects dangling references | Mostly met. No content hash or mime record. Missing-asset check is a guard (R13b) |
| R6 lifecycle | None by design ("no draft/pending state", "no queue/review state") | Allowed: a domain may declare no lifecycle. **Product question**, see below |
| R11 operations | Create; PATCH with **whole `body_markdown`**; single-block patch (`replace`, `remove`, `insert-before`, `insert-after`); frontmatter patch | Partial. Whole-body replace is the R12 hazard. The block ops are the right shape but address by text match |
| R13b guards | Secrets/PII scan (`assertNoSecrets`), missing-asset check, refuse a zero-block result | This is what R13b describes. It came from the blog |
| R15 version | None. `fs.writeFileSync` straight to the file | **Fail** |
| R4c comments | One JSON file per post, read-modify-write, no lock. Can target an image block id | **Gap.** Same-file lost updates. Reader-authored, so a child aggregate |
| R18 op log | Git history only. Live edits happen on the host checkout and are synced to git by hand ("sync kyoto post with live version") | **Fail.** Live and git drift |
| R21 attribution | One `BLOG_ADMIN_TOKEN` | **Fail.** Cannot tell Alix from Jae |
| R22 credentials | Static admin bearer, Cloudflare Access bypass on `/api/admin/blog/*`. Reader identity is an unverified header (marked a stub in the PRD) | **Fail** |
| R25 errors | Ad hoc (not surveyed in detail) | Not assessed |
| R27 derived views | `excerpt` is derived | Met |
| R29 citations | None; PRD says "no mdrag collection/RAG involvement in content" | Not applicable. L3 citations are declared out of scope for this domain |
| R33 generated tools | Four Letta Cloud custom tools registered out of band; only `upload_blog_asset` has committed source | **Fail.** Also cuts against ADR-057 (no direct Cloud tool registration) |
| R36/R37 storage | Flat files, no atomicity, no lock | Needs the R37 adapter rules |

Not domain state under R0a: `entitlements.json` (identity/authz data that feeds R22), the live Letta chat (run state).

### Conformance path (proposal, in order)

1. Add a version and an op log **inside the file adapter** (R37): a per-post mutex, write-temp-then-rename, and one git commit per accepted version with the actor in the trailer. That single change fixes live/git drift and the same-slug lost update, and keeps the bind-mount workflow.
2. Give every block an id. Because the store is markdown, keep ids in a sidecar `.blocks.json` or an HTML comment per block; the rendered page does not change.
3. Replace `body_markdown` PATCH on the agent surface with id-addressed block ops (`add_block`, `update_block`, `move_block`, `archive_block`) and `update_root` for frontmatter. Keep the secrets and asset checks as guards.
4. Mint per-actor credentials (Alix agent, Jae human, reader) so `actor_kind` is real. Verify the reader header.
5. Move comments to their own append-only child aggregate with a ref to the block id and `keep` on archive.
6. Generate the agent tools from the existing `openapi` route and commit the wrapper source.

Steps 1, 3 and 4 reach L1 and part of L2.

### Product question the spec surfaced

The blog deliberately has no draft state and publishes on write, and its safety model is "the conversation is the seed, never the content." The spec makes a draft → published transition easy to add, and it is the natural home for an antagonistic review pass. Whether to add it is your call. The spec does not require it.

## Spec changes made from these runs (v0.1 → v0.2)

| # | Change | Found by |
|---|---|---|
| 1 | R0a scope test: domain state vs run state vs cache vs identity | both |
| 2 | R0b: contract is HTTP + harness; Pydantic is the Python reference | blog |
| 3 | R0c: one system of record, everything else a projection | bid-buddy |
| 4 | R1: immutable id plus renamable handle | blog |
| 5 | R2: every addressable thing has an id; text match is not an address | blog |
| 6 | R2b: value objects | bid-buddy |
| 7 | R2c: server-minted ids; batch-local aliases | bid-buddy |
| 8 | R4b: internal refs and refs to items in other aggregates, with archive behaviour | both |
| 9 | R4c: child aggregates for reader-authored content | blog |
| 10 | R6: item-level lifecycle, and verbs that set coupled fields together | bid-buddy |
| 11 | R11: `update_root`, `reparent`, batch aliases | both |
| 12 | R13b: guards, and the `guard_failed` / `ref_broken` codes | blog |
| 13 | R22: actor kinds `reader` and `link`; shared admin token fails | both |
| 14 | R37: file/git-backed stores conform under stated rules | blog |

## Still open

1. **Client-minted ids.** v0.2 says server-minted with `Idempotency-Key`. bid-buddy currently relies on client ids for idempotency. Confirm before rewriting its routes.
2. **`Annotation_Support` fit.** bid-buddy's product citations carry `url, label, document_uid`, with no quotation or locator. Decide whether products need the full shape or a lighter `Reference`-style citation.
3. **Op-log granularity.** One row per primitive op inside a batch (spec today) versus one row per batch. Per-op costs more storage and gives better diffs for antagonistic review.
4. **Where the harness lives.** Same mdrag repo as the reference implementation, or its own package so a TypeScript domain can install it without Python.
5. **Do model-authored rendering artifacts belong here?** The blog's rendered page and a STORM report are Artifacts in the CONTEXT.md sense. v0.2 treats them as projections. Confirm.
6. Not surveyed: the blog's error shapes, and whether bid-buddy's frontend computes any derived view itself.
