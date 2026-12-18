"""Small binding to the pinned sherpa-onnx 1.13.4 C API in the isolated worker.

The worker verifies all assets before opening this context. Audio and speaker
vectors stay in memory for the duration of one recording.
"""

from array import array
import ctypes as c
import math
import os
from pathlib import Path
from typing import Callable

from .diarization import MAX_TURNS, check_system
from .speaker_alignment import MAX_SPEAKERS, SpeakerTurn


_RATE = 16_000
_FLOATS = c.POINTER(c.c_float)
_PROGRESS = c.CFUNCTYPE(c.c_int32, c.c_int32, c.c_int32)


# In this API version the segmentation model's nested "pyannote" structure
# contains only "const char *model", giving both model configs the same layout.
class _Model(c.Structure):
    _fields_ = [("model", c.c_char_p), ("num_threads", c.c_int32),
                ("debug", c.c_int32), ("provider", c.c_char_p)]


class _Clustering(c.Structure):
    _fields_ = [("num_clusters", c.c_int32), ("threshold", c.c_float)]


class _Config(c.Structure):
    _fields_ = [("segmentation", _Model), ("embedding", _Model), ("clustering", _Clustering),
                ("min_duration_on", c.c_float), ("min_duration_off", c.c_float)]


class _Segment(c.Structure):
    _fields_ = [("start", c.c_float), ("end", c.c_float), ("speaker", c.c_int32)]


class _API:
    def __init__(self, path: Path):
        lib = c.CDLL(str(path))

        def bind(name, result, *args):
            function = getattr(lib, "SherpaOnnx" + name)
            function.restype = result
            function.argtypes = args
            return function

        if bind("GetVersionStr", c.c_char_p)() != b"1.13.4":
            raise RuntimeError("The installed speaker engine version is incompatible.")
        handle = c.c_void_p
        config = c.POINTER(_Config)
        segments = c.POINTER(_Segment)
        diarizer = "OfflineSpeakerDiarization"
        self.create = bind("Create" + diarizer, handle, config)
        self.destroy = bind("Destroy" + diarizer, None, handle)
        self.rate = bind(diarizer + "GetSampleRate", c.c_int32, handle)
        self.configure = bind(diarizer + "SetConfig", None, handle, config)
        self.process = bind(diarizer + "ProcessWithCallbackNoArg", handle,
                            handle, _FLOATS, c.c_int32, _PROGRESS)
        self.count = bind(diarizer + "ResultGetNumSegments", c.c_int32, handle)
        self.sort = bind(diarizer + "ResultSortByStartTime", segments, handle)
        self.free_segments = bind(diarizer + "DestroySegment", None, segments)
        self.free_result = bind(diarizer + "DestroyResult", None, handle)

        extractor = "SpeakerEmbeddingExtractor"
        self.create_extractor = bind("Create" + extractor, handle, c.POINTER(_Model))
        self.destroy_extractor = bind("Destroy" + extractor, None, handle)
        self.dimension = bind(extractor + "Dim", c.c_int32, handle)
        self.new_stream = bind(extractor + "CreateStream", handle, handle)
        self.feed = bind("OnlineStreamAcceptWaveform", None, handle, c.c_int32, _FLOATS, c.c_int32)
        self.finish = bind("OnlineStreamInputFinished", None, handle)
        self.ready = bind(extractor + "IsReady", c.c_int32, handle, handle)
        self.compute = bind(extractor + "ComputeEmbedding", _FLOATS, handle, handle)
        self.free_vector = bind(extractor + "DestroyEmbedding", None, _FLOATS)
        self.free_stream = bind("DestroyOnlineStream", None, handle)


def _samples(pcm: bytes):
    # Apple Silicon is little-endian. The ctypes view keeps the array alive
    # without creating a Python list or passing millions of ctypes arguments.
    if len(pcm) % 2 or len(pcm) > 2 * _RATE * 20 * 60:
        raise ValueError("Expected at most 20 minutes of 16-bit mono audio.")
    samples = array("f", (value / 32768.0 for value in memoryview(pcm).cast("h")))
    return (c.c_float * len(samples)).from_buffer(samples)


