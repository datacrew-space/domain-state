---
name: conform-to-domain-state
description: "Audit an existing API or app against the domain-state spec: survey routes, models, stores, auth and agent tools, map each entity and mutation to R-numbers, assign a conformance level (L0-L3), list gaps, propose an ordered conformance path, flag security holes, and record it all in a dry-run doc. Use for: \"audit this API against domain-state\", \"what level is bid-buddy\", \"dry run the spec on X\", \"conformance path\", \"does this conform to the domain state spec\", \"brownfield domain-state audit\"."
metadata:
  version: 0.1.0
  created: 2026-09-26
---

# conform-to-domain-state

Role: **standalone**, run once per brownfield system and again after each
conformance step lands. It complements `define-domain-state`, which is for new
domains.

## Prerequisites

- Read [domain-state: docs/spec.md](https://github.com/datacrew-space/domain-state/blob/main/docs/spec.md) (R-numbers, levels in section 11,
  harness tests in section 12).
- Read the method by example: `docs/dry-runs/bid-buddy-onlyalix.md` (bid-buddy and
  the onlyalix blog) and `docs/dry-runs/pattern-hunter.md`
  (contract audit plus implementation audit).
- [domain-state: src/domain_state/audit.py](https://github.com/datacrew-space/domain-state/blob/main/src/domain_state/audit.py) runs the OpenAPI part of the
  audit if it exists. Read it and run it against the system's OpenAPI document,
  then treat its report as input, not the verdict. It cannot see stores, auth
  internals or agent tools.

## Steps

1. **Fix the target.** Name the system and the ref being audited. Read from
   `origin/main` with `gh`, not from the local checkout. A stale local checkout
   makes the audit describe code that no longer exists (the Pattern Hunter run
   found a checkout weeks behind `main`). Note in the doc which lines you checked
   against `main` and mark the rest *uncertain*.
2. **Survey, read-only.** Cover routes, models, stores, auth, and agent tools. The
   survey list is in [references/survey-and-mapping.md](references/survey-and-mapping.md).
   Subagents are fine for parallel read-only surveys; give each one a bounded
   area and require file paths and line numbers back. Nothing is run against a
   live system.
3. **Scope.** Apply R0a to every table and file. Record what is not domain state
   and why.
4. **Map.** For each entity and mutation, write a row: spec requirement, today,
   result (Met, Partial, Gap, Fail, Not applicable, Uncertain).
5. **Assign a level.** L0 to L3 from the requirement sets in spec section 11. The
   level is the highest one whose requirements are all met. "Below L0" is a valid
   result.
6. **Flag security holes** separately from conformance gaps: shared admin tokens,
   client-controlled actor fields, tools that take any id, unverified identity
   headers, missing role checks, routes absent from an authz test. See R21-R24.
7. **Propose the path.** Ordered steps, each naming the level it reaches. Put
   the single system of record first (R0c), then version and error envelope
   (R15, R25), then missing operations, field classes, assets, generated tools.
8. **Record.** Write `docs/dry-runs/<system>.md` in the shape of
   the two dry-run docs: date, method and caveats, verdict, current level, the
   mapping table, out-of-scope state, conformance path, bugs found, spec changes
   suggested, open questions.
9. **Feed the spec.** A gap the spec cannot express is a spec finding, tagged for
   [domain-state: docs/spec.md](https://github.com/datacrew-space/domain-state/blob/main/docs/spec.md). Do not edit the spec from an audit.

Done when every entity and mutation has a row, the level is stated, each gap
appears in the path or the open questions, and security findings are listed
apart from conformance findings.

## Neighbours

`define-domain-state` (new domains, and the target shape for each gap),
`use-domain-state-api` (what an agent does once a system conforms). Issues for
bugs found go through `log-issue`, filed in the repo nearest the code. For the
rest of the skill map, see `manage-skills`.
