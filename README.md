# domain-state

Specification and base implementation of **domain state**: the durable, editable data that humans and
agents both work on, changed only through small typed operations.

- `docs/spec.md`: the normative spec (R-numbered requirements, conformance levels).
- `docs/design.md`: how this library realises the spec (public API, ports, decisions).
- `src/domain_state/`: models, service, stores, FastAPI router factory, conformance harness.

Status: pre-release, built from dry runs against bid-buddy, the onlyalix blog and Pattern Hunter.

## Install

```
pip install "domain-state @ git+https://github.com/datacrew-space/domain-state"
```

Python 3.13 or newer. Optional extras: `[fastapi]`, `[postgres]`, `[mongo]`, `[mdrag]`, `[agent-kit]`. Licensed under the MIT License (see
[`LICENSE`](LICENSE)). Some links below point at private datacrew repositories (ADRs, the server template and
the adoption project); they exist to show provenance and will not open for outside readers.

## Where this fits

- **Why, and where everything lives:** the pattern doc, [`docs/pattern.md`](docs/pattern.md) (map table: terms, dry runs, ADR-060/061, skills, template, adoption project).
- **Building an mdrag knowledge-app plugin:** this spec is the registration contract (declared level, R13, R21, R22, R30c, R32 for owned kinds; the section 12 conformance tests as a release gate). See mdrag ADR 0056, `docs/adr/0056-knowledge-apps-are-plugins.md` (mdrag PR #1887), and the manifest in [mdrag#1871](https://github.com/jaewilson07/mdrag/issues/1871).
- **Skills:** `define-domain-state` (new domain), `conform-to-domain-state` (existing API), `use-domain-state-api` (consuming one), in this repo's `.agents/skills/`.
- **Server template:** `python -m agent_kit.instantiate <empty-dir>` makes a domain-state app with an agent in it (`domain-state[agent-kit]`).
- **Agent plugins:** `openai_compatible` (inline tools, stateless) and `letta_channel` (an agent behind a channel bridge: stateful, tools over the app's MCP endpoint), chosen by configuration through the `agent_kit.agents` entry point. See [`docs/agent-kit/contract.md`](docs/agent-kit/contract.md) sections 9 and 9a.

## mdrag client (optional extra)

`pip install "domain-state[mdrag]"` adds `domain_state.mdrag`, a client over mdrag's public knowledge API. The core
never imports it.

- `MdragSourceResolver(client, credential_for)` is the `SourceResolver` port. `resolve(document_id, collection_id,
  ctx)` is made as the caller in `ctx`: `credential_for(ctx)` supplies that caller's `MdragCredential` per call.
  It reports `ResolvedSource`, `Pending` (still ingesting) or `NotFound`. `complete_pending` may call it with a
  system principal, so `credential_for` must serve that too.
- `CitationMirrorHandler(client, kind=..., collection_id=..., caller=..., annotator_version=..., ledger=...)` is
  the outbox handler for `CITATION_MIRROR_TOPIC`. `upsert` writes an Annotation keyed
  `{aggregate_id}:{item_id}:{citation_id}` (a replay updates the same one); `withdraw` archives it by the
  `document_uid` kept in the `MirrorLedger`, which also gives per-key mutual exclusion (`exclusive(key)`), so concurrent deliveries of one key serialise. Stale entries are dropped by commit version. An intent committed before each mdrag call lets a withdraw that overtakes a lost upsert response still find and archive the Annotation.
  Transient failures raise, so the outbox keeps the entry and `DomainService.relay_outbox` replays it; permanent
  ones (bad payload, 409, 422, `owned_kind_not_owned`, `app_credential_not_allowed_for_slug`) go to `dead_letters`, whole, and `replay_dead_letters` hands them back. `ledger` and `dead_letters` are required: `InMemoryMirrorLedger` and `InMemoryDeadLetters` are test helpers that lose state on restart, so a restarting host uses `StoreMirrorLedger(store)` and `StoreDeadLetters(store)` (SQLite or Postgres, not yet MongoDB; `ds_`-prefixed tables beside the outbox; `exclusive(key)` is a renewed, fenced lease row on both, holding no connection across the mdrag call, and it yields the `MirrorLease` that ledger writes go through; `dead_letters.replay(handler)` hands the survivors back). The domain write never fails.
- `MdragClient.save_extracted_set(credential, request)` replaces the set of Extracted knowledge one run found in one
  source Document (`PUT /api/v1/extracted-knowledge/sets`; `request` is the body as mdrag documents it) and returns
  a `SavedExtractedItem` per item. A 409 or 422 is an `MdragExtractedSetRefusedError`, with a subclass per code; all
  are `permanent`, and after `MdragExtractedSourceChangedError` only a new set, read from the source again, can succeed.
- `MdragClient.save_graph_set(credential, request)` replaces the nodes and edges one run found in one source Document
  (`PUT /api/v1/graph-facts/sets`; `request` is the body as mdrag documents it) and returns a `SavedGraphFact` per node
  and edge. A 409 or 422 is an `MdragGraphSetRefusedError`, with a subclass per code; all are `permanent`, and after
  `MdragGraphSourceChangedError` only a new set, read from the source again, can succeed.
- The actor is the stable principal id (`MirrorCaller.principal_id`), never an email.
