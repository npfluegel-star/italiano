"""Grade a typed EN->IT production answer.

Design notes worth keeping:

* Accents are FORGIVEN. Nick is optimizing to talk in Milan, not to write.
  A missing grave on `caffe` is a spelling detail; fighting him over it every
  day is how the app gets abandoned in week three. We accept and show the
  correct form.

* Typos are forgiven, but ONLY for non-words. A blanket Levenshtein<=2 is
  actively harmful in Italian: casa/cosa (house/thing) and caro/cara are
  distance 1. Crediting those teaches the confusion instead of fixing it.
  So: if the answer is itself a real Italian lemma that isn't the target,
  it's a WRONG WORD, not a typo. Only non-words get forgiveness, and the
  distance budget scales with length.

* The user can always override. Single-user app; he's the only one he'd be
  cheating, and a grader that can't be overruled is a grader that gets rage-quit.
"""

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum

PUNCT = re.compile(r"[!?.,;:¡¿\"'`´()\[\]]")
WS = re.compile(r"\s+")

# How close a real word has to be to the target before we call it a
# confusable near-miss rather than just a wrong answer.
CONFUSABLE_DISTANCE = 2


class Verdict(str, Enum):
    CORRECT = "correct"
    CORRECT_ACCENT = "correct_accent"   # right, but show the accented form
    CORRECT_TYPO = "correct_typo"       # right idea, show the spelling
    WRONG_WORD = "wrong_word"           # a real word, but the wrong one
    WRONG = "wrong"


@dataclass
class Result:
    verdict: Verdict
    correction: str | None = None
    note: str | None = None

    @property
    def passed(self) -> bool:
        return self.verdict in (
            Verdict.CORRECT,
            Verdict.CORRECT_ACCENT,
            Verdict.CORRECT_TYPO,
        )


def normalize(s: str) -> str:
    s = s.strip().lower()
    s = PUNCT.sub("", s)
    return WS.sub(" ", s).strip()


def deaccent(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
    )


def levenshtein(a: str, b: str) -> int:
    """Damerau-Levenshtein (optimal string alignment): transposition costs 1.

    Plain Levenshtein scores a transposition as 2, which is wrong for our
    purpose -- transposing adjacent keys is the most common typing error there
    is, and `vedree` for `vedere` should not cost double a dropped letter.
    """
    la, lb = len(a), len(b)
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = a[i - 1] != b[j - 1]
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


def typo_budget(target: str) -> int:
    """Short words get no tolerance -- too many Italian minimal pairs."""
    n = len(target)
    if n <= 4:
        return 0
    if n <= 7:
        return 1
    return 2


def grade(answer: str, target: str, alternates=(), lexicon=None) -> Result:
    """Grade `answer` against `target`.

    alternates: other fully-acceptable renderings (pre-generated at pipeline time).
    lexicon:    set of real Italian words, used to tell a typo from a wrong word.
                If None, typo-forgiveness is disabled (fail closed, not open).
    """
    a = normalize(answer)
    if not a:
        return Result(Verdict.WRONG, note="empty")

    accepted = [normalize(target), *(normalize(x) for x in alternates)]
    accepted = [x for x in accepted if x]

    # 1. exact
    if a in accepted:
        return Result(Verdict.CORRECT)

    # 2. accents forgiven -- deterministic transform of the target, so safe.
    da = deaccent(a)
    for acc in accepted:
        if da == deaccent(acc):
            return Result(
                Verdict.CORRECT_ACCENT,
                correction=target,
                note="accents",
            )

    if lexicon is None:
        # Can't tell a typo from a wrong word without a lexicon, so fail
        # closed rather than hand out credit.
        return Result(Verdict.WRONG, correction=target)

    best, best_d = None, None
    for acc in accepted:
        d = levenshtein(da, deaccent(acc))
        if best_d is None or d < best_d:
            best, best_d = acc, d

    is_real_word = a in lexicon or da in lexicon

    # 3. A real word that isn't the target is a WRONG WORD, never a typo --
    #    checked before the typo budget so that confusable pairs (casa/cosa,
    #    caro/cara) still get the useful message even though short words have
    #    a zero budget. Crediting these would teach the confusion.
    if is_real_word and best_d is not None and best_d <= CONFUSABLE_DISTANCE:
        return Result(
            Verdict.WRONG_WORD,
            correction=target,
            note=f"'{a}' is a word, but not this one",
        )

    # 4. Typo -- non-words only, budget scales with length.
    if not is_real_word and best_d is not None and best_d <= typo_budget(best):
        return Result(Verdict.CORRECT_TYPO, correction=target, note="typo")

    return Result(Verdict.WRONG, correction=target)


def grade_sentence(answer: str, target: str, alternates=(), lexicon=None) -> Result:
    """Grade a whole sentence, token by token.

    Running the word grader over the whole string is wrong here, and quietly so:
    "sono andato io" vs "sono andata io" is one edit, and the full string isn't
    in the lexicon, so it fails the is-a-real-word test and gets FORGIVEN as a
    typo. But that's a gender agreement error -- exactly what the sentence card
    exists to catch. Grading per token puts each word back under the real
    wrong-word rule.
    """
    a, t = normalize(answer), normalize(target)
    if not a:
        return Result(Verdict.WRONG, note="empty")

    for acc in [t, *(normalize(x) for x in alternates)]:
        if not acc:
            continue
        if a == acc:
            return Result(Verdict.CORRECT)
        if deaccent(a) == deaccent(acc):
            return Result(Verdict.CORRECT_ACCENT, correction=target, note="accents")

    at, tt = a.split(), t.split()
    if len(at) != len(tt):
        return Result(Verdict.WRONG, correction=target,
                      note=f"{len(at)} words, expected {len(tt)}")

    worst = Verdict.CORRECT
    for got, want in zip(at, tt):
        r = grade(got, want, lexicon=lexicon)
        if r.verdict == Verdict.WRONG_WORD:
            return Result(Verdict.WRONG_WORD, correction=target,
                          note=f"'{got}' is a word, but not the one here")
        if r.verdict == Verdict.WRONG:
            return Result(Verdict.WRONG, correction=target)
        if r.verdict == Verdict.CORRECT_TYPO:
            worst = Verdict.CORRECT_TYPO
        elif r.verdict == Verdict.CORRECT_ACCENT and worst == Verdict.CORRECT:
            worst = Verdict.CORRECT_ACCENT
    return Result(worst, correction=target if worst != Verdict.CORRECT else None,
                  note=None if worst == Verdict.CORRECT else worst.value)
