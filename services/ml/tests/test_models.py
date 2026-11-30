"""The pinned model files (I39): only what models.json lists, only with its hash."""

import copy
import hashlib
import json

import pytest

from tspec_ml import models

GOOD = b"weights"


def manifest_entry(**changes) -> dict:
    entry = {
        "repo": "owner/model",
        "revision": "a" * 40,
        "format": "safetensors",
        "license": "mit",
        "files": {
            "model.safetensors": {"size": len(GOOD), "sha256": hashlib.sha256(GOOD).hexdigest()}
        },
    }
    entry.update(changes)
    return entry


def model(**changes) -> models.Model:
    return models._model("test", manifest_entry(**changes))


def serving(content: bytes):
    """A fake download that writes `content`, and records the URLs asked for."""
    asked = []

    def download(url, dest):
        asked.append(url)
        dest.write_bytes(content)

    download.asked = asked
    return download


def test_the_committed_manifest_pins_every_model_the_service_loads():
    manifest = models.load_manifest()
    assert set(manifest) == {"whisper-small", "whisper-base", "siglip", "e5"}
    assert {m.format for m in manifest.values()} == {"safetensors", "ctranslate2"}
    for m in manifest.values():
        assert m.license in {"mit", "apache-2.0"}
        weights = [f for f in m.files if f.endswith((".safetensors", ".bin"))]
        assert weights == (["model.bin"] if m.format == "ctranslate2" else ["model.safetensors"])


@pytest.mark.parametrize(
    "changes",
    [
        # Pickles, which run code when loaded, in either format.
        {"files": {"pytorch_model.bin": {"size": 1, "sha256": "0" * 64}}},
        {"files": {"model.pt": {"size": 1, "sha256": "0" * 64}}},
        {"files": {"weights.pkl": {"size": 1, "sha256": "0" * 64}}},
        {"format": "ctranslate2", "files": {"pytorch_model.bin": {"size": 1, "sha256": "0" * 64}}},
        # Nothing outside the model's directory.
        {"files": {"../model.safetensors": {"size": 1, "sha256": "0" * 64}}},
        # A branch or a short commit can move; only a full commit can't.
        {"revision": "main"},
        {"revision": "a" * 12},
        {"files": {"model.safetensors": {"size": 1, "sha256": "short"}}},
        {"files": {}},
        {"format": "onnx"},
    ],
)
def test_the_manifest_refuses_what_must_never_be_loaded(changes):
    with pytest.raises(models.ManifestInvalid):
        model(**changes)


def test_a_fetched_file_is_kept_only_if_its_hash_matches(tmp_path):
    m = model()
    download = serving(GOOD)
    assert models.fetch(m, tmp_path, download) == ["model.safetensors"]
    url = f"https://huggingface.co/owner/model/resolve/{'a' * 40}/model.safetensors"
    assert download.asked == [url]
    assert (m.directory(tmp_path) / "model.safetensors").read_bytes() == GOOD
    assert models.verify(m, tmp_path) == []

    # Already there and matching: not downloaded again.
    assert models.fetch(m, tmp_path, download) == []
    assert len(download.asked) == 1


def test_a_file_whose_hash_differs_is_refused_and_not_left_behind(tmp_path):
    # Same size, different bytes: only the hash can tell.
    m = model()
    with pytest.raises(models.ModelFileMismatch, match="sha256"):
        models.fetch(m, tmp_path, serving(b"WEIGHTS"))
    assert list(m.directory(tmp_path).iterdir()) == []

    # A file changed on disk after the fetch is fetched again.
    models.fetch(m, tmp_path, serving(GOOD))
    (m.directory(tmp_path) / "model.safetensors").write_bytes(b"WEIGHTS")
    assert models.verify(m, tmp_path) == ["model.safetensors"]
    assert models.fetch(m, tmp_path, serving(GOOD)) == ["model.safetensors"]


def test_the_service_refuses_to_start_without_the_files(tmp_path):
    m = model()
    with pytest.raises(models.ModelsMissing, match="make ml-models"):
        models.require(m, tmp_path)
    models.fetch(m, tmp_path, serving(GOOD))
    assert models.require(m, tmp_path) == m.directory(tmp_path)

    # Cut short (a download interrupted some other way): refused too.
    (m.directory(tmp_path) / "model.safetensors").write_bytes(GOOD[:3])
    with pytest.raises(models.ModelsMissing):
        models.require(m, tmp_path)


def test_a_new_revision_gets_its_own_directory(tmp_path):
    old, new = model(), model(revision="b" * 40)
    assert old.directory(tmp_path) != new.directory(tmp_path)


def test_the_manifest_file_is_checked_as_a_whole(tmp_path):
    data = json.loads(models.MANIFEST.read_text())
    bad = copy.deepcopy(data)
    bad["models"]["siglip"]["files"]["pytorch_model.bin"] = {"size": 1, "sha256": "0" * 64}
    path = tmp_path / "models.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(models.ManifestInvalid, match=r"pytorch_model\.bin"):
        models.load_manifest(path)
