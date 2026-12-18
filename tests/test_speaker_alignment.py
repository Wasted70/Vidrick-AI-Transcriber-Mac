"""Synthetic speaker turns and transcript cues in integer milliseconds."""

import unittest

from vidrick_mac.speaker_alignment import (
    MAX_SPEAKERS, MAX_TIMESTAMP_MS, SpeakerTurn, speaker_labels,
)


class SpeakerAlignmentTests(unittest.TestCase):
    def test_first_voice_keeps_its_number_when_returning_or_querying_a_subset(self):
        turns = (SpeakerTurn(900, 1400, 83), SpeakerTurn(400, 900, 5), SpeakerTurn(0, 400, 83))
        timings = ((500, 600), (900, 1000), (100, 400), (300, 700))
        self.assertEqual(speaker_labels(timings, turns),
                         ["Speaker 2", "Speaker 1", "Speaker 1", "Speaker 2"])
        self.assertEqual(speaker_labels(timings[:1], turns), ["Speaker 2"])

    def test_same_start_has_deterministic_numbering_regardless_of_turn_order(self):
        turns = (SpeakerTurn(0, 800, 5), SpeakerTurn(0, 400, 1), SpeakerTurn(800, 900, 1))
        for order in (turns, turns[::-1]):
            self.assertEqual(speaker_labels([(0, 400), (0, 800), (800, 900)], order),
                             ["Unknown speaker", "Speaker 2", "Speaker 1"])

    def test_sums_disjoint_speech_and_counts_each_speakers_coverage_only_once(self):
        turns = [SpeakerTurn(0, 200, 0), SpeakerTurn(0, 200, 0), SpeakerTurn(50, 60, 0),
                 SpeakerTurn(100, 300, 0), SpeakerTurn(300, 400, 0), SpeakerTurn(600, 700, 0),
                 SpeakerTurn(50, 500, 1)]
        # First speaker covers 400 ms before the gap and an additional 100 ms after.
        self.assertEqual(speaker_labels([(0, 500), (0, 650), (0, 700), (201, 450)], turns),
                         ["Speaker 2", "Unknown speaker", "Speaker 1", "Speaker 2"])

    def test_later_dominant_speaker_breaks_a_tie_without_needing_a_majority(self):
        turns = (SpeakerTurn(0, 10, 7), SpeakerTurn(10, 20, 6), SpeakerTurn(20, 31, 0))
        self.assertEqual(speaker_labels([(0, 20), (0, 31), (0, 30)], turns),
                         ["Unknown speaker", "Speaker 3", "Unknown speaker"])

    def test_no_guess_for_gaps_boundaries_or_zero_duration_cues_and_turns(self):
        turns = (SpeakerTurn(0, 0, 3), SpeakerTurn(100, 200, 1), SpeakerTurn(300, 400, 0))
        timings = [(0, 100), (200, 300), (400, 401), (150, 150), (99, 101), (300, 302)]
        self.assertEqual(speaker_labels(timings, turns),
                         ["Unknown speaker"] * 4 + ["Speaker 1", "Speaker 2"])
        self.assertEqual(speaker_labels(timings, []), ["Unknown speaker"] * len(timings))
        self.assertEqual(speaker_labels([], turns), [])

    def test_millisecond_precision_at_upper_bound(self):
        end = MAX_TIMESTAMP_MS
        turns = (SpeakerTurn(0, end - 1, 0), SpeakerTurn(end - 1, end, 1))
        self.assertEqual(speaker_labels([(end - 1, end), (end - 2, end)], turns),
                         ["Speaker 2", "Unknown speaker"])

    def test_rejects_invalid_times_and_speaker_identifiers(self):
        for start, end in ((True, 1), (0, False), (0, 1.0), ("0", 1), (2, 1),
                           (-1, 0), (0, MAX_TIMESTAMP_MS + 1)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(ValueError):
                    speaker_labels([(start, end)], [])
                with self.assertRaises(ValueError):
                    speaker_labels([(0, 1)], [SpeakerTurn(start, end, 0)])
        for speaker in (-1, False, "0", 0.0):
            with self.subTest(speaker=speaker), self.assertRaises(ValueError):
                speaker_labels([(0, 1)], [SpeakerTurn(0, 1, speaker)])

    def test_bound_applies_to_distinct_speakers_not_number_of_turns(self):
        turns = [SpeakerTurn(i, i + 1, i) for i in range(MAX_SPEAKERS)]
        self.assertEqual(speaker_labels([(0, 1)], turns * 2), ["Speaker 1"])
        with self.assertRaisesRegex(ValueError, "speakers"):
            speaker_labels([(0, 1)], turns + [SpeakerTurn(0, 1, MAX_SPEAKERS)])

    def test_long_recording_with_many_nested_queries(self):
        turns = [SpeakerTurn(i, i + 1, i % 2) for i in range(20_000)]
        timings = [(0, i) for i in range(20_000, 0, -1)]
        self.assertEqual(speaker_labels(timings, turns), ["Unknown speaker", "Speaker 1"] * 10_000)


if __name__ == "__main__":
    unittest.main()
