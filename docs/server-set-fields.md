# Design note: server-set fields stamped by a verb (not implemented)

Status: **decided 2026-10-02: a declared `stamped` field class, not option C below.** A `stamped` field is set once by the engine from the `Principal` at creation and is immutable afterwards, so no verb handler has to remember to stamp it and no caller or role can write it. This keeps `derived` meaning "computed, recomputable" and replaces the three options below. Still to specify and build: the R9 wording, the field class, and whether it may hold any server-fixed value (timestamp, `agent_run_id`) or only principal ids. The options below stay as the record of what was considered. Nothing here is built. Origin: Pattern Hunter's `StageRun` needs `requested_by`,
taken from the credential (R21), written once at enqueue.

## The gap

- `Draft.create` runs `_check_keys(creating=True)`, which refuses any `derived` field with `field_not_writable`,
  and `_check_changes`, where `may_write` is False for `derived` and `immutable` even when the verb is
  `elevated` (design.md: "derived, immutable and system fields stay closed"). `elevated` only lifts guarded-field
  and transition role lists (D11).
- `immutable` fields are writable at create, but from the caller's data, so `requested_by` as an immutable arg is
  forgeable: R21 says attribution comes from the credential, never a request field.
- An `ItemHook` can write server-owned fields (its updates skip field-class checks), but `on_write(ctx, before,
  after)` gives `before is None` for a create and for an import alike, so a hook cannot tell them apart. On import
  the item already carries its historical `requested_by`, which a hook that stamps from `ctx.principal` would
  overwrite with the importer.

## Option A: import marker on the hook context

Add `imported: bool` (or `ctx.kind`) so `on_write` can stamp on create and leave imports alone.

- Permits: a per-collection hook that stamps any server-owned field from `ctx.principal`, for every create path
  (verb, raw `create_item`, batch), with no verb needed. The truthful_answer guard already needs "skip imports" and
  does it by `before is None`, which is exactly the ambiguity this fixes.
- Breaks / costs: `OpContext` is the R13 envelope, `extra="forbid"`, frozen, and wire-shaped. A marker on it must
  not be settable from a request (R21 spirit), so it is a separate argument or a service-set field, not an
  envelope field. Changes the `ItemHook` protocol (a breaking change for existing hooks unless passed as an
  optional keyword). The stamp lives in a hook, away from the verb that makes the intent legible. A hook stamps
  every create of the collection, including ones that should not carry the value.
- Spec: R12 (import: say hooks see an import marker), R6d/D13 hook contract, R21 (stamp source). R13 unchanged
  if the marker is not an envelope field; if it were, op_id idempotency (R17) would need to include it.

## Option B: elevated verbs may set derived fields

Let `elevated=True` lift `derived` for the verb's own `create`/`update`.

- Permits: any elevated verb writes any derived field with any value, from args or computed. Simple.
- Breaks / costs: R9 says derived is writable by "nobody". `elevated` today means "role lists lifted", and is
  declared on verbs that humans call (approve); widening it makes every elevated verb able to forge computed
  values, and a verb that accepts a free arg and writes it into a derived field reintroduces the forgery
  problem with the library's blessing. Does not by itself stop the value coming from the request. The OpenAPI
  `elevated` marker would then mean two things. The import path is unaffected (imports skip field classes
  already).
- Spec: R9 table (`derived` writable by "nobody, except an elevated verb"), design.md D11 and the "Verbs record
  primitive ops" note, R21 (needs an extra rule that the value must come from the principal).

## Option C (recommended): server-set values passed by the verb handler, derived only

Give the Draft an explicit, narrow channel: `draft.create(collection, data, server_set={"requested_by":
draft.principal.actor_id})`. Handler code (not caller data) supplies it; it may name only `derived` fields of the
item class (immutable and system stay closed); it skips the derived-field check for those keys only; the model and
guards still run; the op-log frame records them like any create. No `elevated` needed, no role check bypass for
anything else.

- Permits: exactly "a verb stamps a field from the credential", and it is visible at the call site. Imports are
  untouched (field classes are not checked there and no hook is involved), so there is nothing to disambiguate.
  Works for rerun (`server_set` copied or restamped, the verb decides).
- Breaks / costs: a new Draft parameter and `CreateItem` carrying server-set keys (a new op field, so a frame
  shape change that must fold in `reduce_frames` and the conformance harness). Keys are not part of a verb's args
  schema, so OpenAPI is unchanged. A raw `create_item` cannot stamp, which is intended: only a verb can.
  `RunRecord` could then get `register_run_records(..., server_set=lambda principal: {...})` as sugar over it.
- Spec: R9 (one sentence: derived is written by the server, which includes a verb's stamped values), R21 (a stamped
  attribution field comes from `draft.principal`), D11/"Verbs record primitive ops". R12, R13, R17 unchanged
  (op_id covers the verb call, the stamp is a function of the principal and the call).

## Recommendation

C. A solves import-vs-create but leaves the stamping in a hook far from the verb and changes a public protocol. B
loosens R9 globally and does not guarantee the value is the credential's. C is the smallest change that matches
the requirement ("a verb stamps a server-set field from the credential"), keeps R9 closed to callers, and leaves
R12 imports as they are. If the coordinator still wants A for other reasons (hooks distinguishing imports, e.g.
`truthful_answer`), it is independent of C and can be done separately as an optional keyword on `on_write`.

Open question for the decision: should the stamped field be declared `derived`, or does Pattern Hunter want it
`immutable` (never editable, and today creatable from caller data)? C as written needs `derived`; an
`immutable` stamped field would need `server_set` to be allowed on immutable fields too, which is also safe
(creation only) and a small extension.
