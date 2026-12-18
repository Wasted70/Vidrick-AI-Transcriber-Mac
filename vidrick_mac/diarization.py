"""Local speaker assets and the isolated worker's small file protocol.

Only explicit native Easy setup downloads files. The UI checks metadata only.
The child checks every digest before loading any library or model.
"""

import hashlib
import json
from pathlib import Path
import platform
import sys

from .environment import is_bundled_mac
from .setup_io import Artifact, SetupError, _managed_path, _open_read, _regular_file, setup_data_root
from .speaker_alignment import MAX_SPEAKERS, MAX_TIMESTAMP_MS, SpeakerTurn


_RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
# The 1.27.0 runtime in the default 1.13.4 arm64 package targets macOS 15.5.
# The project's 1.24.4 variant retains the same sherpa API and targets 14.0.
ENGINE = "sherpa-onnx-v1.13.4-onnxruntime-1.24.4-osx-arm64-shared"
SEGMENTATION = "sherpa-onnx-pyannote-segmentation-3-0"
EMBEDDING = "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
API_LIBRARY = "libsherpa-onnx-c-api.dylib"
RUNTIME_LIBRARY = "libonnxruntime.1.24.4.dylib"
SEGMENT_MODEL = "model.int8.onnx"
ENGINE_ARCHIVE = Artifact(
    ENGINE + ".tar.bz2", _RELEASE + "v1.13.4/" + ENGINE + ".tar.bz2",
    "cb4198f8dee474d16e3ff98a4cd2448e3a9a10195a4809e13b738934beab4aad", 31192017,
)
SEGMENT_ARCHIVE = Artifact(
    SEGMENTATION + ".tar.bz2", _RELEASE + "speaker-segmentation-models/" + SEGMENTATION + ".tar.bz2",
    "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488", 6958444,
)
EMBEDDING_MODEL = Artifact(
    EMBEDDING, _RELEASE + "speaker-recongition-models/" + EMBEDDING,
    "f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498", 39593762,
)
FILES = {
    API_LIBRARY: (4141464, "f33688e3fea2c8ac401380da9cc3a295a9ac6a646c0f5541204ae5529e8844bb"),
    RUNTIME_LIBRARY: (35418600, "872533f130f1839a5bc01788ddb4f75c83a189763441ba1178788ed965449289"),
    SEGMENT_MODEL: (1540506, "d582f4b4c6b48205de7e0643c57df0df5615a3c176189be3fc461e9d18827b5d"),
    EMBEDDING: (EMBEDDING_MODEL.size, EMBEDDING_MODEL.sha256),
    "LICENSE": (1061, "14d7016ad68e7394d6e6b78d96cc2ae431c905287b89674cfdf021e79e62b8ba"),
}
MAX_TURNS = 100_000
MAX_TURN_BYTES = 8 * 1024 * 1024
TURN_FILE = "speakers.json"
SETUP_MESSAGE = "Choose Label speakers in Engine & Models and run Set Up on This Mac again."


def check_system() -> None:
    if platform.system() != "Darwin" or platform.machine().lower() != "arm64":
        raise SetupError("Speaker labeling requires an Apple Silicon Mac.")
    version = platform.mac_ver()[0].partition(".")[0]
    if not version.isdigit() or int(version) < 14:
        raise SetupError("Speaker labeling needs macOS 14 or later. Turn off Label speakers to continue without it.")


def speaker_folder(root: Path) -> Path:
    return _managed_path(root / "tools" / ENGINE, root)


def check_files(folder: Path, *, verify: bool) -> None:
    for name, (size, digest) in FILES.items():
        path = _managed_path(folder / name, folder)
        if _regular_file(path).st_size != size:
            raise SetupError(SETUP_MESSAGE)
        if verify:
            with _open_read(path) as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                    raise SetupError(SETUP_MESSAGE)


def speakers_installed() -> bool:
    try:
        check_system()
        check_files(speaker_folder(setup_data_root()), verify=False)
        return True
    except (OSError, SetupError):
        return False


def worker_command(mode: str) -> list[str]:
    if is_bundled_mac():
        return [sys.executable, "--speaker-worker", mode]
    return [sys.executable, "-I", "-B", str(Path(__file__).with_name("speaker_worker.py")), mode]


def read_turns(directory: Path) -> list[SpeakerTurn]:
    """Accept only the worker's bounded integer millisecond triples."""
    try:
        with _open_read(directory / TURN_FILE) as source:
            data = source.read(MAX_TURN_BYTES + 1)
        if len(data) > MAX_TURN_BYTES:
            raise ValueError
        rows = json.loads(data.decode("ascii"))
        if not isinstance(rows, list) or len(rows) > MAX_TURNS:
            raise ValueError
        turns = []
        voices = set()
        for row in rows:
            if not isinstance(row, list) or len(row) != 3 or any(type(i) is not int for i in row):
                raise ValueError
            start, end, speaker = row
            if not 0 <= start < end <= MAX_TIMESTAMP_MS or not 0 <= speaker <= 2**31 - 1:
                raise ValueError
            voices.add(speaker)
            if len(voices) > MAX_SPEAKERS:
                raise ValueError
            turns.append(SpeakerTurn(start, end, speaker))
        return turns
    except (OSError, ValueError, RecursionError, SetupError) as error:
        raise ValueError("The speaker engine returned an unreadable result. " + SETUP_MESSAGE) from error
