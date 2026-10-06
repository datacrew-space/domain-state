# Changelog

## Unreleased

### Breaking

- `SourceResolver.resolve(document_id, collection_id)` is now `resolve(document_id, collection_id, ctx)`, where
  `ctx` is the request's `OpContext`, so a lookup is made as the caller (mdrag#1639, R23). `quotation_in_source`
  passes it for you. A custom `SourceResolver` must accept the third argument; `FakeSourceResolver` already does.
  `DomainService.complete_pending` passes the `ctx` it was given, which may carry a system principal.

### Fixed

- Outbox: commit-time delivery now claims its rows (written with `attempts=1`, `claimed_until = now + lease`), so a
  `relay_outbox` tick no longer delivers the same row at the same time (#26, part of v0.1.0, #24). The cost: a
  delivery that failed inline is retried after the lease (`outbox_lease`, default 5 minutes), not by the next tick.
- Outbox: an attempt cap. `DomainService(outbox_max_attempts=10)` and `relay_outbox(max_attempts=)` move a row that
  used up its attempts to dead letters instead of retrying it forever. `DomainService.dead_outbox()` lists them with
  their `last_error`, `replay_dead_outbox(ids)` hands them back, and `OutboxReport.dead` names those parked by a pass.
- Outbox failure text (`last_error`, `OutboxReport.failed`, the write's warnings) is redacted of credential-shaped
  values (URL userinfo, bearer tokens, JWTs, secret-named parameters) and cut to 1000 characters.

### Breaking (outbox, #26)

- `OutboxStore` has four new methods (`record_outbox_failures`, `park_exhausted_outbox`, `dead_outbox`,
  `replay_dead_outbox`) and `claim_outbox` a `max_attempts` keyword; `OutboxEntry` has `last_error`. A custom
  `OutboxStore` must add them. `InMemoryStore`, `SqliteStore` and `PostgresStore` already do.
- A store that implements some `OutboxStore` methods but not all now makes `DomainService(...)` raise
  `IncompleteOutboxStoreError` (a `TypeError`; `.missing` lists the methods). Before, such a store silently stopped
  matching `OutboxStore` and the service published frames directly, with no outbox, retry or mirror. A store with
  no outbox methods at all still gets the direct-publish fallback.

### Migration (existing outbox tables, #26)

Automatic and additive: `outbox` gains a nullable `last_error` column and an `outbox_dead` table is created. Postgres
does it in `ensure_schema` on first use (an `ALTER TABLE ... ADD COLUMN` run only while the column is missing, so
the brief ACCESS EXCLUSIVE lock on `outbox` is taken once, by the first process to open after the upgrade); SQLite
on open, re-checked under the write lock so two processes can migrate one file. No rows change. A row already at or
past the cap (10 attempts) is parked by the first relay, so check `dead_outbox()` after upgrading. A host that ran its own DDL must add `outbox.last_error TEXT`.

### Added

- `register_run_records(..., enqueue_args=)` and `register_decision_requests(..., request_args=)`: a subclass of
  the library's args model supplies the extra required fields of a `RunRecord` / `DecisionRequest` subclass, so
  an app keeps the library verbs and the `truthful_answer` guard. `rerun_run` copies the extras. Mismatches raise
  `TypeError` at registration. Existing callers are unchanged.
- Optional extra `domain-state[mdrag]` (`domain_state.mdrag`): `MdragClient`, `MdragSourceResolver`,
  `CitationMirrorHandler` with a required `MirrorLedger` and dead-letter sink, `replay_dead_letters`, and named
  errors. The core imports nothing from it.
- `StoreMirrorLedger(store)` and `StoreDeadLetters(store)` (#13, #15): the mirror's ledger and dead letters in the
  database of a `SqliteStore` / `PostgresStore`, in `ds_mirror_ledger`, `ds_mirror_intents`, `ds_mirror_locks` and
  `ds_dead_letters`, which the extra creates on first use (the core stores no longer create mirror tables).
  `exclusive(key)` is a lease row with a fencing token on both backends, renewed while held (`lease_seconds`,
  default 30) and released on cancel; it yields a `MirrorLease`, and ledger writes go only through it
  (`MirrorLeaseLostError` once the lease is not held). An in-flight intent committed before each mdrag call lets a
  withdraw that overtakes a lost upsert response still archive the Annotation; an upsert mdrag refuses abandons its
  intent, and a re-post refused for anything but `cited_document_not_found` dead-letters the withdraw with its
  intents kept, for replay. `exclusive` is not reentrant within a task. `dead_letters.letters()` and
  `.replay(handler)` survive a restart. New `UnsupportedLedgerStoreError`, `MirrorLeaseLostError`,
  `CorruptMirrorRecordError`, `MirrorIntent`, `MirrorLease`; `SqliteStore.run_with_connection` for extensions.

### Migration (deployments that ran a build with #13's ledger)

The mirror's tables were renamed and the Postgres ledger's columns tightened. They are not migrated automatically,
because the old generic names (`mirror_ledger`, `dead_letters`, `mirror_locks`) could belong to the host. Run this
**before the new version first uses the store**: its first use creates empty `ds_` tables, after which the renames
below fail (the old rows would then have to be copied in with `INSERT ... SELECT` instead). With the relay stopped,
on Postgres (in the store's schema):

```sql
DELETE FROM mirror_ledger WHERE action IS NULL;  -- lock placeholders
ALTER TABLE mirror_ledger RENAME TO ds_mirror_ledger;
ALTER TABLE ds_mirror_ledger ALTER COLUMN action SET NOT NULL, ALTER COLUMN version SET NOT NULL,
    ADD CHECK (action IN ('upsert', 'withdraw'));
ALTER TABLE dead_letters RENAME TO ds_dead_letters;
```

On SQLite: `ALTER TABLE mirror_ledger RENAME TO ds_mirror_ledger; ALTER TABLE dead_letters RENAME TO
ds_dead_letters; DROP TABLE mirror_locks;` (the action check is added on new files only). The missing tables are
created on first use. `MirrorLedger` implementations must now yield a `MirrorLease` (`get`, `intend`, `put`,
`pending_upsert`, `abandon`) from `exclusive` and drop `put` from the ledger itself.
