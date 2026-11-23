# Emagr

Standalone visual workspace for human/agent image review. Two implementations
currently coexist in this repository:

- `server.py` + `workspace.html` — the original single-file reference prototype
  (kept intact so its 9 tests still pass and its JSON data is not touched).
- `emagr/` — the new package: SQLite persistence, transactional job leases,
  real image validation, scoped authorization, durable events and SSE.

The new package is the direction of the project. The prototype remains for
reference only; do not expose either implementation directly to a network.

## Run the new service

Python 3.11+ and Pillow are required.

```bash
python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install -e .
emagr serve            # persistent local workspace
emagr dev              # same, plus frontend-change events
emagr doctor           # environment/schema/permission checks (never prints secrets)
emagr migrate          # one-way JSON -> SQLite importer; originals are preserved
emagr test             # run the full test suite
```

The service binds to `127.0.0.1:8769` by default and stores state in
`./data/emagr.sqlite3` with content-addressed blobs under `./data/blobs/`.
Configuration comes from environment variables (`EMAGR_DATA_DIR`, `EMAGR_PORT`,
`EMAGR_PROVIDER`, `EMAGR_ALLOWED_HOSTS`, `EMAGR_ALLOWED_ORIGINS`,
`EMAGR_PROVIDER_TIMEOUT`, etc.). The provider is `cloudflare` by default;
`EMAGR_PROVIDER=mock` runs an explicitly simulated provider for offline tests,
and `IMAGE_ADAPTER_URL` + `EMAGR_PROVIDER=http` targets a generic adapter.

Cloudflare credentials are read **only** from `CLOUDFLARE_ACCOUNT_ID` and
`CLOUDFLARE_API_TOKEN` in the environment. Emagr never reads credential files
from your home directory by default. An explicit opt-in,
`EMAGR_CF_CREDENTIALS_FILE=/path/to/file`, makes the provider parse that file at
runtime; parsed values are never logged, printed, stored in metadata, or
included in error messages.

## Security model

- Host allowlist, `application/json` enforcement on all mutations and a strict
  Origin check on browser requests. A cross-origin `text/plain` POST is rejected
  before any state change.
- Browser writes require a double-submit CSRF token (`X-CSRF-Token` matching the
  `emagr_csrf` cookie issued on `GET /`).
- Agent writes use a separate scoped bearer credential and cannot approve,
  reject or restore revisions. Admin credentials are separate again.
- Request size limits, real Pillow decode with pixel/dimension caps and EXIF
  normalization, canonical content hashes, and a conservative CSP.
- Mask geometry is stored in normalized source coordinates; mask binaries are
  blobs referenced by ID, never embedded in metadata responses.

Dev credentials are generated into `data/tokens.json` with mode `0600` on first
run. Override them with `EMAGR_AGENT_TOKEN` / `EMAGR_ADMIN_TOKEN`.

## Architecture

```
api/       HTTP handlers, scoped auth, durable SSE event fan-out, services
core/      image/mask validation, revision rules, typed errors
storage/   SQLite (WAL, foreign keys, busy timeout), blobs, legacy importer
jobs/      lease-backed coordinator and restartable background worker
providers/ capability contract, Cloudflare crop-based editor, HTTP, mock
```

State transitions use `BEGIN IMMEDIATE` SQLite transactions. A partial unique
index permits only one active edit per artifact, so two submissions against the
same revision cannot both be accepted — the second gets HTTP 409 `job_conflict`.
Provider I/O never runs under a process lock; in-flight work is leased, renewed
and reconciled on restart rather than blindly replayed.

## API summary

```
GET  /healthz  /readyz  /v1/config  /v1/providers
GET  /v1/artifacts                     POST /v1/artifacts/import
POST /v1/artifacts/generate            GET  /v1/artifacts/{id}
GET  /v1/artifacts/{id}/revisions      GET  /v1/artifacts/{id}/revisions/{n}
GET  /v1/artifacts/{id}/annotations    POST /v1/artifacts/{id}/annotations
POST /v1/artifacts/{id}/submissions    GET  /v1/jobs  /v1/jobs/{id}
POST /v1/jobs/{id}/claim|renew|release|cancel|publish
GET  /v1/jobs/{id}/events              GET  /v1/events/stream  (SSE)
POST /v1/revisions/{id}/accept|reject|restore
```

