"""Exercise the pinned C binding using synthetic memory and no installed libraries."""

import ctypes as c
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import Mock, patch

from vidrick_mac import speaker_native as native
from vidrick_mac.setup_io import SetupError
from vidrick_mac.speaker_alignment import SpeakerTurn


ROOT = Path(__file__).resolve().parents[1] / "test-output" / "speaker fixtures"
PATHS = (ROOT / "fake.dylib", ROOT / "segmentation.onnx", ROOT / "embedding.onnx")


class NativeSpeakerTests(unittest.TestCase):
    def setUp(self):
        self.load = self.enterContext(patch.object(c, "CDLL"))
        self.lib = self.load.return_value
        self.lib.SherpaOnnxGetVersionStr.return_value = b"1.13.4"
        self.lib.SherpaOnnxCreateOfflineSpeakerDiarization.return_value = 100
        self.lib.SherpaOnnxOfflineSpeakerDiarizationGetSampleRate.return_value = 16000

    def engine(self):
        with patch.object(native, "check_system"):
            return native.NativeSpeakers(*PATHS)

    def test_non_native_system_never_opens_library(self):
        for system, machine in (("Windows", "ARM64"), ("Darwin", "x86_64")):
            with self.subTest(host=(system, machine)), patch("platform.system", return_value=system), \
                    patch("platform.machine", return_value=machine), self.assertRaises(SetupError):
                native.NativeSpeakers(*PATHS)
        self.load.assert_not_called()

    def test_incompatible_abi_never_receives_config(self):
        self.lib.SherpaOnnxGetVersionStr.return_value = b"2.0.4"
        with self.assertRaisesRegex(RuntimeError, "version"):
            self.engine()
        self.lib.SherpaOnnxCreateOfflineSpeakerDiarization.assert_not_called()

    def test_failed_initialization_cleans_up_only_live_handles(self):
        self.lib.SherpaOnnxOfflineSpeakerDiarizationGetSampleRate.return_value = 8000
        with self.assertRaisesRegex(RuntimeError, "sample rate"), self.engine():
            self.fail("Should not open")
        self.lib.SherpaOnnxCreateOfflineSpeakerDiarization.return_value = None
        with self.assertRaisesRegex(RuntimeError, "start"), self.engine():
            self.fail("Should not open")
        self.lib.SherpaOnnxDestroyOfflineSpeakerDiarization.assert_called_once_with(100)

    @unittest.skipUnless(c.sizeof(c.c_void_p) == 8, "64-bit target ABI")
    def test_pinned_layout_and_configuration(self):
        self.assertEqual((c.sizeof(native._Config), native._Config.embedding.offset,
                          native._Config.clustering.offset, c.sizeof(native._Segment)), (64, 24, 48, 12))
        with patch("os.cpu_count", return_value=32), self.engine() as engine:
            config = engine._config
            self.assertEqual(config.segmentation.model, os.fsencode(PATHS[1]))
            self.assertEqual(config.embedding.model, os.fsencode(PATHS[2]))
            for model in (config.segmentation, config.embedding):
                self.assertEqual((model.num_threads, model.debug, model.provider), (4, 0, b"cpu"))
            self.assertAlmostEqual(config.min_duration_on, 0.20)
            self.assertAlmostEqual(config.min_duration_off, 0.35)

    def test_pcm_progress_real_callback_timing_and_cleanup(self):
        events = []
        pcm = struct.pack("<hhhh", -32768, 0, 16384, 32767) * 4000
        rows = (native._Segment * 3)((0.001, 0.25, 7), (0.288, 1.1, 4), (1.2, 1.6, 7))

        def process(handle, samples, size, callback):
            self.assertEqual((handle, size), (100, 16000))
            self.assertEqual(samples[:4], [-1.0, 0.0, 0.5, 32767 / 32768])
            self.assertEqual(callback(1, 2), 0)
            self.assertEqual(callback(2, 2), 0)
            return 200

        with self.engine() as engine:
            api = engine._api
            api.process.side_effect = process
            api.count.return_value = 3
            api.sort.return_value = rows
            turns = engine.diarize(pcm, 2, 0.82, lambda a, b: events.append((a, b)))
            self.assertEqual(events, [(1, 2), (2, 2)])
            self.assertEqual(turns, [SpeakerTurn(1, 250, 7), SpeakerTurn(288, 1000, 4)])
            self.assertEqual(engine._config.clustering.num_clusters, 2)
            api.free_segments.assert_called_once_with(rows)
            api.free_result.assert_called_once_with(200)
            api.count.return_value = 0
            self.assertEqual(engine.diarize(pcm, None, 0.92, Mock()), [])
            self.assertEqual(engine._config.clustering.num_clusters, -1)
            self.assertAlmostEqual(engine._config.clustering.threshold, 0.92)
            self.assertEqual(api.configure.call_count, 2)
            api.sort.assert_called_once()
        api.destroy.assert_called_once_with(100)
        api.create_extractor.assert_not_called()
        with self.assertRaises(RuntimeError):
            engine.diarize(pcm, None, 0.82, Mock())

    def test_invalid_window_parameters_never_reach_native_code(self):
        with self.engine() as engine:
            for sample, count, threshold in ((b"x", 1, 0.82), (b"xx", True, 0.82),
                                             (b"xx", 0, 0.82), (b"xx", 65, 0.82),
                                             (b"xx", None, float("nan"))):
                with self.assertRaises(ValueError):
                    engine.diarize(sample, count, threshold, Mock())
            self.assertEqual(engine.diarize(b"", None, 0.82, Mock()), [])
            engine._api.process.assert_not_called()

    def test_callback_exception_propagates_after_releasing_result(self):
        with self.engine() as engine:
            api = engine._api
            api.process.side_effect = lambda h, s, n, callback: callback(1, 1) or 51
            with self.assertRaisesRegex(OSError, "progress"):
                engine.diarize(b"xx", None, 0.82, Mock(side_effect=OSError("progress")))
            api.free_result.assert_called_once_with(51)
            api.count.assert_not_called()

    def test_invalid_native_result_is_bounded_and_freed(self):
        with self.engine() as engine:
            api = engine._api
            api.process.return_value = 200
            api.count.return_value = native.MAX_TURNS + 1
            with self.assertRaises(RuntimeError):
                engine.diarize(b"xx", None, 0.82, Mock())
            api.sort.assert_not_called()
            api.count.return_value = 1
            api.sort.return_value = (native._Segment * 1)((0.1, float("nan"), 1))
            with self.assertRaises(RuntimeError):
                engine.diarize(b"xx", None, 0.82, Mock())
            self.assertEqual(api.free_result.call_count, 2)
            api.free_segments.assert_called_once()

    def test_copy_voice_vectors_before_freeing_and_discard_unusable_vectors(self):
        with self.engine() as engine:
            api = engine._api
            api.create_extractor.return_value = 300
            api.new_stream.return_value = 400
            api.dimension.return_value = 2
            api.ready.side_effect = [True, True, True, False]
            values = (c.c_float * 2)(1.0, 0.5)
            api.compute.side_effect = [values, (c.c_float * 2)(0, 0), (c.c_float * 2)(1, float("nan"))]
            api.free_vector.side_effect = lambda vector: vector.__setitem__(0, 0)
            self.assertIsNone(engine.embed(b""))
            self.assertEqual(engine.embed(b"xx"), (1.0, 0.5))
            for _ in range(3):
                self.assertIsNone(engine.embed(b"xx"))
            api.create_extractor.assert_called_once()
            self.assertEqual(api.finish.call_count, 4)
            self.assertEqual(api.free_vector.call_count, 3)
            self.assertEqual(api.free_stream.call_count, 4)
        api.destroy_extractor.assert_called_once_with(300)
        api.destroy.assert_called_once_with(100)

    def test_embedding_failure_releases_stream_and_extractor(self):
        with self.assertRaisesRegex(RuntimeError, "inference"), self.engine() as engine:
            api = engine._api
            api.create_extractor.return_value = 300
            api.dimension.return_value = 512
            api.new_stream.return_value = 400
            api.compute.side_effect = RuntimeError("inference")
            engine.embed(b"xx")
        api.free_vector.assert_not_called()
        api.free_stream.assert_called_once_with(400)
        api.destroy_extractor.assert_called_once_with(300)


if __name__ == "__main__":
    unittest.main()
