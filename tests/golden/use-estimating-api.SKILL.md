---
name: use-estimating-api
description: >
  Read and write estimating domain state (estimate) through its conforming API, one
  generated tool per operation id. Lists tools, concurrency classes, guarded and derived
  fields, lifecycles, verbs and views. Use for: "work on an estimate", "edit line_items", "estimating API error", "which estimating fields can I write".
metadata:
  generated_by: domain_state.skillgen
---

# use-estimating-api

Generated from the `estimating` domain definition and its OpenAPI. Regenerate it; do not edit it.

For the loop (read the outline, one operation per change, `op_id` on every mutation, carry the returned `version` as `base_version`, rebase on 409) follow the generic `use-domain-state-api` skill. This file lists only what is specific to `estimating`.

Roles: `agent:author`, `editor`, `owner`, `viewer`. Hard delete: `owner` only; otherwise dismiss with a verdict.

## Aggregate types

| Type | Path | Collections | Lifecycle |
|---|---|---|---|
| `estimate` | `/estimates` | `line_items` | none |

Every mutation takes `op_id`. A `strict` op also needs `base_version` (else 428 `version_required`); a `commutative` op applies on a stale version and says so in `warnings`. Start from the outline tool (`estimating_outline_estimate`).

## `estimate`

### Aggregate-level operations

| Tool (operation id) | Method | Path | Concurrency | Roles | Does |
|---|---|---|---|---|---|
| `estimating_get_estimate` | GET | `/estimates/{aggregate_id}` | read | readers | Read a whole estimate, with its version (also the ETag). |
| `estimating_update_estimate` | PATCH | `/estimates/{aggregate_id}` | strict | any writer | Patch the estimate's own fields (merge patch). |
| `estimating_outline_estimate` | GET | `/estimates/{aggregate_id}/outline` | read | readers | Outline a estimate: item ids, titles, verdicts, statuses and counts, no bodies. |
| `estimating_history_estimate` | GET | `/estimates/{aggregate_id}/history` | read | readers | The op log of a estimate: one frame per primitive op, with actor and snapshots. |
| `estimating_changes_estimate` | GET | `/estimates/{aggregate_id}/changes` | read | readers | Frames after since_version, or the full estimate when a delta cannot be built. |
| `estimating_view_totals_estimate` | GET | `/estimates/{aggregate_id}/views/totals` | read | readers | The totals view of a estimate, computed on read. |
| `estimating_create_estimate` | POST | `/estimates` | commutative | any writer | Create a estimate. |
| `estimating_batch_estimate` | POST | `/estimates/{aggregate_id}/batch` | strict | any writer | Apply ordered ops to a estimate atomically; new items may take $aliases later ops use. |

### Collection `line_items` operations

| Tool (operation id) | Method | Path | Concurrency | Roles | Does |
|---|---|---|---|---|---|
| `estimating_get_line_items` | GET | `/estimates/{aggregate_id}/line_items/{item_id}` | read | readers | Read one line_items item by id. |
| `estimating_update_line_items` | PATCH | `/estimates/{aggregate_id}/line_items/{item_id}` | strict | any writer | Patch a line_items item (merge patch). |
| `estimating_delete_line_items` | DELETE | `/estimates/{aggregate_id}/line_items/{item_id}` | strict | owner | Hard-delete an unreferenced line_items item (owner only); prefer set_verdict dismissed. |
| `estimating_create_line_items` | POST | `/estimates/{aggregate_id}/line_items` | commutative | any writer | Add a line_items item; the server mints its id. |
| `estimating_set_verdict_line_items` | PUT | `/estimates/{aggregate_id}/line_items/{item_id}/verdict` | commutative | any writer | Keep or dismiss a line_items item; `reason` is stored on the item and in the log. |
| `estimating_move_line_items` | POST | `/estimates/{aggregate_id}/line_items/{item_id}/move` | strict | any writer | Reorder a line_items item among its siblings (neither id = first). |
| `estimating_transition_line_items` | POST | `/estimates/{aggregate_id}/line_items/{item_id}/transition` | strict | defer: any writer; drop: any writer; restore: any writer; lock: editor, owner; unlock: editor, owner | Run a lifecycle transition on a line_items item (defer, drop, restore, lock, unlock). |
| `estimating_mark_not_needed_line_items` | POST | `/estimates/{aggregate_id}/line_items/{item_id}/mark_not_needed` | strict | any writer | Mark a line item not needed and record why, in one step. |
| `estimating_restore_line_items` | POST | `/estimates/{aggregate_id}/line_items/{item_id}/restore` | strict | any writer | Bring a deferred or not-needed line item back, clearing its reason. |
| `estimating_approve_line_items` | POST | `/estimates/{aggregate_id}/line_items/{item_id}/approve` | strict | editor, owner | Record the calling human as the approver. |

