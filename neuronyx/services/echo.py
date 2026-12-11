"""Acoustic echo guard for live talk.

When NYX speaks through loudspeakers, the microphone can pick its own voice back up; speech-to-text then
turns NYX's words into a "user" utterance and NYX answers itself in a loop. Browser echo cancellation does
not reliably cover WebAudio playback, so the server keeps a short memory of what was *spoken aloud* and
checks every voice transcript against it. Typed text is never filtered.

How a transcript is compared (no regular expressions anywhere):

* both sides are normalised the same way: lower case, contractions expanded ("it's" -> "it is"), small
  numbers spelled out ("25" -> "twenty five", "3pm" -> "three pm"), filler words dropped, plural "s"
  removed and common mis-hearings of the name NYX mapped back;
* the transcript is aligned against NYX's recent speech as one continuous stream (an echo often spans a
  sentence boundary) with a local alignment that tolerates dropped, extra and slightly misheard words
  (one edit for words of six letters or more);
* a transcript recorded while NYX was audible (``overlap``) is judged leniently, one recorded after NYX
  went quiet needs a near word-for-word repeat, so a user who quotes NYX is still heard;
* "echo + your words": when an echo is found inside a longer transcript, the echo part is cut out and the
  user's own words are kept (``EchoVerdict.keep``) as long as they carry meaning (two real words, or a
  command such as "stop").

Sentences are remembered for ``WINDOW_S`` seconds after they were *heard*: the client reports when each
sentence starts playing (``touch``), so a long reply that plays for minutes is still recognised.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Hashable
from dataclasses import dataclass

WINDOW_S = 45.0  # how long spoken sentences are remembered (since they were sent or last heard playing)
RECENT_S = 10.0  # for very short transcripts only the last few seconds count
MAX_HEARD = 120  # tokens of a transcript that are aligned (a 25 s utterance has ~70 words)
MAX_STREAM = 400  # tokens of NYX's recent speech that are aligned against

STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "so", "to", "of", "in", "on", "at", "for", "with", "by", "from",
    "is", "am", "are", "was", "were", "be", "been", "it", "its", "i", "me", "my", "you", "your", "we", "us",
    "he", "she", "they", "them", "this", "that", "there", "here", "do", "did", "does", "have", "has", "had",
    "will", "would", "can", "could", "just", "like", "well", "then", "too", "very", "really", "please",
    "yeah", "yes", "ok", "okay", "oh", "now", "also", "about", "what", "how", "not",
})
COMMAND_WORDS = frozenset({"stop", "wait", "pause", "cancel", "hold", "quiet", "enough", "silence", "shush", "no", "nyx"})
FILLERS = frozenset({"uh", "um", "umm", "uhm", "uhh", "erm", "er", "hmm", "hm", "mm", "mmm", "ah"})
BACKCHANNELS = frozenset({
    "mm", "mmm", "hmm", "hm", "mhm", "mmhmm", "uh", "huh", "uhhuh", "um", "ah", "oh", "aha", "yeah", "yep",
    "ok", "okay", "right", "sure", "cool", "nice", "wow", "alright", "i", "see", "got", "it", "gotcha",
})
ALIASES = {"nix": "nyx", "nicks": "nyx", "knicks": "nyx", "niks": "nyx", "nics": "nyx", "nyks": "nyx", "nyxs": "nyx"}
CONTRACTIONS = {
    "it's": ("it", "is"), "that's": ("that", "is"), "what's": ("what", "is"), "there's": ("there", "is"),
    "here's": ("here", "is"), "let's": ("let", "us"), "i'm": ("i", "am"), "you're": ("you", "are"),
    "we're": ("we", "are"), "they're": ("they", "are"), "i've": ("i", "have"), "you've": ("you", "have"),
    "we've": ("we", "have"), "i'll": ("i", "will"), "you'll": ("you", "will"), "we'll": ("we", "will"),
    "it'll": ("it", "will"), "i'd": ("i", "would"), "you'd": ("you", "would"), "don't": ("do", "not"),
    "doesn't": ("does", "not"), "didn't": ("did", "not"), "can't": ("can", "not"), "cannot": ("can", "not"),
    "won't": ("will", "not"), "isn't": ("is", "not"), "aren't": ("are", "not"), "wasn't": ("was", "not"),
    "weren't": ("were", "not"), "shouldn't": ("should", "not"), "wouldn't": ("would", "not"),
    "couldn't": ("could", "not"), "haven't": ("have", "not"), "hasn't": ("has", "not"),
}
ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
        "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
ORDINALS = {"1st": "first", "2nd": "second", "3rd": "third", "4th": "fourth", "5th": "fifth", "6th": "sixth",
            "7th": "seventh", "8th": "eighth", "9th": "ninth", "10th": "tenth", "11th": "eleventh", "12th": "twelfth"}


@dataclass(frozen=True, slots=True)
class EchoVerdict:
    echo: bool  # the transcript (or a part of it) is NYX's own voice coming back
    coverage: float  # share of transcript words aligned with what NYX just said
    run: int  # longest run of consecutive words shared with NYX's recent speech
    reason: str = ""
    keep: str = ""  # the user's own words when the transcript was echo + speech ("" = nothing to keep)

    @property
    def drop(self) -> bool:
        """Nothing in the transcript is the user's: ignore it completely."""
        return self.echo and not self.keep


