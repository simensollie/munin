"""``pipeline.merge``: two tracks into one monotonic timeline, losing no text."""

from __future__ import annotations

from munin.backends.base import TranscriptSegment
from munin.pipeline.merge import TrackUtterance, merge_tracks, split_on_gaps
from munin.pipeline.render import adjust_segments


def words(start: float, *tokens: str, step: float = 0.5) -> tuple[dict, ...]:
    out = []
    t = start
    for token in tokens:
        out.append({"start": round(t, 3), "end": round(t + step, 3), "word": " " + token, "probability": 0.9})
        t += step
    return tuple(out)


def utt(start: float, end: float, text: str, *tokens: str) -> TrackUtterance:
    step = (end - start) / max(1, len(tokens))
    return TrackUtterance(start, end, text, words(start, *tokens, step=step) if tokens else ())


def test_tracks_interleave_by_start_time():
    mic = [utt(0.0, 2.0, "Hei."), utt(5.0, 7.0, "Ja.")]
    app = [utt(2.5, 4.5, "Hallo.")]
    segments, _ = merge_tracks(mic, app)
    assert [(s.speaker, s.text) for s in segments] == [
        ("You", "Hei."), ("Meeting", "Hallo."), ("You", "Ja."),
    ]
    assert all(isinstance(s, TranscriptSegment) for s in segments)


def test_an_interjection_inside_a_long_utterance_splits_it_at_a_word_boundary():
    # You talk for ten seconds, one word a second; the far end says "ja" at
    # 4.1 s. "fem" started at 4.0, before the interjection, so it stays in front.
    mic = [utt(0.0, 10.0, "en to tre fire fem seks sju åtte ni ti",
               "en", "to", "tre", "fire", "fem", "seks", "sju", "åtte", "ni", "ti")]
    app = [utt(4.1, 4.6, "ja", "ja")]
    segments, sidecar = merge_tracks(mic, app)
    assert [(s.speaker, s.text, s.start, s.end) for s in segments] == [
        ("You", "en to tre fire fem", 0.0, 4.1),
        ("Meeting", "ja", 4.1, 4.6),
        ("You", "seks sju åtte ni ti", 5.0, 10.0),
    ]
    adjusted, report = adjust_segments(segments)
    assert report == []
    assert len(adjusted) == 3
    # Every word survives in the sidecar with its speaker.
    assert [w["word"].strip() for w in sidecar if w["speaker"] == "You"] == \
        ["en", "to", "tre", "fire", "fem", "seks", "sju", "åtte", "ni", "ti"]
    assert [w["speaker"] for w in sidecar if w["word"].strip() == "ja"] == ["Meeting"]


def test_two_interjections_split_the_same_utterance_twice():
    mic = [utt(0.0, 10.0, "a b c d e f g h i j", *"abcdefghij")]
    app = [utt(2.1, 2.4, "mm", "mm"), utt(7.1, 7.4, "ja", "ja")]
    segments, _ = merge_tracks(mic, app)
    assert [(s.speaker, s.text) for s in segments] == [
        ("You", "a b c"), ("Meeting", "mm"), ("You", "d e f g h"),
        ("Meeting", "ja"), ("You", "i j"),
    ]


def test_without_word_timings_a_contained_utterance_is_cut_short_not_dropped():
    mic = [utt(0.0, 10.0, "a long sentence")]
    app = [utt(4.0, 4.5, "ja")]
    segments, _ = merge_tracks(mic, app)
    assert [(s.speaker, s.text, s.start, s.end) for s in segments] == [
        ("You", "a long sentence", 0.0, 4.0), ("Meeting", "ja", 4.0, 4.5),
    ]
    _, report = adjust_segments(segments)
    assert report == []


def test_sparse_words_over_a_long_span_do_not_swallow_the_other_track():
    # Seen 2026-10-27: ten far-end words spread over 26 s with silence between,
    # and two of your turns inside. The boundary nearest a turn's start could
    # lie past its end; the cut must go before the first word after the turn.
    app = [TrackUtterance(52.7, 78.4, "w0 w1 w2 w3 w4 w5 w6 w7 w8 w9",
                          tuple({"start": s, "end": s + 0.4, "word": f" w{i}", "probability": 0.9}
                                for i, s in enumerate((52.7, 53.5, 54.0, 65.0, 65.5, 66.0, 70.0, 71.0, 77.0, 78.0))))]
    mic = [utt(56.7, 64.7, "your first turn", "your", "first", "turn"),
           utt(66.5, 69.1, "your second", "your", "second")]
    segments, _ = merge_tracks(mic, app)
    assert [(s.speaker, s.text) for s in segments] == [
        ("Meeting", "w0 w1 w2"), ("You", "your first turn"),
        ("Meeting", "w3 w4 w5"), ("You", "your second"), ("Meeting", "w6 w7 w8 w9"),
    ]
    _, report = adjust_segments(segments)
    assert report == []


