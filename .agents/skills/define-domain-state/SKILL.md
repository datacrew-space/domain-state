---
name: define-domain-state
description: "Interview a workflow or process description into a domain-state definition: what is domain state versus run state, cache or identity, then aggregates, items, ids, field classes, operations, lifecycles, derived views, guards, citations and decision requests. Produces a domain definition module, an ADR stub and CONTEXT.md term updates. Use for: \"define the domain state\", \"model this workflow as an aggregate\", \"what should the API for this look like\", \"which fields can the agent write\", \"design the domain object for X\", \"new domain for domain-state\"."
metadata:
  version: 0.1.0
  created: 2026-09-26
---

# define-domain-state

Role: **chain step**, after `grill-with-docs` and before `to-spec` or
`create-plan`. It turns the nouns of a settled workflow into the one authored
definition that the [domain-state](https://github.com/datacrew-space/domain-state) repo generates everything else from (spec R8).
Brownfield code that already exists goes to `conform-to-domain-state` first.

## Prerequisites

- `grill-with-docs` has run, so CONTEXT.md holds the workflow's vocabulary.
- Read [domain-state: docs/spec.md](https://github.com/datacrew-space/domain-state/blob/main/docs/spec.md) (normative, R-numbered) and
  `docs/pattern.md` (the why).
- Read [domain-state: examples/estimate_domain.py](https://github.com/datacrew-space/domain-state/blob/main/examples/estimate_domain.py) if present, as the
  worked definition, and [domain-state: docs/design.md](https://github.com/datacrew-space/domain-state/blob/main/docs/design.md) for the module
  map (`definition.py`, `fields.py`, `model.py`).
- `agent-backed-app` for where judgement lives (rules 3 and 6). Read it if the
  domain has an agent.

## Steps

Ask one question per message. Each step ends when its output row in the table
below is written down and the user has confirmed it.

1. **Scope test (R0a).** Sort every noun into domain state, run state, cache or
   identity. Only domain state continues. Record run state and cache nouns as
   excluded, with the reason. The user-visible record of a run is a domain item
   (R6c).
2. **Aggregates and items.** One system of record per aggregate (R0c). Name
   aggregates, item collections, value objects (R2b), child aggregates (R4c), the
   handle if any (R1), and refs with their archive behaviour (R4b).
3. **Fields.** Assign every field one class: open, guarded, derived or immutable
   (R9), and name the roles for guarded and role-limited fields (R10).
4. **Operations.** List the named verbs beyond the primitives (R11). Give each a
   concurrency class, `strict` or `commutative` (R15). A verb that sets coupled
   fields together stays one verb (R6).
5. **Lifecycles.** State machines for aggregates or items, with guards and allowed
   roles (R6, R6b). "None" is a valid answer.
6. **Derived and materialised views.** Progress and completeness are derived
   (R27). An expensive or judgement-made derivation is stored with `derived_from`
   (R28b). Keep judgement out of the backend (R28).
7. **Guards, citations, decision requests.** Guards that refuse an op (R13b).
   Citations only to ingested mdrag Documents, with a required quotation and the
   quote check (R29-R30c). Where a human answers a question, use the standard
   decision request item (R6e).
8. **Write the outputs.** See below. Then hand to `to-spec` or `create-plan`.

The full question list, with the failure each question prevents, is in
[references/question-checklist.md](references/question-checklist.md). Work
through it rather than from memory.

## Outputs

| Output | Where | Notes |
|---|---|---|
| Domain definition module | the owning repo's API package, shaped like [domain-state: examples/estimate_domain.py](https://github.com/datacrew-space/domain-state/blob/main/examples/estimate_domain.py) | Models plus operation declarations. Ownership follows ADR-059 |
| ADR stub | `.agents/adrs/ADR-NNN-<slug>.md` in the owning repo, next free number, house format as in `~/GitHub/infra-baseline/.agents/adrs/ADR-059-*.md` | One topic. Status `Proposed`. Record only if the ADR test passes (`grill-with-docs` ADR-FORMAT.md) |
| CONTEXT.md terms | root `CONTEXT.md`, or the owning repo's | Use "domain state" and "domain object". **Artifact** keeps its fixed meaning (read-only generated content), so never name a domain object an artifact |

Do not write route handlers or tool wrappers. Routes come from
`domain_state.fastapi.router` and tools from OpenAPI (R33). Do not restate field
lists in a prompt or a doc.

## Neighbours

`conform-to-domain-state` (existing code), `use-domain-state-api` (the agent that
will work on the result). For the rest of the skill map, see `manage-skills`.