Legacy `/v1/images/*` and `/v1/submissions` paths are aliased for compatibility.

## Browser workspace

`emagr/web/` is the maintained frontend: `index.html`, `styles/app.css` and
small ES modules under `src/` (api, events, state, canvas, annotations,
revisions, queue, app). It is served from `/` with hashed-free immutable names
under `/web/...`. EventSource is the primary update channel, with automatic
reconnect via `Last-Event-ID`, resync handling and a polling fallback only after
two stream failures. `emagr dev` emits `frontend.changed`, which reloads the
browser.

The canvas keeps every mask in source-image pixels; zoom, pan, fit and CSS sizing
only change the view transform. Point, rectangle, brush, eraser and lasso
selection, undo/redo, keyboard shortcuts, pointer/touch input, draft recovery,
saved-annotation overlays and a revision timeline with accept/reject/restore/
branch/compare are implemented. A background revision update never silently
replaces an active selection: a banner offers switch or compare instead.

The legacy `workspace.html` is left in place for the original prototype, but
the new service no longer serves it by default.

## Corrections from review

- Multi-annotation batches now persist per-annotation checkpoints. Recovery
  completes a job only for a contiguous sequence covering every annotation;
  partial work is retried or fails as `partial_batch` with output preserved.
- Every claim carries a monotonically increasing fencing token. Candidate
  creation, checkpoint updates, agent publication and job completion are fenced
  atomic transactions; a wrong owner or expired lease creates zero revisions.
  Concurrent `/process` calls start exactly one worker and return current status.
- SSE clients track the highest processed sequence and reconnect with
  `?after=<seq>`, deduplicate by sequence, and resync on gaps. A full subscriber
  queue flags a dedicated out-of-band resync marker instead of dropping it.
- Accept/restore are single atomic operations. Accepted revisions are immutable;
  restoring moves only the artifact pointer, never a revision's status.
- Hermes plugins and `hermes_tool.py` use `EMAGR_AGENT_TOKEN` bearer credentials,
  the `/v1/artifacts` and `/v1/jobs` endpoints, and no longer call the removed
  ack endpoint. Notification receipt is explicitly not a completion receipt.
- Doctor reports credential presence and access verification as informational;
  it no longer fails merely because Cloudflare credentials are absent.
- Bounded mask deltas replace full-canvas RGBA undo snapshots; drafts are keyed
  per artifact and revision. SSE bursts are coalesced and stale async responses
  are discarded.
- An explicit `branch_head_revision_id` makes candidates editable: annotations
  and jobs may target the accepted revision or the active branch head, branch
  jobs advance the head without moving acceptance, and accepting/rejecting or
  restoring closes the branch.

## Second review corrections

- Branch head changes are compare-and-swap in one SQLite transaction. A branch
  is refused while a job is active unless `force` and `fork_owner` explicitly
  request an independent fork. An in-flight job whose head changed preserves
  its candidate and completes with `error_code=branch_conflict` and a
  `job.conflicted` event; it never replaces the newer head.
- `/v1/revisions/{id}/branch` is human-only. Agent tokens receive HTTP 403 with
  no metadata change, matching accept/reject/restore.
- Hermes image tools use bearer credentials and no ack endpoint. The feedback
  plugin manifest declares all seven registered tools; both plugins pass
  `hermes plugins validate` and `image-primitive` passes `plugins doctor --ci`,
  and both are installed and enabled via `~/.hermes/plugins`. A live Hermes
  session discovered and executed `image_review_queue`.
- Reference-image inputs now have an explicit deny-by-default policy:
  `EMAGR_ALLOWED_IMAGE_ROOTS` for local files and
  `EMAGR_ALLOWED_REFERENCE_HOSTS` for HTTPS hosts.

## Third review corrections

- Human authority now requires a server-issued session created by `GET /`.
  The readable CSRF cookie is bound to that HttpOnly session; fabricated
  cookie/header pairs, anonymous sensitive reads and revoked sessions are
  rejected. Sensitive reads, SSE and mutations all authenticate.
- Agent identity comes from the bearer credential (`EMAGR_AGENT_TOKENS` maps
  distinct tokens to agent IDs, or `EMAGR_AGENT_ID` names a shared token).
  `X-Agent-Id` is ignored. Assigned jobs are claimed only by that agent inside
  the transaction. `EMAGR_AGENT_TOKEN_FILE` supplies a scoped token from a
  protected file for supervised deployments.
