import asyncio
import math
import shutil
import struct
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.subtitle_sync import analyse_silences, estimate_delay


CUES = [(13, 14.2), (16, 18.1), (21.5, 23), (28, 29), (34, 36.2),
        (38, 40), (41, 41.8), (47, 49.8), (52, 54.2), (59, 60), (64, 67)]


def _silences(delay, duration=85):
    borders = [0, *(point + delay for cue in CUES for point in cue), duration]
    return list(zip(borders[::2], borders[1::2]))


@pytest.mark.parametrize("delay", [-3.4, 0, 1.7])
def test_subtitle_sync_estimates_signed_delay(delay):
    assert estimate_delay(CUES, _silences(delay), 0, 85) == pytest.approx(delay, abs=.2)


def test_subtitle_sync_rejects_an_ambiguous_or_empty_sample():
    periodic = [(second, second + 2) for second in range(12, 72, 4)]
    assert estimate_delay(periodic, [(second, second + 2) for second in range(0, 84, 4)], 0, 85) is None
    assert estimate_delay(CUES, [], 0, 85) is None
    assert estimate_delay(CUES[:2], _silences(0), 0, 85) is None


def test_subtitle_sync_rejects_different_delays_across_the_sample():
    borders = [0, *(point + (1.7 if cue[0] < 42 else 3.2) for cue in CUES for point in cue), 85]
    assert estimate_delay(CUES, list(zip(borders[::2], borders[1::2])), 0, 85) is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg audio analysis required")
@pytest.mark.parametrize("sample_start", [0, 38])
def test_subtitle_sync_uses_the_actual_audio_timeline(tmp_path, sample_start):
    rate = 8000
    path = tmp_path / "voice.wav"
    pulse = b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / rate))) for i in range(rate))
    with wave.open(str(path), "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        audio = bytearray((85 + sample_start) * rate * 2)
        cues = [(start + sample_start, end + sample_start) for start, end in CUES]
        for start, end in cues:
            left, right = (round((time + 1.7) * rate) * 2 for time in (start, end))
            samples = right - left
            audio[left:right] = (pulse * (samples // len(pulse) + 1))[:samples]
        file.writeframes(audio)
    silence = asyncio.run(analyse_silences(path, "0:a:0", sample_start, 85))
    assert estimate_delay(cues, silence, sample_start, 85) == pytest.approx(1.7, abs=.2)


def test_subtitle_sync_releases_analysis_when_browser_disconnects(tmp_path, monkeypatch):
    from routers import downloads

    file = tmp_path / "Test.mkv"
    file.write_bytes(b"fixture")
    monkeypatch.setattr(downloads.settings, "DOWNLOADS_ROOT", str(tmp_path))
    monkeypatch.setattr(downloads, "_probe_media_tracks",
                        Mock(return_value={"audio": [{"stream_index": 0}], "duration_seconds": 85}))
    stopped = []

    async def analyse(*args):
        try:
            await asyncio.sleep(.8)
        finally:
            stopped.append(True)
        return []

    monkeypatch.setattr(downloads, "analyse_silences", analyse)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=True))
    payload = downloads.SubtitleSyncRequest(path=file.name, audio=0, start=0, cues=CUES)
    assert asyncio.run(downloads.sync_downloaded_subtitle(request, payload)) == {"delay": None}
    request.is_disconnected.assert_awaited_once()
    assert stopped == [True] and not downloads._subtitle_sync_slot.locked()