def test_a_container_whose_words_all_start_later_yields_only_a_tail():
    mic = [TrackUtterance(0.0, 10.0, "late words",
                          ({"start": 6.0, "end": 6.5, "word": " late"}, {"start": 7.0, "end": 7.5, "word": " words"}))]
    app = [utt(1.0, 2.0, "hi", "hi")]
    segments, _ = merge_tracks(mic, app)
    assert [(s.speaker, s.text, s.start) for s in segments] == [("Meeting", "hi", 1.0), ("You", "late words", 6.0)]


def test_one_word_over_a_long_pause_does_not_swallow_the_far_end():
    # Seen 2026-10-27: nb-whisper put a single word on the mic track spanning
    # 52-74 s while the far end spoke twice inside it. Both turns must survive.
    mic = [utt(52.0, 74.0, "Ja.", "Ja.")]
    app = [utt(56.7, 65.4, "the first turn", "the", "first", "turn"),
           utt(66.5, 69.1, "the second", "the", "second")]
    segments, words = merge_tracks(mic, app)
    assert [(s.speaker, s.text) for s in segments] == [
        ("You", "Ja."), ("Meeting", "the first turn"), ("Meeting", "the second"),
    ]
    assert segments[0].end == 56.7
    assert [w["speaker"] for w in words] == ["You"] + ["Meeting"] * 5
    _, report = adjust_segments(segments)
    assert report == []


def test_a_partial_overlap_is_not_split():
    mic = [utt(0.0, 5.0, "one two three", "one", "two", "three")]
    app = [utt(4.0, 8.0, "four five", "four", "five")]
    segments, _ = merge_tracks(mic, app)
    assert [(s.speaker, s.text) for s in segments] == [("You", "one two three"), ("Meeting", "four five")]


def test_empty_text_is_skipped_and_empty_tracks_are_fine():
    assert merge_tracks([], []) == ([], [])
    segments, _ = merge_tracks([TrackUtterance(0.0, 1.0, "")], [])
    assert segments == []


def test_speaker_labels_are_parameters():
    segments, _ = merge_tracks([utt(0, 1, "hi")], [utt(2, 3, "hey")], you="Ola Nordmann", other="Kari Nordmann")
    assert [s.speaker for s in segments] == ["Ola Nordmann", "Kari Nordmann"]


def test_a_one_word_head_inside_the_other_tracks_turn_splits_that_turn_too():
    # Seen 2026-10-28: one mic segment spanned 112 s (two words, 100 s of
    # silence, seventeen more words). Splitting it at the far end's first turn
    # left a one-word head [1.0, ...] that itself lay inside that turn, which
    # began at 0.82. The merge used to check only the row just written, so the
    # renderer dropped the head. Now the far end's turn is split as well.
    def w(*starts, step=0.3):
        return tuple({"start": s, "end": s + step, "word": f" w{i}", "probability": 0.9}
                     for i, s in enumerate(starts))
    mic = [TrackUtterance(0.56, 112.74, "mic", w(0.6, 1.0, 103.2, 104.1, 105.0, 106.3, 110.0, 112.4))]
    app = [TrackUtterance(0.82, 33.82, "far one", w(0.8, 1.2, 1.5, 3.4, 11.1, 18.4, 30.6, 33.5)),
           TrackUtterance(33.82, 41.0, "far two", w(33.8, 34.3, 36.0, 40.7)),
           TrackUtterance(99.12, 110.33, "far three", w(99.1, 99.3, 100.3, 102.3, 103.9, 110.0)),
           TrackUtterance(110.33, 125.92, "far four", w(110.3, 110.5, 117.8, 120.0, 125.6))]
    segments, words = merge_tracks(mic, app)
    _, report = adjust_segments(segments)
    assert [a["action"] for a in report if a["action"] == "dropped"] == []
    # Every word survives, once, with its speaker.
    assert sorted(x["word"] for x in words if x["speaker"] == "You") == sorted(x["word"] for x in mic[0].words)
    assert len([x for x in words if x["speaker"] == "Meeting"]) == sum(len(a.words) for a in app)
    # The two mic words at 0.6 and 1.0 come out as two short You rows inside
    # the far end's first turn, not as one row spanning the silence.
    you_rows = [(s.start, s.end) for s in segments if s.speaker == "You"]
    assert you_rows[0] == (0.56, 0.82)
    assert you_rows[1][0] == 1.0 and you_rows[1][1] <= 1.5


