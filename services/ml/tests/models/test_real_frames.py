from pathlib import Path

import pytest

from tspec_ml.limits import Deadline

pytestmark = pytest.mark.models
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("topic", ["cooking", "basketball", "dogs", "gardening"])
def test_a_photo_finds_its_topic(real_backends, real_scorer, topic):
    image = real_backends.image
    [frame] = image.embed_images([(FIXTURES / f"{topic}.jpg").read_bytes()])
    assert frame.shape == (image.dim,) == (768,)
    raw, _ = real_scorer.score({}, [frame.tolist()], image.model_id, Deadline(10))
    scores = raw["frames_max"]
    assert topic in sorted(scores, key=scores.get, reverse=True)[:5]
