"""Run the actual packaged speaker worker in a disposable Apple Silicon build."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import wave


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from vidrick_mac import diarization, setup_service
from vidrick_mac.environment import preview_data_directory
from vidrick_mac.setup_io import setup_data_root
from vidrick_mac.speaker_alignment import speaker_labels


def conversation(folder: Path):
    """Use two installed system voices if speech synthesis is available."""
    turns = [
        ("Samantha", "The train leaves at nine tomorrow morning. Can we meet by the station?"),
        ("Daniel", "That sounds good to me. I will bring the tickets and a map of the city."),
        ("Samantha", "Thank you for getting the tickets. I'll see you by the front entrance."),
    ]
    pcm = bytearray()
    timings = []
    for index, (voice, words) in enumerate(turns):
        clip = folder / f"voice-{index}.wav"
        subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(clip), "--file-format=WAVE",
                        "--data-format=LEI16@16000", words], check=True, timeout=25)
        with wave.open(str(clip), "rb") as source:
            if (source.getframerate(), source.getsampwidth(), source.getnchannels()) != (16000, 2, 1):
                raise ValueError("Unexpected speech format")
            data = source.readframes(source.getnframes())
        if len(data) < 32000 or not any(data):
            raise ValueError("No synthetic speech")
        start = len(pcm) // 32
        pcm.extend(data)
        timings.append((start, len(pcm) // 32))
        pcm.extend(bytes(16000))
    return pcm, timings


def verify(executable: Path, home: Path, installed: Path):
    # The bundle derives its own Application Support path from HOME. Keep
    # even temporary recordings and models outside the image being uploaded.
    env = {key: value for key, value in os.environ.items() if not key.startswith("DYLD_")}
    env.update(HOME=str(home), TMPDIR=str(home))
    data = preview_data_directory(home)
    root = data / "local-setup"
    work = root / "work/setup-probe"
    staging = work / "speakers"
    shutil.copytree(installed, staging)
    command = [str(executable), "--speaker-worker"]
    subprocess.run([*command, "check"], cwd=work, env=env, check=True, timeout=120)
    destination = diarization.speaker_folder(root)
    destination.parent.mkdir()
    staging.rename(destination)
    print("The packaged app loaded both speaker models.", flush=True)

    def analyze(name, pcm):
        job = data / "runtime-output" / f"job-{name}"
        job.mkdir(parents=True)
        with wave.open(str(job / "recording.wav"), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(pcm)
        subprocess.run([*command, "auto"], cwd=job, env=env, check=True, timeout=120)
        return diarization.read_turns(job)

    if analyze("silence", bytes(32000)):
        raise RuntimeError("The speaker engine reported speech in silence.")
    print("The packaged speaker worker returned no turns for silence.", flush=True)
    try:
        pcm, timings = conversation(home)
    except (OSError, ValueError, EOFError, wave.Error, subprocess.SubprocessError) as error:
        # Some runner images have no installed voices. The model and file
        # protocol checks above remain mandatory on every build.
        print(f"::warning::Optional two-voice synthesis unavailable ({type(error).__name__}).")
        return
    labels = speaker_labels(timings, analyze("conversation", pcm))
    print("Synthetic conversation: " + ", ".join(labels), flush=True)
    if labels != ["Speaker 1", "Speaker 2", "Speaker 1"]:
        raise RuntimeError("The packaged engine did not distinguish the two returning voices.")


def main():
    diarization.check_system()
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Run this check in the private preview build.")
    app, = (PROJECT / "dist").glob("mac-preview-*/Vidrick.app")
    ca, = (app / "Contents/Resources").rglob("cacert.pem")
    os.environ["SSL_CERT_FILE"] = str(ca)
    root = setup_data_root()
    parent = root / "work"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="setup-", dir=parent) as work:
        setup_service._install_speakers(root, Path(work), threading.Event(), lambda event: None)
    tests = PROJECT / "test-output"
    tests.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="speaker home ", dir=tests) as folder:
        verify(app / "Contents/MacOS/Vidrick", Path(folder).resolve(), diarization.speaker_folder(root))


if __name__ == "__main__":
    main()
