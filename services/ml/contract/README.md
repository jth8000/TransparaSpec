# Contract fixtures

Example requests and responses for the ML service's HTTP API
(`tspec_ml/schemas.py`). The service's tests check that each one parses
against its schema. Phoenix's client tests (Phase 1b, M3) decode the same
files, so a change to either side that breaks the other fails a test.

`health.response.json` is `GET /health`, which needs no secret: the model ids and versions the service would use now, which Phoenix's backfill compares with what's stored.

Real responses carry about 350 topics per modality and 768-dimensional
embeddings; these are trimmed to stay readable.

Errors are `{"error": code, "detail": text}` (`detail` is optional).
`detail` names fields, hosts and stages, never what the request carried:
an `invalid_request` lists the fields and the kind of problem, not their
values. A 503 `busy` carries `Retry-After`.

`errors.json` lists every code with its status. Phoenix acts on the code
(`TSpec.ML`), and its tests check it knows each one:
- **A verdict on the media** is permanent: the job gives up and the code is
  stored with the video. `unsupported_media`, `media_too_large`,
  `media_decode_failed`, `media_tool_crashed`, `no_video` (422); for a
  score, `frame_model_mismatch` (409) queues a new extraction instead.
- **A failure on this input** may pass, so it's an attempt:
  `media_tool_killed`, `internal` (500), `media_not_found` (502: the media
  host answered 404 or 410, which can be a CDN that hasn't caught up yet),
  `deadline_exceeded` (504).
- **Not about the item at all**, so the job waits it out without using up
  an attempt: `busy` (503), `media_fetch_failed` (502: the media host is
  down, overloaded or refusing us), and the deployment's own problems:
  `media_url_not_allowed` (400), `unauthorized` (401), `request_too_large`
  (413: the body is capped in bytes, far above what Phoenix sends, since
  each text is cut before it's embedded), `invalid_request` (422: Phoenix
  validates what it sends, so this means a version skew). So does any
  status without one of these codes, such as a proxy's 502.

ffmpeg killed by a signal from outside (`media_tool_killed`: the CPU
backstop, the OOM killer, an operator) is retryable. ffmpeg crashing
(`media_tool_crashed`: SIGSEGV, SIGBUS, SIGABRT, SIGFPE, SIGILL) is not: it
would crash again on the same input. A spike of crashes points at ffmpeg
rather than the media.