class NativeSpeakers:
    """Reuse the native models across consecutive windows of a single job."""

    def __init__(self, library: Path, segmentation: Path, embedding: Path):
        check_system()
        if not all(path.is_absolute() for path in (library, segmentation, embedding)):
            raise ValueError("Speaker models and libraries need absolute paths.")
        self._api = _API(library)
        threads = min(4, os.cpu_count() or 1)
        self._config = _Config(_Model(os.fsencode(segmentation), threads, 0, b"cpu"),
                               _Model(os.fsencode(embedding), threads, 0, b"cpu"),
                               _Clustering(-1, 0.82), 0.20, 0.35)
        self._engine = None
        self._extractor = None

    def __enter__(self):
        if self._engine:
            raise RuntimeError("The speaker engine is already running.")
        self._engine = self._api.create(c.byref(self._config))
        if not self._engine:
            raise RuntimeError("Could not start the local speaker engine.")
        if self._api.rate(self._engine) != _RATE:
            self.close()
            raise RuntimeError("The speaker model requires a different sample rate.")
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        if self._extractor:
            self._api.destroy_extractor(self._extractor)
            self._extractor = None
        if self._engine:
            self._api.destroy(self._engine)
            self._engine = None

    def diarize(self, pcm: bytes, count: int | None, threshold: float,
                progress: Callable[[int, int], None]) -> list[SpeakerTurn]:
        if not self._engine:
            raise RuntimeError("The speaker engine is not running.")
        if count is not None and (type(count) is not int or not 1 <= count <= MAX_SPEAKERS):
            raise ValueError("Invalid speaker count.")
        if not 0 < threshold <= 2:
            raise ValueError("Invalid speaker clustering threshold.")
        if not pcm:
            return []
        samples = _samples(pcm)
        api = self._api
        self._config.clustering = _Clustering(count or -1, threshold)
        api.configure(self._engine, c.byref(self._config))
        failure = None

        @_PROGRESS
        def report(done, total):
            # ctypes cannot propagate callback exceptions across the C boundary.
            nonlocal failure
            if failure is None:
                try:
                    progress(done, total)
                except BaseException as error:
                    failure = error
            return 0

        result = api.process(self._engine, samples, len(samples), report)
        if not result:
            raise RuntimeError("The speaker engine did not return a result.")
        try:
            if failure is not None:
                raise failure
            return self._turns(result, (len(samples) + 15) // 16)
        finally:
            api.free_result(result)

    def _turns(self, result, duration_ms: int) -> list[SpeakerTurn]:
        api = self._api
        count = api.count(result)
        if not 0 <= count <= MAX_TURNS:
            raise RuntimeError("Invalid number of speaker turns.")
        if not count:
            return []
        segments = api.sort(result)
        if not segments:
            raise RuntimeError("The speaker engine returned no timing data.")
        turns = []
        try:
            for index in range(count):
                row = segments[index]
                if (not 0 <= row.start <= row.end or not math.isfinite(row.end)
                        or row.speaker < 0):
                    raise RuntimeError("The speaker engine returned an invalid turn.")
                # Short inputs can be padded to a complete model window.
                start = round(row.start * 1000)
                end = min(duration_ms, round(row.end * 1000))
                if start < end:
                    turns.append(SpeakerTurn(start, end, row.speaker))
        finally:
            api.free_segments(segments)
        return turns

    def embed(self, pcm: bytes) -> tuple[float, ...] | None:
        """Copy one voice vector for cross-window matching, if usable."""
        if not self._engine:
            raise RuntimeError("The speaker engine is not running.")
        if not pcm:
            return None
        samples = _samples(pcm)
        api = self._api
        if not self._extractor:
            self._extractor = api.create_extractor(c.byref(self._config.embedding))
            if not self._extractor:
                raise RuntimeError("Could not start the voice comparison model.")
        size = api.dimension(self._extractor)
        if not 0 < size <= 4096:
            raise RuntimeError("The voice comparison model returned an invalid dimension.")
        stream = api.new_stream(self._extractor)
        if not stream:
            raise RuntimeError("Could not prepare the speaker audio.")
        try:
            api.feed(stream, _RATE, samples, len(samples))
            api.finish(stream)
            if not api.ready(self._extractor, stream):
                return None
            vector = api.compute(self._extractor, stream)
            if not vector:
                return None
            try:
                values = tuple(vector[:size])
                return values if any(values) and all(map(math.isfinite, values)) else None
            finally:
                api.free_vector(vector)
        finally:
            api.free_stream(stream)
