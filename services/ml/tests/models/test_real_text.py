import json
from pathlib import Path

import numpy as np
import pytest

from tspec_ml.limits import Deadline, DeadlineExceeded

pytestmark = pytest.mark.models
FIXTURES = Path(__file__).parent / "fixtures"


def ranked(scorer, **texts) -> dict[str, list[str]]:
    raw, _ = scorer.score(texts, None, None, Deadline(60))
    return {m: sorted(s, key=s.get, reverse=True) for m, s in raw.items()}


def test_captions_in_many_languages_find_their_topic(real_scorer):
    # A regression bound on raw, uncalibrated scores: 28 of these 32 had an
    # expected topic in their top 5 when this was written (M2). Per-topic
    # normalization (M4) should raise it. A broken pipeline scores about 1.
    captions = json.loads((FIXTURES / "captions.json").read_text())
    misses = []
    for caption, expected in captions:
        order = ranked(real_scorer, caption=caption)["caption"]
        if not set(order[:5]) & set(expected):
            misses.append((caption, expected, order[:5]))
    assert len(captions) - len(misses) >= 26, misses


@pytest.mark.parametrize(
    ("caption", "topic"),
    [
        ("Easy weeknight one-pot pasta recipe", "cooking"),
        ("NBA playoffs highlights and analysis", "basketball"),
        ("Gol de Messi en el último minuto", "soccer"),
    ],
)
def test_the_plainest_captions_rank_their_topic_first(real_scorer, caption, topic):
    assert ranked(real_scorer, caption=caption)["caption"][0] == topic


def test_a_long_transcript_is_read_in_windows(real_backends, real_scorer):
    # Well past e5's 512 tokens: the cooking at the end is only seen if
    # every window is read.
    transcript = "Let me tell you about my week at work. " * 120 + (
        "Now the recipe: boil the pasta, fry the garlic in olive oil, toss it all "
        "together with parmesan and black pepper. " * 6
    )
    [chunks] = real_backends.text.embed_chunks([transcript], Deadline(60))
    assert len(chunks) > 3
    assert np.allclose(np.linalg.norm(chunks, axis=1), 1)
    order = ranked(real_scorer, transcript=transcript)
    assert "cooking" in order["transcript_max"][:3]
    assert order["transcript_max"].index("cooking") < order["transcript"].index("cooking")


def test_embedding_stops_at_the_deadline(real_backends):
    expired = Deadline(0)
    with pytest.raises(DeadlineExceeded):
        real_backends.text.embed_chunks(["word " * 5000], expired)


def test_the_models_say_exactly_which_weights_and_adapter_they_are(real_backends):
    assert real_backends.versions() == {
        "image": "google/siglip-base-patch16-224@7fd15f0689c7+a1",
        "text": "intfloat/multilingual-e5-small@614241f622f5+a1",
        "transcriber": "Systran/faster-whisper-small@536b0662742c+a1",
    }
    prompts = real_backends.text.embed_prompts(["Cooking", "Basketball"])
    assert prompts.shape == (2, real_backends.text.dim) == (2, 384)
    assert np.allclose(np.linalg.norm(prompts, axis=1), 1)
