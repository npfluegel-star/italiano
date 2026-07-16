"""How many frequent unaccented forms collide with a real Italian word?

The corpus drops accents inconsistently, which shows up as a distinctive
fingerprint: the unaccented and accented spellings end up with roughly EQUAL
counts (piu 394k / piu` 424k). A genuine homograph pair would instead have
counts driven by its own semantics -- `pero` (pear tree) should be nowhere near
`pero`` (however).

This measures the collisions so the fold rule is chosen from data rather than
from my guess about Italian.
"""

import pickle
import unicodedata
from pathlib import Path

BASE = Path(__file__).parent.parent
ix = pickle.loads((BASE / "build" / "kaikki.pkl").read_bytes())


def deaccent(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


freq = {}
for line in (BASE / "raw" / "it_50k.txt").read_text(encoding="utf-8").splitlines():
    p = line.split()
    if len(p) == 2 and p[0].isalpha():
        freq[p[0]] = int(p[1])

all_words, forms, lemma_words = ix["all_words"], ix["forms"], ix["lemma_words"]
damap = ix["deaccent_map"]

rows = []
for word, count in freq.items():
    if deaccent(word) != word:
        continue  # already accented
    variants = {v for v in damap.get(word, set()) if v != word and deaccent(v) == word}
    if not variants:
        continue
    acc = max(variants, key=lambda v: freq.get(v, 0))
    acc_count = freq.get(acc, 0)
    if count < 5000 and acc_count < 5000:
        continue

    is_real = word in all_words
    is_lemma = word in lemma_words
    bases = sorted(forms.get(word, []))
    base_count = max((freq.get(b, 0) for b in bases), default=0) if bases else 0
    ratio = count / max(acc_count, 1)

    rows.append((count, word, acc, acc_count, ratio, is_real, is_lemma, bases[:2], base_count))

rows.sort(key=lambda r: -r[0])

print(f"{'unacc':<12}{'count':>9}  {'accented':<12}{'count':>9}  {'ratio':>6}  "
      f"{'real':<5}{'lemma':<6}{'base(count)':<24}")
print("-" * 92)
for count, w, acc, ac, ratio, real, lem, bases, bc in rows[:40]:
    b = f"{bases[0]}({bc})" if bases else "-"
    print(f"{w:<12}{count:>9}  {acc:<12}{ac:>9}  {ratio:>6.2f}  "
          f"{str(real):<5}{str(lem):<6}{b:<24}")

print(f"\n{len(rows)} collisions above the 5k floor")
print("\nsplit-fingerprint (ratio 0.5-2.0 => the corpus dropped accents at random):")
split = [r for r in rows if 0.5 <= r[4] <= 2.0]
print(f"  {len(split)} of {len(rows)}")
print("\nblocked by 'real word' but showing the split fingerprint:")
for count, w, acc, ac, ratio, real, lem, bases, bc in rows:
    if real and 0.5 <= ratio <= 2.0:
        kind = "LEMMA" if lem else f"form-of {bases[0] if bases else '?'}({bc})"
        print(f"  {w:<10}{count:>9} / {acc:<10}{ac:>9}  ratio={ratio:.2f}  {kind}")
