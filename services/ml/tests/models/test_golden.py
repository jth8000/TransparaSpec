"""The real models still give the outputs committed in `golden.json`.

A model id names the weights and how the service uses them, but the outputs
also depend on the libraries that run them: torch, transformers, tokenizers,
Pillow, CTranslate2, which Dependabot updates. The other real-model tests
check rankings, which a small shift would pass. This compares the outputs
themselves, model by model.

If it fails after an upgrade, the upgrade moved the outputs of the models it
names. Bump those models' tags in `ADAPTERS` (`backends/real.py`), so
nothing stored is compared with the new outputs, and write them:

    TSPEC_ML_WRITE_GOLDEN=1 make test-ml-models

Embeddings are compared through their dot products with 32 fixed random
directions: small to commit, and any change to an embedding moves them.
They're bit-identical from run to run and with 1 or 16 threads, and forcing
torch from AVX-512 down to SSE4.1 moved them by 2e-7, so the tolerance
leaves room for other CPUs. A subtle real change (a photo re-encoded as
JPEG) moves them by about 1e-2.

The transcript must match exactly on the CPU that wrote the golden file. On
another CPU it may not: Whisper decodes greedily in int8, the arithmetic
differs by instruction set, and a near tie can go the other way. Forcing
CTranslate2 from AVX2 to AVX-512 or to generic code changed 1 word in 331
of a longer reading. So on another CPU, a tenth of the words may differ
(case and punctuation ignored). That still catches a lost segment, the
wrong language or invented text, but not a one-word change, which only the
writing machine sees.
"""

import json
import os
import platform
import re
from pathlib import Path

import numpy as np
import pytest

from tspec_ml.limits import Deadline

pytestmark = pytest.mark.models
FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = FIXTURES / "golden.json"
TOLERANCE = 1e-4
WORDS_ELSEWHERE = 0.1  # the share of the transcript's words that may differ on another CPU
PHOTOS = ("cooking", "basketball", "dogs", "gardening")
IMAGE_PROMPTS = ["a photo of Cooking.", "a video frame showing Dogs."]
TEXT_PROMPTS = ["Cooking", "Basketball"]
TEXTS = ["Let me tell you about my week at work. " * 120, "Gol de Messi en el último minuto"]
# Which model made each output, so a failure names the tag to bump.
EMBEDDINGS = {
    "image": "image",
    "image_prompts": "image",
    "text_prompts": "text",
    "text_windows": "text",
}


def sketch(rows: np.ndarray) -> list[list[float]]:
    directions = np.random.default_rng(2026_11_29).standard_normal((32, rows.shape[1]))
    directions /= np.linalg.norm(directions, axis=1, keepdims=True)
    return np.round(rows @ directions.T, 7).tolist()


def outputs(backends, speech: Path) -> dict:
    photos = [(FIXTURES / f"{p}.jpg").read_bytes() for p in PHOTOS]
    windows = np.concatenate(backends.text.embed_chunks(TEXTS, Deadline(60)))
    return {
        "image": sketch(backends.image.embed_images(photos)),
        "image_prompts": sketch(backends.image.embed_prompts(IMAGE_PROMPTS)),
        "text_prompts": sketch(backends.text.embed_prompts(TEXT_PROMPTS)),
        "text_windows": sketch(windows),
        "transcript": backends.transcriber.transcribe(speech, Deadline(120)).text,
    }


def cpu() -> str:
    """The processor: another one can round differently in the last bits."""
    info: dict[str, str] = {}
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            key, _, value = line.partition(":")
            info.setdefault(key.strip(), value.strip())
    except OSError:
        pass
    # x86 names the model; ARM gives numbers for who designed the core and which.
    name = info.get("model name") or " ".join(
        f"{k.removeprefix('CPU ')}={info[k]}"
        for k in ("CPU implementer", "CPU part", "CPU variant")
        if k in info
    )
    return f"{platform.machine()} {name}".strip()


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def words_changed(a: str, b: str) -> int:
    """Word-level edit distance, ignoring case and punctuation."""
    x, y = words(a), words(b)
    previous = list(range(len(y) + 1))
    for i, p in enumerate(x, 1):
        row = [i]
        for j, q in enumerate(y, 1):
            row.append(min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (p != q)))
        previous = row
    return previous[-1]


