import json
import subprocess

from conftest import FFMPEG

from tspec_ml import cli


def make_video(path, seconds=2):
    subprocess.run(
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=10:d={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )  # fmt: skip


def test_a_directory_of_clips_is_extracted_and_scored_once(tmp_path, capsys):
    clips = tmp_path / "clips"
    (clips / "b").mkdir(parents=True)
    make_video(clips / "one.mp4")
    make_video(clips / "b" / "one.mp4")  # same name, another folder: another clip
    (clips / "notes.txt").write_text("not a video")
    out = tmp_path / "results.jsonl"

    assert cli.main([str(clips), "--out", str(out), "--fake", "--caption", "Cooking"]) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["file"] for r in lines] == ["b/one.mp4", "one.mp4"]
    first = lines[0]
    assert first["media_seconds"] == 2.0
    assert first["extract"]["frames"]["model"] == "fake-image-v1"
    assert first["extract"]["transcript"]["model"] == "fake-transcriber-v1"
    assert set(first["raw_scores"]) == {
        "caption", "transcript", "transcript_max", "frames_mean", "frames_max",
    }  # fmt: skip
    assert "s per media second" in capsys.readouterr().out

    # A second run skips what's done, so a long run can be resumed.
    make_video(clips / "two.mp4")
    assert cli.main([str(clips), "--out", str(out), "--fake"]) == 0
    assert [json.loads(line)["file"] for line in out.read_text().splitlines()] == [
        "b/one.mp4", "one.mp4", "two.mp4",
    ]  # fmt: skip


def test_a_broken_clip_is_reported_and_the_rest_still_run(tmp_path, capsys):
    make_video(tmp_path / "good.mp4")
    (tmp_path / "broken.mp4").write_bytes(b"\0" * 1000)
    out = tmp_path / "results.jsonl"
    assert cli.main([str(tmp_path), "--out", str(out), "--fake"]) == 1
    assert [json.loads(line)["file"] for line in out.read_text().splitlines()] == ["good.mp4"]
    assert "broken.mp4: MediaDecodeFailed" in capsys.readouterr().err
