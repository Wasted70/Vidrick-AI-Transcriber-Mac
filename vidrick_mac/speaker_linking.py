"""Link local speaker clusters within one recording using short, clean voice samples."""

from collections import Counter
from dataclasses import dataclass
from heapq import nlargest
from math import hypot, isfinite
from operator import add, mul
from typing import Callable, Sequence

from .speaker_alignment import MAX_SPEAKERS, SpeakerTurn, _turn_order


MAX_CLUSTERS = 2048
MAX_TURNS = 100_000
MIN_SIMILARITY = 0.78
MIN_MARGIN = 0.03
_Embed = Callable[[int, int], Sequence[float] | None]


def _evidence(turns: list[SpeakerTurn]):
    """Sweep the turns once to find solo speech and pairs that spoke simultaneously."""
    events = []
    spans = {}
    conflicts = {}
    for turn in sorted(turns, key=_turn_order):
        speaker = turn.speaker
        if speaker not in spans:
            if len(spans) >= MAX_CLUSTERS:
                raise ValueError("Too many local speaker groups to match safely.")
            spans[speaker] = []
            conflicts[speaker] = set()
        if turn.start < turn.end:
            events.extend(((turn.start, 1, speaker), (turn.end, -1, speaker)))

    active = Counter()
    previous = 0
    for time, change, speaker in sorted(events):
        if previous < time and len(active) == 1:
            solo = spans[next(iter(active))]
            start = solo.pop()[0] if solo and solo[-1][1] == previous else previous
            solo.append((start, time))
        previous = time
        # End events precede starts at the same time. Adjacent turns can match.
        if change > 0 and speaker not in active:
            if len(active) >= MAX_SPEAKERS:
                raise ValueError("Too many simultaneous speakers.")
            conflicts[speaker].update(active)
            for other in active:
                conflicts[other].add(speaker)
        active[speaker] += change
        if not active[speaker]:
            del active[speaker]
    return spans, conflicts


def _unit(vector: Sequence[float] | None) -> tuple[float, ...]:
    if vector is None or not 0 < len(vector) <= 4096:
        return ()
    norm = hypot(*vector)
    if not norm or not isfinite(norm):
        return ()
    return tuple(value / norm for value in vector)


def _center(spans: list[tuple[int, int]], embed: _Embed) -> tuple[float, ...]:
    # Limit inference to 18 seconds per local speaker, regardless of file length.
    vectors = []
    for start, end in nlargest(3, spans, key=lambda span: span[1] - span[0]):
        length = min(6000, end - start)
        if length < 1000:
            break
        start += (end - start - length) // 2
        vector = _unit(embed(start, start + length))
        if vector:
            if vectors and len(vector) != len(vectors[0]):
                return ()
            vectors.append(vector)
    return _unit(tuple(map(sum, zip(*vectors))))


@dataclass
class _Voice:
    members: set[int]
    windows: set[int]
    conflicts: set[int]
    total: tuple[float, ...]
    center: tuple[float, ...]

    def absorb(self, other: "_Voice") -> None:
        self.members.update(other.members)
        self.windows.update(other.windows)
        self.conflicts.update(other.conflicts)
        self.total = tuple(map(add, self.total, other.total))
        self.center = _unit(self.total)

    def score(self, other: "_Voice", *, target: bool = False) -> float:
        if (not self.center or len(self.center) != len(other.center)
                or not self.conflicts.isdisjoint(other.members)):
            return 0.0
        same_window = not self.windows.isdisjoint(other.windows)
        if same_window and not target:
            return 0.0
        cosine = sum(map(mul, self.center, other.center))
        # Retain the runner-up's raw score even if it's just below the
        # automatic threshold. Two almost equal candidates are ambiguous.
        if target and cosine < (MIN_SIMILARITY if same_window else 0.55):
            return 0.0
        return cosine


def _reduce(voices: list[_Voice], target: int) -> None:
    # A requested count is a target. Never manufacture a speaker or combine
    # unrelated voices simply to reach it. Only compare the bounded roster.
    while len(voices) > target:
        score, left, right = max(
            (voice.score(voices[j], target=True), i, j)
            for i, voice in enumerate(voices) for j in range(i + 1, len(voices))
        )
        if not score:
            return
        voices[left].absorb(voices.pop(right))


def link_speakers(turns: list[SpeakerTurn], embed: _Embed, speaker_count: int | None = None,
                  *, window_ids: dict[int, int] | None = None) -> list[SpeakerTurn]:
    """Reconcile unique per-window IDs and preserve turn timing and input order.

    The callback takes absolute millisecond bounds. All voice features are
    temporary. Without a window map each local cluster is treated independently.
    """
    if speaker_count is not None and (type(speaker_count) is not int or not 1 <= speaker_count <= MAX_SPEAKERS):
        raise ValueError("Invalid requested speaker count.")
    if len(turns) > MAX_TURNS:
        raise ValueError("Too many speaker turns to match safely.")
    spans, conflicts = _evidence(turns)
    if window_ids is not None and any(type(window_ids.get(key)) is not int for key in spans):
        raise ValueError("Each speaker needs a source window.")
    voices = []
    for speaker, samples in spans.items():
        window = speaker if window_ids is None else window_ids[speaker]
        center = _center(samples, embed)
        local = _Voice({speaker}, {window}, conflicts[speaker], center, center)
        matches = nlargest(2, ((local.score(voice), i) for i, voice in enumerate(voices)))
        if (matches and matches[0][0] >= MIN_SIMILARITY
                and (len(matches) == 1 or matches[0][0] - matches[1][0] >= MIN_MARGIN)):
            voices[matches[0][1]].absorb(local)
        else:
            voices.append(local)
        if len(voices) > MAX_SPEAKERS:
            if speaker_count is not None:
                _reduce(voices, speaker_count)
            if len(voices) > MAX_SPEAKERS:
                raise ValueError(f"Speaker labeling supports up to {MAX_SPEAKERS} speakers.")
    if speaker_count is not None:
        _reduce(voices, speaker_count)
    ids = {member: i for i, voice in enumerate(voices) for member in voice.members}
    return [SpeakerTurn(t.start, t.end, ids[t.speaker]) for t in turns]
