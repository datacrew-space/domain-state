# __APP_PROJECT__

A domain-state server that a person and an agent edit together.
It was made by `python -m agent_kit.instantiate`. The domain is in `app/domain.py`; everything else is wiring that
you can leave alone until you need to change it.

## Run it

```sh
python -m venv .venv && . .venv/bin/activate        # on Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m pytest                                    # the app's tests, including the conformance suite
APP_AUTH=local uvicorn app.main:create_app_from_env --factory   # development sign-in; open http://127.0.0.1:8000/
```

`pip install` must be able to find `domain-state`. This app depends on it by name; if you got it from a wheel, a
checkout or your own package index, install it first, or make the dependency line in `pyproject.toml` say where it
is (`domain-state[fastapi,agent-kit] @ file:///path/to/domain_state.whl`).

`APP_AUTH` has no default: the app refuses to start until you choose an identity provider, so the development issuer
(`local`) is never active by accident, and it logs a warning when it is. With that set, the app uses a SQLite file
(`app.db`) and the `openai_compatible` agent pointed at `http://127.0.0.1:11434/v1`. A turn fails with a clear error until an endpoint is listening there; set
`APP_AGENT_PLUGIN=echo` to try the app with no model at all.

## Settings

Everything is configuration, read once at start from `APP_*` environment variables (`env.example` lists them).

| Variable | Meaning |
| --- | --- |
| `APP_DATABASE` | SQLite file path, or `:memory:` |
| `APP_AGENT_PLUGIN` | Which agent plugin runs turns: `openai_compatible` (default) or `echo`, or any installed plugin |
| `APP_AGENT_SETTINGS` | That plugin's other settings, as one JSON object |
| `APP_AGENT_API_KEY` | The endpoint's key, if it needs one |
| `APP_AUTH` | Identity provider, required: `local` (development only) or `crew-auth` |
| `APP_AUTH_AUDIENCE`, `APP_AUTH_ISSUER`, `APP_AUTH_JWKS_URL` | For providers that verify a real issuer's tokens |
| `APP_TURN_KEY` | Signs the per-turn credential; 32 characters or more |
| `APP_SIGNIN` and `APP_SIGNIN_*` | Browser sign-in, optional (see Browser sign-in below) |

### Choosing the agent

The agent is a plugin chosen by name: `APP_AGENT_PLUGIN=openai_compatible` talks to any OpenAI-compatible
chat-completions endpoint (`APP_AGENT_SETTINGS={"base_url": "...", "model": "..."}`); `APP_AGENT_PLUGIN=echo` is an
offline agent that repeats the message. Another plugin is one more entry point in the group `agent_kit.agents` (see
`app/echo_agent.py` for the smallest one). Nothing in `app/` changes when you choose another. An unknown name stops
the start with the list of installed plugins.

### Browser sign-in

A person can also sign in from the browser. That is not code in this app either: `agent_kit.signin` carries the whole
flow (`/auth/datacrew/start`, the return at `/auth/datacrew`, `/auth/signout`, `/auth/session`), and `app/main.py` only
hands it the settings. Set `APP_SIGNIN=datacrew` with `APP_SIGNIN_ISSUER`, `APP_SIGNIN_JWKS_URL`,
`APP_SIGNIN_SSO_URL`, `APP_SIGNIN_AUDIENCE` (this app's own origin) and `APP_SIGNIN_COOKIE_KEY` (see `env.example`).
`APP_SIGNIN_RESOURCE` defaults to this app's name. The handoff token is single use, recorded in the same store as
your data; the session is an absolute 12 hours at most. A bearer token always wins over the cookie, and a write made
with the cookie must come from this site's own pages. Another provider is one more entry point in the group
`agent_kit.signin`.

### Identity

Sign-in is not code in this app. `app/main.py` imports it from `agent_kit.identity`, which is built on the
`crew-auth` package: crew-auth verifies the token (signature, issuer, audience, expiry, key set), and the module maps
what it verified to who is calling. There is no identity or key-set file in `app/` to keep in step with anyone. A
provider is registered in the entry-point group `agent_kit.identity`, and `APP_AUTH` names the one to use.

* `local` is a development issuer inside the app: it signs RS256 tokens with a key made at start and
  publishes the public key as a key set, so there is no account to make. `POST /local/token` hands a token to a caller
  on this machine and refuses anyone else, including a request whose `Host` header is not `localhost`, `127.0.0.1`
  or `[::1]` (a page on another name that resolves here, DNS rebinding). It is for development and tests, not for a deployment that other people
  can reach.
* `crew-auth` verifies tokens issued for your deployment. Set `APP_AUTH=crew-auth`, `APP_AUTH_AUDIENCE`, and either
  `APP_AUTH_ISSUER` with `APP_AUTH_JWKS_URL` or neither (to trust the DataCrew issuer).

A caller's tenancy (`scope`) and the id its writes are attributed to both come from the token's immutable user id
(`sub`), never from an email address: an address can be reassigned, and its next holder would otherwise see the
previous holder's records. Nothing reads an `email` claim. A user id that is blank, not text or email-like (an `@`
after Unicode NFKC normalisation, so a fullwidth `@` counts) is refused with the same 401 as any bad token. That
includes a credential whose `sub` is an email address: it is refused on purpose, so such an issuer must issue
immutable ids to use this app. With `crew-auth`, the claims must say the user id is immutable (`user_id_immutable`). Scope comes
from the verified token of each request and travels with that request's principal, so one subject holding tokens for
two tenants gets the right tenant's data on every request. Two credentials share a scope only when their ids are
the same: with `crew-auth`, a credential made for a person shares that person's scope only if its `sub` equals the
person's access-token `user_id` (a credential whose `sub` is an email is refused); with the local issuer, subjects
share a tenancy through the optional `tenant` claim, held to the same rules. Without either, the scope is the
subject. The credential an agent runs
under for one turn is separate: the app makes it, signs it with `APP_TURN_KEY` and it reaches one record for the
length of the turn.

## Tests

`python -m pytest` runs offline. `tests/test_conformance.py` is domain-state's conformance suite against the real
app. `tests/test_browser.py` drives the page in a real browser when Playwright and a browser are installed
(`pip install -e ".[browser]"` then `playwright install chromium`) and is skipped otherwise.

## Deploying

This app ships no deployment files: where it runs is your decision. Run `uvicorn app.main:create_app_from_env
--factory` behind whatever you use, with `APP_*` set as environment variables. The store is SQLite (one process);
for another store, add a function next to `open_store` in `app/main.py`.
