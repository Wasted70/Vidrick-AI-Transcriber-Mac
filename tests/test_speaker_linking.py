"""Cross-window voice matching with synthetic vectors and millisecond turns."""

import unittest
from unittest.mock import Mock, patch

from vidrick_mac.speaker_alignment import MAX_SPEAKERS, SpeakerTurn
from vidrick_mac.speaker_linking import link_speakers


def _ids(turns):
    return [turn.speaker for turn in turns]


class SpeakerLinkingTests(unittest.TestCase):
    def test_reappearing_voices_across_windows_preserve_times_and_input_order(self):
        turns = [SpeakerTurn(7_200_000, 7_203_000, 15), SpeakerTurn(0, 3000, 25),
                 SpeakerTurn(5000, 7000, 7), SpeakerTurn(900_000, 902_000, 9),
                 SpeakerTurn(7_204_000, 7_206_000, 2)]
        windows = {25: 0, 7: 0, 9: 1, 15: 8, 2: 8}
        vectors = {0: [0, 17], 5000: [1, 0], 900_000: [90, -1],
                   7_200_000: [0.1, 1], 7_204_000: [12, 0]}
        result = link_speakers(turns, lambda start, end: vectors[start], window_ids=windows)
        self.assertEqual(_ids(result), [0, 0, 1, 1, 1])
        self.assertEqual([(t.start, t.end) for t in result], [(t.start, t.end) for t in turns])
        self.assertEqual(_ids(turns), [15, 25, 7, 9, 2])

    def test_uses_three_longest_solo_samples_with_a_six_second_limit(self):
        turns = [SpeakerTurn(0, 30_000, 2), SpeakerTurn(500, 600, 2),
                 SpeakerTurn(12_000, 22_000, 1), SpeakerTurn(32_000, 33_000, 2),
                 SpeakerTurn(34_000, 37_000, 2), SpeakerTurn(38_000, 38_999, 2)]
        samples = []
        link_speakers(turns, lambda a, b: samples.append((a, b)))
        self.assertEqual(samples, [(3000, 9000), (23_000, 29_000), (34_000, 37_000)])

    def test_touching_samples_can_link_but_simultaneous_voices_never_merge(self):
        turns = [SpeakerTurn(0, 3000, 0), SpeakerTurn(3000, 6000, 1),
                 SpeakerTurn(5999, 9000, 2)]
        result = link_speakers(turns, lambda a, b: [1, 0], speaker_count=1)
        self.assertEqual(_ids(result), [0, 0, 1])

    def test_overlap_remains_forbidden_through_intermediate_merges(self):
        turns = [SpeakerTurn(0, 3000, 0), SpeakerTurn(2000, 5000, 1),
                 SpeakerTurn(5000, 8000, 2), SpeakerTurn(8000, 11000, 3)]
        result = link_speakers(turns, lambda a, b: [1, 0], speaker_count=1,
                               window_ids={0: 0, 1: 0, 2: 1, 3: 1})
        self.assertNotEqual(result[0].speaker, result[1].speaker)

    def test_same_window_keeps_local_distinctions_unless_strong_and_above_target(self):
        turns = [SpeakerTurn(0, 2000, 1), SpeakerTurn(2000, 4000, 5),
                 SpeakerTurn(4000, 6000, 1)]
        windows = {1: 9, 5: 9}
        same = Mock(return_value=[1, 0])
        self.assertEqual(_ids(link_speakers(turns, same, window_ids=windows)), [0, 1, 0])
        self.assertEqual(_ids(link_speakers(turns, same, 2, window_ids=windows)), [0, 1, 0])
        self.assertEqual(_ids(link_speakers(turns, same, 1, window_ids=windows)), [0, 0, 0])
        weaker = Mock(side_effect=[[1, 0], [1, 0], [0.6, 0.8]])
        self.assertEqual(_ids(link_speakers(turns, weaker, 1, window_ids=windows)), [0, 1, 0])

    def test_requested_count_allows_a_weaker_match_across_windows_only_when_needed(self):
        turns = [SpeakerTurn(0, 2000, 0), SpeakerTurn(2000, 4000, 1), SpeakerTurn(4000, 6000, 2)]
        vectors = {0: [1, 0, 0], 2000: [0.6, 0.8, 0], 4000: [0, 0, 1]}

        def embed(start, end):
            return vectors[start]

        self.assertEqual(_ids(link_speakers(turns, embed)), [0, 1, 2])
        self.assertEqual(_ids(link_speakers(turns, embed, 2)), [0, 0, 1])
        self.assertEqual(_ids(link_speakers(turns, embed, 1)), [0, 0, 1])
        self.assertEqual(_ids(link_speakers(turns[:1], embed, 8)), [0])

    def test_near_tied_candidates_do_not_get_an_arbitrary_assignment(self):
        turns = [SpeakerTurn(0, 2000, 0), SpeakerTurn(2000, 4000, 1), SpeakerTurn(4000, 6000, 2)]
        vectors = Mock(side_effect=[[1, 0.5], [1, -0.5], [1, 0.01]])
        self.assertEqual(_ids(link_speakers(turns, vectors)), [0, 1, 2])
        # The top candidates score about 0.79 and 0.77, straddling the cutoff.
        vectors = Mock(side_effect=[[0.79, 0.613], [0.77, -0.638], [1, 0]])
        self.assertEqual(_ids(link_speakers(turns, vectors)), [0, 1, 2])

    def test_normalizes_before_averaging_each_clusters_samples(self):
        turns = [SpeakerTurn(0, 2000, 0), SpeakerTurn(3000, 5000, 0), SpeakerTurn(6000, 8000, 1)]
        vectors = Mock(side_effect=[[5000, 0], [0, 0.01], [1, 1]])
        self.assertEqual(_ids(link_speakers(turns, vectors)), [0, 0, 0])

    def test_missing_or_unusable_vectors_never_force_a_match(self):
        turns = [SpeakerTurn(0, 2000, 10), SpeakerTurn(2000, 4000, 20)]
        for vector in (None, [], [0, 0], [float("inf"), 0], [float("nan"), 0], [1], [1] * 4097):
            with self.subTest(vector_length=len(vector or ())):
                embed = Mock(side_effect=[[1, 0], vector])
                self.assertEqual(_ids(link_speakers(turns, embed, 1)), [0, 1])

    def test_short_or_fully_overlapping_spans_never_reach_the_embedder(self):
        turns = [SpeakerTurn(0, 999, 1), SpeakerTurn(1000, 4000, 2), SpeakerTurn(1000, 4000, 3)]
        embed = Mock()
        self.assertEqual(link_speakers([], embed), [])
        self.assertEqual(_ids(link_speakers(turns, embed)), [0, 1, 2])
        embed.assert_not_called()

    def test_embedding_cancellation_propagates_immediately(self):
        turns = [SpeakerTurn(0, 2000, 0), SpeakerTurn(2000, 4000, 1)]
        embed = Mock(side_effect=InterruptedError())
        with self.assertRaises(InterruptedError):
            link_speakers(turns, embed)
        self.assertEqual(embed.call_count, 1)

    def test_limits_allow_many_windows_but_bound_distinct_voices(self):
        turns = [SpeakerTurn(i * 1000, (i + 1) * 1000, i) for i in range(MAX_SPEAKERS + 1)]
        self.assertEqual(_ids(link_speakers(turns, lambda a, b: [1, 0])), [0] * len(turns))
        with self.assertRaisesRegex(ValueError, "supports up to"):
            link_speakers(turns, lambda a, b: None)
        with self.assertRaisesRegex(ValueError, "simultaneous"):
            link_speakers([SpeakerTurn(0, 1, i) for i in range(MAX_SPEAKERS + 1)], Mock())

    def test_invalid_inputs_are_rejected_before_embedding(self):
        turns = [SpeakerTurn(0, 2000, 0), SpeakerTurn(2000, 4000, 1)]
        embed = Mock()
        for count in (0, -1, True, MAX_SPEAKERS + 1):
            with self.subTest(count=count), self.assertRaises(ValueError):
                link_speakers(turns, embed, count)
        for bound in ("MAX_TURNS", "MAX_CLUSTERS"):
            with patch("vidrick_mac.speaker_linking." + bound, 1), self.assertRaises(ValueError):
                link_speakers(turns, embed)
        with self.assertRaises(ValueError):
            link_speakers(turns + [SpeakerTurn(0, -1, 2)], embed)
        with self.assertRaisesRegex(ValueError, "window"):
            link_speakers(turns, embed, window_ids={0: 1})
        embed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
