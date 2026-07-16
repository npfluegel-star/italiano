#!/usr/bin/env bash
#
# Build the artifact to AirDrop to a friend.
#
#   ./ship.sh              -> dist/lessico-YYYY-MM-DD.tar
#   ./ship.sh /some/dir    -> writes there instead
#
# The friend gets the code + the compressed content database, and nothing
# personal. Deliberately EXCLUDED:
#   data/progress.db     Nick's SRS state -- private, and meaningless to them
#   data/backups/        snapshots of the same
#   app/.venv/           non-relocatable (absolute shebangs, aarch64-only);
#                        install.sh rebuilds it on their machine
#   pipeline/raw/        pipeline inputs; they never run the pipeline
#   pipeline/build/      pipeline intermediates, same
#
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${1:-$REPO/dist}"
STAMP="$(date +%Y-%m-%d)"
NAME="lessico-$STAMP"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
info() { printf '  \033[34m..\033[0m   %s\n' "$*"; }
ok()   { printf '  \033[32mok\033[0m   %s\n' "$*"; }
die()  { printf '\n\033[31mFAILED\033[0m %s\n' "$*" >&2; exit 1; }

bold "Building $NAME"

[[ -f "$REPO/data/content.db" ]] || die "data/content.db not found -- nothing to ship."

mkdir -p "$OUT_DIR" "$STAGE/$NAME"

# --- code ---
info "copying code"
mkdir -p "$STAGE/$NAME/data"
cp -R "$REPO/app"      "$STAGE/$NAME/app"
cp -R "$REPO/pipeline" "$STAGE/$NAME/pipeline"
cp -R "$REPO/deploy"   "$STAGE/$NAME/deploy"
cp "$REPO/install.sh" "$REPO/ship.sh" "$STAGE/$NAME/"
for f in README.md START-HERE.md .gitignore; do
  [[ -f "$REPO/$f" ]] && cp "$REPO/$f" "$STAGE/$NAME/"
done

# --- scrub everything that must not travel ---
#
# Matched by NAME anywhere in the tree, not by fixed path. An earlier version
# of this script deleted pipeline/.cub by path and shipped pipeline/src/.cub
# (Nick's cub job state) because it sat one level deeper. Depth-independent
# rules are the only kind that hold as the repo moves around.
FORBIDDEN_DIRS=(.venv __pycache__ .pytest_cache .cub backups raw build)
FORBIDDEN_FILES=('*.pyc' 'progress.db*')

info "removing venv, caches, progress state, pipeline scratch"
for d in "${FORBIDDEN_DIRS[@]}"; do
  find "$STAGE/$NAME" -name "$d" -type d -prune -exec rm -rf {} + 2>/dev/null || true
done
for f in "${FORBIDDEN_FILES[@]}"; do
  find "$STAGE/$NAME" -name "$f" -delete 2>/dev/null || true
done

# --- content.db, compressed ---
info "compressing content.db ($(du -h "$REPO/data/content.db" | cut -f1)) -- this takes a few minutes"
gzip -9 -c "$REPO/data/content.db" > "$STAGE/$NAME/data/content.db.gz"
ok "content.db.gz $(du -h "$STAGE/$NAME/data/content.db.gz" | cut -f1)"

# Also carry the small seed file the app reads, if present.
# NOT duolingo-297.txt. It is Nick's personal Duolingo vocabulary -- his
# learning history, not deck content. It is inert unless the friend runs
# import_known.py (which they never do; they get a built deck), but
# personal data should not travel by default just because it is harmless.
# A friend importing it would also mark 232 words they have never seen as
# already known.

# --- verify the scrub actually held ---
#
# Re-scan by the same NAME rules rather than re-checking the paths we happened
# to delete: a check that only looks where you already cleaned cannot fail.
info "verifying nothing private is in the bundle"
leaked=()
for d in "${FORBIDDEN_DIRS[@]}"; do
  while IFS= read -r hit; do leaked+=("$hit")
  done < <(find "$STAGE/$NAME" -name "$d" 2>/dev/null)
done
for f in "${FORBIDDEN_FILES[@]}"; do
  while IFS= read -r hit; do leaked+=("$hit")
  done < <(find "$STAGE/$NAME" -name "$f" 2>/dev/null)
done
if (( ${#leaked[@]} )); then
  printf '\n' >&2
  for hit in "${leaked[@]}"; do echo "  leaked: ${hit#$STAGE/}" >&2; done
  die "the bundle contains files that must not be shipped (see above)."
fi
ok "clean -- no venv, caches, cub state, backups or progress.db"

# --- pack ---
ARTIFACT="$OUT_DIR/$NAME.tar"
info "packing"
tar -cf "$ARTIFACT" -C "$STAGE" "$NAME"

echo
bold "Artifact ready"
echo
echo "    $ARTIFACT"
echo "    $(du -h "$ARTIFACT" | cut -f1)"
echo
echo "  AirDrop it. On the other Mac:"
echo "      tar -xf $NAME.tar && cd $NAME && ./install.sh"