@dataclass(slots=True)
class _Spoken:
    at: float
    tokens: list[str]
    key: Hashable | None


# --------------------------------------------------------------- tokenising
def word_spans(text: str) -> list[tuple[str, int, int]]:
    """(lower-case word, start, end) for every word; apostrophes inside words are kept (don't, nyx's)."""
    spans: list[tuple[str, int, int]] = []
    start = -1
    length = len(text)
    for index, ch in enumerate(text):
        if ch.isalnum():
            if start < 0:
                start = index
        elif ch in "'’" and start >= 0 and index + 1 < length and text[index + 1].isalnum():
            continue
        elif start >= 0:
            spans.append((text[start:index].lower().replace("’", "'"), start, index))
            start = -1
    if start >= 0:
        spans.append((text[start:].lower().replace("’", "'"), start, length))
    return spans


def _number_words(digits: str) -> list[str]:
    value = int(digits)
    if value < 20:
        return [ONES[value]]
    if value < 100:
        tens, ones = divmod(value, 10)
        return [TENS[tens]] + ([ONES[ones]] if ones else [])
    hundreds, rest = divmod(value, 100)
    return [ONES[hundreds], "hundred"] + (_number_words(str(rest)) if rest else [])


def _split_alnum(token: str) -> list[str]:
    """'3pm' -> ['3', 'pm'], 'mp3' -> ['mp', '3'] (digits and letters are separate words when spoken)."""
    parts: list[str] = []
    current = ""
    for ch in token:
        if current and ch.isdigit() != current[-1].isdigit():
            parts.append(current)
            current = ""
        current += ch
    if current:
        parts.append(current)
    return parts


def _stem(token: str) -> str:
    if len(token) >= 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _expand(word: str) -> list[str]:
    """Normalised tokens for one spoken / transcribed word (may be none: fillers)."""
    if word in CONTRACTIONS:
        return list(CONTRACTIONS[word])
    if word in ORDINALS:
        return [ORDINALS[word]]
    clean = word.replace("'", "")
    out: list[str] = []
    for part in _split_alnum(clean):
        if part.isdigit():
            out.extend(_number_words(part) if len(part) <= 3 else [part])
            continue
        part = ALIASES.get(part, part)
        if part in FILLERS:
            continue
        out.append(_stem(part))
    return out


def normalize(text: str) -> tuple[list[str], list[int], list[tuple[str, int, int]]]:
    """Normalised tokens, the index of the original word each token came from, and the original words."""
    spans = word_spans(text)
    tokens: list[str] = []
    origin: list[int] = []
    for index, (word, _start, _end) in enumerate(spans):
        for token in _expand(word):
            tokens.append(token)
            origin.append(index)
    return tokens, origin, spans


def tokens_of(text: str) -> list[str]:
    return normalize(text)[0]


