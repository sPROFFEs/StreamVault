"""Estimate a global subtitle shift from a short audio sample."""
import asyncio
import re
import shutil
from math import sqrt

from services.download_limits import stop_process


SAMPLE_SECONDS = 85
MAX_SHIFT = 12
TICKS_PER_SECOND = 10
_SILENCE_EVENT = re.compile(rb"silence_(start|end):\s*(-?\d+(?:\.\d+)?)")


async def analyse_silences(path, audio_map, start, duration):
    priority = ["nice", "-n", "10"] if shutil.which("nice") else []
    process = await asyncio.create_subprocess_exec(
        *priority, "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info",
        "-threads", "1", "-ss", str(start), "-i", str(path), "-t", str(duration),
        "-map", audio_map, "-vn", "-sn", "-dn", "-filter_threads", "1",
        "-af", "aformat=channel_layouts=mono,highpass=f=180,lowpass=f=3300,silencedetect=n=-34dB:d=0.16",
        "-f", "null", "-", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, output = await asyncio.wait_for(process.communicate(), timeout=12)
        if process.returncode:
            return []
    finally:
        await stop_process(process)
    silence, left = [], None
    for event, time in _SILENCE_EVENT.findall(output):
        second = max(0, min(duration, float(time)))
        if event == b"start":
            left = second
        elif left is not None:
            silence.append((left, second))
            left = None
    if left is not None:
        silence.append((left, duration))
    return silence


def subtitle_intervals(cues, start, duration):
    padding = MAX_SHIFT * TICKS_PER_SECOND
    span = round(duration * TICKS_PER_SECOND) - 2 * padding
    intervals = [(max(0, round((left - start) * TICKS_PER_SECOND) - padding),
                  min(span, round((right - start) * TICKS_PER_SECOND) - padding))
                 for left, right in cues]
    return [(left, right) for left, right in intervals if right - left >= 3]


def estimate_delay(cues, silences, start, duration):
    """Return a signed shift, or None when the likely offset is ambiguous."""
    limit = round(duration * TICKS_PER_SECOND)
    padding = MAX_SHIFT * TICKS_PER_SECOND
    span = limit - 2 * padding
    if len(silences) < 4 or span < 20 * TICKS_PER_SECOND:
        return None

    audible = bytearray(b"\1") * limit
    for left, right in silences:
        first = max(0, round(left * TICKS_PER_SECOND))
        last = min(limit, round(right * TICKS_PER_SECOND))
        if first < last:
            audible[first:last] = bytes(last - first)
    audible_fraction = sum(audible) / limit
    if not .1 <= audible_fraction <= .88:
        return None

    intervals = subtitle_intervals(cues, start, duration)
    if len(intervals) < 6:
        return None

    def scores_for(first, last):
        length = last - first
        clipped = [(max(first, left), min(last, right)) for left, right in intervals]
        clipped = [(left, right) for left, right in clipped if right - left >= 3]
        occupied = {point for left, right in clipped for point in range(left, right)}
        fraction = len(occupied) / length
        if len(clipped) < 3 or not .06 <= fraction <= .75:
            return []
        scores = []
        for origin in range(2 * padding + 1):
            active = sum(audible[origin + first:origin + last]) / length
            matched = sum(audible[origin + point] for point in occupied) / length
            variance = active * (1 - active) * fraction * (1 - fraction)
            scores.append((matched - active * fraction) / sqrt(variance) if variance > 0 else 0)
        return scores

    def best_shift(scores):
        return max(range(len(scores)), key=lambda index: (scores[index], -abs(index - padding)))

    scores = scores_for(0, span)
    if not scores:
        return None
    best = best_shift(scores)
    alternate = max((score for index, score in enumerate(scores)
                     if abs(index - best) >= TICKS_PER_SECOND), default=0)
    if scores[best] < .38 or scores[best] - alternate < .07 or best in (0, len(scores) - 1):
        return None
    # A single delay must fit both halves. Reject offsets that only align
    # one scene, such as a subtitle cut with a missing section.
    for first, last in ((0, span // 2), (span // 2, span)):
        scores = scores_for(first, last)
        if not scores or scores[best] < .32 or abs(best_shift(scores) - best) > 7:
            return None
    return (best - padding) / TICKS_PER_SECOND
