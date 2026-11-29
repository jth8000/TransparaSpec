import subprocess
import time
import wave
from pathlib import Path

import pytest
from conftest import FFMPEG

from tspec_ml.limits import Deadline, DeadlineExceeded

pytestmark = pytest.mark.models
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def speech(tmp_path) -> Path:
    # As ffmpeg.extract_audio writes it: 16 kHz mono 16-bit PCM.
    wav = tmp_path / "speech.wav"
    subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(FIXTURES / "gettysburg.opus"),
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
        check=True,
    )  # fmt: skip
    return wav


def test_speech_is_transcribed_with_its_language(real_backends, speech):
    result = real_backends.transcriber.transcribe(speech, Deadline(120))
    text = result.text.lower()
    assert "four score and seven years ago" in text
    assert "liberty" in text
    assert result.language == "en"


def test_silence_is_an_empty_transcript_not_an_invented_one(real_backends, tmp_path):
    wav = tmp_path / "silence.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 5)
    result = real_backends.transcriber.transcribe(wav, Deadline(60))
    assert (result.text, result.language) == ("", None)


def test_transcription_stops_at_the_deadline(real_backends, speech):
    start = time.monotonic()
    with pytest.raises(DeadlineExceeded):
        real_backends.transcriber.transcribe(speech, Deadline(0.2))
    # Past the deadline by at most one window's decoding.
    assert time.monotonic() - start < 10
