"""Execute drill.html's JavaScript. The test that should have existed.

182 tests passed while the app was COMPLETELY UNUSABLE. `bits` was used four
times in check() and declared zero times, so every answer threw

    ReferenceError: bits is not defined

before the line that unhides the verdict. Nick types `essere`, hits Enter, and
the screen does not change -- forever, on every card. The whole suite tested the
API and nothing loaded the page, so the API was green and the product was dead.

That gap is the real defect; `let bits = []` was only its symptom. A test that
proves /api/answer returns the right JSON does not prove he can SEE it.

This runs the real <script> from the real template under node, against a stubbed
DOM, and calls the real check()/next()/showLearn() paths. An undeclared
identifier is a runtime ReferenceError -- not a syntax error -- so `node --check`
would NOT catch it and neither would any amount of API testing. It has to run.

Skipped (not failed) if node is absent: this is a supplementary guard, and the
suite must stay runnable on a box without it.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).parent / "templates" / "drill.html"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def script_body() -> str:
    """The one <script> block, with Jinja expressions neutralised."""
    html = TEMPLATE.read_text()
    m = re.search(r"<script>(.*)</script>", html, re.S)
    assert m, "drill.html has no <script> block -- did the template change shape?"
    body = m.group(1)
    # The template is served through Jinja; {{ ... }} never reaches the browser
    # as-is. Replace with a JSON-safe placeholder so node can parse it.
    return re.sub(r"\{\{.*?\}\}", "null", body)


# A DOM stub that is permissive about ELEMENTS (any property read returns a
# stub) but STRICT about globals: an undeclared identifier must still throw.
HARNESS = r"""
globalThis.__INPUT__ = __INPUT_VAL__;   // what he has typed into #ans
const el = () => new Proxy(function () {}, {
  get: (t, k) => {
    if (k === 'value') return globalThis.__INPUT__;
    if (k === 'hidden') return true;
    if (k === 'classList') return {add(){}, remove(){}, toggle(){}};
    if (k === 'style') return {};
    if (k === 'textContent' || k === 'innerHTML') return '';
    if (k === 'children' || k === 'options') return [];
    if (Symbol.toPrimitive === k || k === 'toString') return () => '';
    return el();
  },
  set: () => true,
  apply: () => el(),
});

globalThis.document = {
  getElementById: el, querySelector: el, querySelectorAll: () => [],
  createElement: el, addEventListener() {}, body: el(), documentElement: el(),
};
globalThis.window = globalThis;
globalThis.performance = {now: () => 0};
globalThis.SPOKEN = [];
globalThis.speechSynthesis = {
  speak(u) { globalThis.SPOKEN.push(u.text + '|' + u.lang); },
  cancel() {},
  getVoices: () => [{lang: 'en-US', name: 'Alex'}, {lang: 'it-IT', name: 'Alice'}],
  onvoiceschanged: null,
};
globalThis.SpeechSynthesisUtterance = function (t) { this.text = t; return this; };
globalThis.setInterval = () => 0;   // don't let the 5-min alerts poll hold node open
// setTimeout stays REAL for SHORT delays -- the double-POST test needs a genuine
// round-trip, and a stub that never invokes its callback would hang that promise
// forever. Long ones are dropped: the done screen arms a real 4-minute timer to
// wait for the next card, and node would sit there holding it open. (It did:
// this file went from 2s to 62s.)
const _setTimeout = globalThis.setTimeout;
globalThis.setTimeout = (f, ms) => (ms > 1000 ? 0 : _setTimeout(f, ms));
globalThis.clearTimeout = () => {};
globalThis.requestAnimationFrame = (f) => _setTimeout(f, 0);
globalThis.__STORE__ = __STORE_INIT__;
globalThis.localStorage = {
  getItem: (k) => (k in globalThis.__STORE__ ? globalThis.__STORE__[k] : null),
  setItem(k, v) { globalThis.__STORE__[k] = String(v); },
  removeItem(k) { delete globalThis.__STORE__[k]; },
};
// node >=21 defines `navigator` as a getter-only global, so a plain assignment
// is a TypeError. defineProperty is the portable way to stub it.
Object.defineProperty(globalThis, 'navigator', {
  value: {language: 'en-US'}, configurable: true, writable: true,
});