def test_true_cross_talk_keeps_the_earlier_turn_whole_and_cut_short():
    # Both talk from 3 to 10 s. The far end started first; its words after 3 s
    # would be a tail ending with yours, which the renderer must drop. Instead
    # the far end's sentence stays whole and ends at 3 s in the .txt; the
    # sidecar keeps the real word times.
    app = [utt(0.0, 10.0, "one two three four five", "one", "two", "three", "four", "five")]
    mic = [utt(3.0, 10.0, "yes but no", "yes", "but", "no")]
    segments, words = merge_tracks(mic, app)
    assert [(s.speaker, s.text, s.start, s.end) for s in segments] == [
        ("Meeting", "one two three four five", 0.0, 3.0), ("You", "yes but no", 3.0, 10.0),
    ]
    _, report = adjust_segments(segments)
    assert report == []
    assert [x["start"] for x in words if x["speaker"] == "Meeting"][-1] == 8.0


def test_random_layouts_never_lose_a_word_and_rarely_lose_a_row():
    # Deterministic fuzz. Two invariants: every word reaches the sidecar with
    # a speaker, once; and the renderer drops well under 1 % of rows. The
    # residual is true cross-talk with coinciding boundaries (measured 0.2 %
    # of random layouts, 1 row in ~1000 on real calls) and is reported in the
    # sidecar's adjustments rather than papered over here.
    import random

    def track(rng, n, t0=0.0):
        out, t = [], t0
        for i in range(n):
            start = t + rng.choice([0.0, 0.0, rng.uniform(0.1, 5)])
            ws, wt = [], start + rng.choice([0.0, 0.0, rng.uniform(0, 3)])
            for k in range(rng.randint(1, 6)):
                d = rng.uniform(0.1, 1.5)
                ws.append({"start": round(wt, 2), "end": round(wt + d, 2), "word": f" w{i}_{k}", "probability": 0.9})
                wt += d + rng.choice([0.0, 0.0, 0.0, rng.uniform(0.5, 30)])
            end = round(max(ws[-1]["end"], start + 0.1) + rng.choice([0.0, 0.0, rng.uniform(0, 2)]), 2)
            out.append(TrackUtterance(round(start, 2), end, "t", tuple(ws)))
            t = end
        return out

    rows = dropped = 0
    for seed in range(3000):
        rng = random.Random(seed)
        mic, app = track(rng, rng.randint(0, 4)), track(rng, rng.randint(0, 4), rng.uniform(0, 3))
        segments, words = merge_tracks(mic, app)
        expected = sorted(w["word"] for u in mic + app for w in u.words)
        assert sorted(w["word"] for w in words) == expected, seed
        assert all(w["speaker"] in ("You", "Meeting") for w in words)
        _, report = adjust_segments(segments)
        rows += len(segments)
        dropped += sum(1 for a in report if a["action"] == "dropped")
    assert rows > 10000
    assert dropped / rows < 0.01, (dropped, rows)


# -- split_on_gaps -----------------------------------------------------------


def test_an_utterance_spanning_a_silence_is_cut_at_the_silence():
    # Ten words' worth of row, three minutes of nothing in the middle.
    first = words(10.0, "one", "two", "three")
    second = words(190.0, "four", "five", "six")
    whole = TrackUtterance(10.0, 192.0, "one two three four five six", first + second)

    head, tail = split_on_gaps([whole])

    assert (head.start, head.end, head.text) == (10.0, first[-1]["end"], "one two three")
    assert (tail.start, tail.end, tail.text) == (190.0, 192.0, "four five six")
    assert head.words + tail.words == whole.words


def test_a_pause_the_vad_would_have_kept_does_not_split():
    spoken = words(0.0, "one") + words(2.0, "two")  # 1.5 s between the words
    whole = TrackUtterance(0.0, 2.5, "one two", spoken)
    assert split_on_gaps([whole]) == [whole]


def test_several_silences_give_several_rows_and_keep_every_word():
    spoken = words(0.0, "a", "b") + words(20.0, "c") + words(60.0, "d", "e")
    pieces = split_on_gaps([TrackUtterance(0.0, 61.0, "a b c d e", spoken)])
    assert [p.text for p in pieces] == ["a b", "c", "d e"]
    assert [w for p in pieces for w in p.words] == list(spoken)
    assert all(p.start < p.end for p in pieces)
    assert all(a.end <= b.start for a, b in zip(pieces, pieces[1:]))


def test_no_word_timings_passes_through():
    whole = TrackUtterance(0.0, 300.0, "nothing to cut on")
    assert split_on_gaps([whole]) == [whole]


def test_a_split_row_no_longer_swallows_the_other_track():
    # Before the split the mic row spanned 10..192 and the far end's turn at
    # 100 sat inside it; now the three rows simply interleave.
    mine = TrackUtterance(
        10.0, 192.0, "first second", words(10.0, "first") + words(190.0, "second")
    )
    theirs = utt(100.0, 105.0, "in between", "in", "between")
    segments, _ = merge_tracks(split_on_gaps([mine]), [theirs])
    assert [(s.speaker, s.text) for s in segments] == [
        ("You", "first"), ("Meeting", "in between"), ("You", "second"),
    ]