- Lease expiry and fencing tokens are mandatory for completion, failure,
  release and agent publication. Agent-published output is checked for mask
  preservation, source-revision lineage and branch-head CAS in one transaction.
- Branch creation inserts the candidate and CASes the head in one transaction;
  `expected_head` is required and `force` must be a real boolean. Review
  accept/reject/restore transitions are single transactions.
- SSE replay emits a resync marker when the replay limit truncates the backlog.
  `job.conflicted` is registered in the browser, conflicted jobs show a
  "Review detached candidate" action, and Hermes wait results carry the
  conflict note.
- HTTPS reference images reject redirects and internal/reserved addresses in
  addition to the explicit host allowlist.
- Added `packaging/emagr.service` and a Git repository with a `.gitignore`
  that excludes credentials and runtime data.

## Fourth review corrections

- `GET /` no longer grants human authority. The browser shows an owner-pairing
  form; `POST /v1/session` requires the owner credential (`EMAGR_OWNER_TOKEN` /
  `EMAGR_OWNER_TOKEN_FILE`, defaulting to the admin token) before issuing a
  server-side session. `GET /v1/session` reports pairing state. An explicit
  `EMAGR_TRUST_LOCALHOST=1` opt-in restores the old auto-session behaviour for
  isolated local use only.
- Hermes image generation now uses one authenticated client for JSON and binary
  revision downloads, validates that the download path is a relative Emagr
  artifact path, and enforces MIME/size limits. An installed-provider integration
  test generates through the mock backend and decodes the saved image.
- Both Hermes adapters accept `EMAGR_AGENT_TOKEN_FILE` with a permission check;
  group/world-readable token files are rejected.
- Multi-annotation agent publishing validates one union of the permitted masks,
  so a change inside any selected region is valid and changes outside all
  regions are rejected.
- `packaging/emagr.service` no longer conflicts with the writable default data
  directory. A mode-0600 agent token file exists at
  `~/.config/emagr/agent_token`; the unit and gateway are not auto-enabled.

## Fifth review corrections

- All token-bearing clients (both Hermes plugins and `hermes_tool.py`) use a
  no-redirect opener and reject unexpected 30x responses. A two-server local
  regression test asserts a redirected endpoint never receives the bearer token.
- `EMAGR_ADMIN_TOKEN` is computed once and used as the default owner token;
  explicit `EMAGR_OWNER_TOKEN`/`EMAGR_OWNER_TOKEN_FILE` overrides still win.
- `EMAGR_TRUST_LOCALHOST=1` now fails startup on a non-loopback listener and
  requires a loopback peer before auto-issuing a session. A local reverse proxy
  can still defeat the peer check; do not expose that mode.

## Verification status

`python3 -m unittest discover -s tests -t .` — 96 tests pass, covering real PNG
decode, truncation/decompression limits, cross-origin rejection, Host/Content-Type/
CSRF checks, agent scope isolation, the two-submission race, lease exclusivity,
restart recovery, outside-mask pixel preservation, accept/reject/restore, SSE
delivery and reconnect replay, and responsive reads during a stalled provider.
The original 9 prototype tests also pass.

A live credential-backed Cloudflare generation was attempted with the opt-in
credential loader. The request reached the Workers AI endpoint but Cloudflare
returned HTTP 401 `Authentication error` (error code 10000). Follow-up
diagnostics showed `GET /accounts/{id}` returning HTTP 403 code 9109
`Invalid access token` and `/ai/models` returning HTTP 404 code 10001
`Unable to authenticate request`. The token itself is invalid or not associated
with the account; this is not a Workers-AI permission-scope issue Emagr can fix.
No live generation result can be claimed until a valid token is supplied.
Browser interaction and a full
Hermes CLI → Emagr → browser → Hermes CLI workflow were verified against a live
`emagr serve` process (generation, annotation, submission, candidate creation,
job readback through the authenticated CLI, human acceptance and durable
re-inspection). Branch-then-annotate-then-accept was also exercised in the
browser with the accepted revision unchanged until the human accepted. A real
Hermes gateway session discovered and executed `image_review_queue`; the tool
returned the plugin's own missing-token error because the gateway process does
not inherit the CLI shell's `EMAGR_AGENT_TOKEN`. Authenticated CLI and unit-level
adapter execution are verified; gateway-side token injection remains a Hermes
environment configuration matter.
