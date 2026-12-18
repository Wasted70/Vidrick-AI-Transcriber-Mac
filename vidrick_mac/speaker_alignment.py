"""Match transcript timings to local speaker turns, in integer milliseconds."""

from bisect import bisect_left
from dataclasses import dataclass
from itertools import groupby
from typing import Iterable


MAX_SPEAKERS = 64
MAX_TIMESTAMP_MS = 999_999_999_999
UNKNOWN_SPEAKER = "Unknown speaker"


@dataclass(frozen=True)
class SpeakerTurn:
    start: int
    end: int
    speaker: int


def _check_times(start: int, end: int) -> None:
    if (type(start) is not int or type(end) is not int
            or not 0 <= start <= end <= MAX_TIMESTAMP_MS):
        raise ValueError("Invalid timing for speaker labeling.")


def _turn_order(turn: SpeakerTurn) -> tuple[int, int]:
    if not isinstance(turn, SpeakerTurn) or type(turn.speaker) is not int or turn.speaker < 0:
        raise ValueError("The speaker identifier is invalid.")
    _check_times(turn.start, turn.end)
    return turn.start, turn.speaker


class _Timeline:
    """One speaker's disjoint speech intervals with cumulative durations."""

    def __init__(self, number: int):
        self.label = f"Speaker {number}"
        self.starts: list[int] = []
        self.ends: list[int] = []
        self.before: list[int] = []

    def add(self, start: int, end: int) -> None:
        # Turns arrive in start order. Merge duplicates, overlaps and adjacent
        # turns so a millisecond of speech contributes at most once.
        if self.ends and start <= self.ends[-1]:
            self.ends[-1] = max(self.ends[-1], end)
            return
        total = self.before[-1] + self.ends[-1] - self.starts[-1] if self.ends else 0
        self.before.append(total)
        self.starts.append(start)
        self.ends.append(end)

    def covered_until(self, time: int) -> int:
        """Return total milliseconds spoken before this point in the audio."""
        index = bisect_left(self.starts, time) - 1
        if index < 0:
            return 0
        return self.before[index] + min(time, self.ends[index]) - self.starts[index]


def speaker_labels(timings: Iterable[tuple[int, int]], turns: Iterable[SpeakerTurn]) -> list[str]:
    """Label each cue with the unique speaker covering the most milliseconds.

    Numbering follows first appearance in the audio, independent of which
    cues are requested or their order. Gaps, ties and empty cues are unknown.
    Two binary searches per speaker let even overlapping cues query a long
    recording without rescanning its turns.
    """
    speakers: dict[int, _Timeline] = {}
    for turn in sorted(turns, key=_turn_order):
        if turn.start == turn.end:
            continue
        if turn.speaker not in speakers:
            if len(speakers) >= MAX_SPEAKERS:
                raise ValueError(f"Speaker labeling supports up to {MAX_SPEAKERS} speakers.")
            speakers[turn.speaker] = _Timeline(len(speakers) + 1)
        speakers[turn.speaker].add(turn.start, turn.end)

    labels = []
    for start, end in timings:
        _check_times(start, end)
        label = UNKNOWN_SPEAKER
        best = 0
        for timeline in speakers.values():
            duration = timeline.covered_until(end) - timeline.covered_until(start)
            if duration > best:
                best = duration
                label = timeline.label
            elif duration == best:
                label = UNKNOWN_SPEAKER
        labels.append(label)
    return labels


def _words(text, start, end, tokens):
    """Recover whole words only if Whisper's token text and timings agree.

    Subwords and punctuation stay with their word. Skip Whisper's control
    tokens. Fall back to the original segment for translations, scripts without
    word boundaries, or partial/inconsistent token data.
    """
    if not isinstance(tokens, list) or not 2 <= len(tokens) <= 4096:
        return []
    words = []
    previous = start
    for token in tokens:
        if not isinstance(token, dict) or not isinstance(token.get("text"), str):
            return []
        part = token["text"]
        if not part or (part.startswith("[_") and part.endswith("]")):
            continue
        offsets = token.get("offsets")
        if not isinstance(offsets, dict):
            return []
        a, b = offsets.get("from"), offsets.get("to")
        if type(a) is not int or type(b) is not int or not previous <= a <= b <= end:
            return []
        if words and not part[0].isspace():
            first, _, prefix = words.pop()
            words.append((first, b, prefix + part))
        else:
            words.append((a, b, part))
        previous = b
    if (len(words) < 2 or any(a >= b or not part.strip() for a, b, part in words)
            or "".join(part for _, _, part in words).strip() != text):
        return []
    return words


def label_segments(segments, turns: list[SpeakerTurn]):
    """Split a cue at evidenced word boundaries without estimating any times."""
    timings = []
    prepared = []
    for start, end, text, tokens in segments:
        words = _words(text, start, end, tokens)
        prepared.append((start, end, text, words))
        timings.append((start, end))
        timings.extend((a, b) for a, b, _ in words)
    labels = iter(speaker_labels(timings, turns))
    for start, end, text, words in prepared:
        label = next(labels)
        parts = [(next(labels), word) for word in words]
        if len({name for name, _ in parts} - {UNKNOWN_SPEAKER}) < 2:
            yield start, end, f"{label}: {text}"
            continue
        for name, group in groupby(parts, key=lambda item: item[0]):
            run = [word for _, word in group]
            phrase = "".join(part for _, _, part in run).strip()
            yield run[0][0], run[-1][1], f"{name}: {phrase}"
