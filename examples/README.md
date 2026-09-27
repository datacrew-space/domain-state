# Examples

`estimate_domain.py` is the reference domain: a small estimate with line items, built only from the public `domain_state` API. Skills and the conformance harness point at it. `tests/test_estimate_example.py` pins the behaviour described here.

| Part | What it demonstrates | Spec |
|---|---|---|
| `domain = Domain("estimating", roles=[...])` | One authored node; roles are declared once and every role used later is checked against them at import time | R8, R10 |
| `Estimate(Aggregate)` with `line_items: list[LineItem]` | An aggregate owns typed item collections; ids, versions and history belong to the aggregate | R1, R2 |
| `Cost` | A value object: no id, embedded in the line item, patched by field (`{"cost": {"labor": 40}}`) | R2b, R11 |
| `LineItem.lifecycle` and `status` | An item state machine (`ordinary`, `undecided`, `not_needed`, `locked`); `status` never changes through `update`, only through named transitions, some of them (`lock`, `unlock`) limited to human roles | R6 |
| `_reason_only_when_not_needed` | A model-level state validator: `not_needed` without a reason (or a reason without `not_needed`) cannot be constructed on any write path | R6b |
| `mark_not_needed` verb | Fields that change together are set by one verb, which expands to a single `drop` transition carrying the reason, so callers never coordinate two writes | R6, R11 |
| `restore` verb | The inverse, clearing the reason in the same step | R6 |
| `approved_by = guarded(roles=HUMANS)` | A guarded field: an agent role writing it gets `field_not_writable` and nothing changes | R9 |
| `approve` verb (`roles=HUMANS`) | A verb gated by role that records the caller's own principal id; its write still passes the field-class checks (it is not `elevated`) | R9, D11 |
| `total = derived(compute=...)` on both classes | Ordinary derived fields: computed by a plain function after every change, never writable; a root total change is logged as its own frame so history folds to the full read | R9, R20 |
| `approved_items_have_a_price` guard | A guard checks the proposed state before commit and refuses with its name; it never rewrites | R13b |
| `totals` view | A declared derived view, computed on read and listed in `derived_stale` when a line item or the root changes | R27 |

What the estimate does not show (nesting, refs, elevated verbs, root lifecycles, aggregate-wide guards, materialised derivations) is exercised by `tests/research_domain.py`.
