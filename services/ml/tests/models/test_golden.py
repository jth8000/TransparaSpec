"""The real models still give the outputs committed in `golden.json`.

A model id names the weights and how the service uses them, but the
embeddings also depend on the libraries that run them: torch, transformers,
tokenizers, Pillow, CTranslate2, which Dependabot updates. CI runs only the
fakes, and the other real-model tests check rankings, which a small shift
would pass. This compares the outputs themselves.

If it fails after an upgrade, the upgrade moved the embeddings or the
transcript. Bump `ADAPTER` in `backends/real.py`, so nothing stored is
compared with the new ones, and write the new outputs:

    TSPEC_ML_WRITE_GOLDEN=1 make test-ml-models

Embeddings are compared through their dot products with 32 fixed random
directions: small to commit, and any change to an embedding moves them. On
this machine the outputs are bit-identical from run to run and with 1 or 16
threads, so the tolerance only allows for float differences between CPUs. A
subtle real change (a photo re-encoded as JPEG) moves them by about 1e-2.
"""

import json
import os
import platform
from pathlib import Path

import numpy as np
import pytest

from tspec_ml.limits import Deadline

pytestmark = pytest.mark.models
FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = FIXTURES / "golden.json"
TOLERANCE = 1e-4
PHOTOS = ("cooking", "basketball", "dogs", "gardening")
IMAGE_PROMPTS = ["a photo of Cooking.", "a video frame showing Dogs."]
TEXT_PROMPTS = ["Cooking", "Basketball"]
TEXTS = ["Let me tell you about my week at work. " * 120, "Gol de Messi en el último minuto"]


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


def test_the_models_still_give_the_committed_outputs(real_backends, speech):
    from tspec_ml.backends.real import stack

    got = outputs(real_backends, speech)
    if os.environ.get("TSPEC_ML_WRITE_GOLDEN"):
        made_with = {"models": real_backends.versions(), "stack": stack()}
        made_with["machine"] = platform.machine()
        GOLDEN.write_text(json.dumps({"made_with": made_with, "outputs": got}, indent=1) + "\n")
        pytest.skip(f"wrote {GOLDEN.name}")

    golden = json.loads(GOLDEN.read_text())
    then, now = golden["made_with"], {"stack": stack(), "machine": platform.machine()}
    context = f"golden.json was made with {then}; this run has {now}. See this file's docstring."
    assert real_backends.versions() == then["models"], context
    assert got["transcript"] == golden["outputs"]["transcript"], context
    for key in ("image", "image_prompts", "text_prompts", "text_windows"):
        diff = np.abs(np.array(got[key]) - np.array(golden["outputs"][key])).max()
        assert diff <= TOLERANCE, f"{key} moved by {diff:.2e}. {context}"
