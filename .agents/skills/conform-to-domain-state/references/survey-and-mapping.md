# Survey list and mapping notes

## What to survey

Give each area to one read-only pass. Ask for `path:line` evidence.

| Area | Look for | Spec |
|---|---|---|
| Routes | every mutating route, its request model, `response_model`, whether it takes a version, an `op_id` or `Idempotency-Key`, whether a whole-object write exists | R11-R15, R25 |
| Models | dataclass vs Pydantic, `extra` policy, who mints ids, ids on nested items, value objects, `schema_version` | R1-R2c, R7 |
| Stores | how many systems hold one aggregate, transactions, revision or op-log rows, whether granular and bulk writes share one persist function, file or git adapters | R0c, R18, R36, R37 |
| Field ownership | which fields are protected, by what mechanism (role check, pin on a legacy path, prompt text) | R9 |
| Auth | credential kinds, per-turn scoping, actor and role recorded on writes, source of `actor_kind`, 404 for not-yours, route-table authz test | R10, R21-R24 |
| Agent tools | hand-written or generated, which routes they reach, whether any takes an arbitrary aggregate id, where the tool source lives, how the prompt lists fields | R12, R33, R34 |
| Reads | outline, single item, history, changes, derived views | R20, R26, R27 |
| Provenance | citation shape, quotation present, id field name, ingested-only, mirror | R29-R32 |
| Run records and decisions | stage or run status kept on the aggregate, questions to humans | R6c, R6e |

## Mapping rows

Use the table shape of `docs/dry-runs/bid-buddy-onlyalix.md`: Spec, Today,
Result. Quote the fact that decides the result, with its path. A row with no
evidence is *uncertain*.

## Level assignment

Use spec section 11 as the checklist. Record the level and the gap list to the
next level, as section 11 asks of a brownfield domain. Fragments of a higher
level are noted (for example "below L0, with fragments of L1").

## Security findings

Keep a separate list. Each item names the requirement, the path, what an actor
could do, and whether a fix is in the conformance path or urgent on its own. An
urgent one goes to the user in the summary and to `log-issue` in the owning repo.

## Traps

- Local checkouts of nested repos lag `main`. Confirm with `gh api` or
  `gh browse`-style reads of `origin/main`, and say which ref each finding used.
- A symbol appearing in many places proves nothing about whether a path is live.
- Absence claims ("no version check") need a look at every write route, not a
  grep for one name.
- Do not restate the spec's requirements in the audit doc; cite R-numbers.
