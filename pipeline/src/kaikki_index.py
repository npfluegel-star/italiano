"""Stream the kaikki Italian JSONL once and build every index we need.

kaikki does three jobs here that we'd otherwise need three tools for:
  1. lemmatizer  -- inflected entries carry form_of links with full morphology
                    ("first-person singular present indicative of andare"),
                    which is deterministic Wiktionary data rather than a model
                    guessing at bare tokens.
  2. dictionary  -- gloss, POS, gender, plural, IPA, audio.
  3. accent arbiter -- "is `piu` a real Italian word?" (no) vs "is `da`?" (yes).

Only ~4% of entries are lemmas; the rest are inflected forms. Filtering on
'form-of' in senses[0].tags is load-bearing -- without it, translations come
out as "plural of X".
"""

import json
import pickle
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

RAW = Path(__file__).parent.parent / "raw" / "kaikki-it.jsonl"
OUT = Path(__file__).parent.parent / "build"

# POS worth drilling as vocabulary. `conj` is kept deliberately -- perché,
# però, quando, mentre are worth knowing -- while articles/prepositions/clitics
# are grammar you absorb from sentences, not flashcards.
KEEP_POS = {"noun", "verb", "adj", "adv", "num", "intj", "phrase", "conj"}

# Any word with one of these readings is a function word and leaves the deck
# ENTIRELY, no matter what else Wiktionary lists it as. Without this, filtering
# by POS at the lemma level backfires: `la` loses its article reading and then
# inherits all 3.9M counts as "la (musical note)", and `e` becomes "the name of
# the Latin script letter E" at rank 1.
FUNCTION_POS = {"article", "det", "pron", "prep", "particle", "postp", "prefix", "suffix"}

# Junk lemma readings. `sono` is tagged alt-of/poetic/Latinism as "alternative
# form of suono" -- dropping it lets `sono` fall through to its real reading,
# a form of `essere`.
JUNK_TAGS = {
    "alt-of", "alternative", "misspelling", "obsolete", "archaic", "rare",
    "poetic", "dated", "Latinism", "dialectal", "abbreviation", "initialism",
}

# Letter names and do-re-mi notes carry no distinguishing tag -- only the gloss
# gives them away. This is a small, closed, well-understood blocklist: 26 letters,
# 7 notes, the Greek alphabet.
# The do-re-mi notes (do re mi fa sol la si ti) and the letter names collide
# with the highest-frequency function words in the language, so these have to
# match the real gloss wording, not an idealised version of it. Observed:
#   "A (musical note and scale)"  "E (musical note or key)"
#   "si (musical note B)"         "B (note and scale)"
#   "the third note, mi"          "The name of the Latin script letter E/e."
JUNK_GLOSS = re.compile(
    r"name of the (Latin|Greek) script letter"
    r"|\bmusical note\b"
    r"|\bnote (and scale|or key)\b"
    r"|^\w+ \(note\)$"
    r"|^the \w+ note\b"
    r"|\bGreek letter\b"
    r"|\bletter of the (Italian|Latin|Greek) alphabet\b"
    # Wiktionary editorial meta-text, not a translation. Rare (9 primary
    # glosses in 3200) but one was `avere` at rank #2: "to have; See
    # Category:Italian transitive verbs...".
    #
    # `^Used\b` is deliberately NOT here. It looks right -- it would kill
    # essere's "Used as a copula. to be" -- but that one string carries the
    # usage note AND the only translation, so dropping it promoted the next
    # sense, "Denotes absolute time.", to rank #1. Strictly worse. A usage note
    # containing the answer beats a clean sentence that doesn't; the review
    # pass reglosses it to "to be" either way.
    r"|Category:"
    r"|^(See|Synonym|Synonyms|Compare|Alternative form|Alternative spelling)\b",
    re.I,
)

GENDER_TAGS = {"masculine", "feminine", "common-gender"}

# wiktextract does not always structure an inflection entry. `possiamo` and
# `lavoriamo` arrive with tags=None AND form_of=None -- the morphology exists
# only as prose:
#   "first-person plural present indicative/present subjunctive of potere"
# Skipping unstructured entries silently knocked the 1st-person-plural out of
# potere and others, i.e. exactly the irregular verbs the drill exists to teach.
# This recovers the tags from the gloss text.
INFL_GLOSS = re.compile(
    r"^(?P<person>first|second|third)-person\s+"
    r"(?P<num>singular|plural)\s+"
    r"(?P<rest>.*?)\s+of\s+(?P<lemma>[\w'àèéìòùÀÈÉÌÒÙ]+)",
    re.I,
)
_MOODWORD = {
    "indicative": "indicative", "subjunctive": "subjunctive",
    "conditional": "conditional", "imperative": "imperative",
}
_TENSEWORD = {
    "present": "present", "imperfect": "imperfect", "future": "future",
    "past historic": "historic", "historic": "historic", "preterite": "historic",
}


