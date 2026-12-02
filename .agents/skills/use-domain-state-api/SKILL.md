---
name: use-domain-state-api
description: "How an agent reads and writes a domain-state API that conforms to the spec: the orientation loop, one operation per change, op_id on every mutation, handling 409 and the error envelope, dry runs, dismissals, guarded fields, citations and decision requests. Use for: \"edit the estimate through the API\", \"update a domain object\", \"I got a 409 version_conflict\", \"field_not_writable\", \"how do I cite a source in a claim\", \"agent working on domain state\", \"domain-state tool call failed\"."
metadata:
  version: 0.1.0
  created: 2026-09-26
---

# use-domain-state-api

Role: **standalone**, loaded by an agent while it works on a conforming API. The
API's own generated skill (from [domain-state: src/domain_state/skillgen.py](https://github.com/datacrew-space/domain-state/blob/main/src/domain_state/skillgen.py))
and its OpenAPI list the tool names, verbs and field lists for that domain. This
skill holds only what is true for every conforming domain, and never restates
per-domain names or fields. Read the generated skill first when one exists.

## Prerequisites

- Your credential is a per-turn token scoped to one user and aggregate scope
  (spec R22). You do not choose the actor, role or scope; the server records them.
- You know which aggregate id you are working on, from the conversation or the task.

## The loop

1. **Orient.** Read the aggregate's outline (ids, titles, statuses, counts). Read
   single items by id only when you need their content.
2. **Act.** Make one operation per change, addressed by item id. Send `op_id` on
   every mutation, using your tool-call id or `{aggregate}:{step}:{n}`. Retrying
   with the same `op_id` is safe and returns the original result.
3. **Carry the version.** Every mutation response returns the new `version` and
   the changed items. Use that `version` as `base_version` on your next `strict`
   operation, with no re-read.
4. **On 409 `version_conflict`.** Read the current items embedded in the error. If
   `touched_items_changed` is false, retry with the new version. If true, decide
   again against the current content. When the embedded items are not enough, read
   the changes feed since your last version.
5. **Finish.** Report what changed by item id and version.

## Rules

- Change fields, not objects. Send a patch with only the fields you mean to
  change: omitted means unchanged, explicit `null` means clear. A whole-object
  replace does not exist for you, and re-sending unchanged fields is how data
  gets lost.
- Use `dry_run` when unsure whether an operation is allowed, or when a batch is
  large. Read the result, then send it again without `dry_run` and a fresh `op_id`.
- Use `batch` for edits that must land together. New items can take local aliases
  that later operations in the batch refer to.
- Every error carries `code`, `message`, `hint` and `retryable`. Follow `hint`.
  Retry only when `retryable` is true. The code registry and the action for each
  is in [references/error-codes.md](references/error-codes.md).
- Dismissed items are restorable. Dismiss with a `reason` through the verdict
  operation, restore the same way, and read dismissed items when they matter. Hard
  delete is an owner action on unreferenced items.
- Guarded fields belong to humans (decisions, approvals, locks). Do not try to
  set them. A `field_not_writable` rejection means ask the user, or open a
  decision request.
- Decision requests: answer one when your role may and the evidence supports it,
  recording your reasoning; otherwise leave it open and continue with work that
  does not depend on it. Do not wait on it. A blocking request that times out
  falls back to its recommendation, marked as a timeout.
- Citations: cite only Documents already ingested in an mdrag collection. Save the
  source first with the mdrag save tools, then cite by `document_id` (the Mongo
  `id`, never `document_uid`). Copy `quotation` verbatim from the Document text.
  A quotation not in the source fails with `guard_failed`. A source still
  ingesting leaves the item `pending_source` until it completes, so leave it.
- Derived views (totals, gaps, progress) are computed by the server on read.
  Do not write them. When a response lists `derived_stale`, re-read that view. A
  stored derivation flagged `regenerable` needs a new run, requested through the
  domain's run operation.
- Operations are deterministic and never call an LLM. An operation that starts
  work returns a run record; check it later instead of waiting.

## Neighbours

`agent-backed-app` (why the agent uses the same APIs as the UI),
`mdrag-research-capture` (saving a source before citing it). For the rest of the
skill map, see `manage-skills`.
