import pytest
from conftest import AUTH, extract_body
from fastapi.testclient import TestClient

from tspec_ml.main import create_app

pytestmark = pytest.mark.models


def test_extract_then_score_with_the_real_models(real_backends, real_settings, host):
    client = TestClient(create_app(real_settings, real_backends, host.transport()))
    r = client.post("/v1/extract/video", json=extract_body("muxed/index.m3u8"), headers=AUTH)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["frames"]["model"] == real_backends.image.model_id
    assert len(data["frames"]["embeddings"][0]) == 768
    # The fixture's audio is a sine tone: no speech, and nothing invented.
    assert data["transcript"] == {
        "text": "",
        "language": None,
        "model": real_backends.transcriber.model_id,
    }

    frames = {"model": data["frames"]["model"], "embeddings": data["frames"]["embeddings"]}
    body = {"content_id": data["content_id"], "caption": "Cooking", "frames": frames}
    scored = client.post("/v1/score", json=body, headers=AUTH).json()
    assert set(scored["raw_scores"]) == {"caption", "frames_mean", "frames_max"}
    assert scored["models"]["text"] == real_backends.text.model_id