# The OTHER shape of unstructured inflection, and the mirror image of the one
# above: the MORPHOLOGY is fully tagged but the `form-of` tag and the form_of
# link are both missing, so `is_form` is False and the entry is filed as a
# LEMMA. The lemma it belongs to survives only in raw_tags:
#
#   word=sapete  tags=[indicative, plural, present, second-person, singular]
#                raw_tags=["of sapere"]   form_of=None   head=("it", "verb form")
#
# That is rank 9 losing `sapete` -- the voi-form of "to know" -- from the
# present indicative, while every other cell of sapere sat there looking fine.
# tags_from_gloss can't rescue it: the gloss is "(you) know", which carries no
# morphology at all.
PERSON_TAGS = {"first-person", "second-person", "third-person"}
RAW_OF = re.compile(r"^of\s+([\w'àèéìòùÀÈÉÌÒÙ]+)$", re.I)


def is_verb_form_head(entry: dict) -> bool:
    """Does the headword line declare this entry a verb FORM rather than a lemma?"""
    return any(str(h.get("args", {}).get("2", "")) == "verb form"
               for h in (entry.get("head_templates") or []))


def lemma_from_raw_tags(sense: dict):
    """`raw_tags: ["of sapere"]` -> "sapere".

    Deliberately strict. The loose version -- 'any verb entry carrying a person
    tag' -- matches 42 entries, and 41 of them are DEFECTIVE VERBS: nevicare,
    accadere, prudere, vertere are real lemmas that only exist in the third
    person, and Wiktionary tags them so. Rescuing those files `nevicare` as an
    inflection of `snow`. Requiring the entry to declare itself a verb form AND
    to name its lemma in raw_tags matches exactly the entries that are one.
    """
    for rt in sense.get("raw_tags") or []:
        m = RAW_OF.match(rt.strip())
        if m:
            return m.group(1)
    return None


def tags_from_gloss(gloss: str):
    """(tags, lemma) recovered from an unstructured inflection gloss, or (None, None)."""
    m = INFL_GLOSS.match(gloss.strip())
    if not m:
        return None, None
    rest = m.group("rest").lower()
    tags = {f"{m.group('person').lower()}-person", m.group("num").lower(), "form-of"}
    for word, tag in _MOODWORD.items():
        if word in rest:
            tags.add(tag)
    for word, tag in _TENSEWORD.items():
        if word in rest:
            tags.add(tag)
    # "present indicative/present subjunctive" -> both moods, one tense. If no
    # mood word appears at all, the tense stands alone and mood_tense() will
    # read it as indicative, which is the right default.
    if not (tags & set(_MOODWORD.values())) and not (tags & set(_TENSEWORD.values())):
        return None, None
    return sorted(tags), m.group("lemma")


def deaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def main():
    if not RAW.exists():
        sys.exit(f"missing {RAW}")
    OUT.mkdir(exist_ok=True)

    lemmas = {}                      # word -> dict of dictionary data
    forms = defaultdict(set)         # inflected form -> {lemma, ...}
    verb_forms = defaultdict(list)   # lemma -> [(form, tags), ...]  for conjugation
    deaccent_map = defaultdict(set)  # deaccented -> {real accented words}

    # EVERY Italian word Wiktionary knows, regardless of POS or lemma-ness.
    # This -- not lemma_words -- is the accent-fold arbiter, and the distinction
    # is load-bearing: lemma_words excludes function words, so asking it "is `e`
    # a real word?" returns False and `e` (and) would fold into `è` (is).
    # Same trap for da/dà, la/là, si/sì, ne/né, se/sé.
    all_words = set()
    function_words = set()

    n = n_lemma = n_form = n_junk = n_rescued = n_rescued_vf = 0
    for line in RAW.open(encoding="utf-8"):
        n += 1
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue

        word, pos = d.get("word"), d.get("pos")
        senses = d.get("senses") or []
        if not word or not pos or not senses:
            continue

        s0 = senses[0]
        tags0 = s0.get("tags") or []
        is_form = "form-of" in tags0

        # Rescue unstructured inflections (tags=None, form_of=None) by reading
        # the prose gloss. Verbs only -- that's where the holes were.
        if not is_form and pos == "verb" and not s0.get("form_of"):
            for s in senses:
                if s.get("tags") or s.get("form_of"):
                    continue
                g = (s.get("glosses") or [""])[0]
                rtags, rlemma = tags_from_gloss(g)
                if rtags and rlemma:
                    n_rescued += 1
                    forms[word].add(rlemma)
                    verb_forms[rlemma].append((word, rtags))
                    is_form = True

            # Second shape: morphology tagged, lemma link missing, lemma named
            # only in raw_tags. See PERSON_TAGS/lemma_from_raw_tags above.
            if not is_form and (set(tags0) & PERSON_TAGS) and is_verb_form_head(d):
                rlemma = lemma_from_raw_tags(s0)
                if rlemma:
                    n_rescued_vf += 1
                    forms[word].add(rlemma)
                    verb_forms[rlemma].append((word, sorted(set(tags0) | {"form-of"})))
                    is_form = True

        all_words.add(word)
        deaccent_map[deaccent(word)].add(word)
        if pos in FUNCTION_POS:
            function_words.add(word)

        if is_form:
            n_form += 1
            # EVERY sense, not just senses[0]. An Italian verb form routinely
            # fills several cells at once -- `fai` is both "2sg imperative of
            # fare" and "2sg present indicative of fare", in separate senses.
            # Reading only senses[0] takes the imperative and silently drops
            # the indicative, which knocked a hole in the present tense of 114
            # verbs (fare/potere/sapere/cercare...) while every other tense sat
            # at ~100% and nothing complained.
            for s in senses:
                stags = s.get("tags") or []
                if "form-of" not in stags:
                    continue
                for fo in s.get("form_of") or []:
                    target = fo.get("word")
                    if not target:
                        continue
                    # Wiktionary's gloss parsing leaks trailing words into the
                    # target: "...indicative of avere and..." yields "avere
                    # and", "uovo m" keeps the gender marker. Only 0.85% of
                    # targets, but they include ho/hai/ha/hanno -- every present
                    # form of `avere`. Keep both and let lookup pick the hit.
                    forms[word].add(target)
                    if " " in target:
                        forms[word].add(target.split()[0])
                    if pos == "verb":
                        verb_forms[target.split()[0]].append((word, stags))
            continue

        if pos not in KEEP_POS:
            continue

        # Keep only senses that are real, current, content-bearing readings.
        glosses = []
        for s in senses:
            stags = set(s.get("tags") or [])
            if "form-of" in stags or stags & JUNK_TAGS:
                continue
            for g in s.get("glosses") or []:
                if JUNK_GLOSS.search(g):
                    continue
                glosses.append(g)
        if not glosses:
            n_junk += 1
            continue
        n_lemma += 1

        gender = None
        for s in senses:
            for t in s.get("tags") or []:
                if t in GENDER_TAGS:
                    gender = t
                    break
            if gender:
                break

        # A VERB has no plural. kaikki tags its noi-form "plural" (as in
        # "first-person plural present indicative"), so taking the first
        # plural-tagged form filed `siàmo` as the plural of `essere` for 664
        # verbs -- stress mark and all, since Wiktionary marks stress and
        # Italian spelling doesn't. Nothing rendered it, so it sat there.
        #
        # The rule is exactly "a verb has no plural" -- NOT "only nouns and
        # adjectives have one". I wrote the allow-list version first and it
        # silently dropped `milione -> milioni` (pos=num) and `bravo -> bravi`
        # (pos=intj), which are correct Italian. An allow-list has to enumerate
        # every part of speech that pluralises; the deny-list only has to know
        # the one that doesn't.
        plural = None
        if pos != "verb":
            for f in d.get("forms") or []:
                tags = f.get("tags") or []
                if "plural" not in tags or not f.get("form"):
                    continue
                # Belt and braces for the same bug: "first-person plural present
                # indicative" is tagged `plural` too. A real plural is tagged
                # plural and little else.
                if {"first-person", "second-person", "third-person"} & set(tags):
                    continue
                plural = f["form"]
                break

        ipa = audio = None
        for snd in d.get("sounds") or []:
            if not ipa and snd.get("ipa"):
                ipa = snd["ipa"]
            if not audio and snd.get("mp3_url"):
                audio = snd["mp3_url"]

        # kaikki emits ONE LINE PER ETYMOLOGY, so (word, pos) is NOT unique --
        # `fragola` has a noun entry for the fruit (feminine) and another for
        # the colour (masculine). A plain assignment kept the LAST and silently
        # dropped the first, which is how `la fragola` became masculine and
        # `l'auto` became `il auto`. 1,457 keys collide; 117 reached the deck;
        # 18 ended up with the wrong gender.
        #
        # Merge instead: the FIRST etymology is the primary sense, so its gender
        # and glosses lead, and later etymologies only fill gaps and append
        # senses.
        entry = {
            "word": word,
            "pos": pos,
            "glosses": glosses[:6],
            "gender": gender,
            "plural": plural,
            "ipa": ipa,
            "audio": audio,
        }
        prev = lemmas.get((word, pos))
        if prev is None:
            lemmas[(word, pos)] = entry
        else:
            for g in entry["glosses"]:
                if g not in prev["glosses"] and len(prev["glosses"]) < 6:
                    prev["glosses"].append(g)
            for k in ("gender", "plural", "ipa", "audio"):
                if prev[k] is None:
                    prev[k] = entry[k]

        if n % 100000 == 0:
            print(f"  {n} lines...", file=sys.stderr)

    # NOTE: function_words is diagnostic only -- deliberately NOT used to
    # exclude. Blanket-excluding any word with a pronoun/article reading also
    # killed `cosa` (1.4M: "what" the pronoun, but also "thing" the noun),
    # `piu`` (more), `pero`` (however) and `no`. All core vocabulary.
    #
    # The KEEP_POS + JUNK_GLOSS filters already do the job precisely: a word
    # survives iff it has at least one content-POS reading with a real gloss.
    # `la` keeps only "la (musical note)", which JUNK_GLOSS kills, so it drops
    # out on its own -- while `cosa` keeps "thing" and stays. Same outcome for
    # the words that should go, without the collateral damage.
    lemma_words = {w for (w, _) in lemmas}
    with (OUT / "kaikki.pkl").open("wb") as fh:
        pickle.dump(
            {
                "lemmas": lemmas,
                "lemma_words": lemma_words,
                "all_words": all_words,
                "function_words": function_words,
                "forms": dict(forms),
                "verb_forms": dict(verb_forms),
                "deaccent_map": dict(deaccent_map),
            },
            fh,
            protocol=5,
        )

    print(f"\nread {n} entries", file=sys.stderr)
    print(f"  lemmas (kept POS) : {n_lemma}  -> {len(lemmas)} (word,pos) keys, {len(lemma_words)} words", file=sys.stderr)
    print(f"  dropped all-junk  : {n_junk}", file=sys.stderr)
    print(f"  rescued from prose: {n_rescued} (wiktextract left these unstructured)", file=sys.stderr)
    print(f"  rescued from raw_tags: {n_rescued_vf} (tagged inflections filed as lemmas, "
          f"e.g. sapete)", file=sys.stderr)
    print(f"  function words    : {len(function_words)} (excluded from the deck)", file=sys.stderr)
    print(f"  inflected forms   : {n_form}  -> {len(forms)} mapped", file=sys.stderr)
    print(f"  verbs w/ forms    : {len(verb_forms)}", file=sys.stderr)
    print(f"  all words (arbiter): {len(all_words)}", file=sys.stderr)

    print("\n=== junk filter (these must NOT be drillable lemmas) ===", file=sys.stderr)
    for w in ["e", "la", "si", "mi", "ti", "di", "a", "con", "sono", "ha", "il", "un"]:
        print(f"  {w:6} drillable={w in lemma_words:<5} function={w in function_words:<5} "
              f"form_of={sorted(forms.get(w, []))[:2]}", file=sys.stderr)

    print("\n=== lemmatizer spot checks (should all resolve) ===", file=sys.stderr)
    for w in ["vado", "vai", "sai", "dici", "perso", "andato", "tornato", "riesco"]:
        print(f"  {w:10} -> form_of {sorted(forms.get(w, [])) or 'NOT A FORM'}", file=sys.stderr)

    print("\n=== accent arbiter (fold only where unaccented is NOT a word) ===", file=sys.stderr)
    for w in ["piu", "più", "verita", "verità", "perche", "perché",
              "e", "è", "da", "dà", "la", "là", "si", "sì", "pero", "però", "ne", "né", "se", "sé"]:
        print(f"  {w:8} real_word={w in all_words:<5} drillable_lemma={w in lemma_words}", file=sys.stderr)


if __name__ == "__main__":
    main()
