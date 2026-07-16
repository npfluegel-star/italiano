"""Unit tests for pipeline/src/conjugation.py -- the morphology, not the data.

test_content.py asserts against the built content.db, which proves the pipeline
produced the right rows THIS time. These pin the functions, so a rebuild from a
newer kaikki dump can't quietly reintroduce a fixed bug in a lemma nobody
thought to spot-check.

The pipeline is pure stdlib, so it imports cleanly into the app's venv.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pipeline" / "src"))

from conjugation import (  # noqa: E402
    already_cliticised,
    cliticise,
    pronominal_kind,
    strip_participle_clitic,
)


class TestStripParticipleClitic:
    """`esserci` composes to "sono statoci", so the clitic has to come off.

    The trap: kaikki supplies the AGREEING forms, and a plural participle ends
    in exactly the letters a clitic does. Run the stripper ungated and it eats
    real words --

        uccisi    -> "si"? -> ucci
        girati    -> "ti"? -> gira

    -- and the wreckage is still valid Italian (`gira` = "he/she turns"), so
    nothing downstream complains. It shipped. The gate is pronominal_kind():
    only a pronominal lemma can have a welded clitic in the first place.

    These cases are all PLURALS on purpose. My first version of this test used
    the masculine singulars (`ucciso`, `girato`), which end in -o -- they can't
    collide with any clitic, so all 21 tests passed with the guard deleted. The
    test has to use the forms that actually reach the function.
    """

    # (form, lemma) -- every form here ends in a real clitic, and every lemma
    # here is NOT pronominal, so the answer is always "unchanged".
    COLLIDING = [
        ("uccisi", "uccidere"),       # -si
        ("girati", "girare"),         # -ti
        ("riguardati", "riguardare"),
        ("prese", "prendere"),        # -se is not a clitic, but -e shapes are near
        ("visti", "vedere"),          # -ti
        ("scritti", "scrivere"),      # -ti
        ("detti", "dire"),            # -ti
        ("stati", "essere"),          # `essere` is not pronominal; `esserci` is
        ("parlati", "parlare"),
        ("venduti", "vendere"),
        ("caduti", "cadere"),
        ("mossi", "muovere"),         # -si
        ("difesi", "difendere"),      # -si
        ("spinti", "spingere"),       # -ti
        ("messi", "mettere"),         # -si
        ("presi", "prendere"),        # -si
        ("chiusi", "chiudere"),       # -si
        ("morti", "morire"),          # -ti
        ("venuti", "venire"),         # -ti
        ("comprane", "comprare"),     # -ne
    ]

    @pytest.mark.parametrize("form,lemma", COLLIDING)
    def test_non_pronominal_participles_are_untouched(self, form, lemma):
        assert strip_participle_clitic(form, lemma) == form, \
            f"{lemma}: the stripper ate {form!r}"

    def test_the_singulars_are_untouched_too(self):
        # Weaker than the above (these can't collide), but they're what gets
        # stored, so pin them anyway.
        for participle, lemma in [("ucciso", "uccidere"), ("girato", "girare"),
                                  ("riguardato", "riguardare"), ("stato", "essere")]:
            assert strip_participle_clitic(participle, lemma) == participle

    def test_pronominal_participles_lose_the_clitic(self):
        assert strip_participle_clitic("statoci", "esserci") == "stato"

    def test_a_short_participle_is_not_stripped_to_a_stub(self):
        # The length guard: stripping "si" off a 4-letter participle would leave
        # two letters. Whatever that is, it isn't a participle.
        for lemma in ("esserci", "andarsene", "accorgersi"):
            for f in ("suo", "che", "ci", "si"):
                assert strip_participle_clitic(f, lemma) == f, \
                    f"{lemma}: {f!r} was stripped to a stub"

    def test_a_bare_pronominal_participle_survives(self):
        # accorgersi's participle arrives BARE from kaikki ("accorto"), not
        # welded. -to is a clitic-shaped ending, so a naive stripper would give
        # "accor". The length guard and the clitic list have to agree here.
        assert strip_participle_clitic("accorto", "accorgersi") == "accorto"
        assert strip_participle_clitic("andato", "andarsene") == "andato"


class TestPronominalKind:
    def test_classifies_the_three_shapes(self):
        assert pronominal_kind("accorgersi")[0] == "reflexive"
        assert pronominal_kind("andarsene")[0] == "ne"
        assert pronominal_kind("esserci")[0] == "ci"

    def test_plain_verbs_are_not_pronominal(self):
        # `essere` vs `esserci` is the pair that matters: they differ by two
        # letters and only one of them takes a clitic.
        for lemma in ("essere", "avere", "parlare", "uccidere", "girare",
                      "prendere", "vedere", "dire", "cadere"):
            assert pronominal_kind(lemma)[0] is None, f"{lemma} misread as pronominal"


class TestCliticise:
    def test_the_clitic_inflects_with_the_person(self):
        assert cliticise("accorgo", "reflexive", 1, "singular", "accorgersi") == \
            "mi accorgo"
        assert cliticise("accorge", "reflexive", 3, "singular", "accorgersi") == \
            "si accorge"
        assert cliticise("accorgiamo", "reflexive", 1, "plural", "accorgersi") == \
            "ci accorgiamo"

    def test_ci_is_invariant(self):
        # `ci` doesn't inflect: ci sono, ci sei, ci siamo -- never "mi sono".
        for person, num in ((1, "singular"), (2, "singular"), (1, "plural")):
            got = cliticise("sono", "ci", person, num, "esserci")
            assert got.startswith("ci "), f"esserci {person}{num[0]} -> {got!r}"

    def test_ne_compounds_contract(self):
        assert cliticise("vado", "ne", 1, "singular", "andarsene") == "me ne vado"
        assert cliticise("andiamo", "ne", 1, "plural", "andarsene") == "ce ne andiamo"

    def test_check_guard_does_not_fire_on_a_participle(self):
        # already_cliticised() reads a trailing -ti as a welded clitic, so it
        # misfires on `siamo accorti` and compose.py passes check=False. If the
        # guard ever stops being wrong here, compose can stop lying to it.
        assert cliticise("siamo accorti", "reflexive", 1, "plural", "accorgersi",
                         check=False) == "ci siamo accorti"

    def test_no_doubled_clitic_when_kaikki_already_supplied_one(self):
        # kaikki is inconsistent: `esserci` arrives WITH its clitic. Prefixing
        # blindly gave "ci ci sono".
        assert already_cliticised("ci sono", "ci")
        got = cliticise("ci sono", "ci", 1, "singular", "esserci")
        assert not got.startswith("ci ci"), f"doubled: {got!r}"


class TestNoRegressionOnTheWholeClitcAlphabet:
    """The stripper's clitic list vs every participle ending Italian has.

    The AGREEING endings are the dangerous ones: -ti, -si, -ci, -li, -ne, -la,
    -le, -mi, -vi all appear as participle endings AND as clitics. This is the
    exhaustive version of the spot-check above -- the audit's finding was that I
    fix one lemma and never generalise.
    """

    # Every clitic the stripper knows, as a participle ending.
    ENDINGS = ["ti", "si", "ci", "li", "ne", "la", "le", "mi", "vi", "lo"]

    @pytest.mark.parametrize("stem", ["parla", "vendu", "fini", "mes", "vis",
                                      "mor", "aper", "chiu", "cor", "spin"])
    def test_no_non_pronominal_participle_is_ever_shortened(self, stem):
        for end in self.ENDINGS:
            p = stem + end
            for lemma in ("parlare", "vendere", "finire", "uccidere", "essere"):
                assert strip_participle_clitic(p, lemma) == p, \
                    f"{lemma}/{p}: shortened to {strip_participle_clitic(p, lemma)!r}"