### Fields that are not plain open content

Every field not listed here is open to every writer; the create and patch schemas in the OpenAPI list them.

`estimate` root.

| Field | Class | Writable by | Notes |
|---|---|---|---|
| `total` | derived | nobody | computed by the server |

`line_items` item (LineItem).

| Field | Class | Writable by | Notes |
|---|---|---|---|
| `status` | lifecycle | nobody directly | changes only through a transition or verb |
| `approved_by` | guarded | editor, owner |  |
| `total` | derived | nobody | computed by the server |

### Lifecycles

`line_items` items: `status` starts as `ordinary`; states: locked, not_needed, ordinary, undecided.

- `defer`: ordinary -> undecided
- `drop`: ordinary, undecided -> not_needed
- `restore`: undecided, not_needed -> ordinary
- `lock`: ordinary -> locked (roles: editor, owner)
- `unlock`: locked -> ordinary (roles: editor, owner)

### Verbs

A verb sets its fields together in one op; call it instead of patching them one by one.

- `mark_not_needed` on a `line_items` item (tool `estimating_mark_not_needed_line_items`, strict, roles: any writer; args: `reason`): Mark a line item not needed and record why, in one step.
- `restore` on a `line_items` item (tool `estimating_restore_line_items`, strict, roles: any writer; args: none): Bring a deferred or not-needed line item back, clearing its reason.
- `approve` on a `line_items` item (tool `estimating_approve_line_items`, strict, roles: editor, owner; args: none): Record the calling human as the approver.

### Guards

A refusal is `guard_failed` naming the guard; guards check, they never rewrite.

- `approved_items_have_a_price` on `line_items`

### Derived views

Computed on read; never write them. Re-read one when a response lists it in `derived_stale`.

- `totals` (tool `estimating_view_totals_estimate`): stale after changes to line_items, root

## System fields

Server-owned on every item; they are not in any patch schema.

- `id`: Ids are server-minted and immutable.
- `schema_version`: schema_version is maintained by the server.
- `verdict`: Use set_verdict to keep or dismiss an item.
- `verdict_reason`: Use set_verdict with a reason.
- `position`: Use move with after_id or before_id to reorder.
- `parent_id`: Use reparent to move an item to another parent.
- `regenerable`: regenerable is set by the server when a source item changes.
- `regenerable_reason`: regenerable_reason is set by the server.

## Errors to expect

Every error is `{error: {code, message, hint, retryable, ...}}`. Follow `hint`; retry only when `retryable`.

| Code | HTTP | Retryable | What to do |
|---|---|---|---|
| `validation_failed` | 422 | no | The request shape is wrong; fix the named `field` and resend. |
| `field_not_writable` | 403 | no | Your role may not change that field or call that op; ask a human or open a decision request. |
| `version_required` | 428 | no | A strict op was sent without `base_version`; resend with the version you hold. |
| `version_conflict` | 409 | yes | Someone wrote first; rebase on the embedded `current_items`, or retry at `current_version` when `touched_items_changed` is false. |
| `not_found` | 404 | no | No such aggregate or item for you (another scope's data is also not found). |
| `transition_not_allowed` | 409 | no | The item is not in a state that transition starts from, or your role may not run it. |
| `idempotency_mismatch` | 409 | no | That `op_id` was used for a different request; use a new one. |
| `turn_in_progress` | 409 | yes | Another turn holds the aggregate; retry after it ends. |
| `dependency_unavailable` | 503 | yes | A service the op needs is down; retry later. |
| `guard_failed` | 422 | no | A domain guard refused the change (`guard` names it); change the content, not the call. |
| `ref_broken` | 422 | no | A reference points at a missing item, or removing an item would break one. |
