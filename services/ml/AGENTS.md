# services/ml

The ML service (ADR 0003, amended for Phase 1b). The project-wide rules are in the root `AGENTS.md`; the review packet's page for this service is `docs/review/ml-service.md`.

## Commands
- `make ml-setup`, `make ml` (port 8000, fake models), `make test-ml` (ruff, then pytest; fakes only).
- Real models: `make ml-models` (installs the `models` group and fetches the pinned files, about 1.9 GB), `make ml-real` (the service with them), `make test-ml-models` (the tests in `tests/models/`), `make ml-smoke FILE=<video or directory> [OUT=results.jsonl]` (the pipeline on local videos, with timings).
- Run `uv` with `PYTHONPATH` unset (`env -u PYTHONPATH uv …`, as the Makefile does). This machine has ROS installed, whose `PYTHONPATH` loads its pytest plugins and fails the run with `No module named 'yaml'`.
- `uv add <pkg>` / `uv add --group dev <pkg>` / `uv add --group models <pkg>` to add dependencies; commit `uv.lock`. `uv lock` checks every package has wheels for Linux x86_64 and aarch64; don't add one that doesn't.

## Rules
- **Work endpoints are plain `def`, never `async def`.** FastAPI runs them in its thread pool, so the event loop stays free for `/health` and for refusing a second request (I36). An `async def` doing CPU work would block both.
- **One uvicorn worker.** The one-request-at-a-time lock lives in the process.
- **Every fetch goes through `Fetcher.get`** (I37). Never give ffmpeg a URL, and never let an HTTP client follow redirects by itself.
- **ffmpeg and ffprobe run through `media.ffmpeg.Runner`**, which wraps them in `prlimit` and passes `-protocol_whitelist file` and an explicit input format (I38). Don't use `subprocess` with `preexec_fn`: it can deadlock in a threaded process.
- **Never log captions, transcripts or embeddings.** Log content ids, stages and timings.
- **Errors map to statuses in `main.ERRORS`:** a 4xx is permanent for that input, a 5xx retryable. Pick deliberately; Phoenix's jobs act on the difference. A limit or a kill is never the input's fault: a tool killed by a signal is `MediaToolKilled` (500), not `MediaDecodeFailed` (422). A crash is the exception (`CRASH_SIGNALS`: SIGSEGV, SIGBUS, SIGABRT, SIGFPE, SIGILL): it repeats on every retry, so it's `MediaToolCrashed` (422).
- **Error bodies never carry request values.** `invalid_request` names fields and error types only; Pydantic's own errors include the input, which may be a caption.
- **No character limits on text fields.** Phoenix counts graphemes, which can be many code points each. The request is capped in bytes (`BodyLimit`), and texts are cut before embedding.
- **CPU time adds up across threads.** A `prlimit --cpu` (or any CPU budget) equal to wall-clock seconds kills a multi-threaded ffmpeg early. The wall-clock timeout enforces the deadline; the CPU limit is the time left times the usable CPUs.
- **`taxonomy.json` is generated** (`mix tspec.export_taxonomy`); edit `prompts.json` instead. Topics with `model: false` are never scored.
- **Models come only from `models.json`, loaded in `backends/real.py`.** To change one, run `python -m tspec_ml.models pin …` (it writes the entry from the Hub's metadata) and review the diff. Weights are safetensors or CTranslate2: never `torch.load`, never a pickle (`.bin`, `.pt`, `.pth`, `.pkl`), never `trust_remote_code=True`, always `local_files_only=True` (I39, U16).
- **Bump a model's tag in `ADAPTERS` (`backends/real.py`)** whenever its outputs change while its weights don't: how it's used (a prefix, pooling, the windows, image handling), or a new version of a library that runs it. The tag is part of the model's id, so old and new outputs are never compared. Bump only the models whose outputs moved: a new SigLIP id means re-extracting every video, while text is re-scored cheaply. Prompt wording and image templates live in `prompts.json` instead, versioned by `prompts_version`.
- **An update to the model stack** (torch, transformers, tokenizers, sentencepiece, safetensors, Pillow, numpy, CTranslate2, faster-whisper, onnxruntime; Dependabot's `model-stack` group) merges only when the `ML models` workflow is green: it runs the real-model tests on x86_64 and aarch64 for any change under `services/ml`. If the golden test (`tests/models/test_golden.py`) fails, the outputs moved. Bump the tags of the models it names, then rewrite the golden file with `TSPEC_ML_WRITE_GOLDEN=1 make test-ml-models` on the machine that wrote it (its `made_with.cpu`), in the same PR. A failure that blames another CPU isn't an upgrade: don't bump a tag for it.
- **Give the transcriber samples, not files.** faster-whisper decodes a path with libav, in this process and outside `prlimit`; `real.read_wav` reads the PCM ffmpeg wrote.
- **torch and transformers stay out of everything but `backends/real.py`**, imported inside functions: tests and CI don't install the `models` group.
- **The contract** is `tspec_ml/schemas.py`, with examples in `contract/`. Change both together; Phoenix's tests read the same files.
- **Tests:** the real-model tests in `tests/models/` are marked `models` and run only with `-m models`; their fixtures (public-domain photos and speech) are listed in `tests/models/fixtures/README.md`. Media fixtures are generated with ffmpeg in `tests/conftest.py`, and served through `httpx.MockTransport`, so tests never touch the network. A test that needs a request genuinely in progress uses a real uvicorn server and a backend that waits on an event (`test_busy.py`).
