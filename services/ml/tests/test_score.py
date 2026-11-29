import re
import time

import numpy as np
from conftest import AUTH, CONTENT_ID, extract_body

from tspec_ml.backends import fake
from tspec_ml.limits import Deadline
from tspec_ml.main import ROOT
from tspec_ml.scoring import Scorer
from tspec_ml.taxonomy import load


def score(client, **body):
    return client.post("/v1/score", json={"content_id": CONTENT_ID, **body}, headers=AUTH)


def test_a_caption_that_names_a_topic_scores_it_highest(client):
    data = score(client, caption="One-pot pasta #Cooking").json()
    caption = data["raw_scores"]["caption"]
    assert max(caption, key=caption.get) == "cooking"
    assert len(data["text_embeddings"]["caption"]) == fake.DIM


def test_only_the_modalities_given_are_scored(client):
    data = score(client, body="A long post about gardening", caption="  ").json()
    assert set(data["raw_scores"]) == {"body"}


def test_containers_are_never_scored(client):
    scores = score(client, caption="Industries").json()["raw_scores"]["caption"]
    assert "industries" not in scores
    assert "genres" not in scores
    assert "cooking" in scores


def test_stored_frames_are_scored_without_the_video(client, host):
    frames = client.post(
        "/v1/extract/video", json=extract_body("muxed/index.m3u8"), headers=AUTH
    ).json()["frames"]
    host.requests.clear()

    data = score(
        client, frames={"model": frames["model"], "embeddings": frames["embeddings"]}
    ).json()
    assert data["raw_scores"].keys() == {"frames_mean", "frames_max"}
    mean, top = data["raw_scores"]["frames_mean"], data["raw_scores"]["frames_max"]
    assert all(top[slug] >= mean[slug] for slug in mean)
    assert host.requests == []


def test_frames_from_another_image_model_need_a_re_extract(client):
    r = score(client, frames={"model": "siglip-old", "embeddings": [[0.1] * fake.DIM]})
    assert r.status_code == 409
    assert r.json()["error"] == "frame_model_mismatch"

    r = score(client, frames={"model": "fake-image-v1", "embeddings": [[0.1, 0.2]]})
    assert r.status_code == 409


def test_shadow_mode_emits_no_labels_but_says_which_versions_scored(client):
    data = score(client, caption="Cooking").json()
    assert data["labels"] == []
    assert data["policy_version"] == "v0"
    assert re.fullmatch(r"[0-9a-f]{12}", data["prompts_version"])
    assert data["models"] == {"image": "fake-image-v1", "text": "fake-text-v1"}


def test_a_long_transcript_is_read_whole_and_its_best_window_is_scored_too(client):
    # The fake reads 50-word windows. Gardening comes up only in the last
    # minute: the mean of the windows is mostly weather, the best window for
    # gardening is all gardening, and reading only the first window (all an
    # encoder with a token limit would see) would miss it entirely.
    transcript = " ".join(["the weather"] * 150 + ["gardening"] * 60)
    data = score(client, transcript=transcript).json()
    raw = data["raw_scores"]
    assert set(raw) == {"transcript", "transcript_max"}
    mean, best = raw["transcript"], raw["transcript_max"]
    assert max(mean, key=mean.get) == "weather"
    assert max(best, key=best.get) == "gardening"
    assert best["gardening"] > mean["gardening"]
    # One embedding per text, the mean of its windows, normalized.
    assert abs(sum(x * x for x in data["text_embeddings"]["transcript"]) - 1) < 1e-4


def test_only_the_transcript_gets_a_best_window(client):
    long = " ".join(["cooking"] * 120)
    raw = score(client, caption=long, body=long).json()["raw_scores"]
    assert set(raw) == {"caption", "body"}


def test_scoring_stops_at_the_clients_deadline(make_client):
    # Half a second: past the client's 200 ms, well within the service's own
    # 30 s, so only the client's deadline can make this a 504.
    class Slow(fake.FakeTextEmbedder):
        def embed_chunks(self, texts, deadline):
            time.sleep(0.5)
            return super().embed_chunks(texts, Deadline(10))

    backends = fake.backends()
    backends.text = Slow()
    r = score(make_client(backends=backends), caption="Cooking", deadline_ms=200)
    assert (r.status_code, r.json()["error"]) == (504, "deadline_exceeded")


def test_topic_matrices_are_cached_per_model_and_prompts(tmp_path):
    taxonomy = load(ROOT)
    calls = []

    class Counting(fake.FakeTextEmbedder):
        def embed_prompts(self, texts):
            calls.append(len(texts))
            return super().embed_prompts(texts)

    def scorer(text=None, model_id=None):
        backends = fake.backends()
        backends.text = text or Counting()
        if model_id:
            backends.text.model_id = model_id
        return Scorer(backends, taxonomy, 20_000, cache_dir=tmp_path)

    first = scorer()
    second = scorer()
    assert len(calls) == 1
    assert np.array_equal(first.text_topics, second.text_topics)
    assert np.array_equal(first.image_topics, second.image_topics)

    # Another model: computed afresh, not read from the first one's cache.
    scorer(model_id="fake-text-v2")
    assert len(calls) == 2


def test_image_prompts_go_through_every_template(make_client):
    seen = []

    class Recording(fake.FakeImageEmbedder):
        def embed_prompts(self, texts):
            seen.extend(texts)
            return super().embed_prompts(texts)

    backends = fake.backends()
    backends.image = Recording()
    make_client(backends=backends)
    assert "a photo of Cooking." in seen
    assert "a video frame showing Cooking." in seen
    assert "Cooking" not in seen


def test_a_library_upgrade_never_reuses_the_cached_topics(tmp_path):
    # Same model ids, other library versions: the embeddings may differ, so
    # the cache must not hand back the old ones.
    taxonomy = load(ROOT)
    calls = []

    class Counting(fake.FakeTextEmbedder):
        def embed_prompts(self, texts):
            calls.append(len(texts))
            return super().embed_prompts(texts)

    for stack in ("torch==2.15.0", "torch==2.15.0", "torch==2.16.0"):
        backends = fake.backends()
        backends.text, backends.stack = Counting(), stack
        Scorer(backends, taxonomy, 20_000, cache_dir=tmp_path)
    assert len(calls) == 2
