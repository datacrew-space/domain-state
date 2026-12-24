# Agent kit contract (baseline)

Status: draft, parent spec #39, ticket #40. This file fixes what the turn module, tool surface, plugins and template build against, and what the two consumer apps may rely on. Where code and this file disagree, fix the code or amend this file in the same pull request.

Keywords MUST, SHOULD, MAY per RFC 2119. R-numbers are `docs/spec.md`.

## 1. Package layout

One wheel, two import packages.

```
src/domain_state/        the state core. Imports nothing from agent_kit (a test enforces it).
src/agent_kit/
  port/                  Agent port, event union, tool-access shapes, credential port, local credential
  turns/                 TurnRunner, run-record and transcript registration, renewable lock, turn records
  testing/               FakeAgent, make_agent_contract_tests, SseConnection (an ASGI client for event streams)
  grants.py              one owner per record, editors by grant, a start for a person with their token (section 13)
  tools/                 tool definitions derived from the served API description; AppToolSurface (in process)
  mcp/                   (optional, extra agent-kit-mcp) the same tools over an MCP endpoint, mount_mcp
  http/                  turn credential dependency, the agent app and the user app, turn routes and stream
  plugins/               (later layer) openai_compatible (inline), letta_channel (remote)
templates/server/        the server template, shipped as package data; `instantiate.py` copies it into a new app
```

Dependency direction: `agent_kit` imports `domain_state`; `agent_kit.turns` imports `agent_kit.port`; plugins import only `agent_kit.port` (and `agent_kit.testing` in their tests). Python 3.11 is the floor today; code is also valid on 3.13.

## 2. The Agent port (`agent_kit.port`)

One operation: run a turn.

```python
class Agent(Protocol):
    name: str  # plugin name, stored on the run record
    stateful: bool  # True: agent keeps the conversation, send only the new input
    tool_mode: Literal["inline", "remote"]  # which ToolAccess shape the plugin consumes

    def run_turn(
        self,
        *,
        conversation_ref: str | None,  # opaque; None on the first turn of a conversation
        turn: TurnInput,
        tools: ToolAccess,  # InlineTools | RemoteTools, matching tool_mode
        transcript: Sequence[TranscriptEntry] = (),  # filled only when stateful is False
    ) -> AsyncIterator[AgentEvent]: ...
```

