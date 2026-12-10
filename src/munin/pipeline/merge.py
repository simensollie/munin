"""Merge the two tracks' utterances into one timeline (local-backend-v1).

Munin records two tracks (D2): track 1 is the microphone, track 2 is the
meeting application. The ``local`` backend transcribes each on its own, which
gives spec 7.4's tier-1 attribution for free: whatever is on track 1 is
``You``, whatever is on track 2 is the far end. This module interleaves the two
lists by start time.

The one subtlety is overlap. The renderer enforces strictly increasing times
(``render.adjust_segments``): it clamps a start up to the previous end and
*drops* a segment that ends before that. Cross-talk is normal in a meeting --
a "ja" from the far end inside a long sentence of yours -- and a drop there is
a lost utterance. So when one track's utterance falls inside the other's, the
containing utterance is split before the first word that starts at or after
the interjection, and both halves keep their words. When every word started
earlier (one word stretched over a pause, or no word timings at all) the
container is cut short at the interjection's start instead: text and words
stay whole, only its end moves. Either way the interjection survives. Nothing
here drops text; whatever the renderer still has to clamp is reported in the
sidecar as before.

Pure: no I/O, no model, no clock. Word dicts are the runner's
``{start, end, word, probability}`` and pass through untouched.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable
from dataclasses import dataclass, field

from munin.backends.base import TranscriptSegment

__all__ = ["MAX_WORD_GAP_SECONDS", "TrackUtterance", "merge_tracks", "split_on_gaps"]

YOU = "You"
MEETING = "Meeting"
# The VAD filter removes silences of 2 s and more before the model sees the
# audio, so a longer hole between two words of one utterance is a silence the
# model never heard, not a pause it chose to keep together.
MAX_WORD_GAP_SECONDS = 2.0


@dataclass(frozen=True)
class TrackUtterance:
    """One utterance from one track, already on the session timeline."""

    start: float
    end: float
    text: str
    words: tuple[dict, ...] = field(default_factory=tuple)

    def split_at(self, at: float) -> tuple["TrackUtterance | None", "TrackUtterance | None"] | None:
        """Cut before the first word that starts at or after ``at``.

        Returns ``(head, tail)``: ``head`` holds the words spoken before ``at``
        and ends where its last word does (never later than ``at``); ``tail``
        holds the rest and starts where its first word does. ``head`` is
        ``None`` when no word started before ``at`` and ``tail`` is ``None``
        when none started after it (the utterance is simply cut short).
        ``None`` altogether when there are no word timings.

        The cut is *not* the boundary nearest ``at``: on real audio a model puts
        ten words across 26 s of mostly silence, and the nearest boundary can
        lie past the end of the interjection, which then still gets swallowed.
        The head ends at its last word for the same reason: a head that kept
        ``at`` as its end would span the silence and swallow whatever the other
        track said in it.
        """
        if not self.words:
            return None
        index = next(
            (i for i, w in enumerate(self.words) if float(w["start"]) >= at),
            len(self.words),
        )
        head_words, tail_words = self.words[:index], self.words[index:]
        head = None
        if head_words:
            head_end = min(at, float(head_words[-1]["end"]))
            if head_end <= self.start:
                head_end = min(at, self.end)
            head = TrackUtterance(self.start, head_end, _join(head_words), head_words)
        tail = (
            TrackUtterance(float(tail_words[0]["start"]), self.end, _join(tail_words), tail_words)
            if tail_words else None
        )
        return head, tail


def _join(words: tuple[dict, ...]) -> str:
    # faster-whisper words carry their leading space; join and trim once.
    return "".join(str(w.get("word", "")) for w in words).strip()


def split_on_gaps(
    utterances: Iterable[TrackUtterance], *, max_gap: float = MAX_WORD_GAP_SECONDS
) -> list[TrackUtterance]:
    """Cut one track's utterances wherever two words are more than ``max_gap`` apart.

    The model transcribes speech with the silences taken out, and an utterance
    can come back spanning one: ten words, then three minutes of nothing, then
    the rest, all on one row whose times cover the lot. Each piece here ends at
    its last word and the next starts at its first, so the row says when the
    words were spoken. No word is dropped and none moves. An utterance without
    word timings passes through untouched.
    """
    out: list[TrackUtterance] = []
    for utterance in utterances:
        words = utterance.words
        cuts = [
            i + 1
            for i in range(len(words) - 1)
            if float(words[i + 1]["start"]) - float(words[i]["end"]) > max_gap
        ]
        if not cuts:
            out.append(utterance)
            continue
        bounds = [0, *cuts, len(words)]
        for n, (lo, hi) in enumerate(zip(bounds, bounds[1:])):
            piece = words[lo:hi]
            start = utterance.start if n == 0 else float(piece[0]["start"])
            end = utterance.end if hi == len(words) else float(piece[-1]["end"])
            if end <= start:
                end = float(piece[-1]["end"])
            out.append(TrackUtterance(start, end, _join(piece), piece))
    return out


def _cut_short(utterance: TrackUtterance, at: float) -> TrackUtterance:
    return TrackUtterance(utterance.start, at, utterance.text, utterance.words)


def merge_tracks(
    mic: list[TrackUtterance],
    app: list[TrackUtterance],
    *,
    you: str = YOU,
    other: str = MEETING,
) -> tuple[list[TranscriptSegment], list[dict]]:
    """Interleave two tracks into monotonic segments plus the sidecar's words.

    Returns ``(segments, words)``. Each word dict gains a ``speaker`` key so the
    sidecar can be re-attributed later without re-running ASR.

    A priority queue by start time. When the row last written contains the
    utterance just taken, that row comes back out, is split at the utterance's
    start, and both pieces go back into the queue with the utterance. The head
    is then checked against the row *before* it, which matters: a head cut
    from a long, sparse utterance can be one word that was spoken inside the
    other track's previous turn, and that turn has to be split as well. Each
    piece is strictly shorter than what it came from, so this ends.
    """
    queue: list[tuple[float, float, int, TrackUtterance, str]] = []
    counter = 0

    def push(utterance: TrackUtterance, speaker: str) -> None:
        nonlocal counter
        counter += 1
        heapq.heappush(queue, (utterance.start, utterance.end, counter, utterance, speaker))

    for utterance in mic:
        push(utterance, you)
    for utterance in app:
        push(utterance, other)

    out: list[tuple[TrackUtterance, str]] = []
    while queue:
        _, _, _, current, speaker = heapq.heappop(queue)
        if out:
            previous, previous_speaker = out[-1]
            contained = (
                previous_speaker != speaker
                and previous.start < current.start
                and previous.end >= current.end
            )
            if contained:
                out.pop()
                parts = previous.split_at(current.start)
                if parts is None:
                    # No word timings: keep the text whole and cut the time short.
                    parts = (_cut_short(previous, current.start), None)
                head, tail = parts
                if tail is not None and tail.end <= current.end:
                    # True cross-talk: the rest of the previous turn was spoken
                    # entirely during this one. The .txt cannot hold both (it is
                    # strictly monotonic), so the previous turn keeps its whole
                    # text and ends where this one starts; the sidecar's words
                    # keep the real times.
                    head, tail = _cut_short(previous, current.start), None
                if head is not None:
                    push(head, previous_speaker)
                push(current, speaker)
                if tail is not None:
                    push(tail, previous_speaker)
                continue
        out.append((current, speaker))

    segments = [
        TranscriptSegment(start=u.start, end=u.end, speaker=who, text=u.text)
        for u, who in out
        if u.text
    ]
    words = [
        {**w, "speaker": who}
        for u, who in out
        for w in u.words
    ]
    return segments, words
