# Changelog

## Unreleased

### Breaking

- `SourceResolver.resolve(document_id, collection_id)` is now `resolve(document_id, collection_id, ctx)`, where
  `ctx` is the request's `OpContext`, so a lookup is made as the caller (mdrag#1639, R23). `quotation_in_source`
  passes it for you. A custom `SourceResolver` must accept the third argument; `FakeSourceResolver` already does.
  `DomainService.complete_pending` passes the `ctx` it was given, which may carry a system principal.

### Added

- Optional extra `domain-state[mdrag]` (`domain_state.mdrag`): `MdragClient`, `MdragSourceResolver`,
  `CitationMirrorHandler` with a required `MirrorLedger` and dead-letter sink, `replay_dead_letters`, and named
  errors. The core imports nothing from it.
