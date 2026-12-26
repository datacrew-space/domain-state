# Changelog

## Unreleased

### Breaking

- `SourceResolver.resolve(document_id, collection_id)` is now `resolve(document_id, collection_id, ctx)`, where
  `ctx` is the request's `OpContext`, so a lookup is made as the caller (mdrag#1639, R23). `quotation_in_source`
  passes it for you. A custom `SourceResolver` must accept the third argument; `FakeSourceResolver` already does.
  `DomainService.complete_pending` passes the `ctx` it was given, which may carry a system principal.

### Added

- `MdragClient.save_graph_set` (#138): replaces the set of graph facts one run found in one source Document and
  returns a typed row per node and edge. A 409 or 422 from this route raises `MdragGraphSetRefusedError` or its
  subclass for the code, never an Annotation or Extracted-knowledge error.
- `MdragClient.save_extracted_set` (#136): replaces the set of Extracted knowledge one run found in one source Document
  and returns a typed row per item. A 409 or 422 from this route raises `MdragExtractedSetRefusedError` or its subclass
  for the code, never an Annotation error.
- `agent_kit.grants` (#128): one owner per record and editor agents by grant. `GrantAuthorizer`, `GrantCreationPolicy`,
  `register_grants`, `OwnerTokenMiddleware` with `verified_owner` (an agent starts a record for a person only with that
  person's `X-Owner-Token`), the `/granted-*` and `/agent-grants/remove` routes, and `GrantlessToolSurface`. The app
  supplies the principal dependency, the ceiling and the `GrantSearch` query (contract section 13).
- `DomainService(creation_policy=)` (#122): an app's `CreationPolicy` names the `owner_id` of a new aggregate (the verified
  person an agent creates it for) and items the server writes in the same commit (the agent's grant), while every frame
  still names the real actor. Guards and item hooks recognise those items by `OpContext.server_item_ids`. A create that
  no policy answers for behaves as before. See design "Addendum (2026-12-23)".
- `domain_state.caller_skill.CallerSkill` (#118): an app's committed skill for its callers. It takes the domain, a hand-written
  guide, the output path, a function returning the served OpenAPI and the path prefixes to leave out; the guide names routes
  by operation id (`{{op:name}}`, `{{app:id}}`), and `python -m <app module> --check` exits 1 when the file is missing or stale.

- `agent_kit.signin` (#94): the DataCrew browser sign-in flow as an importable module, so an app carries no sign-in or key-set
  file. Routes `/auth/datacrew/start`, `/auth/datacrew`, `/auth/signout`, `/auth/session`; a state cookie bound to the browser, checked
  before the token; a single-use handoff whose `jti` is recorded by a compare-and-swap create in the app's store (SQLite, Postgres, MongoDB);
  a signed `__Host-` session cookie with key rotation (`APP_SIGNIN_COOKIE_KEY`, `APP_SIGNIN_COOKIE_KEY_PREVIOUS`) and a 12-hour absolute cap;
  `cookie_principal_dependency` (a bearer token or the cookie, same-origin writes only for the cookie). Providers are entry points of the group
  `agent_kit.signin` (`datacrew` ships); `APP_SIGNIN_RESOURCE` has no default. The issuer's key set is crew-auth's `JwksCache`, awaited with one
  shared fetch and a total deadline (`CrewAuthKeys`). The server template uses it and ships no sign-in files.

- `agent_kit.plugins.letta_channel` (entry point `letta_channel`): an agent behind a channel bridge runs the turn. Stateful, remote
  tools; sends only the new input, `<app>:<conversation id>`, the MCP endpoint and the turn credential to `POST {bridge_url}/turn`
  and reads its SSE events; fixed error messages, deadlines, cancellation by closing the stream (contract section 9a, #47).

- `agent_kit.identity.SessionDelegations` and `accepting_delegated_tokens` (#90): a person's session holds a delegated `dcd_` token
  (exchanged at sign-in through crew-auth's `DelegatedTokenClient`, refreshed in its window); each turn hands it to its provider
  (`TurnRunner.start(delegation=...)`, `InlineTools.delegated_token`, `RemoteTools.delegated_token`) and the app's API accepts it
  as the user mdrag says it belongs to. A missing, anonymous or unrefreshable token is refused (`DelegationRefusedError`, 401
  `delegation_refused`). Provider-neutral; contract section 11. crew-auth is pinned to a commit until it has a release.

### Changed

- `MongoStore`: one deadline now covers a whole transaction call, retries included (`timeout_ms`, was only per command: a commit with a dead connection took 69 s with 2.5 s configured). A commit that reaches the deadline after it was sent is `MongoCommitUnknownError`, never a connection failure. Named errors carry no driver error as `__cause__` or `__context__`. `setup()` that runs out of time building an index raises the new `MongoSetupTimeoutError` instead of `MongoConnectionError`. The `mongo` extra now needs `pymongo>=4.17` (was 4.13): from 4.17.0 `with_transaction` stops at the deadline, before that it kept re-running a failing commit for 120 s. CI runs the Mongo cases on 4.17.0, the floor.
- Starting a turn checks access before it validates the body, so a caller who may not see the aggregate gets 404 for any body
  (it was 422 for a malformed one). `StartTurnRequest` accepts and ignores an optional `base_version`.

### Fixed

- `MongoStore` hardening from the review of #61 (#62): majority writes and primary reads whatever the URI says; driver
  errors after `open()` are named (`MongoConnectionError`, `MongoAuthorizationError`, `MongoOperationError`, and
  `MongoCommitUnknownError` when a commit may have landed) and carry no host or port; a malformed URI is
  `MongoConfigurationError`; `open()` checks that indexes are unique and keyed as required, and `setup()` raises
  `MongoIndexConflictError` for a clashing index instead of reporting a connection error; a lost creation race
  reports the aggregate's real version; `claim_outbox` walks an index in claim order over a bounded window;
  `MongoSettings.max_pool_size` (default 10, env `DOMAIN_STATE_MONGO_MAX_POOL_SIZE`) bounds the pool.
  **Upgrade:** the outbox index is now `outbox_order` (`created_at`, `_id`) in place of `outbox_ready`. A database
  set up by the first release is refused by `open()` (`MongoNotSetUpError`) until you run `MongoStore.setup()`
  once; the old `outbox_ready` index is left alone and can be dropped.

### Added

- The tools over MCP (#45): `agent_kit.mcp.mount_mcp(agent_app, runner, McpSettings(public_url))` serves the same operations
  the inline tools offer on a streamable-HTTP, stateless MCP endpoint, under the turn credential as a bearer token. `tools/list`
  is `AppToolSurface.definitions`, a call goes through the new `TurnRunner.run_tool` (the inline executor's path: `tool_deadline`,
  stall-watchdog activity) to `AppToolSurface.execute`, and the credential is checked once per request by
  `TurnRunner.authenticate`, refused with the agent app's own 401. Retried calls replay (the call id hashes the JSON-RPC id,
  tool and arguments; `_meta["space.datacrew.domain-state/call-id"]` names one). Host and Origin are checked (DNS rebinding).
  Optional: new extra `agent-kit-mcp` (`mcp>=2.3,<3`); an app that does not import `agent_kit.mcp` never loads the SDK, and
  nothing changes for it. See `docs/agent-kit/contract.md` section 6.
  **Upgrade:** a remote agent's `RemoteTools.endpoint` is now `{AppToolSurface.endpoint}/{aggregate_type}/{aggregate_id}`
  (it was the surface's `endpoint` unchanged), because the credential port verifies a credential against an aggregate.
- Listing a caller's own aggregates: `AggregateType.listable(summary=, summary_model=)` opts a type in, then
  `DomainService.list_own(type, principal, limit=, cursor=)` and `GET /{path}` return the verified caller's own aggregates,
  newest activity first, in capped pages with an opaque cursor that cannot be used by another caller. A row is `id`, `kind`,
  `created_at`, `updated_at` and the app's small `summary`, never the state. A type that does not declare it (a private
  per-user draft) is never listable. New optional port `ListingStore` (`list_owned`, `backfill_listing`), implemented by the
  memory, sqlite, postgres and mongo stores; `Commit` gained optional `owner_id` and `at`. A store without the port fails
  with `ListingNotSupportedError` (at `build_router` time for a listable type), and a type without the declaration with
  `NotListableError`. See docs/design.md, "Listing a caller's own aggregates".
  **Upgrade:** sqlite and postgres add their columns and index on open. The first postgres start builds the index
  (not concurrently), which blocks writes to `aggregates` while it runs: on a large table run
  `CREATE INDEX CONCURRENTLY aggregates_by_owner ON aggregates (owner_id, updated_at DESC, id DESC)` first, and later starts
  skip it. For MongoDB run `MongoStore.setup()` once (adds one index; `open()` still accepts the old database). Then, once
  per database, `await service.backfill_listing()` so aggregates written before this release appear. It works in batches and
  holds no store-wide lock across them; the report gives `updated`, a count `skipped` of rows it could not place and the
  first few ids in `skipped_sample`. Such a row is marked, so a rerun does not look at it or count it again.
  A summary hook that fails or exceeds 2 KiB lists that row with `summary: null` and a `ListSummaryWarning`.
- `MongoStore` and `MongoSettings` (`domain_state.stores.mongo`, extra `domain-state[mongo]`): `Store` and `OutboxStore` on MongoDB via pymongo's `AsyncMongoClient`, one transaction per commit, a named refusal of servers without transactions, explicit `setup()` for the unique indexes, a deadline on every call, and connection details kept out of logs and errors. See docs/design.md, "Mongo store decisions" (#60).
- `python -m agent_kit.instantiate` (script `agent-kit-new`) and the server template it copies (#48): a domain-state app with an
  agent chosen by configuration, identity behind a port (`APP_AUTH` required: the `local` development issuer, Host-checked, or the optional `dc-auth` extra),
  its own tests and a real-browser turn. See `docs/agent-kit/contract.md` section 10.
- `agent_kit.plugins`: the inline `openai_compatible` agent plugin (#46) and `load_agent`, which builds the plugin named in
  configuration from the `agent_kit.agents` entry-point group. See `docs/agent-kit/contract.md` section 9.
- `AggregateType.outline_extras(model)` (#27, R26): an `Outline` subclass plus a function `(state) -> dict` that adds
  typed fields to a type's outline, folded from the same load so one `version` covers them. The generated
  `outline` route and OpenAPI document use the declared model. `OutlineExtrasError` for a model that is not an
  `Outline` subclass or redeclares a library field, a second registration, or extras that are not a dict, set a
  library field, or set a field the model does not declare. Types that declare none are unchanged.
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
