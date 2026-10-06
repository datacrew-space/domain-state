# Changelog

## Unreleased

### Breaking

- `SourceResolver.resolve(document_id, collection_id)` is now `resolve(document_id, collection_id, ctx)`, where
  `ctx` is the request's `OpContext`, so a lookup is made as the caller (mdrag#1639, R23). `quotation_in_source`
  passes it for you. A custom `SourceResolver` must accept the third argument; `FakeSourceResolver` already does.
  `DomainService.complete_pending` passes the `ctx` it was given, which may carry a system principal.

### Added

- `Principal.on_behalf_of` and `ActorRef.on_behalf_of` (#17, #25, R21): the delegating user's stable id on frames,
  with `actor_id` staying the agent. `ActorRef.principal_id` gives `on_behalf_of` or, for direct writes and frames
  stored before this field, the `actor_id`. Stored frames need no migration. A direct write's frame omits the key
  (and `on_behalf_of == actor_id` is normalised to None), so it is byte-identical to a pre-0.1.0 frame. A
  delegated frame carries `actor.on_behalf_of`, which an older wheel rejects (`ActorRef` is `extra="forbid"`):
  upgrade every reader of frames (history clients, `EventSink` consumers) before a writer records delegated
  writes, and do not roll a writer back past 0.1.0 once it has.
- Conformance: a profile may name a `delegated` actor (an agent acting for `owner`); C11 then checks that
  `on_behalf_of` is the owner's stable id before and after the rename. C06 also sends the forged attribution
  headers on a valid request, so a host that reads `X-On-Behalf-Of` or `X-Actor-Id` fails.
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