- `TurnInput`: `text: str | None`, `actions: list[TurnAction]`; at least one of the two is present. `TurnAction`: `name: str` (snake_case), `payload: dict[str, Any]` (JSON). A plugin that can only carry text calls the shared `render_input(turn) -> str`; no plugin renders actions its own way.
- `TranscriptEntry`: `role: "user" | "assistant"`, `text: str`.
- **Conversation reference.** Opaque to the turn module. The app author supplies one, or the plugin returns one in `Done`. The turn module stores the returned value on the run record and passes it back on the next turn (explicit argument, else the latest completed run's value).
- **Stateless plugins** receive the prior transcript in `transcript` and MUST NOT assume memory. The turn module keeps it as an item collection on the aggregate (section 5).
- A plugin MUST yield exactly one terminal event (`Done` or `ErrorEvent`) and nothing after it. A failure it can name is an `ErrorEvent`; it MAY instead raise `AgentPortError` (carries a `code`), which the turn module converts. Any other exception is a bug in the plugin: the turn is failed with `agent_failed` and the traceback is logged.
- A plugin MUST NOT put the credential, the prompt or reply text in a log line, an event field other than `ReplyDelta.text`, or an exception message.

### Tool access

```python
@dataclass(frozen=True) class InlineTools:
    definitions: Sequence[ToolDefinition]      # name, description, parameters (JSON Schema)
    execute: Callable[[ToolCall], Awaitable[ToolResult]]   # supplied by the turn module; checks the credential on every call
    delegated_token: SecretStr | None = None   # the user's session token (section 11), or None

@dataclass(frozen=True) class RemoteTools:
    endpoint: str                              # the app's MCP URL for this turn's aggregate (section 6, MCP endpoint)
    credential: SecretStr                      # the turn's credential, for the harness to present
    delegated_token: SecretStr | None = None   # the user's session token (section 11), or None
```

`ToolCall`: `call_id`, `name`, `arguments: dict`. `ToolResult`: `content: Any` (JSON-able), `is_error: bool`. In inline mode the model never sees the credential: `execute` closes over it and runs it through `TurnRunner.authenticate` (section 3) on every call, so it is refused (`is_error`, code `credential_refused`) once the turn has ended or lost its lock. `execute` never raises for a refused or failed call; it returns `is_error=True` with the envelope's message and hint so the model can recover. The turn module wraps `execute` with a deadline (`tool_deadline`).

### Event union (`AgentEvent`, closed, discriminated on `type`, frozen, `extra="forbid"`)

| `type` | fields | notes |
|---|---|---|
| `reply_delta` | `text: str` (non-empty) | appended to the reply |
| `tool_started` | `call_id`, `name` | |
| `tool_finished` | `call_id`, `name`, `status: "ok" \| "error"` | same `call_id` as its start |
| `done` | `conversation_ref: str` (non-empty) | terminal; the ref to store |
| `error` | `code: AgentErrorCode`, `message: str` | terminal |
| `keepalive` | none | heartbeat only |

The union is closed for a given version but may grow: consumers (routes, clients, plugins relaying events) MUST ignore event types they do not know.

`AgentErrorCode` (closed): `agent_unavailable`, `conversation_not_found`, `agent_rejected`, `tool_loop_exceeded`, `agent_failed`. Exceptions: `AgentPortError` base with `AgentUnavailableError`, `ConversationNotFoundError`, `AgentRejectedError`.

## 3. Per-turn credential (`agent_kit.port`)

```python
class TurnCredentials(Protocol):
    async def mint(self, principal: Principal, aggregate: AggregateRef, run_id: str, ttl: timedelta) -> TurnCredential
    async def verify(self, credential: str | SecretStr | None, *, aggregate: AggregateRef,
                     run_id: str | None = None) -> TurnClaims   # raises CredentialRefusedError(reason)
```

`verify` is bound to scope: it checks authenticity, expiry and that the credential is for `aggregate` (and for `run_id` when given), so a caller cannot forget the scope check. It cannot know whether the run is still alive; that is the turn module's check.

**One chokepoint.** `TurnRunner.authenticate(credential, *, aggregate) -> TurnClaims` calls `verify` and then requires liveness: the credential's run record is `running`, and (in the process that owns the turn) the turn has not ended or lost its lock. Once the run's end is on record (completed, failed or stalled), every process refuses its credential at once with `run_ended`, however much of its ttl remains; the process that owns the turn refuses it from the moment the turn is over, before the record is written. Everything that accepts a credential goes through it: the inline tool executor, and the HTTP and MCP auth dependency (the aggregate comes from the route). The tool layer never sees a raw credential: `ToolSurface.execute(claims, call)` receives the already-checked `TurnClaims`. A raw credential goes only to a remote harness, inside `RemoteTools`. Limit: another process sees the run record and the lock. It accepts a credential only while the record says `running` **and** the run's own lock is the current holder: the run record keeps the SHA-256 of the lock token it took at `start` (`lock_digest`, written by the system verb `bind_turn_lock`; the token itself is never stored, logged or put in claims), and `authenticate` asks `DomainService.turn_holder(type, id)` (under `store_deadline`) and requires the holder's digest to match. A turn that could not record its end has released its lock, and a dead owner's lock lapses, so in both cases every process refuses the credential (`run_ended`) as soon as the lock is free; and if a different turn takes the lock first, the old credential is refused too. No sweep and no waiting for expiry. A `start` that finds a `running` record it cannot mark stalled answers 503 `dependency_unavailable` and takes no lock, so two `running` records never coexist under one lock holder. The record is still failed later by `reclaim_stalled` or the next `start`, which keeps the data right; the credential no longer depends on it. A live owner that could not record the end also refuses the credential itself. **In-flight tool calls.** The credential is checked once, when a tool call starts. A call that passed the check may still commit its write after the run's end is on record (the check is not repeated at commit, because the write goes through the app's own route, which knows nothing of runs); the write is attributed to its run, and every call that starts after the end is refused. The window is bounded by `tool_deadline` for inline tools only; a remote agent's own HTTP request carries no deadline in this code, so its window is the time that request takes. A lock backend that does not answer within `store_deadline` raises `TimeoutError` (the route answers 503): it never accepts.

`TurnCredential`: `token: SecretStr`, `claims: TurnClaims`. `TurnClaims` (frozen): `user_id` (the delegating person's `actor_id`), `agent_id` (the `actor_id` the agent acts as), `role` (agent role, e.g. `agent:author`), `run_id`, `aggregate_type`, `aggregate_id`, `issued_at`, `expires_at`. `claims.principal()` builds the `Principal` the host's auth returns: `actor_kind=agent`, `ai_assisted=True`, `agent_run_id=run_id`, which is how every write is attributed (R21, R22). `claims.require(aggregate_type, aggregate_id)` raises `CredentialRefusedError(wrong_aggregate)`.

Refusal reasons (closed): `missing`, `malformed`, `bad_signature`, `expired`, `wrong_aggregate`, `wrong_run` (also: no such run record), `run_ended` (from `authenticate` only). Any malformed input, including non-ASCII text, is `malformed` or `bad_signature`; `verify` never raises anything else for a bad token. Tokens are compared as bytes. The reason is for server logs only; HTTP and MCP answer all of them identically (section 6).

Local default `HmacTurnCredentials(key: SecretStr, clock, agent_id, agent_role)`: token `ak1.<base64url(claims json)>.<base64url(HMAC-SHA256)>`. Key is supplied by the host (at least 32 characters), is held as `SecretStr`, and is never logged. Signature compare is constant time, over bytes. Single user, single run, single aggregate, short-lived: the turn module mints with `credential_ttl` (default 30 minutes). TODO: long remote turns that outlive the ttl need a refresh; not built.

Authorizing the user's scope from the claims (an authorizer that reads `user_id`) belongs to the host's auth; the tool layer ships the dependency that does it.

## 4. Turn lifecycle (`agent_kit.turns`)

```python
class TurnRunner:
    def __init__(self, service: DomainService, *, agent: Agent, credentials: TurnCredentials,
                 tools: ToolSurface, system_principal: Principal, config: TurnConfig = TurnConfig()) -> None
    async def start(self, type_name: str, aggregate_id: str, principal: Principal, turn: TurnInput, *,
                    conversation_ref: str | None = None, op_id: str | None = None) -> TurnStream
    async def reclaim_stalled(self, aggregates: Iterable[tuple[str, str]] = ()) -> list[str]   # run ids
    def subscribe(self, type_name: str, aggregate_id: str) -> Subscription
    async def aclose(self) -> None
```

`TurnConfig`: `heartbeat_limit` (default 120 s), `tool_deadline` (60 s), `close_deadline` (10 s), `store_deadline` (10 s), `credential_ttl` (30 min), `subscriber_queue` (1000), `runs_collection` ("runs"), `transcript_collection` (None).

`TurnRunner.authenticate(credential, *, aggregate) -> TurnClaims` is described in section 3. A store or lock call, or the credential port's `verify`, that exceeds `store_deadline` inside `authenticate` raises `TimeoutError` (the route answers 503, not 401).

`start` is idempotent on `op_id`: a repeated `start` whose `op_id` already started a run does not run the agent again. It returns a `TurnStream` with `replayed=True`, the original `run_id`, holding only `turn_ended` with the original run's status, error code and conversation ref (read from its record), and it releases the lock it took. A replayed `start` while the original is still running is refused as `TurnInProgressError` like any second start (HTTP 409).

Raised by the runner: `TurnConfigError` (wiring: non-renewable lock, non-system principal, remote agent with no endpoint, closed runner), `TranscriptNotConfiguredError`, `TurnAbandonedError` (from `TurnStream.wait()` when `aclose()` ended the turn), and the service's `TurnInProgressError` / `NotFoundError` from `start`.

`ToolSurface` (implemented by the tool layer): `endpoint: str | None` (the app's MCP base URL; a remote turn is handed `{endpoint}/{aggregate_type}/{aggregate_id}`), `definitions(role) -> Sequence[ToolDefinition]`, `async execute(claims: TurnClaims, call: ToolCall) -> ToolResult`. `claims` come from `TurnRunner.authenticate`; the surface verifies nothing and runs the call as `claims.principal()`.

### State machine

The run record is a `RunRecord` subclass (`TurnRun`: adds `agent`, `started_by`, `conversation_ref`) in the aggregate's `runs` collection, written only by the runner's system principal.

```
            start(): lock taken, record written          event (any)            terminal event
(none) ---------------------------------------> running ------------> running -----------------> completed
   |  lock held                                    |  renew lock                                  | Done
   v  TurnInProgressError, nothing written         |                                              v
 refused                                           |-- Error event / no terminal / agent raised --> failed (error_code = the agent's code or agent_failed)
                                                   |-- silent for heartbeat_limit ---------------> failed (error_code = turn_stalled)
                                                   |-- lock lost on renew -----------------------> failed (error_code = turn_lock_lost)
                                                   '-- process dies: record stays running; the lock lapses; reclaim_stalled or the next start() marks it failed (turn_stalled)
```

"Stalled" is `failed` with `error_code="turn_stalled"`. A turn is never resumed after a restart: a plugin stream cannot be re-attached, so a restart mid-turn ends stalled. A stateful agent's conversation is untouched and the next turn continues it.

Rules:

1. `start` takes the turn lock (`service.begin_turn`, which checks the caller may write) and then writes the run record in one commit (`start_turn_run`, a verb that creates the record and starts it). A held lock raises the existing `TurnInProgressError` (409 `turn_in_progress`) and writes nothing. Lock and record are released and failed together if anything after the lock fails.
2. Any `running` record found while holding a freshly taken lock belongs to a dead turn (the lock lapsed) and is marked `turn_stalled` first.
3. The lock is renewed to `now + heartbeat_limit` on start, on every agent event (keepalive included) and on entry to and exit from a tool call. `renew` MUST check the lock token and move the expiry atomically (compare-and-set in one backend operation, as `SET ... XX` with a token check or a conditional `UPDATE`), never read then write. The lock lapsing is therefore the persisted heartbeat; no per-event database write exists. The service's turn lock MUST be a `RenewableTurnLock` (`acquire`, `release`, `renew(key, token, ttl, now) -> bool` and `holder(key, now) -> token | None`, a read-only query of who holds the key; `RenewableInMemoryTurnLock` is the reference); the runner refuses any other at construction, because `domain_state.ports.TurnLock` has no renew.
4. Every await on the agent carries a deadline: the wait for the next event (`heartbeat_limit`; while a tool call is running (inline, or over the MCP endpoint), the longer of that and `tool_deadline`, with the lock renewed to match), each tool call (`tool_deadline`; a timeout becomes an `is_error` result with code `tool_timeout`, and the turn continues), and closing the agent stream (`close_deadline`). Every call the runner makes to the lock or the store (acquire, renew, release, reading the aggregate, writing the run record or the transcript) also has a deadline, `store_deadline`. A renew that times out counts as a lost lock; a release, record write or transcript write that times out is logged and the turn still ends (a record left `running` is failed by `reclaim_stalled`; a failed transcript write ends the turn `transcript_write_failed`). A hung backend therefore cannot prevent `turn_ended`. There is no whole-turn clock. A remote harness's tool activity is not visible to the runner; its `tool_started`/`tool_finished` events are the heartbeat.
5. The turn runs in a background task owned by the runner, so a disconnected client does not end it. On the terminal event the runner marks the turn over (its credential is dead from here), cancels the agent stream without waiting for it, finishes the run record (`finish_turn_run`, sets `conversation_ref`; one retry if the write fails), then waits up to `close_deadline` for the agent to stop, releases the lock, and only then relays the terminal agent event and `turn_ended`, so a client that sees them can start the next turn.
6. `reclaim_stalled(aggregates)` tries the lock of each named aggregate with the system principal; if it gets it, the holder is dead, so it marks any `running` record stalled and releases. Hosts pass the aggregates to sweep (their own list); there is no global index of active turns in the state core. The system principal MUST be able to read and write every aggregate.
7. `aclose()` cancels running turns without finishing them (as a crash would). Records stay `running` and are reclaimed after the lock lapses.
7a. A turn that lost its lock forwards nothing of the agent's ending: no `done` or `error` event, no conversation ref on the failed record, no transcript. Its credential is dead from that moment.
8. A finish that finds the record already terminal (reclaimed from elsewhere, for instance a sweep that took the lapsed lock and failed the run as `turn_stalled` first) is logged at info and is not an error: the owner reports the ending that is on record (its status, error code and conversation ref), forwards nothing of the agent's own ending, and does not label the run unrecorded. A run has exactly one ending.
9. Endings the runner decides (`turn_stalled`, `turn_lock_lost`, `turn_start_failed`, `transcript_write_failed`, `turn_end_unrecorded`) are signalled by `turn_ended` alone; there is no `error` event, because `AgentErrorCode` is the agent's closed set. An agent failure (an `error` event, a raised `AgentPortError`, a crash, a stream with no terminal event) reaches the client as an `error` event with an `AgentErrorCode` and then `turn_ended`.
10. A restart never resumes a turn; and the run id is the id of the run record, minted by the `start_turn_run` commit.

`TurnStream`: `run_id`, async iterable of `TurnEvent`, `await wait() -> TurnEnded`. `TurnEvent` is the closed union `turn_started(run_id, conversation_ref)` | the six agent events | `turn_ended(run_id, status "completed"|"failed", error_code, conversation_ref)`. `subscribe()` yields `TurnEnvelope(run_id, event)` for every turn on the aggregate; the caller (route) has already checked read access. Each subscription has a bounded queue (`subscriber_queue`): a consumer that falls further behind than that is dropped, its backlog discarded, `Subscription.overflowed` set and its iteration ended; the stream route then resynchronises it the way it does a reconnecting client (`since_version` or `full`). Finished turns are forgotten by the runner when they end.

Run-record verbs registered by `register_turn_runs(at, collection="runs")`: `start_turn_run`, `bind_turn_lock` (system-only; ties the run to its lock), `finish_turn_run`, all commutative, plus a guard `turn_runs_are_system_written` refusing any change to the collection from a non-system principal (so an agent cannot edit or finish its own run).

### Turn records

An app that wants one start and one end record per turn builds `LoggedTurnRunner` in place of `TurnRunner` and gives it the same log as the agent wrapper: `LoggedTurnRunner(service, agent=LoggedAgent(agent, log), records=log, watch=watch, ...)`. `log` implements `TurnLog`, backed by the app's own logging package (this package depends on none). It scrubs what it writes, and `failure` records an exception's type and frames, never its message. `watch` turns an aggregate's state into `Watched`: the ids of the items a turn may add, and the content to compare, without the runs and transcript collections. A completed turn that added no such item and left that content unchanged ends as a warning. The end record is written after clients see `turn_ended`; `aclose()` waits for it. A log that raises loses that record and never fails the turn.

## 5. Transcript for stateless plugins

`register_transcript(at, collection="transcript")` adds a `TranscriptItem` collection (`conversation_ref`, `run_id`, `role`, `text`, all immutable) with the verb `append_transcript` and a system-only guard. The runner reads entries for the conversation before the turn and appends the user and assistant entries after a `Done`; a failed turn writes none. Configuring a stateless agent without `transcript_collection` raises `TranscriptNotConfiguredError` at `start`. Transcript text is never logged.

## 6. HTTP routes, the event stream and the tool surface (`agent_kit.http`, `agent_kit.tools`)

Needs the `agent-kit` extra (FastAPI, httpx). `agent_kit`, `agent_kit.port`, `agent_kit.turns` and `agent_kit.testing` import neither (a test enforces it).

### Two apps over one service

| App | Built by | Takes | Carries |
|---|---|---|---|
| agent app | `create_agent_app(domain, service, runner)` | the turn credential, nothing else | the state routes (`build_router`); what a tool call and a remote agent reach |
| user app | `create_user_app(domain, service, runner, principal_dependency, *, keepalive=15.0, poll_interval=1.0)` | the host's own authentication | the state routes and the turn routes below |

Both serve the same state routes from the same service, so a write is the same write however it arrives. There is no single app that accepts both kinds of credential. The tool surface is bound to the agent app (`AppToolSurface.bind(agent_app)`): a model can read and write the aggregate but cannot start turns, and a person's credential never reaches a tool.

### Turn routes

Mounted by `build_agent_router(domain, runner, principal_dependency, ...)`, consistent with `domain_state.fastapi.router`: path prefix `/{aggregate path}/{aggregate_id}`, operation ids `{domain}_{verb}_{target}` (target = aggregate type), the same error envelope, the host's principal dependency. The existing opt-in `/turn` lock routes (`begin_turn`, `end_turn`) are unrelated and stay; these use the plural `/turns`. An aggregate with a collection or a root verb named `turns`, or an operation id that would repeat, raises `ValueError` when the routes are built. Their `x-domain-state` ops are `start_turn` and `stream`, which the tool surface never offers.

| Operation id | Route | Notes |
|---|---|---|
| `{d}_start_turn_{type}` | `POST /{path}/{id}/turns` | 202; the caller must be able to write the aggregate |
| `{d}_stream_turns_{type}` | `GET /{path}/{id}/turns/events` | SSE; the caller must be able to read the aggregate |

**Start.** Request `{ "text": str|null, "actions": [{"name", "payload"}], "conversation_ref": str|null, "op_id": str }`. `op_id` is required, in the body or as `Idempotency-Key` (both given and different: 422 with field `op_id`). Unknown keys, an empty text, and neither text nor actions are 422 `validation_failed`. Response 202 `{ "run_id", "aggregate_id", "conversation_ref", "started_at" }`. Refusals use the existing envelope: 404 `not_found` (cannot write, or no such aggregate), 409 `turn_in_progress` (`retryable: true`; nothing is written, the agent is not started), 503 `dependency_unavailable`. The response never contains a credential.

A start whose `op_id` already started a run, repeated after that run has ended, returns 202 with the original run and does not run the agent again (`TurnRunner.start` returns a stream with `replayed=True`, section 4). Repeated while that run is still going it is 409 like any second start; the client watches the stream for the run's end.

**Stream.** `text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`. One stream per aggregate carries the agent's reply events and the aggregate's state frames. Each event is `event: <name>`, optionally `id: <n>`, `data: <one line of json>`.

| SSE `event` | `data` | `id` |
|---|---|---|
| `turn_started` | `{run_id, conversation_ref}` | none |
| `reply_delta` | `{run_id, text}` | none |
| `tool_started` | `{run_id, call_id, name}` | none |
| `tool_finished` | `{run_id, call_id, name, status}` | none |
| `done` | `{run_id, conversation_ref}` | none |
| `error` | `{run_id, code, message}` | none |
| `turn_ended` | `{run_id, status, error_code, conversation_ref}` | none |
| `frame` | one `Frame` from `domain_state.frames` | the frame's `version`, on the last frame of that version only |
| `full` | a `FullView` | its `version` |
| `keepalive` | `{}` | none |

A turn ends with exactly one `turn_ended`, after any `done` or `error`, also when it fails. There is no terminal event for the stream itself.

*Order.* State frames come in commit order. Before each agent event the stream sends every state frame committed so far, so a frame is never later than an agent event emitted after its commit (the note a tool wrote is on the stream before that call's `tool_finished`, and the run record's end before `turn_ended`). A frame may arrive earlier than the agent event that describes it.

*State is polled.* The core has no push channel for committed state, so the stream reads `DomainService.changes` every `poll_interval` (default 1 s) and before each agent event. `keepalive` is sent after `keepalive` seconds (default 15) with nothing else written.

*Start of a stream.* Without `since_version` the stream starts at the aggregate's current version: only changes from then on are sent. A client that has just read the aggregate passes that version as `since_version`, so nothing between the read and the connection is lost.

*Resume.* `?since_version=N` or the `Last-Event-ID` header (the query wins) sends every state change after version N first, by the same code as `changes`, then goes live. The id of a `frame` is its version and is on the last frame of that version, so the last id a client received is a complete version and resuming from it neither misses nor repeats a frame. When a delta cannot be built (the frames were compacted, or an item was deleted in the range) it sends one `full` event instead, whose id is the current version. A value that is not an integer, is negative or is above the current version is 422 with field `since_version`, before any streaming. Agent events are not replayed: a client that reconnects mid-turn learns the turn's end from `turn_ended` and the run's record from the aggregate.

*Slow consumers.* Each stream holds a bounded queue (`TurnConfig.subscriber_queue`). A consumer that falls further behind is dropped: its backlog is discarded, a warning is logged and the response ends. It reconnects with `since_version` and is brought up to date from the state. A client that disconnects leaves nothing behind and does not end its turn; closing the runner ends every stream.

A person who cannot read the aggregate gets 404 before streaming and no subscription is kept; a request with no host credential is the host dependency's answer (401 for a bearer scheme).

*Tested over real sockets.* `tests/agent_kit/test_live_server.py` runs both apps on uvicorn (the `dev` extra) and checks the start, the stream to its end, resume by `Last-Event-ID`, keepalive, release after a client disconnects, and the byte-exact 401 with its headers. A slow consumer being dropped is tested in process only: over a socket the kernel's buffers decide when the queue overflows.

### Credential on the agent app and the MCP endpoint

`Authorization: Bearer <turn credential>`, checked by the one auth dependency the HTTP routes use (`credential_principal_dependency(runner)`) and, once per request, by the MCP endpoint (section 6, "MCP endpoint"); both call `TurnRunner.authenticate` (signature, expiry, this aggregate, and the run still running). A missing (also on a body that fails JSON parsing, `json_invalid`: the agent app turns that 422 into this 401 unless the caller holds a live credential; a body that is not UTF-8, is nested too deep or holds a number too large still gets 400 `{"detail": ...}` outside the error envelope, with no credential check), malformed, badly signed, expired, other-user, other-aggregate, other-run or ended-run credential gets the same answer: 401 with `WWW-Authenticate: Bearer`, body `{"error":{"code":"credential_refused","message":"credential refused","retryable":false}}` byte for byte, no reason, no hint. The reason goes to the server log (never the token, a prompt or a reply). A store or lock that does not answer in time is 503 `dependency_unavailable`, not a refusal. This is a deliberate exception to R23's 404, so a probing agent learns nothing about which part failed (see the addendum below). The agent app serves no `/docs`, `/redoc` or `/openapi.json`; the schema is read in process.

### Tool surface

`derive_tools(openapi, role, domain)` turns the app's served description into tools; `AppToolSurface(domain, endpoint=None, timeout=30 s)` is the `ToolSurface` the runner uses. `bind(agent_app)` takes the description the app serves (a drift test compares them), `definitions(role)` returns the tools for the role, and `execute(claims, call)` runs a call.

- A tool is one operation, named by its operation id (`{domain}_{verb}_{target}`; a name a model API would refuse raises `ToolSurfaceError` at startup). Its parameters are the operation's path and query parameters and body properties in one JSON Schema object (`additionalProperties: false`). An argument that is a `$ref` also states the type of what it points at (`"type": "object"` for an object), because some models send an object argument as a JSON string when only the `$ref` describes it.
- Never offered: the lock routes, batch, anything with no aggregate id in its path (a credential is bound to one aggregate), writes to the run and transcript collections, the runner's own verbs (`SYSTEM_VERBS`), an operation or transition the role may not run, the turn routes.
- Never in the arguments: the aggregate id (the credential fixes it; an `aggregate_id` argument is `invalid_arguments`), `op_id` (the surface sets it), and any field the role may not write (`x-roles` excludes the role) or that is derived. The route still enforces the role, so a field a model sends anyway is refused with 403 `field_not_writable`. `dry_run` and `base_version` stay.
- A call runs as the app's own route, in process (ASGI), as the credential's principal: the claims travel in a context variable that only an in-process call sets, so a network request never inherits them. Writes are attributed to the agent and the run (`actor.agent_run_id`). The `Idempotency-Key` is `{run_id}:{call_id}`: a retried call has the effect of the first and returns its stored result; the same call id with other arguments is an error result (`idempotency_mismatch`) and writes nothing more.
- Every path argument (an item id, and the turn's aggregate id) must be one plain path segment: empty, `.`, `..`, or anything holding `/` or `\`, also once percent-decoded, is refused as `invalid_arguments` before any request, and the built path must match the tool's own route template. Otherwise an id of `..` would be collapsed by the HTTP client into a different route.
- A call that cannot be run, or fails, is a `ToolResult` with `is_error`, never an exception: `unknown_tool`, `invalid_arguments`, `tool_timeout`, `tool_failed` (a bug in a route gives no detail to the model), or the route's own error envelope.
- A tool write in flight when a turn ends can still commit: the window is bounded by `tool_deadline` for inline tools and for calls over the MCP endpoint (below). A remote agent that calls the app's HTTP routes directly with its credential has no such deadline here.

### MCP endpoint

The same tools, served to a harness that runs its own tool loop (a remote plugin, `RemoteTools`). Optional: `agent_kit.mcp` needs the `agent-kit-mcp` extra (the official `mcp` SDK, `>=2.3,<3`) and nothing else in `agent_kit` imports it, so an app that does not enable MCP never loads the SDK (`tests/agent_kit/test_mcp_optional.py`). Off by default; the template does not turn it on.

*Turning it on.* The app picks a public URL and gives it to both halves: `AppToolSurface(domain, endpoint=url)` and `mount_mcp(agent_app, runner, McpSettings(public_url=url))` (call after `surface.bind`). The agent app must run its lifespan (uvicorn does by default; `mount_mcp` adds the SDK's task group to it). `McpSettings` and the surface must agree or `McpConfigError` is raised. An app that sets no endpoint behaves as before, and a remote agent then fails fast with `TurnConfigError` as it did.

*URL.* A remote turn is handed `RemoteTools(endpoint=f"{url}/{aggregate_type}/{aggregate_id}", credential)` (`remote_endpoint`). The credential port verifies a credential against an aggregate, so the aggregate is named in the path, as on every state route; a credential on another aggregate's URL is the same 401. The endpoint is streamable HTTP, stateless, JSON responses: every request stands alone, there is no session to hijack and nothing to resume. It is not part of the served OpenAPI description.

*One generator, two serialisations.* `tools/list` is `AppToolSurface.definitions(credential.role)`, which is `derive_tools`, serialised as MCP `Tool(name, description, inputSchema)` with the inline `parameters` unchanged. `tools/call` goes to `TurnRunner.run_tool(claims, call)`, the inline executor's own path after authentication, and ends in `AppToolSurface.execute`: the app's own route, in process, as the credential's principal, so writes are attributed to the agent and the run. There are no hand-written tools and no second authorization check. A result is the same `ToolResult`, as one text block of JSON (`content`) with `isError` carried over, so a refusal by a route has the same envelope (`code`, `message`, `hint`: the rule and what to do next) as inline. `unknown_tool`, `invalid_arguments`, `tool_timeout` and `tool_failed` are the same results.

*Credential.* `Authorization: Bearer <turn credential>` is checked once per HTTP request, for every method (`initialize`, `tools/list`, `tools/call`, the SDK's own housekeeping), by `TurnRunner.authenticate`, before the SDK sees the request. Missing, malformed, badly signed, expired, other-user, other-aggregate, other-run and ended-run credentials get the agent app's 401, byte for byte (`REFUSED_BODY`, `WWW-Authenticate: Bearer`, no reason: see the credential section above; the reason goes to the log); a store that does not answer in time is 503 `dependency_unavailable`. An ended run's credential is refused on its next request. A call already running when the run ends can still commit, bounded by `tool_deadline` (as inline).

*Activity and deadline.* A remote call is activity for the stall watchdog exactly as an inline one: it extends the silence limit to `tool_deadline` and renews the lock lease on entry and exit, and it is bounded by `tool_deadline` (a timeout is the same `tool_timeout` result). This is recorded in the process that owns the turn (`TurnRunner._turns`); a call that reaches another process is run but cannot keep the turn alive there, so in a fleet route MCP requests to the process that owns the run. Tool calls over MCP emit no `tool_started`/`tool_finished` events: the harness owns its loop and its plugin reports what it sees.

*Idempotency.* MCP has no call id. The JSON-RPC request id is per connection and may repeat (a stateless client can restart its ids, and two clients both start at 1), so `{run_id}:{request id}` would replay or refuse a different call. The call id is `mcp-` plus the first 32 hex characters of SHA-256 over the canonical JSON of `[request id, tool name, arguments]`, and the key is `{run_id}:{call_id}` as inline:

- the same request resent (a transport retry: same id, same call) replays the first result and writes nothing more;
- another call that reuses an id has another key: it runs, and is neither replayed nor refused;
- the same call under a new request id is a new call (two requests are two calls), as two inline call ids are;
- the one ambiguous case is a restarted id repeating the identical call within the same run: it replays. A client that cannot accept that, or that wants its own application-level retry to replay under a new request id, names the call in `params._meta["space.datacrew.domain-state/call-id"]` (`CALL_ID_META_KEY`, `[A-Za-z0-9._:-]{1,128}`, else `invalid_arguments`). A named id is used as is, so it behaves exactly like an inline `call_id`: the same id and arguments replay, the same id with other arguments is `idempotency_mismatch`.

*Hosts and origins.* DNS-rebinding protection is on. `Host` must be the public URL's host (and port if it has one) or one of `McpSettings.extra_hosts` (`host:*` allows any port); `Origin`, when sent, must be the public origin or one of `extra_origins` (a non-browser client sends none). Behind a reverse proxy that passes the public `Host` through, nothing more is needed; one that rewrites it lists the internal host. A wrong `Host` is 421, a wrong `Origin` 403. The request body is limited to `max_request_body_size` (1 MiB). Request bodies, arguments, results and the credential are never logged.

*Tested.* `tests/agent_kit/test_mcp.py` (parity of names, descriptions and schemas; a scripted remote turn; every refusal compared with the HTTP answer; idempotency retry and collision; activity and deadline; host and origin; logs) and `tests/agent_kit/test_live_mcp.py` (the SDK's real client against uvicorn).

## 7. Plugin contract suite (`agent_kit.testing`)

`make_agent_contract_tests(factory, checks=None)` (module `agent_kit.testing.pytest_plugin`, in the style of `make_conformance_tests`; the checks themselves are `agent_kit.testing.contract.CHECKS`): `factory(scenario: Scenario) -> Agent` builds the plugin against a recorded or fake endpoint behaving as the scenario says. `Scenario` has `reply`, `conversation_ref`, `tool` (inline: the backend asks for this tool call), `failure` (an `AgentErrorCode`) and `handed` (remote: the backend appends `(endpoint, credential)` for each tool endpoint it is handed). A check that does not apply to a plugin's mode is skipped. The suite checks: exactly one terminal event, last; reply deltas reassemble to the scripted reply; `Done` carries a non-empty ref that the plugin accepts on the next turn; inline plugins call the executor with the scripted name and arguments and bracket it with `tool_started`/`tool_finished` of one `call_id`, an error result gives `status="error"` and the turn continues; remote plugins hand the endpoint and credential to the harness unchanged; a backend failure becomes an `error` event with a named code; no event or repr carries the credential; closing the stream early returns promptly. `FakeAgent(script, stateful=..., tool_mode=...)` replays a scripted turn (events, `CallTool`, `Callback`, `Sleep`, `Hang`, `Raise`) in either mode and passes it (`fake_agent_factory`).

## 8. Not decided here

- Letta, Claude Code and Hermes plugin specifics: later layers. (The MCP serialisation is section 6, "MCP endpoint".)
- Credential refresh for turns longer than `credential_ttl`; a persistent index of active turns for fleet-wide `reclaim_stalled`; user-initiated cancel. Each is deferred, not forbidden.

## 9. Plugin: `openai_compatible` (inline, stateless; `agent_kit.plugins`)

A full turn against any OpenAI-compatible chat-completions endpoint (`POST {base_url}/chat/completions`, `stream: true`). `name="openai_compatible"`, `stateful=False`, `tool_mode="inline"`. It needs `httpx` (the `agent-kit` extra); no other dependency.

**Selection and discovery.** A plugin is an entry point in the group `agent_kit.agents`: a function `build(settings: Mapping) -> Agent`. `agent_kit.plugins.load_agent(settings)` builds the one `settings["plugin"]` names and passes it the other settings, so configuration chooses the agent and the app imports no plugin module. An unknown name raises `UnknownAgentError` (listing the installed ones); two packages claiming one name raise `AgentConfigError`; a settings error names the field and its error type, never the value. Settings for this plugin: `base_url`, `model` (required), `api_key` (optional), `system_prompt`, `connect_deadline` (30 s), `idle_deadline` (300 s), `keepalive_interval` (5 s), `max_tool_rounds` (12).

**The loop.** The opening request holds the optional system prompt, the transcript the turn module passes (a stateless plugin gets it; the turn module resends the stored transcript on every turn after the first), and the turn's input through `render_input`. The plugin offers `InlineTools.definitions` as function tools and relays reply text as `ReplyDelta`. For each tool call in a response it emits `tool_started`, runs `InlineTools.execute` (in the order the endpoint gave, one at a time), emits `tool_finished`, and sends every result back in the next request. Arguments that are not a JSON object are an `is_error` result (`invalid_arguments`) and never reach the executor. More than `max_tool_rounds` requests in a turn end it with `tool_loop_exceeded`. `Done.conversation_ref` is the ref passed in, else a new `conv-<hex>`.

**The credential.** The plugin holds none. It receives definitions and an executor, and given `RemoteTools` it raises `InlineToolsRequiredError` before any request rather than forward a credential. The only secret it sends is the endpoint's own `api_key`, as one bearer header.

**Deadlines.** Every request carries them: `connect_deadline` bounds sending the request and receiving the response head, and `idle_deadline` bounds the silence between two data chunks of the stream (both as httpx timeouts and as explicit asyncio timeouts, so a transport that ignores one is still bounded). There is no clock on the whole turn: a stream that keeps producing is never cut, whatever it produces. A hung endpoint ends the turn: as `turn_stalled` when the runner's `heartbeat_limit` is the shorter, which is the intended wiring and the default pairing (`heartbeat_limit` 120 s, `idle_deadline` 300 s; keep `idle_deadline` above it), else as `agent_unavailable` when `idle_deadline` passes. The head wait counts against `connect_deadline`, so an endpoint that holds its response headers until the first token (a model loading, some gateways) is failed as unavailable after it; raise `connect_deadline` for such an endpoint.

**Signs of life.** The runner counts silence as no agent event (section 4, rule 3: every event, `keepalive` included, renews the lock). Reply text is an event. A tool call arriving in fragments, reasoning-only deltas, usage chunks and any other data chunk with no reply text are not, so the plugin reports them as `keepalive`, at most one per `keepalive_interval`, which must stay well under `heartbeat_limit`. SSE comment lines (`: ...`, which gateways send while a model works) are reported the same way, because they show the connection is open; they do not reset `idle_deadline`, which counts data chunks only, so an endpoint or proxy that sends nothing but comments still ends as `agent_unavailable` after `idle_deadline`. The runner relays a `keepalive` to the stream and its subscribers like any agent event; it is never part of the reply or the stored transcript, and the HTTP stream sends it as a `keepalive` event with no `id`, so it does not move a client's `Last-Event-ID`.

**Errors** (never carrying a prompt, reply or key): 404 with `error.code` `conversation_not_found` is `conversation_not_found` (this plugin's own convention, so the contract suite can reach that code; no real endpoint has been checked for it, and none is known to send it); 408, 425, 429, 5xx, a transport failure, a timeout and a stream that ends before a `finish_reason` are `agent_unavailable`; other 4xx are `agent_rejected`; a stream the plugin cannot parse, or a reply cut off in a tool call, is `agent_failed`.

**Manual acceptance (not CI).** Nothing in the test suite calls a real endpoint. Before relying on an endpoint, run one turn by hand: build the agent with `load_agent({"plugin": "openai_compatible", "base_url": ..., "model": ..., "api_key": ...})` (take the key from your own secret store, not a file in the repository), start a turn on a scratch aggregate through the app, and check that (1) the reply streams, (2) a prompt that needs two tool calls ends `completed` and the writes read back through `GET` on the aggregate, (3) a second turn on the same conversation shows the earlier exchange in the model's answer, and (4) the endpoint's request log, if it keeps one, holds no `ak1.` token. Record the endpoint, model and date in the pull request or issue that adopts it.

## 9a. Plugin: `letta_channel` (remote, stateful; `agent_kit.plugins`, #47)

A turn run by an agent behind a channel bridge: the shared seam of a channel harness, which takes `POST {bridge_url}/turn` and answers in named server-sent events. `name="letta_channel"`, `stateful=True`, `tool_mode="remote"`. It needs `httpx` (the `agent-kit` extra) and, for the agent to reach the app, the `agent-kit-mcp` extra's endpoint on the app.

**Settings** (`load_agent({"plugin": "letta_channel", ...})`): `bridge_url`, `bridge_token_env`, `app_name` (required); `expires_in` (1800 s), `connect_deadline` (30 s), `idle_deadline` (330 s). `bridge_token_env` is the NAME of an environment variable; the plugin reads it at the start of each turn and sends it as the bearer token. A value that is not a legal variable name is refused, so a pasted token is a settings error that repeats nothing. An unset variable ends the turn as `agent_rejected` before any request.

**Request.** `{"chatId": "<app_name>.<conversation id>", "text": "<this turn's input via render_input>", "toolEndpoint": RemoteTools.endpoint, "toolCredential": <the turn credential>, "expiresIn": <expires_in>}`. Only the new input is sent, never the transcript: the agent keeps the conversation. The key has no colon because letta-code 0.34.72 normalizes the chat id its agent passes to the MessageChannel tool by dropping a `word:` prefix, which would stop the bridge finding the route; `app_name` therefore allows only letters, digits, `_` and `-`. The conversation id is the ref the turn module passes, else a new `conv-<hex>`, returned in `Done` and passed back on the next turn. `expires_in` is a setting because `RemoteTools` carries no expiry; keep it at or below the runner's `credential_ttl`. The harness is expected to hold the credential in memory for the turn only; the credential is refused by the app once the run ends whatever the harness does (section 3).

**Events.** `token` becomes `reply_delta`; `done` ends the turn with `done` (if the `done` text extends what was streamed, the rest is relayed as a last `reply_delta`; a rewrite of earlier text cannot be expressed and is dropped); `thinking`, `keepalive` and SSE comments become `keepalive` (the seam names a tool but never its outcome, so `thinking` is a sign of life, not a `tool_started`/`tool_finished` pair); an event name the plugin does not know is ignored; anything after the terminal event is ignored.

**Errors** (always a fixed message; the harness's text, a status body or a malformed frame never reach an event or exception): 401 and other 4xx and 3xx are `agent_rejected`; 409 (a turn already in flight for the chat), 408, 425, 429, 5xx, a refused connection, a timeout and a stream that ends without `done` are `agent_unavailable`; an `error` event, a 200 that is not an event stream, an unparseable or wrongly shaped frame and a frame over 1 MiB are `agent_failed`. The seam's `error` frame carries only a message, so the plugin also honours an optional `code` field from a closed set (`AgentErrorCode`); this is an extension of the seam that no bridge sends yet, and it is what lets the contract suite reach `conversation_not_found` and `tool_loop_exceeded` with a fake channel. Handing the plugin inline tools, or remote tools with no endpoint, raises `RemoteToolsRequiredError` before any request; a surface with no MCP endpoint is refused earlier, when the `TurnRunner` is built (`TurnConfigError`).

**Deadlines and cancellation.** The request and the wait for the response head are bounded by `connect_deadline`; between data frames the stream may be silent for `idle_deadline` (keepalives and comments do not reset it, matching the bridge's own idle clock; keep it above the bridge's timeout, 300 s, so the bridge's own `error` arrives first). There is no clock on the whole turn. Closing the event stream closes the HTTP response; the seam treats that hang-up as the end of the chat's pending turn. Whether the harness also aborts the agent's run is not something the seam does (it only frees the chat), and is not proven here.

**Not proven here.** Nothing in the suite talks to a real bridge or agent. Manual acceptance: with a bridge running and its bearer token in the environment variable named by `bridge_token_env`, run one turn on a scratch aggregate that makes a write through the MCP endpoint, then check that (1) the reply streams, (2) the write is attributed to the run, (3) a second turn on the same conversation shows the agent remembers the first, (4) the bridge's logs hold no `ak1.` token, and (5) the credential is refused after the turn.

## Addendum (2026-12-02)

Departures from `docs/spec.md` made while building the baseline, recorded here and not in the spec:

- **Uniform 401 for a refused credential (departure 5).** R23 answers an unauthorised caller with 404 so existence is not leaked. A turn credential is presented by an agent that already holds one, and the same refusal body for every reason (missing through `run_ended`) is the stronger choice: a probe learns nothing about which part failed, including whether the run exists or has ended. R23 still applies to user principals.
- **Replayed `start` returns the original run (B2).** Idempotency of `start` means the effect, the agent turn, happens once; the replay reports the recorded outcome.
- **Verification is bound to scope and run liveness (B1, S5).** Section 3: `verify(credential, *, aggregate, run_id=None)` plus `TurnRunner.authenticate`; the tool layer receives checked claims.
- **An end the store cannot record is a failure, not a success (N1).** If writing the run's end fails or times out twice, a turn that would have completed gets `turn_ended` with status `failed` and `error_code="turn_end_unrecorded"` (no `done` event, no conversation ref), never `completed`: the turn is over but its record still says `running`. The code replaces only a completed turn's ending: a turn that failed keeps its own error code (`agent_rejected`, `turn_lock_lost`, ...) even when its end is not recorded either. The lock is still released. The owning process refuses the run's credential until it expires; other processes refuse it as soon as the lock is free (section 3, Limit; #55). The error code `turn_end_unrecorded` is exported as `END_UNRECORDED`.
- **The end is recorded before the runner waits on the agent (N2).** Marking the turn over and recording its end no longer wait for `close_deadline`: the agent stream is cancelled, the record is written, and only then does the runner wait for a stubborn agent. Other processes refuse the credential as soon as the record is written. The only remaining gap is the span between the turn being over and its lock being released: for a stateless agent the transcript write (one `store_deadline`) and the end write (up to two attempts, each up to `store_deadline`), so at most three `store_deadline`s; for a stateful agent at most two. The owner refuses the credential throughout; other processes accept it until the lock is released, and `turn_ended` is sent only after that.
- **The time bound needs a sweep (N4).** The contract's bound on an ended-but-unrecorded run holds only when the host sweeps the aggregate with `reclaim_stalled` or starts another turn on it; otherwise it is the credential's ttl. The sweep waits for the lock, so a dead owner's window is the longer of `heartbeat_limit` and `tool_deadline`, plus the sweep interval.
- **`authenticate` has a deadline throughout (N5).** `credentials.verify` runs under `store_deadline`, so a remote signer that hangs gives `TimeoutError` (503), not a hung request.
- **A credential is refused once its lock is free, in every process (#55).** `RenewableTurnLock` gains `holder(key, *, now) -> str | None` (the token holding an unexpired lock, else None; a read, never a take). `TurnRunner.authenticate` calls it after the record check, under `store_deadline`, and refuses with `run_ended` when nobody holds the aggregate. This supersedes the cross-process bounds in the two entries above (N1, N4): an unrecorded end, or a dead owner whose lock lapsed, is refused elsewhere at once, not at the next sweep or at expiry; the sweep still fails the record. A lock backend that does not answer within `store_deadline` raises `TimeoutError`, it never accepts. `agent_kit.testing.locks.make_renewable_lock_contract_tests` is the suite a host lock runs.

## 10. Template and instantiate command (#48)

`python -m agent_kit.instantiate <directory> [--name NAME] [--domain-state REQUIREMENT]` (also the script `agent-kit-new`) copies `src/agent_kit/templates/server/` into an empty or new directory. It refuses a directory that holds anything, including a hidden entry, and checks the name and requirement before it writes the first file. The template is inside the wheel (the earlier plan of a `templates/server/` directory beside the packages would not ship); its dotfiles are stored as `gitignore` and `env.example`.

The app has one domain (`app/domain.py`), a SQLite store, the user and agent apps from `agent_kit.http`, a page that drives one turn, and tests including the conformance suite and a real-browser run against a fake OpenAI-compatible endpoint. It names no host of ours and no package index; `tests/agent_kit/test_template_hygiene.py` greps an instantiated app for that.

Decisions:

- The agent plugin is a setting (`APP_AGENT_PLUGIN`, `APP_AGENT_SETTINGS`), looked up by `load_agent`; an unknown name stops the start and lists the installed plugins. The default is `openai_compatible` at a local endpoint.
- Identity is the importable module `agent_kit.identity` (issue #89), built on crew-auth: the port `IdentityProvider.authenticate(token) -> Identity`, chosen by `APP_AUTH` from the entry-point group `agent_kit.identity`. The app carries no identity or key-set file and imports no auth library; token verification and key sets are crew-auth's. `APP_AUTH` has no default: an unset or empty value stops the start, so the development issuer is never active by accident. `local` is a development issuer (RS256, a key made at start, served as a key set that crew-auth fetches over a private loopback port; it logs a warning at start, and `/local/token` answers only a direct loopback caller whose `Host` header is `localhost`, `127.0.0.1` or `[::1]`); `crew-auth` (also selected by the earlier name `dc-auth`) verifies a real issuer's tokens.
- Identity uses no email. Scope and actor id both derive from the token's immutable user id (`sub`; for crew-auth its `user_id`), because an address can be reassigned and its next holder would inherit the earlier holder's records. A user id that is blank, not text or email-like (NFKC-normalised, so a fullwidth `@` counts) is refused with the uniform 401, an email-valued `sub` included, on purpose; a claims object with `user_id_immutable` must have it true. The local issuer's optional `tenant` claim, held to the same rules, lets several subjects share a tenancy; with `crew-auth` a credential shares a person's scope only when its `sub` equals the person's access-token `user_id`. The scope is carried by a `ScopedPrincipal` made from each request's verified token, with no shared map, so concurrent requests of one subject holding tokens for two tenants cannot cross. Read-only access: `Identity.viewer` (default False) is set by the local issuer's boolean `viewer` claim (`LocalIssuer.mint(viewer=True)`); `crew-auth` never sets it, as Grill's copy did not. `principal_dependency(..., viewer_role=None)` maps a viewer to `viewer_role` and refuses a viewer token with 403 when no role is named (it is never promoted to the person's role). `ScopeAuthorizer(read_only_roles=())` reads like any scoped principal but `can_write` is False for those roles. The per-turn credential (section 5) stays separate and bypasses the scope check because it is bound to one aggregate, user and run.
- `StartTurnRequest` accepts and ignores `base_version`, and the access check on turn start now runs before the body is validated, so a caller who may not see the aggregate gets 404 whatever the body (conformance check C08).
- Not in the template: Postgres, MCP, a remote plugin, `reclaim_stalled` at startup, deployment files.

## 11. The user's delegated token (`agent_kit.identity`, `agent_kit.port`, #90)

Every turn carries the user it runs for, whichever provider runs it. Decision record: mdrag#3176 (ADR-0056 addendum, still Proposed).

- **At sign-in** the app calls `SessionDelegations.sign_in(credential)`: crew-auth's `DelegatedTokenClient` exchanges the person's credential for a `dcd_` (actor = the app's agent, `agent_run_id` = a new id for the session), then asks mdrag who it belongs to. The session is kept by that user id; a new sign-in replaces the old. A credential mdrag resolves to no user (the anonymous `users/me` record, empty `user_id`) is `DelegationRefusedError(anonymous)`, never a session.
- **Each turn** is started with the session (`TurnRunner.start(..., delegation=session)`; the user app's `build_agent_router(..., delegations=...)` and `create_user_app(..., delegations=...)` look it up by the caller's `actor_id`). The runner takes the token first, before the aggregate's turn is taken or anything is written, and hands it to the provider as `ToolAccess.delegated_token` on both shapes. It is not on `TurnInput` (which flows into transcripts) and not in `run_turn`'s signature, so a provider that ignores it is unchanged and a new provider gets it by the same field. The plugins shipped here do not use it yet (the Letta channel is #47).
- **Refresh.** `DelegatedSession.token()` refreshes once the token has `refresh_margin` seconds left (default 120). mdrag's exchange response carries no refresh window, so the window has closed only when mdrag answers `delegated_token_refresh_expired`. The session keeps no copy of the user's credential: a token that has expired, or whose window closed, ends the session (it is dropped) and the next turn is refused with a reason (`expired`, `refresh_expired`, `refused`) for the person to sign in again. If mdrag cannot be reached the token in hand is used until it expires, then `DelegationUnavailableError`.
- **Refusals over HTTP.** No session, an expired or unrefreshable one: 401 `delegation_refused` with `reason` in the body (unlike a turn credential, the reason is the answer). It comes after the check that the caller may see the aggregate, so a stranger still gets 404. mdrag unreachable: 503.
- **The app's API accepts a `dcd_`.** `accepting_delegated_tokens(provider, client)` wraps the app's `IdentityProvider`: a bearer starting `dcd_` is resolved by `GET /api/v1/users/me` (not cached, so a revoked token stops at once) into the user's own `Identity` (their id and scope, `agent=True`), and every other token still goes to `provider`. No token, an unknown one, an anonymous answer and an expired one are 401; mdrag unreachable is 503. The run id mdrag reports is never put on the principal: a principal with an `agent_run_id` skips `ScopeAuthorizer`'s scope check, so user A's `dcd_` would read user B's data.
- **The token is a secret.** `SecretStr` throughout, `repr=False` on the fields that carry it, absent from logs, events, run records, transcripts and error text (`tests/agent_kit/test_delegated_token.py`).
- **Deadlines.** Each call to mdrag carries the client's deadline (`HTTP_TIMEOUT_SECONDS`) and runs off the event loop.

## 12. Browser sign-in (`agent_kit.signin`, #94)

- Browser sign-in is the importable module `agent_kit.signin`, separate from `agent_kit.identity` and built on it and on crew-auth. A provider is an entry point of the group `agent_kit.signin` that builds a `BrowserSignIn` (`session_identity`, `allows_cookie_write`, `routes(store)`, `production_problems`) from `SignInSettings`; `APP_SIGNIN` names one and `datacrew` ships. The app passes its own `resource` to `from_environ`: `APP_SIGNIN_RESOURCE` has no default.
- The handoff token is checked here with PyJWT pinned to RS256, not by crew-auth's `Verifier`, which refuses a bare token that is not `typ: at+jwt` on purpose (an SSO handoff shares the issuer's signing key and must not pass as an API credential). The key set is crew-auth's `JwksCache`; `CrewAuthKeys` only bounds the wait (own threads, one shared fetch, a total deadline, at most one forced refresh per interval on an unknown `kid`).
- Order of checks on the return: the state equals this browser's cookie; the token; then the single-use record. The `jti` is a one-version aggregate created through `Store.commit` with `expected_version=None`; a `VersionConflictError` means it was used. Its scope contains an `@`, which no user id can.
- `cookie_principal_dependency(provider, signin, ...)` takes the bearer path unchanged when the request has any `Authorization` header (a bad one never falls back to the cookie), and otherwise the cookie; a write on the cookie must pass `allows_cookie_write` (`Sec-Fetch-Site` / `Origin`).
- No handoff token or cookie key is logged or echoed: refusals log a short reason code, and the sign-in routes redact the `token` and `state` query values in the request scope before the response starts, which is what uvicorn's access log prints.

## 13. Grants: one owner, editors by grant (`agent_kit.grants`, #128)

Rule (app-baseline ADR 0001, addendum of 2026-12-23): a record has one owner, the person it is for. An editor steers it with its own token. An agent starts a record for a person only by also presenting that person's token, and that person becomes the owner. It needs the `agent-kit` extra and imports nothing from an app.

**The record.** The aggregate has `grants: list[Grant]` and is registered with `register_grants(aggregate)`, and the domain declares the role `owner`. A grantee is `kind` (`agent`), `grantee_id` (its immutable `actor_id`, never an email address or a blank-padded value) and `role` (`editor`). `register_grants` adds the verbs `grant_agent` and `remove_agent` (role `owner`) and two guards: only a person in the role `owner`, outside a turn, gives, changes or removes a grant, whichever route writes it (the one exception is the server's own grant at create, `ctx.server_item_ids`), and a grantee has at most one kept grant.

**Who gets in (`GrantAuthorizer`).** A person reads and writes the records of their own scope; a role in `read_only_roles` never writes. An agent reaches a record only through a kept grant on it, and never further than `ceiling(meta)` (`Access.none`, `read` or `write`) lets the owner go now. Anything else is a 404. `scope_admits_agents` says whether a matching scope also admits an agent. The system principal and the agent of a running turn (`agent_run_id` set) skip the check, so a turn finishes even if its starter has since lost its grant. Any other principal that is not a `GrantPrincipal` is refused.

**Who owns what an agent creates (`GrantCreationPolicy`).** The person whose token it presented, else the agent itself, with an editor grant for the agent in the creating commit. The agent may create only in the scope of the owner: the person whose token it presented, else itself. With `scope_admits_agents=True` it may also create in the scope its own token proves, with or without a person's token; without one, the agent is the owner.

**What the app supplies.**

- `DomainService(domain, store, GrantAuthorizer(grants_of=stored_grants(store), ceiling=..., scope_admits_agents=..., read_only_roles=[...]), creation_policy=GrantCreationPolicy())`.
- A principal dependency that returns a `GrantPrincipal` (`scope` from the verified token). When `request.state` holds `OWNER_STATE_KEY`, it refuses a caller that is not an agent (`ValidationFailedError`), runs `verified_owner(verify, token, principal.actor_id)` and sets `person_id`; `OwnerTokenRefusedError` becomes `FieldNotWritableError(field=OWNER_HEADER)`, and a provider that is unreachable becomes `DependencyUnavailableError`.
- `verify`, a `PersonVerifier` over its identity provider, returning a `Person` (`actor_id`, `scope`, `read_only`). `verified_owner` refuses a read-only token, the agent's own token and a person whose scope is not their id.
- `document_owner_header(app, create_path)`, then `app.add_middleware(OwnerTokenMiddleware, create_path=create_path)`, added last so it is outermost. The middleware takes `X-Owner-Token` out of the request and refuses it (422) on any call but that `POST`, without `Authorization`, or twice.
- For `mount_grant_routes(app, Grants(service, store, type_name, on_removal_failed=...), principal_dependency, path=..., summarize=...)`: a store that implements `GrantSearch.records_granting(type_name, grantee_id)`, and a callback that logs a grant that was not removed. It adds `GET /granted-{path}` and `POST /agent-grants/remove`.
- `GrantlessToolSurface` in place of `AppToolSurface` for the app's own agent, so it is offered no tool that writes a grant.

`tests/agent_kit/grants_app.py` is a complete example.
