#!/usr/bin/env bash
#
# Install Lessico as an always-on local service on this Mac.
#
#   ./install.sh            install for real
#   ./install.sh --dry-run  run every check and render the plists to a temp
#                           dir, but touch nothing (no venv, no LaunchAgents,
#                           no launchctl). Safe on a machine already running it.
#
# What you need before running this:
#   - macOS
#   - Python 3.12 or newer
#   - data/content.db (177MB) or data/content.db.gz (43MB), from Nick
#
# The venv is REBUILT here, never copied: a copied venv has absolute shebangs
# baked into its console scripts and is pinned to one CPU architecture.
#
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
PORT=8780
LOG_DIR="$HOME/Library/Logs/Lessico"
AGENT_DIR="$HOME/Library/LaunchAgents"

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
elif [[ -n "${1:-}" ]]; then
  echo "usage: $0 [--dry-run]" >&2
  exit 2
fi

# ---------------------------------------------------------------- output ----
bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32mok\033[0m   %s\n' "$*"; }
info() { printf '  \033[34m..\033[0m   %s\n' "$*"; }
skip() { printf '  \033[33mskip\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31mFAILED\033[0m %s\n' "$*" >&2; exit 1; }

if (( DRY_RUN )); then
  bold "Lessico installer - DRY RUN (nothing will be modified)"
else
  bold "Lessico installer"
fi
echo "  repo: $REPO"
echo

# ------------------------------------------------------------ 1. preflight --
bold "1. Checking this machine"

[[ "$(uname -s)" == "Darwin" ]] || die \
  "This installer is macOS-only (it uses launchd). Detected: $(uname -s)."
ok "macOS $(sw_vers -productVersion 2>/dev/null || echo '?')"

# Find a python3.12+. 3.12 is listed FIRST on purpose: it is the version this
# app is actually proven on, and the pinned wheels are known to exist for it.
# Newer is only a fallback.
PYTHON=""
for candidate in python3.12 python3.13 python3.14 python3 \
                 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  cmd="$(command -v "$candidate" 2>/dev/null || true)"
  [[ -n "$cmd" ]] || continue
  if "$cmd" -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)' \
       2>/dev/null; then
    PYTHON="$cmd"
    break
  fi
done

if [[ -z "$PYTHON" ]]; then
  found="$(command -v python3 >/dev/null 2>&1 && python3 --version 2>&1 || echo 'none found')"
  die "Python 3.12+ is required (found: $found).

  Install it with Homebrew:
      brew install python@3.12
  or download it from https://www.python.org/downloads/macos/
  then re-run this script."
fi
ok "$("$PYTHON" --version) at $PYTHON"

# ------------------------------------------------------- 2. content.db ------
bold "2. Checking the content database"

DB="$REPO/data/content.db"
DB_GZ="$REPO/data/content.db.gz"

if [[ -f "$DB" ]]; then
  ok "data/content.db present ($(du -h "$DB" | cut -f1))"
elif [[ -f "$DB_GZ" ]]; then
  if (( DRY_RUN )); then
    skip "would gunzip data/content.db.gz -> data/content.db"
  else
    info "unpacking data/content.db.gz (this takes a minute)..."
    gunzip -k -c "$DB_GZ" > "$DB.tmp"
    mv "$DB.tmp" "$DB"
    ok "data/content.db unpacked ($(du -h "$DB" | cut -f1))"
  fi
else
  die "data/content.db is missing, and so is data/content.db.gz.

  The app cannot run without it. This is the ~43MB content.db.gz that Nick
  AirDrops you -- put it at:
      $DB_GZ
  and re-run this script.

  Do NOT try to rebuild it with pipeline/rebuild.sh. That path needs an
  Anthropic subscription and hours of compute, and --fast is currently broken."
fi

# ------------------------------------------------------------- 3. venv ------
bold "3. Building the Python environment"

VENV="$REPO/app/.venv"
if (( DRY_RUN )); then
  if [[ -d "$VENV" ]]; then
    skip "app/.venv exists; would pip install -r app/requirements.txt into it"
  else
    skip "would create app/.venv and pip install -r app/requirements.txt"
  fi