# the word lists compared against normalised tokens get the same treatment ("does" -> "doe")
_STOP = frozenset(token for word in STOP_WORDS for token in _expand(word))
_COMMANDS = frozenset(token for word in COMMAND_WORDS for token in _expand(word))


# ----------------------------------------------------------------- matching
def _within_one_edit(a: str, b: str) -> bool:
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(a) == len(b):
            i += 1
        j += 1
    return edits + (len(b) - j) + (len(a) - i) <= 1


def similar(a: str, b: str) -> bool:
    """Same word, or a long word misheard by one letter ("northern" / "nothern"). Short words must match
    exactly: right / night / light differ by one letter and mean different things."""
    if a == b:
        return True
    if min(len(a), len(b)) < 6:
        return False
    return _within_one_edit(a, b)


@dataclass(frozen=True, slots=True)
class Alignment:
    matched: tuple[int, ...]  # transcript token indices aligned with NYX's words
    run: int  # longest run of consecutive matches
    lo: int  # first / last transcript token of the aligned region (-1 when nothing matched)
    hi: int


def align(heard: list[str], stream: list[str]) -> Alignment:
    """Best local alignment (Smith-Waterman: +2 match, -1 mismatch / missing / extra word)."""
    n, m = len(heard), len(stream)
    if not n or not m:
        return Alignment((), 0, -1, -1)
    cache: dict[tuple[str, str], bool] = {}

    def same(x: str, y: str) -> bool:
        key = (x, y)
        hit = cache.get(key)
        if hit is None:
            hit = cache[key] = similar(x, y)
        return hit

    score = [[0] * (m + 1) for _ in range(n + 1)]
    move = [[0] * (m + 1) for _ in range(n + 1)]  # 1 match, 2 mismatch, 3 extra heard word, 4 missing word
    runs = [0] * (m + 1)
    best_run = 0
    best = (0, 0, 0)
    for i in range(1, n + 1):
        token = heard[i - 1]
        row, prev = score[i], score[i - 1]
        moves = move[i]
        prev_runs = runs
        runs = [0] * (m + 1)
        for j in range(1, m + 1):
            match = same(token, stream[j - 1])
            if match:
                runs[j] = prev_runs[j - 1] + 1
                if runs[j] > best_run:
                    best_run = runs[j]
            diagonal = prev[j - 1] + (2 if match else -1)
            up = prev[j] - 1
            left = row[j - 1] - 1
            value = max(0, diagonal, up, left)
            row[j] = value
            if value == 0:
                moves[j] = 0
            elif value == diagonal:
                moves[j] = 1 if match else 2
            elif value == up:
                moves[j] = 3
            else:
                moves[j] = 4
            if value > best[0]:
                best = (value, i, j)
    if best[0] == 0:
        return Alignment((), best_run, -1, -1)
    i, j = best[1], best[2]
    matched: list[int] = []
    while i > 0 and j > 0 and score[i][j] > 0:
        step = move[i][j]
        if step == 1:
            matched.append(i - 1)
            i, j = i - 1, j - 1
        elif step == 2:
            i, j = i - 1, j - 1
        elif step == 3:
            i -= 1
        elif step == 4:
            j -= 1
        else:
            break
    matched.reverse()
    return Alignment(tuple(matched), best_run, matched[0] if matched else -1, matched[-1] if matched else -1)


def _contains_sequence(haystack: list[str], needle: list[str]) -> bool:
    size = len(needle)
    return any(haystack[i : i + size] == needle for i in range(len(haystack) - size + 1))


def meaningful(tokens: list[str]) -> int:
    """Normalised tokens that carry meaning on their own (not "the", "you", "please"...)."""
    return sum(1 for token in tokens if token not in _STOP and len(token) > 1)


def is_backchannel(text: str) -> bool:
    """'mm-hmm', 'okay', 'i see', 'got it': listener noises that should not stop NYX mid-sentence."""
    words = [word.replace("'", "") for word, _s, _e in word_spans(text)]
    return 0 < len(words) <= 3 and all(word in BACKCHANNELS for word in words)


