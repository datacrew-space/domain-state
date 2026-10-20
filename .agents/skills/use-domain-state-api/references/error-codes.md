# Error envelope and what to do

Every error has the shape `{error: {code, message, field?, item_id?, hint?,
current_version?, retryable}}` (spec R25). The registry is closed. Names below are
the spec's; the API's OpenAPI is authoritative for status codes.

| Code | Meaning | Action |
|---|---|---|
| `validation_failed` | Shape wrong, unknown key, bad value | Fix the named `field`, resend with a new `op_id` |
| `field_not_writable` | Your role may not write that field. Nothing changed | Drop the field. Ask the user, or open a decision request |
| `version_required` | A `strict` operation had no `base_version` (428) | Add the last `version` you received, or read the outline for it |
| `version_conflict` | Stale `base_version` (409). Body has the current touched items | See the loop, step 4. Use `current_version` |
| `not_found` | Missing, or not visible to you (R23) | Check the id from the outline. Do not probe other ids |
| `transition_not_allowed` | Lifecycle refuses the move for this state or role | Read the status, follow `hint`, or ask the user |
| `idempotency_mismatch` | Same `op_id` with a different request body | Use a new `op_id` for a new request. Reuse one only for an exact retry |
| `turn_in_progress` | Another turn holds the aggregate lock | Retry after a pause, when `retryable` is true |
| `dependency_unavailable` | A needed service is down | Retry later if `retryable`. Otherwise report it |
| `guard_failed` | A named guard refused the change (`guard`, detail) | Read the guard name and detail. Fix the content. Do not work around the guard |
| `ref_broken` | A referenced item is missing or archived and the ref restricts it | Restore the target, or change the ref |

Replaying the exact same request with the same `op_id` after a crash converges on
the same result, so a retry after an uncertain outcome is safe.
