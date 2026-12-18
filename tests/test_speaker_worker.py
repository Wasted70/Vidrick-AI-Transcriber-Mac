"""Exercise the isolated speaker worker with synthetic audio and model results."""

from itertools import groupby
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

from vidrick_mac import bundle_launcher, diarization, speaker_native, speaker_worker as worker
from vidrick_mac.speaker_alignment import SpeakerTurn


PROJECT = Path(__file__).resolve().parents[1]


class SpeakerWorkerTests(unittest.TestCase):
    def setUp(self):
        (PROJECT / "test-output").mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=PROJECT / "test-output", prefix="speaker worker ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.job = self.root / "runtime-output" / "job-synthetic"
        self.job.mkdir(parents=True)
        self.addCleanup(patch.stopall)
        self.engine = Mock()
        self.events = []

    def configure_worker(self, cwd):
        patch.object(diarization, "check_system").start()
        patch.object(worker, "app_data_root", return_value=self.root).start()
        patch.object(worker, "setup_data_root", return_value=self.root / "local-setup").start()
        patch.object(Path, "cwd", return_value=cwd).start()
        self.check = patch.object(diarization, "check_files").start()
        self.native = patch.object(speaker_native, "NativeSpeakers").start()
        self.native.return_value.__enter__.return_value = self.engine
        patch.object(worker.os, "write", side_effect=lambda fd, line: self.events.append(line)).start()

    def recording(self, milliseconds, *, channels=1):
        path = self.job / "recording.wav"
        with wave.open(str(path), "wb") as file:
            file.setparams((channels, 2, 16000, 0, "NONE", "not compressed"))
            file.writeframes(bytes(32 * channels * milliseconds))
        return path

    def test_source_and_bundle_entry_points_use_private_interpreter_without_tk(self):
        with patch.object(diarization, "is_bundled_mac", return_value=False):
            command = diarization.worker_command("auto")
            self.assertEqual(command[:3], [sys.executable, "-I", "-B"])
            self.assertEqual(Path(command[3]).resolve(), Path(worker.__file__).resolve())
        with patch.object(diarization, "is_bundled_mac", return_value=True):
            command = diarization.worker_command("3")
        with patch.object(sys, "argv", command), patch.object(worker, "main", return_value=0) as run, \
                patch.object(bundle_launcher, "inspect_environment") as gui:
            self.assertEqual(bundle_launcher.main(), 0)
            gui.assert_not_called()
            run.assert_called_once_with(["3"])

    def test_windows_worker_exits_before_accessing_files_or_library(self):
        with patch("platform.system", return_value="Windows"), patch.object(Path, "cwd") as cwd, \
                patch.object(speaker_native, "NativeSpeakers") as native, patch.object(worker.os, "write"):
            self.assertEqual(worker.main(["auto"]), 2)
            cwd.assert_not_called()
            native.assert_not_called()

    def test_worker_rejects_untrusted_cwd_or_unexpected_mode(self):
        self.configure_worker(self.root)
        for args in ([], ["1"], ["auto", "/other/file"], ["auto"], ["check"]):
            self.assertEqual(worker.main(args), 2)
        self.native.assert_not_called()

    def test_setup_exercises_both_models_without_using_a_recording(self):
        folder = self.root / "local-setup/work/setup-test"
        folder.mkdir(parents=True)
        self.configure_worker(folder)
        self.engine.embed.return_value = (1.0, 0.5)
        self.assertEqual(worker.main(["check"]), 0)
        self.check.assert_called_once_with(folder / "speakers", verify=True)
        self.assertEqual(self.engine.diarize.call_args.args[0], bytes(32000))
        self.assertNotEqual(self.engine.embed.call_args.args[0], bytes(32000))
        self.assertEqual(list(folder.iterdir()), [])
        self.engine.embed.return_value = None
        self.assertEqual(worker.main(["check"]), 2)

    def test_manual_worker_publishes_only_turns_and_real_progress(self):
        self.configure_worker(self.job)
        self.recording(2000)

        def run(pcm, count, threshold, report):
            self.assertEqual((len(pcm), count, threshold), (64000, 2, 0.5))
            for done in (1, 1, 0, 3, 4):
                report(done, 3)
            return [SpeakerTurn(0, 950, 33), SpeakerTurn(1000, 2000, 1)]

        self.engine.diarize.side_effect = run
        self.assertEqual(worker.main(["2"]), 0)
        self.check.assert_called_once_with(diarization.speaker_folder(self.root / "local-setup"), verify=True)
        self.assertEqual(self.events, [b"vidrick_speakers 33%\n", b"vidrick_speakers 99%\n"])
        self.assertEqual(diarization.read_turns(self.job), [SpeakerTurn(0, 950, 33), SpeakerTurn(1000, 2000, 1)])
        self.assertEqual({p.name for p in self.job.iterdir()}, {"recording.wav", "speakers.json"})
        self.engine.embed.assert_not_called()

    def test_integrity_error_never_loads_native_library(self):
        self.configure_worker(self.job)
        self.check.side_effect = diarization.SetupError("integrity check failed")
        self.assertEqual(worker.main(["auto"]), 2)
        self.native.assert_not_called()
        self.assertFalse((self.job / diarization.TURN_FILE).exists())

    def test_auto_rechecks_fragmented_interview_with_two_dominant_voices(self):
        self.configure_worker(self.job)
        self.recording(15000)
        pair = [SpeakerTurn(0, 7000, 0), SpeakerTurn(7000, 14000, 1)]

        def run(pcm, count, threshold, report):
            report(1, 1)
            return pair if count == 2 else pair + [SpeakerTurn(14000, 15000, 3)]

        self.engine.diarize.side_effect = run
        self.assertEqual(worker.main(["auto"]), 0)
        self.assertEqual(diarization.read_turns(self.job), pair)
        self.assertEqual([c.args[1:3] for c in self.engine.diarize.call_args_list], [(None, 0.82), (2, 0.5)])
        self.assertEqual(self.events, [b"vidrick_speakers 99%\n", b"vidrick_speakers refining\n",
                                       b"vidrick_speakers 99%\n"])

    def test_long_audio_clips_context_and_links_reversed_voice_order(self):
        # Compress the window lengths, retaining real sample and timestamp units.
        calls = []

        def run(pcm, count, threshold, report):
            calls.append((len(pcm), count, threshold))
            report(1, 2)
            return [SpeakerTurn(0, 6000, 0), SpeakerTurn(6000, 12000, 1)]

        self.engine.diarize.side_effect = run
        self.engine.embed.side_effect = [(1, 0), (0, 1), (0, 1), (1, 0)]
        with wave.open(str(self.recording(20000)), "rb") as audio, \
                patch.object(worker, "LONG_RECORDING_MS", 20000), \
                patch.object(worker, "WINDOW_MS", 10000), patch.object(worker, "CONTEXT_MS", 2000):
            results = worker.analyze(audio, self.engine, 3, lambda d, n: self.events.append(d / n),
                                     self.events.append)
        self.assertEqual(calls, [(12000 * 32, None, 0.9)] * 2)
        self.assertEqual(self.events, [0.25, 0.75, "matching"])
        self.assertEqual([(t.start, t.end) for t in results],
                         [(0, 6000), (6000, 10000), (10000, 14000), (14000, 20000)])
        self.assertEqual([s for s, _ in groupby(t.speaker for t in results)], [0, 1, 0])

    def test_missing_malformed_or_oversized_worker_data_never_reaches_editor(self):
        with self.assertRaises(ValueError):
            diarization.read_turns(self.job)
        output = self.job / diarization.TURN_FILE
        for value in ({}, [0], [[0, 2]], [[1, 2, True]], [[-1, 2, 0]], [[2, 2, 0]], [[0, 2, -1]],
                      [[0, 2, 0.0]], [[0, 2, i] for i in range(65)]):
            output.write_text(json.dumps(value), encoding="ascii")
            with self.assertRaises(ValueError):
                diarization.read_turns(self.job)
        output.write_text("[]", encoding="ascii")
        self.assertEqual(diarization.read_turns(self.job), [])
        with patch.object(diarization, "MAX_TURN_BYTES", 1), self.assertRaises(ValueError):
            diarization.read_turns(self.job)

    def test_invalid_recording_fails_before_native_processing(self):
        self.configure_worker(self.job)
        self.recording(2000, channels=2)
        self.assertEqual(worker.main(["auto"]), 2)
        self.engine.diarize.assert_not_called()


if __name__ == "__main__":
    unittest.main()