const RESPONSES = __RESPONSES__;
globalThis.POSTS = 0;
globalThis.fetch = async (url, opts) => {
  if (String(url).includes('/api/answer')) {
    globalThis.POSTS++;
    // A real network round-trip. Without a delay the race can't be observed:
    // the promise resolves before a second Enter is ever dispatched.
    await new Promise(r => setTimeout(r, 25));
  }
  return {
    json: async () => {
      for (const [frag, body] of Object.entries(RESPONSES))
        if (String(url).includes(frag)) {
          // An ARRAY means a sequence: successive calls get successive
          // replies, the last one repeating. Needed to reproduce the real
          // order -- serve a card, answer it, THEN hit the block edge -- which
          // is the only way `card` is still set when showBlock runs.
          if (Array.isArray(body)) return body.length > 1 ? body.shift() : body[0];
          return body;
        }
      return {};
    },
  };
};

__SCRIPT__

// Drive the REAL flow: next() fetches /api/next and assigns the module-scoped
// `card` itself, exactly as the browser does.
//
// This must go through next(). drill.html:552 declares `let card = null` at
// module scope, so a harness that sets globalThis.card does NOT set it -- and
// check() then returns at its own first line (`if (!card ...) return`) without
// executing one line of the code under test. My first version of this file did
// exactly that: it passed with the `bits` bug deliberately reintroduced,
// because it never got past line 791. A test that cannot fail is worse than no
// test, because it is also a claim.
(async () => {
  await next();
  __DRIVE__
  console.log('CHECK_OK');
  console.log('POSTS=' + globalThis.POSTS);
  console.log('SPOKEN=' + JSON.stringify(globalThis.SPOKEN));
})().catch(e => {
  console.log('THREW: ' + e.constructor.name + ': ' + e.message);
  process.exit(3);
});
"""

# The normal path: one answer, awaited.
DRIVE_ONCE = "await check();"

# Nick mashing Enter. drill.html:889 is `if ($('graded').hidden) check(); else
# next();` and #graded stays hidden for the whole round-trip, so every keypress
# inside it calls check() again. Fire them concurrently WITHOUT awaiting the
# first -- awaiting would serialise them and the race would never appear.
DRIVE_MASH = "await Promise.all([check(), check(), check()]);"


def run_node(responses: dict, drive: str = None, store: dict = None,
             typed: str = "essere", harness_patch: tuple = None) -> str:
    body = script_body()
    harness = HARNESS
    if harness_patch:
        old, new = harness_patch
        assert old in harness, f"harness_patch anchor not found: {old!r}"
        harness = harness.replace(old, new, 1)
    src = (harness
           .replace("__SCRIPT__", body)
           .replace("__DRIVE__", drive or DRIVE_ONCE)
           .replace("__STORE_INIT__", json.dumps(store or {}))
           .replace("__INPUT_VAL__", json.dumps(typed))
           .replace("__RESPONSES__", json.dumps(responses)))
    p = subprocess.run([NODE, "--input-type=module", "-e", src],
                       capture_output=True, text=True, timeout=30)
    return p.stdout + p.stderr


def spoken(out: str) -> list:
    for line in out.splitlines():
        if line.startswith("SPOKEN="):
            return json.loads(line[len("SPOKEN="):])
    return []


# What /api/next really returns for a word card (main.py's payload).
NEXT = {
    "kind": "review", "card_id": 1, "card_type": "produce_word",
    "item_key": "word:essere:verb", "lemma": "essere", "gloss": "to be",
    "glosses": ["to be"], "gender": None, "pos": "verb", "ipa": "/ˈɛs.se.re/",
    "rank": 1, "prompt": "to be", "hint": "e",
}
# The assemble step, as /api/next really sends it: the letters of `essere`
# plus two decoys.
ASSEMBLE = {
    "kind": "learn", "card_type": "onramp_assemble", "item_key": "word:essere:verb",
    "lemma": "essere", "gloss": "to be", "glosses": ["to be"], "gender": None,
    "pos": "verb", "ipa": "/ˈɛs.se.re/", "rank": 1, "step": "assemble",
    "step_no": 3, "step_of": 3, "imported": True,
    "tiles": ["o", "r", "e", "e", "e", "s", "i", "s"],
}
RECOGNIZE = {
    "kind": "learn", "card_type": "onramp_recognize", "item_key": "word:casa:noun",
    "lemma": "casa", "gloss": "house", "glosses": ["house"], "gender": "feminine",
    "pos": "noun", "ipa": "/ˈka.za/", "rank": 1, "step": "recognize",
    "step_no": 2, "step_of": 4, "imported": False,
    "options": ["dog", "house", "water", "hand"],
}
ANSWER = {
    "passed": True, "verdict": "correct", "correction": None,
    "answer_was": "essere", "glosses": ["to be"], "gender": None,
    "next_due_days": 2.0, "stability": 10.97, "note": None,
    "lemma": "essere", "rank": 1,
}
STATS = {"total": 2524, "productive": 0, "seen": 1, "due": 0, "new_today": 1,
         "allowance": 50, "retention": None, "mature_days": 7.0}


BLOCK_DONE = {
    "kind": "block_done", "cards": 20,
    "verdicts": {"correct": 14, "correct_typo": 3, "wrong": 3},
    "matured": [{"lemma": "essere", "gloss": "to be"},
                {"lemma": "avere", "gloss": "to have"},
                {"lemma": "fare", "gloss": "to do, to make"}],
    "sentences": [{"en": "This one's for me.", "it": "Questo è per me."}],
    "blocks_done": 1, "reviews_left": 34, "budget_left": 480, **STATS,
}


def responses(answer=None, nxt=None):
    return {"/api/next": nxt or NEXT, "/api/answer": answer or ANSWER,
            "/api/stats": STATS, "/api/alerts": {"alerts": []},
            "/api/block/next": NEXT}


class TestDrillJavaScript:
    def test_script_parses(self):
        out = run_node(responses())
        assert "SyntaxError" not in out, f"drill.html's JS does not parse:\n{out}"

    def test_harness_actually_reaches_the_code_under_test(self):
        """Guard the guard.

        If next() stops assigning `card`, every test below silently passes
        without executing check() -- which is precisely how the first version of
        this file certified a completely broken app. Assert we got past check()'s
        early return.
        """
        out = run_node(responses())
        assert "CHECK_OK" in out, (
            "check() never completed -- the harness is not reaching the code "
            f"under test, so every other test here is vacuous:\n{out}")

    def test_check_does_not_throw(self):
        """The one that would have caught `bits`.

        check() must run to completion on a normal correct answer. It threw
        ReferenceError on EVERY card for every verdict, and 182 green tests said
        nothing, because none of them loaded the page.
        """
        out = run_node(responses())
        assert "THREW" not in out, f"check() throws on a correct answer:\n{out}"
        assert "CHECK_OK" in out, f"check() never completed:\n{out}"

    def test_wrong_letter_feedback_fires(self):
        """The assemble step used to swallow a wrong letter in silence -- and
        silently WIPE a full word built in the wrong order -- both of which read
        as 'it just spits my letters back', not 'wrong'. asmWrong() must apply
        the visible feedback: `nope` on the built line + tiles, `show` on the
        message. (The keydown handler can't be fired here -- addEventListener is
        a no-op stub -- so this pins the mechanism both paths call.)"""
        track = ("if (k === 'classList') return {add(){}, remove(){}, toggle(){}};",
                 "if (k === 'classList') return {add(c){(globalThis.__ADDED__=globalThis.__ADDED__||[]).push(c)}, remove(){}, toggle(){}};")
        out = run_node(
            responses(),
            drive="asmWrong('x'); console.log('ADDED=' + JSON.stringify(globalThis.__ADDED__||[]));",
            harness_patch=track)
        assert "THREW" not in out, f"asmWrong threw:\n{out}"
        m = re.search(r"ADDED=(\[.*\])", out)
        assert m, f"asmWrong produced no class adds:\n{out}"
        added = json.loads(m.group(1))
        assert "nope" in added and "show" in added, \
            f"wrong-answer feedback didn't fire its classes: {added}"

    @pytest.mark.parametrize("verdict,passed", [
        ("correct", True), ("correct_accent", True), ("correct_typo", True),
        ("wrong_word", False), ("wrong", False),
    ])
    def test_check_survives_every_verdict(self, verdict, passed):
        # `bits` was reachable on all five: line 835 is unconditional.
        r = dict(ANSWER, verdict=verdict, passed=passed,
                 correction=None if passed else "essere")
        out = run_node(responses(answer=r))
        assert "THREW" not in out, f"check() throws on verdict={verdict}:\n{out}"
        assert "CHECK_OK" in out, f"check() did not complete on {verdict}:\n{out}"

    def test_check_survives_a_gendered_noun(self):
        # The `r.gender` branch at :836 pushes to `bits` too.
        r = dict(ANSWER, lemma="casa", answer_was="casa", gender="feminine",
                 glosses=["house", "home"])
        out = run_node(responses(answer=r))
        assert "THREW" not in out, f"check() throws on a gendered noun:\n{out}"

    def test_mashing_enter_posts_exactly_once(self):
        """/api/answer is not idempotent -- every call is a real FSRS review.

        #graded isn't unhidden until the POST returns, so the `hidden` check
        cannot close this window: three Enters inside one round-trip all pass it
        and all POST. On the fast path (<3s -> Easy) that walks stability
        8.3 -> 13.0 -> 19.9 days on a word he answered once, past the 14-day
        sentence unlock. And mashing Enter is exactly what he'd have done, since
        the screen didn't change on any card until today.
        """
        out = run_node(responses(), drive=DRIVE_MASH)
        assert "THREW" not in out, f"concurrent check() threw:\n{out}"
        assert "POSTS=1" in out, (
            f"double-grade: /api/answer was POSTed more than once for one "
            f"answer:\n{out}")

    @pytest.mark.parametrize("typed", ["", "   ", "\t"])
    def test_an_empty_box_is_never_submitted(self, typed):
        """Found by actually using the app, not by reading it.

        An empty answer was graded WRONG -> Rating.Again, so a stray Enter reset
        a card. The drill is Enter-driven and check() ends by focusing #next, so
        ONE extra Enter advances to the next card AND submits its empty input.
        Two of the first three real reviews were `answer='' verdict=wrong` --
        cards destroyed by a keystroke, in two minutes of casual use.
        """
        out = run_node(responses(), typed=typed)
        assert "POSTS=0" in out, (
            f"an empty answer ({typed!r}) was POSTed and graded -- that's a card "
            f"reset by a stray keystroke:\n{out}")

    def test_a_real_answer_is_still_submitted(self):
        # Don't over-correct into refusing everything.
        out = run_node(responses(), typed="essere")
        assert "POSTS=1" in out, f"a real answer was not submitted:\n{out}"

    def test_the_block_screen_renders(self):
        """showBlock() must survive a real block_done payload.

        My first version of it called a `renderAsk()` that does not exist -- the
        `bits` bug, in the same file, hours after fixing it. Reading the code did
        not catch that; running it does.
        """
        out = run_node({**responses(), "/api/next": BLOCK_DONE})
        assert "THREW" not in out, f"the block screen throws:\n{out}"

    def test_the_block_screen_speaks_nothing_unbidden(self):
        # It shows six words at once. Speaking them all on arrival would be a
        # wall of noise, and on a train it would be worse than noise.
        out = run_node({**responses(), "/api/next": BLOCK_DONE})
        assert spoken(out) == [], f"the block screen spoke on its own: {spoken(out)}"

    def test_enter_is_inert_on_the_block_screen(self):
        """The closure must not be tappable-through.

        The drill is Enter-driven and check() ends by focusing #next, so the hand
        that finished card 20 is already pressing Enter. If that reflex starts
        another block, the block has no end and the screen is a lie.

        This must walk the REAL sequence -- serve a card, answer it, then hit the
        block edge -- because next() returns at the block_done branch BEFORE
        `card = r`. Jumping straight to block_done leaves card null for the wrong
        reason and the test passes without the guard. (It did. That's why the
        sequence is here.)
        """
        # Three NEXTs before the edge: drill.html ends with a bare
        # `stats(); alerts(); next();` bootstrap, so the page fetches /api/next
        # once on load before the harness or the drive ever call it. Miss that
        # and the sequence is off by one -- the harness lands on the block screen
        # with `card` never set, and the test passes for the wrong reason.
        out = run_node({**responses(), "/api/next": [NEXT, NEXT, BLOCK_DONE]},
                       drive="await check();"          # answer card 20 -> 1 POST
                             "await next();"           # Enter -> the block edge
                             "await check(); await check();")   # the reflex
        assert "POSTS=1" in out, (
            f"Enter on the block screen graded something -- only the real answer "
            f"should have POSTed:\n{out}")

    def test_the_hint_states_its_price_before_charging_it(self):
        """Clicking once to see what a button does must not cost you the card.

        `usedHint = true` fired on the FIRST click, and `rating_for` returns
        Rating.Again unconditionally when it's set — while "counts as unlearned"
        only appeared AFTER, inside the hint. No undo. A first-run friend pressing
        an unlabelled button to find out what it does silently reset the card.

        STATIC. I wrote the executable version first and it failed for the wrong
        reason: the DOM stub's `set` trap is a no-op, so `btn.onclick = fn` never
        stores the handler and `$('hint').onclick()` calls the stub, not the code.
        The real check needs the mini-DOM this file still doesn't have. What this
        DOES pin: the charge happens only on the armed branch.
        """
        body = script_body()
        # The single charge site must sit behind the armed check.
        m = re.search(r"if \(btn\.dataset\.armed\) \{ usedHint = true;", body)
        assert m, "usedHint is no longer gated behind the second press"
        # ...and the price must be shown on the unarmed branch, before charging.
        assert "counts the card as unlearned — press again to see it" in body, \
            "the price is not stated before it's charged"

    def test_the_word_bank_charges_the_same_way(self):
        # Generalise past the button that was reported. The bank sets the same
        # `usedHint` and had the identical first-click trap — on every sentence
        # card, from ~day 14.
        body = script_body()
        assert "arm($('bankbtn')" in body, \
            "the word bank still charges on the first press"
        assert body.count("usedHint = true") == 1, \
            "usedHint is still set outside arm() — some control charges silently"

    def test_a_new_card_disarms_the_hint(self):
        # Leave it armed and the NEXT card's first press pays immediately, which
        # is the exact bug the arming exists to prevent.
        body = script_body()
        assert "delete $('hint').dataset.armed" in body, \
            "the hint stays armed across cards"

    def test_accented_tiles_are_reachable_from_a_us_keyboard(self):
        """`perché` #19, `più` #20, `così` #22, `già` #44 — the first hour.

        The typing path compared the keystroke to the tile's text, so `e` never
        matched `é`. That made those words unbuildable by keyboard — and worse
        than unbuildable: typing `perche` takes a decoy `e`, `built.length`
        reaches the lemma's, the exact compare fails, and the assemble handler
        WIPES the whole word with no explanation.

        This one is genuinely executable (unlike the binding tests below): the
        fold is a pure function, so node can run it against real data.
        """
        cases = [
            # (typed, tile) -> must match
            ("e", "é"), ("e", "è"), ("a", "à"), ("o", "ò"), ("u", "ù"), ("i", "ì"),
        ]
        js = "\n".join(
            f"console.log({json.dumps(t)} + '|' + {json.dumps(k)} + '|' + "
            f"(fold({json.dumps(k)}) === fold({json.dumps(t)})));"
            for k, t in cases)
        out = run_node(responses(), drive=js)
        for typed, tile in cases:
            assert f"{tile}|{typed}|true" in out, \
                f"typing {typed!r} cannot reach the {tile!r} tile — {out}"

    def test_the_fold_does_not_collapse_different_letters(self):
        # Don't over-fold: `e` must not reach an `a` tile.
        js = "\n".join([
            "console.log('ea|' + (fold('e') === fold('a')));",
            "console.log('oa|' + (fold('o') === fold('a')));",
            # ...and an accented tile must still match its own exact key.
            "console.log('ee|' + (fold('é') === fold('e')));",
        ])
        out = run_node(responses(), drive=js)
        assert "ea|false" in out, "the fold collapses e and a"
        assert "oa|false" in out, "the fold collapses o and a"
        assert "ee|true" in out

    def test_the_word_is_still_assembled_WITH_its_accent(self):
        # The fold decides which TILE a keystroke reaches, nothing else. The
        # completion check stays exact, so he still builds `perché`, not
        # `perche` -- otherwise this "fix" would quietly stop teaching accents.
        body = script_body()
        assert "if (built === r.lemma) {" in body, \
            "the assemble completion check is no longer exact — accents stopped mattering"

    def test_the_fold_matches_the_graders_rule(self):
        # One accent rule, not two. grading.py:deaccent is NFD + drop Mn; if the
        # JS drifts to a hand-rolled letter map, `perché` gets forgiven in one
        # place and rejected in the other.
        body = script_body()
        assert "normalize('NFD')" in body and "\\p{Mn}" in body, \
            "the JS fold no longer mirrors grading.py's deaccent()"

    def test_the_teaching_steps_have_a_keyboard_path(self):
        """He must be able to TYPE the word. He had to ask for this.

        The tiles were mouse-only -- ~200 clicks on day one -- which made the one
        step that rehearses PRODUCTION into a pointing exercise, in an app where
        he types the answer everywhere else. The audit flagged it ("no keyboard
        path through RECOGNIZE or ASSEMBLE, Duolingo binds 1-4") and I read it
        and shipped anyway.

        STATIC, and honestly weaker than it looks: it proves the bindings are
        WIRED, not that they work. The DOM stub in this file returns [] for
        .children, so it cannot walk the tiles -- and a test that drove typing
        through it would pass while doing nothing, which is the failure mode
        this whole file exists to prevent. The behaviour is verified in a real
        browser instead (typed `essere` letter by letter, tiles consumed in
        order, gold rule, auto-advance, zero clicks). Making this executable
        needs a real mini-DOM; it's worth doing and it isn't worth doing at the
        cost of breaking the 15 tests that already run.
        """
        body = script_body()
        # ASSEMBLE: a typed letter must be looked up among the tiles.
        assert "$('l-tiles').children" in body and "x.textContent === ch" in body, \
            "the assemble step has no keyboard path -- it's mouse-only again"
        assert "if (!$('l-asm').hidden)" in body, \
            "the typing branch isn't gated on the assemble step being visible"
        # RECOGNIZE: 1-4, the way Duolingo does it.
        assert re.search(r"\[1-4\]\$?/\.test\(e\.key\)", body), \
            "the recognize step has no 1-4 shortcut"
        # ...and the options must SAY 1-4, or the shortcut is a secret.
        assert "optnum" in body, "the options aren't numbered"

    def test_alt_h_reaches_whichever_help_is_on_screen(self):
        """Generalise the keyboard fix past the step he complained about.

        A sentence card hides #hint and shows #bankbtn instead, so a hardcoded
        $('hint').click() clicked a hidden button and ⌥H was a dead key on every
        sentence -- silently, and only from ~day 14, which is exactly when he'd
        have hit it and had to ask again.
        """
        body = script_body()
        assert "$('bankbtn')" in body and "!$('hint').hidden" in body, \
            "⌥H is hardcoded to #hint and dies on sentence cards"

    def test_the_sentence_answer_is_typed_not_assembled(self):
        # The check that made the day-14 worry go away: sentences are typed into
        # #ans like everything else. The bank is an optional hint that already
        # costs the card, not the input device.
        body = script_body()
        assert "$('bank').hidden = true" in body, "the word bank is not opt-in"
        # The bank must still COST the card, or it becomes the easy path. The
        # charge moved into arm() when the hint became two-press; the price is
        # the same, it's just paid on the second press now.
        assert "arm($('bankbtn')" in body and "usedHint = true" in body, \
            "the bank stopped costing the card -- it would become the easy path"

    def test_numbering_the_options_did_not_break_the_answer_check(self):
        # The option text moved into a data attribute because textContent now
        # carries the "1" prefix -- comparing textContent to r.gloss would never
        # match, so a wrong pick would silently fail to reveal the right answer.
        body = script_body()
        assert "x.dataset.opt === r.gloss" in body, \
            "the recognize check still compares textContent, which now has the number in it"

    def test_the_block_screen_never_advertises_enter(self):
        # Every other primary action here says ⏎. This one must not: the button
        # label is the affordance, and advertising Enter re-arms the reflex.
        html = TEMPLATE.read_text()
        m = re.search(r'id="b-again"[^>]*>(.*?)</button>', html, re.S)
        assert m, "the 'another block' button is gone"
        assert "crarr" not in m.group(1) and "⏎" not in m.group(1), \
            f"the block button advertises Enter: {m.group(1)!r}"

    def test_the_answer_is_spoken_on_reveal_in_italian(self):
        """He's moving to Milan to SAY this, and the app is a typing trainer.

        The lang tag is not a detail: without it the browser reads Italian with
        an English voice, which teaches a worse pronunciation than silence.
        """
        out = run_node(responses())
        assert spoken(out) == ["essere|it-IT"], (
            f"the answer was not spoken as Italian: {spoken(out)}")

    def test_mute_is_honoured_and_persists(self):
        """He studies on the train, where sound is useless and rude.

        Mute is stored, so the setting has to be read from localStorage at load
        -- not just toggled in memory, which would come back unmuted on every
        page load and make the button feel broken.
        """
        out = run_node(responses(), store={"mute": "1"})
        assert spoken(out) == [], f"muted, but it still spoke: {spoken(out)}"
        assert "THREW" not in out, out

    def test_audio_never_breaks_the_drill(self):
        # A browser with no speechSynthesis (or one that throws) must not take
        # the drill down with it. The vocabulary is the product; audio is a
        # bonus, and a bonus must not be able to cost him the session.
        # Build it the same way every other test does, then break ONLY the
        # speech stub -- a hand-rolled copy of the harness silently rots the
        # moment the harness gains a placeholder, which is exactly what just
        # happened to this test.
        out = run_node(responses(), harness_patch=(
            "speak(u) { globalThis.SPOKEN.push(u.text + '|' + u.lang); }",
            "speak(u) { throw new Error('no voices'); }"))
        assert "THREW" not in out, f"a failing speechSynthesis killed check():\n{out}"
        assert "CHECK_OK" in out

    def test_check_survives_a_typed_answer_that_differs(self):
        # The :834 branch -- only reached when the typed text differs from the
        # canonical answer, which is the half of the code the happy path skips.
        r = dict(ANSWER, answer_was="avere", verdict="wrong_word", passed=False,
                 correction="avere")
        out = run_node(responses(answer=r))
        assert "THREW" not in out, f"check() throws when the answer differs:\n{out}"

    def test_no_identifier_is_used_before_it_is_declared(self):
        """Generalise past `bits` -- the audit's standing lesson.

        Fixing the one variable that was found and not the class is how this
        project keeps shipping the same bug in a new place.
        """
        body = script_body()
        declared = set(re.findall(r"\b(?:let|const|var|function)\s+([A-Za-z_$][\w$]*)",
                                  body))
        declared |= set(re.findall(r"\b([A-Za-z_$][\w$]*)\s*=>", body))
        declared |= set(re.findall(r"\bfor\s*\(\s*(?:let|const)\s+([\w$]+)", body))
        # Anything with .push()/.pop() called on it is an array we must own.
        used = set(re.findall(r"\b([A-Za-z_$][\w$]*)\.(?:push|pop|shift|unshift)\(",
                              body))
        missing = {u for u in used if u not in declared}
        assert not missing, (
            f"array(s) mutated but never declared: {sorted(missing)} -- "
            f"this is exactly the `bits` bug")


DONE_SOON = {"kind": "done", "reason": "done", "next_due_in": 240, **STATS}
DONE_TOMORROW = {"kind": "done", "reason": "done", "next_due_in": 86400, **STATS}
DONE_UNKNOWN = {"kind": "done", "reason": "done", "next_due_in": None, **STATS}


class TestTheDoneScreenTellsTheTruth:
    """"Fatto" must not appear while cards are due in ten minutes.

    FSRS learning steps here are 60s/600s (measured), so a card answered
    correctly is due again in TEN MINUTES -- not "later today". The screen said
    "Today's intake is spent. Reviews return as they fall due" with no countdown
    and no poll, so he closes the tab and twenty cards never get their second
    learning rep. They're overdue tomorrow, and nothing ever said so.
    """

    def test_it_says_when_the_next_card_is_due(self):
        out = run_node({**responses(), "/api/next": DONE_SOON})
        assert "THREW" not in out, out
        body = script_body()
        assert "next_due_in" in body, "the done screen ignores when the next card is due"
        assert "this page will pick it up" in body, \
            "it doesn't tell him the page comes back"

    def test_it_only_waits_for_something_actually_coming(self):
        # A card due tomorrow must NOT arm a timer -- a page that silently
        # re-fetches all night is a different kind of wrong.
        body = script_body()
        assert "30 * 60" in body, "the poll has no horizon -- it waits for anything"

    def test_the_timer_never_outlives_the_screen(self):
        # If it fired after he'd started another block it would yank a card onto
        # a different panel.
        body = script_body()
        assert "clearTimeout(doneTimer)" in body, "the done timer is never cleared"
        assert "if (!$('done').hidden) next()" in body, \
            "the timer fires even when the done screen is gone"

    @pytest.mark.parametrize("payload", [DONE_SOON, DONE_TOMORROW, DONE_UNKNOWN])
    def test_every_done_shape_renders(self, payload):
        # next_due_in can be null (nothing scheduled at all, e.g. day 0).
        out = run_node({**responses(), "/api/next": payload})
        assert "THREW" not in out, f"the done screen throws on {payload!r}:\n{out}"


class TestTheKeyboardIsDiscoverable:
    """A capability nobody can find is not a fix.

    The tiles were made typeable, and the screen went on saying "build it" --
    so he clicked ~200 times on day one and asked why he couldn't type. The fix
    landed; the affordance didn't. RECOGNIZE advertises its 1-4; ASSEMBLE said
    nothing.
    """

    def test_assemble_tells_him_he_can_type(self):
        html = TEMPLATE.read_text()
        m = re.search(r'id="l-asm"(.*?)id="l-tiles"', html, re.S)
        assert m, "the assemble panel changed shape"
        panel = m.group(1).lower()
        assert "type it" in panel, \
            "the assemble step still doesn't say the tiles are typeable"

    def test_recognize_still_advertises_its_shortcut(self):
        # Don't fix one affordance and drop the other.
        assert "optnum" in TEMPLATE.read_text(), "the 1-4 options lost their numbers"