def _echo_rules(coverage: float, run: int, matched: int, overlap: bool) -> bool:
    if matched < 2:
        return False
    if coverage >= 0.9 and matched >= 3:
        return True  # word for word, whenever it was heard
    if overlap:  # recorded while NYX was audible: an echo is likely, so be lenient
        return run >= 4 or (coverage >= 0.6 and run >= 2) or coverage >= 0.75
    # recorded after NYX went quiet: only a long, almost verbatim repeat (a user quoting NYX is still heard)
    return run >= 12 or (coverage >= 0.85 and run >= 8)


class EchoGuard:
    def __init__(self, window_s: float = WINDOW_S, clock=time.monotonic) -> None:
        self.window_s = window_s
        self.clock = clock
        self._spoken: deque[_Spoken] = deque(maxlen=160)

    def spoken(self, text: str, key: Hashable | None = None) -> None:
        """Record a sentence that was sent to the speakers (``key`` lets ``touch`` find it again)."""
        tokens = tokens_of(text)
        if tokens:
            self._spoken.append(_Spoken(self.clock(), tokens, key))

    def touch(self, key: Hashable) -> bool:
        """The client started playing this sentence: remember it from now on."""
        for entry in reversed(self._spoken):
            if entry.key == key:
                entry.at = self.clock()
                return True
        return False

    def _recent(self, max_age: float) -> list[list[str]]:
        """Sentences heard within ``max_age`` seconds, in the order NYX said them."""
        now = self.clock()
        while self._spoken and now - self._spoken[0].at > self.window_s:
            self._spoken.popleft()
        return [entry.tokens for entry in self._spoken if now - entry.at <= min(max_age, self.window_s)]

    def check(self, transcript: str, overlap: bool = False) -> EchoVerdict:
        """``overlap`` = the utterance was recorded while NYX was audible (sent by the client)."""
        heard, origin, spans = normalize(transcript)
        if not heard:
            return EchoVerdict(False, 0.0, 0)
        recent = self._recent(self.window_s)
        if not recent:
            return EchoVerdict(False, 0.0, 0)
        stream = [token for sentence in recent for token in sentence][-MAX_STREAM:]
        if len(heard) <= 2:
            # one or two words ("okay", "right?"): only an echo when caught while NYX was audible and it just said them
            short = self._recent(RECENT_S)
            hit = overlap and any(_contains_sequence(sentence, heard) for sentence in short)
            coverage = sum(1 for token in heard if token in stream) / len(heard)
            return EchoVerdict(hit, coverage, len(heard) if hit else 0, "short echo of NYX's last words" if hit else "")
        heard = heard[:MAX_HEARD]
        found = align(heard, stream)
        matched = len(found.matched)
        coverage = matched / len(heard)
        full = _echo_rules(coverage, found.run, matched, overlap)
        span = found.hi - found.lo + 1 if matched else 0
        strong_span = matched >= 4 and found.run >= 4 and matched / max(1, span) >= 0.7
        if not (full or strong_span):
            return EchoVerdict(False, coverage, found.run)
        keep = self._remainder(transcript, heard, origin, spans, found)
        if keep:
            return EchoVerdict(True, coverage, found.run, "cut NYX's own words out of what you said", keep)
        if full:
            reason = "heard while NYX was speaking and mostly NYX's words" if overlap and coverage < 0.9 else "transcript repeats what NYX just said"
            return EchoVerdict(True, coverage, found.run, reason)
        return EchoVerdict(False, coverage, found.run)

    @staticmethod
    def _remainder(text: str, heard: list[str], origin: list[int], spans: list[tuple[str, int, int]], found: Alignment) -> str:
        """The user's words outside the echoed region, if they say something on their own."""
        rest = heard[: found.lo] + heard[found.hi + 1 :]
        if not rest:
            return ""
        if meaningful(rest) < 2 and not any(token in _COMMANDS for token in rest):
            return ""
        first_word, last_word = origin[found.lo], origin[found.hi]
        before = text[: spans[first_word][1]].strip().rstrip(",;:-–—").strip()
        after = text[spans[last_word][2] :].strip().lstrip(",;:-–—.!?…").strip()
        return " ".join(part for part in (before, after) if part).strip()
