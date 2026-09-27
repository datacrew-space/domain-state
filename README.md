# domain-state

Specification and base implementation of **domain state**: the durable, editable data that humans and
agents both work on, changed only through small typed operations.

- `docs/spec.md`: the normative spec (R-numbered requirements, conformance levels).
- `docs/design.md`: how this library realises the spec (public API, ports, decisions).
- `src/domain_state/`: models, service, stores, FastAPI router factory, conformance harness.

Status: pre-release, built from dry runs against bid-buddy, the onlyalix blog and Pattern Hunter.
