"""Run the service's pipeline on local videos, without HTTP (`make ml-smoke`).

    python -m tspec_ml.cli VIDEO_OR_DIR [--out results.jsonl] [--caption TEXT] [--fake]

For each video: probe, frames, transcript, then scores, with the same models,
limits and deadline the service would use. It prints the transcript, each
modality's top topics and how long each stage took (seconds per second of
media is what sets the service's deadline).

With `--out`, it appends one JSON line per video (the extraction and the
scores, as the service would return them) and skips videos already there,
so a long run over a directory of clips can be stopped and resumed. M4's
evaluation reads these lines.

Local files only: the input format comes from the extension and ffmpeg's
protocol allowlist is still `file`. This path never fetches anything.
"""

import argparse
import json
import sys
import tempfile
import time
import uuid
from pathlib import Path

from pydantic import SecretStr

from . import extract, scoring
from . import taxonomy as taxonomy_mod
from .backends import fake
from .config import Settings
from .limits import DeadlineExceeded, deadline_for
from .main import ROOT
from .media import ffmpeg
from .media.hls import Stream, Streams

FORMATS = {
    ".mp4": "mov",
    ".m4v": "mov",
    ".mov": "mov",
    ".ts": "mpegts",
    ".mkv": "matroska",
    ".webm": "matroska",
}


def videos(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    return sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in FORMATS)


def run_one(path: Path, name: str, settings, runner, backends, scorer, caption: str | None) -> dict:
    stream = Stream(path=path, format=FORMATS[path.suffix.lower()])
    # The service's own deadline for a video this long.
    probe = ffmpeg.probe(runner, stream, deadline_for(settings, None, None))
    duration_s = probe.duration_s or 0.0
    deadline = deadline_for(settings, int(duration_s * 1000), None)
    content_id = uuid.uuid5(uuid.NAMESPACE_URL, name)
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="tspec-ml-cli-") as tmp:
        extracted = extract.analyze(
            content_id,
            Streams(video=stream, audio=None, duration_s=duration_s),
            workdir=Path(tmp),
            settings=settings,
            runner=runner,
            backends=backends,
            deadline=deadline,
            timings={},
        )
    transcript = extracted.transcript.text if extracted.transcript else None
    raw, _ = scorer.score(
        {"caption": caption, "transcript": transcript},
        extracted.frames.embeddings,
        extracted.frames.model,
        deadline_for(settings, None, None),
    )
    seconds = time.monotonic() - start
    return {
        "file": name,
        "media_seconds": round(duration_s, 3),
        "seconds": round(seconds, 3),
        "extract": extracted.model_dump(mode="json"),
        "raw_scores": raw,
    }


def report(result: dict) -> str:
    lines = [f"== {result['file']}"]
    t = result["extract"]["transcript"]
    if t is None:
        lines.append("transcript: (no audio)")
    else:
        lines.append(f"transcript ({t['language']}): {t['text'][:300] or '(no speech)'}")
    for modality, scores in result["raw_scores"].items():
        top = sorted(scores, key=scores.get, reverse=True)[:5]
        lines.append(f"{modality:15s} " + ", ".join(f"{s} {scores[s]:.3f}" for s in top))
    media = result["media_seconds"]
    per = result["seconds"] / media if media else float("nan")
    lines.append(
        f"timings_ms {result['extract']['timings_ms']}; {result['seconds']:.1f} s for "
        f"{media:.1f} s of media ({per:.2f} s per media second)"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tspec_ml.cli")
    parser.add_argument("path", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--caption")
    parser.add_argument("--fake", action="store_true", help="the fake models (for tests)")
    args = parser.parse_args(argv)

    # No HTTP here, so the secret is never used; Settings requires one.
    settings = Settings(
        secret=SecretStr("cli-has-no-callers-" + "x" * 32),
        backend="fake" if args.fake else "real",
    )
    if args.fake:
        backends = fake.backends()
    else:
        from .backends import real

        backends = real.load(settings)
    taxonomy = taxonomy_mod.load(ROOT)
    cache = settings.model_dir / "cache" if settings.backend == "real" else None
    scorer = scoring.Scorer(backends, taxonomy, settings.max_text_chars, cache)
    runner = ffmpeg.Runner(ffmpeg.Tools.find(), settings)

    done = set()
    if args.out and args.out.exists():
        done = {json.loads(line)["file"] for line in args.out.read_text().splitlines() if line}
    base = args.path if args.path.is_dir() else args.path.parent
    failures = 0
    for path in videos(args.path):
        # Relative to the directory given, so the same name in two folders is two videos.
        name = str(path.relative_to(base))
        if name in done:
            continue
        try:
            result = run_one(path, name, settings, runner, backends, scorer, args.caption)
        except (DeadlineExceeded, ffmpeg.MediaDecodeFailed, ffmpeg.NoVideoStream) as e:
            failures += 1
            print(f"== {name}: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        print(report(result))
        if args.out:
            with args.out.open("a") as f:
                f.write(json.dumps(result) + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
