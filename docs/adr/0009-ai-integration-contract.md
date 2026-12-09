# 0009. The kori ↔ kori-ai integration contract

- Status: Proposed
- Date: 2026-12-09
- Refs: S1 · https://trello.com/c/6krJKrQP (unblocks M3-01, M3-02 and M3-06). The card's text says
  "ADR-0007"; that number is taken by budgets, so this is 0009 (see the owner's note on the card).
  Builds on [ADR-0003](0003-two-repo-split.md), [ADR-0004](0004-money-and-dates.md) and
  [ADR-0006](0006-background-jobs.md).

## Context

M3 builds the seams that M4–M8 (the owner's AI work) fill in. Getting auth, transport and data
ownership wrong would force a redesign later, so they are fixed here. Constraints:

- The AI must never exceed the user's permissions.
- Writes are proposals the user confirms in the UI (AGENTS.md).
- $0 hosting ([ADR-0005](0005-hosting.md)), and everything runs locally with Compose.

The owner answered several of the spike's questions on 2026-12-08 (recorded on the M3 card
https://trello.com/c/D6d5pMog and in the project brief). This ADR records those answers with their
reasons. It does not reopen them.

## Decision

### Three flows

```mermaid
sequenceDiagram
  autonumber
  participant B as Browser
  participant K as kori
  participant A as kori-ai
  Note over B,A: Ask: "how much on food last month?"
  B->>K: POST /api/v1/ai/chat (session cookie)
  K->>K: mint kai_ token (read-only, 5 min)
  K->>A: POST /v1/chat (service token, X-Kori-User-Token, X-Request-ID)
  A->>K: GET /api/v1/reports/spending (Bearer kai_...)
  K-->>A: spending report
  A-->>K: SSE delta, delta, done
  K-->>B: SSE delta, delta, done
```

```mermaid
sequenceDiagram
  autonumber
  participant B as Browser
  participant K as kori
  participant A as kori-ai
  Note over B,A: Act: "add 500 lunch" -> proposal -> confirm -> write
  B->>K: POST /api/v1/ai/parse {text}
  K->>A: POST /v1/parse (service token, user token)
  A-->>K: ProposedTransaction + summary
  K-->>B: proposal event
  B->>B: user reviews and confirms
  B->>K: POST /api/v1/transactions {origin: "ai"}
  K->>K: saved with source = ai
```

```mermaid
sequenceDiagram
  autonumber
  participant K as kori
  participant A as kori-ai
  Note over K,A: Background: transaction created -> categorize
  K->>K: create transaction (line = fallback category, category_source = default)
  K->>A: POST /v1/categorize (short timeout)
  A-->>K: category_id + confidence
  K->>K: apply only if confidence >= 0.7 and line is still "default"
  K->>K: category_source = ai
  Note over K: on failure the tick retries (ADR-0006)
```

### 1. Auth on behalf of the user (Q2)

- **Token for kori-ai → kori:** an **opaque token stored hashed** (SHA-256, like sessions), prefixed
  `kai_`, with a 5-minute expiry (`KORI_AI_TOKEN_TTL_SECONDS`) and **read-only** scope: GET and HEAD
  only, any other method is 403. It is tied to the session (`ON DELETE CASCADE`), so logging out
  revokes it, and the tick purges expired tokens. kori mints one per AI request (M3-02).
- **kori → kori-ai (service auth):** `Authorization: Bearer <KORI_AI_SERVICE_TOKEN>`, a shared secret
  of at least 32 characters, compared in constant time, plus `X-Request-ID`. The user's token travels
  in `X-Kori-User-Token`. kori-ai sends it back to kori as `Authorization: Bearer kai_…`.
- **Why opaque, not a signed JWT:** kori already looks up sessions in its DB on every request, so
  revocation on logout is one row delete. A JWT would need a denylist to match that, and a leaked one
  would stay valid until expiry. A 5-minute opaque token costs one indexed lookup.
- **Why read-only:** every write is a proposal confirmed in the UI and applied by the browser through
  kori's normal endpoints. The AI therefore never needs write access, and a leaked or injected token
  cannot change data.
- **No token is ever logged or stored by kori-ai.**

### 2. Browser path (Q3)

The browser talks only to kori's `/api/v1/ai/*` proxy, as ADR-0003 says. One origin, no CORS, and the
session cookie stays the only credential the browser holds. kori-ai is never reachable from the
browser.

### 3. Transport (Q4): HTTP/JSON with SSE, confirmed

Events on a streamed reply: `delta {text}`, `proposal {action}`, `done {}`, `error {title, detail}`.

A framing measurement on one 27-event reply (285 bytes of text; the script is the arithmetic in the
table notes):

| Transport | Bytes on the wire for the reply | Browser can use it directly | Free-tier hosting | Debuggable with curl and LLM tracing |
|---|---|---|---|---|
| **HTTP/JSON + SSE** | 1,176 | Yes (`fetch` stream) | Works everywhere on HTTP/1.1 | Yes |
| WebSocket (JSON text frames) | 1,122 | Yes | Needs upgrade and idle-timeout handling | Harder |
| gRPC server streaming (protobuf) | about 717 | **No**, needs gRPC-web or a conversion to SSE in kori anyway | HTTP/2 support differs by host | Needs extra tooling |

Notes: the byte counts are framing arithmetic (SSE `event:` and `data:` lines; WebSocket 2-byte frame
headers; gRPC 5-byte message prefix, protobuf field header and a 9-byte HTTP/2 DATA header). They are
**not** a network benchmark. The differences are under 500 bytes for a whole reply, while the reply
waits on an LLM for hundreds of milliseconds to seconds, so overhead does not decide this. What decides
it is that kori would still convert gRPC to SSE for the browser, and that two contracts (protobuf plus
OpenAPI) would be needed. **SSE is kept; this confirms ADR-0003.** M10 revisits gRPC if a
high-volume internal hop appears.

### 4. Proposed actions

A union discriminated on `kind`. M3 has only `create_transaction`: a `ProposedTransaction` plus a
one-line `summary`. Confirming a proposal is a normal `POST /api/v1/transactions` with
`origin: "ai"`, saved as `source = ai`. Money is a decimal string in taka (ADR-0004). Proposals are
not stored by kori-ai, and kori applies nothing until the browser confirms.

### 5. Background categorization

Applied automatically, but **only** to lines left as "Let Kori choose" (`category_source = default` on
the user's fallback category). kori calls kori-ai right after create under a short timeout, and the
tick retries failures (ADR-0006). An answer is applied at confidence 0.7 or higher
(`KORI_AI_CATEGORIZE_MIN_CONFIDENCE`). A category the user picked is never changed, and the user can
Keep or Undo (M3-13).

### 6. Embeddings and agent state (Q5)

They live in a **`kori_ai` schema in the same Postgres**, with **its own DB role** that cannot read
kori's tables. M5 creates it, and M6's checkpoints go there too. Nothing is stored in M3.
Alternatives: pgvector inside kori's own schema (the AI role could then read financial tables), or a
separate database (a second free-tier database to host and back up for one user).

### 7. Tool surface and versioning

- **Tools (read-only `kai_` calls to kori):**
  - `GET /api/v1/auth/me`
  - `GET /api/v1/categories`, `/payment-methods`, `/tags`
  - `GET /api/v1/transactions` and `/transactions/{id}`
  - `GET /api/v1/budgets`
  - `GET /api/v1/reports/spending`, `/reports/trend`, `/reports/budget-status`
  - `GET /api/v1/recurring-rules`
- **Not tools:** every POST, PUT, PATCH and DELETE (the token cannot call them), and
  `/transactions/export.csv`.
- **Versioning:** kori-ai generates a typed Python client from kori's committed `openapi.json`,
  pinned to a kori commit (`KORI_OPENAPI_REF`). CI regenerates it and fails on drift (M3-01).

### 8. kori-ai routes

| Route | Purpose | Card |
|---|---|---|
| `POST /v1/parse` | text to a proposed transaction (exists since M1-03) | M3-06 |
| `POST /v1/chat` | streamed answer over SSE | M3-03 |
| `POST /v1/categorize` | transaction line to category + confidence | M3-04 |
| `POST /v1/insights` | generate insights | M3-04 |

All routes under `/v1` need the service token, and `/healthz` does not. Errors are
`application/problem+json` with `request_id`, the same shape as kori.
The pydantic contract models and stubs are written by M3-03 and M3-04. **This spike adds no code to
kori-ai**, so those cards define them once, following this ADR.

## Threat model

| Threat | Mitigation |
|---|---|
| **Prompt injection through a transaction note or merchant** | The model's tools are read-only, so injected text cannot write or delete. Its output is only a proposal, shown in full to the user before anything is saved. kori validates a confirmed proposal like any other POST |
| **Token leakage** | The `kai_` token lives 5 minutes, is read-only, and dies on logout. Only its hash is stored. Neither token is logged by either service (M3-01 tests the logs). The service token is a secret in the deployment, compared in constant time, and is rotated by redeploying both services |
| **Proposal replay** | A proposal is not a capability: confirming creates a transaction through the normal endpoint with the user's session and CSRF protection. Replaying it creates a transaction the user made themselves, no different from submitting the form twice. kori-ai holds no state that a replay could reuse |
| **Calling kori-ai without kori** | The service token is required on every `/v1` route. Unset outside production only, so `make dev` works |
| **Cross-user access** | The `kai_` token maps to one session and one user, and kori's service layer filters by `user.id`. Another user's resource is still a 404 |
| **Data sent to an LLM provider** | Out of scope here; S5 sets the provider, the spending cap and the redaction policy before M4 |

## Consequences

- The AI can never exceed the user's permissions, and a compromised kori-ai can only read one user's
  data for 5 minutes at a time.
- Every kori-ai feature that needs data is a typed, read-only call into kori, so kori's API is the
  tool surface. New read endpoints become tools without a new contract.
- Features that apply a change need two PRs, one per repo (as ADR-0003 accepted).
- Not verified: the byte counts above are arithmetic, and no network or hosting test was run for
  WebSocket or gRPC. The decision does not depend on them.
- If the spike's kori-ai OpenAPI stubs are wanted before M3-03, that is a separate small card.