else
  if [[ -x "$VENV/bin/python" ]]; then
    info "app/.venv exists, reusing it"
  else
    info "creating app/.venv"
    "$PYTHON" -m venv "$VENV"
  fi
  # A venv made by `uv venv` has no pip; ensurepip fixes that in place.
  if [[ ! -x "$VENV/bin/pip" ]]; then
    info "bootstrapping pip"
    "$VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || true
  fi
  info "installing dependencies"
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  "$VENV/bin/python" -m pip install --quiet -r "$REPO/app/requirements.txt"
  ok "dependencies installed"
fi

# -------------------------------------------------------- 4. log dir --------
bold "4. Creating the log directory"
if (( DRY_RUN )); then
  skip "would mkdir -p $LOG_DIR"
else
  mkdir -p "$LOG_DIR"
  ok "$LOG_DIR"
fi

# ------------------------------------------------------- 5. launch agents ---
bold "5. Installing the launchd agents"

# Label derived from the current user, so two people on one machine never
# collide and nothing says "nick" on a friend's Mac.
USER_SLUG="$(whoami | tr '[:upper:]' '[:lower:]' | tr -cd '[:alnum:]')"
[[ -n "$USER_SLUG" ]] || die "could not derive a launchd label from \$(whoami)"
LABEL="com.${USER_SLUG}.lessico"
LABEL_BACKUP="com.${USER_SLUG}.lessico-backup"

# sed uses | as its delimiter, so a | in these paths would corrupt the output.
case "$REPO$HOME" in
  *"|"*) die "repo path or \$HOME contains a '|', which this installer cannot template" ;;
esac

if (( DRY_RUN )); then
  RENDER_DIR="$(mktemp -d)"
  info "rendering plists to $RENDER_DIR (dry run)"
else
  RENDER_DIR="$AGENT_DIR"
  mkdir -p "$AGENT_DIR"
fi

render() {  # render <template> <label> <outfile>
  local template="$1" label="$2" out="$3"
  [[ -f "$template" ]] || die "missing template: $template"
  sed -e "s|__LABEL__|$label|g" \
      -e "s|__REPO__|$REPO|g" \
      -e "s|__HOME__|$HOME|g" \
      "$template" > "$out"
  # Refuse to install a plist that still has an unsubstituted placeholder.
  if grep -q '__[A-Z_]*__' "$out"; then
    die "template $template has placeholders this installer does not know how to fill:
  $(grep -o '__[A-Z_]*__' "$out" | sort -u | tr '\n' ' ')"
  fi
  plutil -lint "$out" >/dev/null || die "rendered plist is not valid: $out"
}

render "$REPO/deploy/com.USER.lessico.plist.template" \
       "$LABEL" "$RENDER_DIR/$LABEL.plist"
render "$REPO/deploy/com.USER.lessico-backup.plist.template" \
       "$LABEL_BACKUP" "$RENDER_DIR/$LABEL_BACKUP.plist"
ok "rendered $LABEL.plist"
ok "rendered $LABEL_BACKUP.plist"

if (( DRY_RUN )); then
  skip "would launchctl unload + load both agents"
  rm -rf "$RENDER_DIR"
else
  for l in "$LABEL" "$LABEL_BACKUP"; do
    # unload may legitimately fail (not loaded yet) -- that is not an error.
    launchctl unload "$AGENT_DIR/$l.plist" 2>/dev/null || true
    launchctl load "$AGENT_DIR/$l.plist" || die "launchctl load failed for $l"
    ok "loaded $l"
  done
fi

# ------------------------------------------------------------ 6. health -----
bold "6. Checking the app is up"

if (( DRY_RUN )); then
  skip "would curl http://localhost:$PORT/health"
  echo
  bold "Dry run complete - no changes made."
  exit 0
fi

for _ in $(seq 1 30); do
  if curl -fsS "http://localhost:$PORT/health" >/dev/null 2>&1; then
    echo
    bold "Lessico is running."
    echo
    echo "    http://localhost:$PORT"
    echo
    echo "  Bookmark it. It starts on login and restarts if it crashes."
    echo "  Logs:    $LOG_DIR/app.err.log"
    echo "  Stop:    launchctl unload $AGENT_DIR/$LABEL.plist"
    echo "  Restart: launchctl kickstart -k gui/\$(id -u)/$LABEL"
    exit 0
  fi
  sleep 1
done

die "the app did not answer on http://localhost:$PORT/health within 30s.

  The launchd agent is installed but the app is not responding. Look here:
      $LOG_DIR/app.err.log
      $LOG_DIR/app.out.log
  Check nothing else is already using port $PORT:
      lsof -iTCP:$PORT -sTCP:LISTEN"