def moved(got: dict, want: dict, same_cpu: bool) -> list[str]:
    out = []
    for key, role in EMBEDDINGS.items():
        diff = np.abs(np.array(got[key]) - np.array(want[key])).max()
        if diff > TOLERANCE:
            out.append(f"{role}: {key} moved by {diff:.2e}")
    if same_cpu:
        if got["transcript"] != want["transcript"]:
            out.append(f"transcriber: the transcript is now {got['transcript']!r}")
    else:
        changed = words_changed(got["transcript"], want["transcript"])
        total = len(words(want["transcript"]))
        if changed > WORDS_ELSEWHERE * total:
            out.append(f"transcriber: {changed} of {total} words differ: {got['transcript']!r}")
    return out


def explain(problems: list[str], then: dict, now: dict) -> str:
    old = dict(p.split("==") for p in then["stack"].split(";"))
    new = dict(p.split("==") for p in now["stack"].split(";"))
    upgrades = [
        f"{k} {old.get(k)} -> {new.get(k)}" for k in sorted(old | new) if old.get(k) != new.get(k)
    ]
    lines = ["The outputs moved:", *(f"  {p}" for p in problems)]
    if upgrades:
        lines.append(f"Libraries since golden.json: {', '.join(upgrades)}.")
        lines.append("Bump the named models' tags in ADAPTERS and rewrite it (see the docstring).")
        if now["cpu"] != then.get("cpu"):
            lines.append(
                f"This isn't the CPU that wrote golden.json ({then.get('cpu')}) either. CPUs "
                "move embeddings far less than the tolerance, but run it there to be sure."
            )
    elif now["cpu"] != then.get("cpu"):
        lines.append(
            f"The libraries are the ones golden.json was written with, on another CPU "
            f"({then.get('cpu')}; this is {now['cpu']}). That's the CPU's arithmetic, not an "
            "upgrade: don't bump a tag. See docs/review/ml-service.md, Library upgrades."
        )
    else:
        lines.append("Same libraries, same CPU: how the models are used changed. Bump their tags.")
    return "\n".join(lines)


def test_the_models_still_give_the_committed_outputs(real_backends, speech):
    from tspec_ml.backends.real import stack

    got = outputs(real_backends, speech)
    now = {"models": real_backends.versions(), "stack": stack(), "cpu": cpu()}
    if os.environ.get("TSPEC_ML_WRITE_GOLDEN"):
        GOLDEN.write_text(json.dumps({"made_with": now, "outputs": got}, indent=1) + "\n")
        pytest.skip(f"wrote {GOLDEN.name}")

    golden = json.loads(GOLDEN.read_text())
    then = golden["made_with"]
    assert now["models"] == then["models"], (
        f"golden.json is for {then['models']}, these are {now['models']}: after pinning a model "
        "or bumping a tag, rewrite it (see this file's docstring)"
    )
    want = golden["outputs"]
    # How far this CPU is from the one that wrote golden.json, in the log
    # (CI runs pytest with -rP), failing or not.
    diffs = {k: np.abs(np.array(got[k]) - np.array(want[k])).max() for k in EMBEDDINGS}
    changed = words_changed(got["transcript"], want["transcript"])
    print(
        f"{now['cpu']} vs golden.json's {then.get('cpu')}: "
        + ", ".join(f"{k} {d:.1e}" for k, d in diffs.items())
        + f", transcript {changed} of {len(words(want['transcript']))} words"
    )
    problems = moved(got, want, same_cpu=now["cpu"] == then.get("cpu"))
    assert not problems, explain(problems, then, now)
