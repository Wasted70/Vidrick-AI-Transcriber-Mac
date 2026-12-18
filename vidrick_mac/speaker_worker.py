"""Cancellable, isolated CPU speaker analysis for one private Mac job."""

from array import array
import json
import math
import os
from pathlib import Path
import sys
import wave

if __name__ == "__main__" and not __package__:
    # Source preview runs this file with -I -B inside the job's private cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidrick_mac import diarization as speakers
from vidrick_mac.environment import app_data_root
from vidrick_mac.setup_io import _managed_path, _open_read, setup_data_root
from vidrick_mac.speaker_alignment import SpeakerTurn
from vidrick_mac.speaker_linking import link_speakers


SAMPLES_PER_MS = 16
LONG_RECORDING_MS = 20 * 60_000
WINDOW_MS = 15 * 60_000
CONTEXT_MS = 3000


def _read_pcm(audio, start: int, end: int) -> bytes:
    first = start * SAMPLES_PER_MS
    count = min(end * SAMPLES_PER_MS, audio.getnframes()) - first
    if count <= 0:
        raise ValueError("Invalid speaker analysis window.")
    audio.setpos(first)
    data = audio.readframes(count)
    if len(data) != count * 2:
        raise ValueError("The recording ended unexpectedly during speaker analysis.")
    return data


def _short_recording(engine, pcm, count, progress, stage):
    """Retry fragmented automatic results only when there is useful evidence."""
    turns = engine.diarize(pcm, count, 0.50 if count else 0.82, progress)
    if count or not turns:
        return turns
    durations = {}
    for turn in turns:
        durations[turn.speaker] = durations.get(turn.speaker, 0) + turn.end - turn.start
    if len(durations) <= 2:
        return turns
    # Prefer a constrained second pass for two dominant voices plus fragments.
    top = sorted(durations.values(), reverse=True)
    if sum(top[:2]) >= 0.78 * sum(top):
        retry_count, threshold = 2, 0.50
    elif len(durations) > 6:
        retry_count, threshold = None, 0.92
    else:
        return turns
    stage("refining")
    retry = engine.diarize(pcm, retry_count, threshold, progress)
    return retry or turns


def analyze(audio, engine, count, report, stage) -> list[SpeakerTurn]:
    if (audio.getframerate() != 16000 or audio.getnchannels() != 1
            or audio.getsampwidth() != 2 or audio.getcomptype() != "NONE" or not audio.getnframes()):
        raise ValueError("Speaker analysis needs nonempty 16 kHz mono PCM audio.")
    duration = (audio.getnframes() + SAMPLES_PER_MS - 1) // SAMPLES_PER_MS
    if duration < LONG_RECORDING_MS:
        return _short_recording(engine, _read_pcm(audio, 0, duration), count, report, stage)

    # Clustering the whole file needs a quadratic distance matrix. Evenly
    # divide it, keeping a little extra context on either side of each cut.
    windows = (duration + WINDOW_MS - 1) // WINDOW_MS
    turns = []
    window_ids = {}
    for index in range(windows):
        start = duration * index // windows
        end = duration * (index + 1) // windows
        left, right = max(0, start - CONTEXT_MS), min(duration, end + CONTEXT_MS)

        def progress(done, total):
            if total > 0:
                report(index * total + done, windows * total)

        # A participant may be absent from any particular window. Apply the
        # requested count when matching voices across the whole recording.
        # A looser 0.96 merged distinct speakers in sparsely voiced windows,
        # before the global matcher had a chance to compare their samples.
        local = engine.diarize(_read_pcm(audio, left, right), None, 0.90, progress)
        ids = {}
        for turn in local:
            a, b = max(start, left + turn.start), min(end, left + turn.end)
            if b <= a:
                continue
            if turn.speaker not in ids:
                identity = len(window_ids)
                ids[turn.speaker] = identity
                window_ids[identity] = index
            turns.append(SpeakerTurn(a, b, ids[turn.speaker]))
            if len(turns) > speakers.MAX_TURNS:
                raise ValueError("Too many speaker turns. Try a shorter recording.")
    if not turns:
        return []

    def embed(start, end):
        return engine.embed(_read_pcm(audio, start, end))

    stage("matching")
    return link_speakers(turns, embed, count, window_ids=window_ids)


def _worker(mode: str) -> None:
    speakers.check_system()
    from vidrick_mac.speaker_native import NativeSpeakers

    checking = mode == "check"
    if not checking and mode not in ("auto", "2", "3", "4", "5"):
        raise ValueError("Choose Automatic or a speaker count between 2 and 5.")
    directory = Path.cwd()
    root = setup_data_root()
    parent = root / "work" if checking else app_data_root() / "runtime-output"
    if directory.parent != parent or not directory.name.startswith("setup-" if checking else "job-"):
        raise ValueError("Speaker analysis requires a private Vidrick working directory.")
    _managed_path(directory, parent)
    folder = directory / "speakers" if checking else speakers.speaker_folder(root)
    speakers.check_files(folder, verify=True)
    last = -1

    def stage(name):
        nonlocal last
        last = -1
        os.write(2, f"vidrick_speakers {name}\n".encode("ascii"))

    def report(done, total):
        nonlocal last
        if 0 <= done <= total and total > 0:
            value = min(99, done * 100 // total)
            if value > last:
                last = value
                os.write(2, f"vidrick_speakers {value}%\n".encode("ascii"))

    with NativeSpeakers(folder / speakers.API_LIBRARY, folder / speakers.SEGMENT_MODEL,
                        folder / speakers.EMBEDDING) as engine:
        if checking:
            engine.diarize(bytes(32000), None, 0.82, report)
            # A single silent window bypasses voice comparison. Test that
            # model separately with a generated one-second frequency sweep.
            probe = array("h", (int(5000 * math.sin(i * (0.06 + i * 0.000002))) for i in range(16000)))
            if not engine.embed(probe.tobytes()):
                raise RuntimeError("The voice comparison model failed its setup check.")
            return
        count = None if mode == "auto" else int(mode)
        with _open_read(directory / "recording.wav") as source, wave.open(source, "rb") as audio:
            turns = analyze(audio, engine, count, report, stage)
    if len(turns) > speakers.MAX_TURNS:
        raise ValueError("Too many speaker turns. Try a shorter recording.")
    # Speaker vectors and audio never enter the result, even for long jobs.
    with (directory / speakers.TURN_FILE).open("x", encoding="ascii") as output:
        json.dump([(t.start, t.end, t.speaker) for t in turns], output, separators=(",", ":"))


def main(args: list[str]) -> int:
    try:
        if len(args) != 1:
            return 2
        _worker(args[0])
        return 0
    except Exception as error:
        detail = " ".join(str(error).split())[:500] or type(error).__name__
        os.write(2, f"Speaker labeling failed. {detail}\n".encode("utf-8", errors="replace"))
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
