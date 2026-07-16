"""The install path is the one thing that cannot be tested by running the app.

Everything here guards a failure mode that is SILENT on Nick's machine and only
shows up on the friend's: a hardcoded /Users/nick, a label that says "nick", a
dependency that exists in the venv but not in requirements.txt, a placeholder
the installer forgets to substitute. None of these break anything locally,
which is exactly why they need a test.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
APP = REPO / "app"
DEPLOY = REPO / "deploy"
INSTALL_SH = REPO / "install.sh"
SHIP_SH = REPO / "ship.sh"
REQUIREMENTS = APP / "requirements.txt"

TEMPLATES = sorted(DEPLOY.glob("*.plist.template"))


# --------------------------------------------------------------- helpers ---
def _requirement_names() -> set[str]:
    """Normalised distribution names pinned in requirements.txt."""
    names = set()
    for line in REQUIREMENTS.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name = re.split(r"[=<>!~\[]", line, 1)[0].strip()
        if name:
            names.add(name.lower().replace("-", "_"))
    return names


def _local_module_names() -> set[str]:
    """Modules importable from within the repo, not from PyPI."""
    local = set()
    for d in (APP, REPO / "pipeline" / "src"):
        if d.is_dir():
            local |= {p.stem for p in d.glob("*.py")}
    return local


def _toplevel_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            # level > 0 is a relative import -- always local.
            if node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    return mods


# --------------------------------------------- the templates are portable ---
def test_templates_exist():
    assert TEMPLATES, f"no plist templates found in {DEPLOY}"


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_template_has_no_hardcoded_home(template: Path):
    """The whole point of B2: nothing may say /Users/nick."""
    text = template.read_text()
    hits = [
        f"line {i}: {line.strip()}"
        for i, line in enumerate(text.splitlines(), 1)
        if "/Users/nick" in line
    ]
    assert not hits, "template hardcodes Nick's home:\n" + "\n".join(hits)


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_template_has_no_hardcoded_user_in_label(template: Path):
    text = template.read_text()
    hits = [
        f"line {i}: {line.strip()}"
        for i, line in enumerate(text.splitlines(), 1)
        if "com.nick." in line
    ]
    assert not hits, "template hardcodes Nick's launchd label:\n" + "\n".join(hits)


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_template_uses_placeholders(template: Path):
    """A template with no placeholders is a template that forgot to be one."""
    text = template.read_text()
    for placeholder in ("__REPO__", "__HOME__", "__LABEL__"):
        assert placeholder in text, f"{template.name} never uses {placeholder}"


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_installer_substitutes_every_placeholder(template: Path):
    """Catches a placeholder added to a template but not to install.sh.

    That failure ships a plist containing a literal __FOO__ to the friend.
    """
    used = set(re.findall(r"__[A-Z_]+__", template.read_text()))
    installer = INSTALL_SH.read_text()
    unhandled = {p for p in used if p not in installer}
    assert not unhandled, (
        f"{template.name} uses {sorted(unhandled)}, which install.sh never "
        "substitutes -- the rendered plist would contain the raw placeholder"
    )


def test_rendered_template_is_clean_for_a_different_user(tmp_path):
    """Render as a fake friend and prove no trace of Nick survives."""
    fake_home = "/Users/testfriend"
    fake_repo = "/Users/testfriend/lessico"
    for template in TEMPLATES:
        label = "com.testfriend.lessico"
        rendered = (
            template.read_text()
            .replace("__LABEL__", label)
            .replace("__REPO__", fake_repo)
            .replace("__HOME__", fake_home)
        )
        assert "/Users/nick" not in rendered, f"{template.name} leaks Nick's home"
        assert "com.nick." not in rendered, f"{template.name} leaks Nick's label"
        assert not re.search(r"__[A-Z_]+__", rendered), (
            f"{template.name} has an unsubstituted placeholder: "
            f"{re.findall(r'__[A-Z_]+__', rendered)}"
        )


# ------------------------------------------------ requirements are complete --
def test_requirements_exists_and_pins_versions():
    assert REQUIREMENTS.is_file(), f"{REQUIREMENTS} does not exist"
    lines = [
        line.split("#", 1)[0].strip()
        for line in REQUIREMENTS.read_text().splitlines()
    ]
    reqs = [line for line in lines if line]
    assert reqs, "requirements.txt has no requirements in it"
    unpinned = [r for r in reqs if "==" not in r]
    assert not unpinned, f"these requirements are not pinned: {unpinned}"


def test_every_app_import_is_stdlib_local_or_pinned():
    """A missing dependency here is an ImportError on the friend's Mac only."""
    stdlib = set(sys.stdlib_module_names)
    local = _local_module_names()
    pinned = _requirement_names()

    missing: dict[str, set[str]] = {}
    for py in sorted(APP.glob("*.py")):
        for mod in _toplevel_imports(py):
            key = mod.lower().replace("-", "_")
            if mod in stdlib or mod in local or key in pinned:
                continue
            missing.setdefault(py.name, set()).add(mod)

    assert not missing, (
        "these imports are satisfied by neither stdlib, a local module, nor "
        f"requirements.txt: { {k: sorted(v) for k, v in missing.items()} }"
    )


def test_pipeline_is_pure_stdlib():
    """The friend never builds a pipeline venv, so this claim must stay true."""
    src = REPO / "pipeline" / "src"
    if not src.is_dir():
        pytest.skip("no pipeline/src")
    stdlib = set(sys.stdlib_module_names)
    local = _local_module_names()

    third_party: dict[str, set[str]] = {}
    for py in sorted(src.glob("*.py")):
        for mod in _toplevel_imports(py):
            if mod in stdlib or mod in local:
                continue
            third_party.setdefault(py.name, set()).add(mod)

    assert not third_party, (
        "the pipeline is documented as pure stdlib but imports third-party "
        f"packages: { {k: sorted(v) for k, v in third_party.items()} }"
    )


# --------------------------------------------------- the scripts are sane ---
@pytest.mark.parametrize("script", [INSTALL_SH, SHIP_SH], ids=lambda p: p.name)
def test_script_exists_and_is_executable(script: Path):
    assert script.is_file(), f"{script} does not exist"
    assert os.access(script, os.X_OK), (
        f"{script.name} is not executable -- `chmod +x {script.name}`"
    )


@pytest.mark.parametrize("script", [INSTALL_SH, SHIP_SH], ids=lambda p: p.name)
def test_script_parses(script: Path):
    r = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True
    )
    assert r.returncode == 0, f"{script.name} is not valid bash:\n{r.stderr}"


@pytest.mark.parametrize("script", [INSTALL_SH, SHIP_SH], ids=lambda p: p.name)
def test_script_is_strict(script: Path):
    assert "set -euo pipefail" in script.read_text(), (
        f"{script.name} must `set -euo pipefail` -- a silent partial install "
        "is worse than a loud failure"
    )


def test_install_does_not_hardcode_nicks_home():
    text = INSTALL_SH.read_text()
    hits = [
        f"line {i}: {line.strip()}"
        for i, line in enumerate(text.splitlines(), 1)
        if "/Users/nick" in line
    ]
    assert not hits, "install.sh hardcodes Nick's home:\n" + "\n".join(hits)


def test_install_does_not_send_the_friend_to_rebuild():
    """rebuild.sh --fast raises an uncaught FileNotFoundError with no `claude`
    on PATH. Telling the friend to run it is a dead end -- they must ask Nick
    for content.db.gz instead."""
    text = INSTALL_SH.read_text()
    directive = re.search(r"^\s*(?!#).*run\s+(\./)?(pipeline/)?rebuild\.sh", text,
                          re.MULTILINE | re.IGNORECASE)
    assert directive is None, (
        "install.sh tells the user to run rebuild.sh, which is broken without "
        "an Anthropic subscription"
    )


def test_gitignore_covers_the_big_and_the_private():
    gitignore = REPO / ".gitignore"
    assert gitignore.is_file(), "no .gitignore at the repo root"
    text = gitignore.read_text()
    for pattern in (
        "data/*.db",
        "data/backups/",
        "app/.venv/",
        "pipeline/raw/",
        "pipeline/build/",
        "__pycache__",
        "*.pyc",
    ):
        assert pattern in text, f".gitignore is missing {pattern!r}"


def test_ship_excludes_progress_db():
    """progress.db is Nick's private SRS state and must never travel."""
    text = SHIP_SH.read_text()
    assert "progress.db" in text, (
        "ship.sh never mentions progress.db -- it must explicitly exclude it"
    )
    assert ".venv" in text, "ship.sh must exclude app/.venv"


def test_ship_excludes_by_name_not_by_path():
    """Regression: ship.sh once deleted pipeline/.cub by path and shipped
    pipeline/src/.cub -- Nick's cub job state -- because it sat one level
    deeper. The exclusion rules must be depth-independent.
    """
    text = SHIP_SH.read_text()
    for name in (".cub", ".venv", "backups", "raw", "build"):
        assert re.search(rf"FORBIDDEN_DIRS=\([^)]*{re.escape(name)}", text), (
            f"{name!r} is not in ship.sh's FORBIDDEN_DIRS -- if it is excluded "
            "by a fixed path instead, a copy at another depth will ship"
        )
    # The exclusions must be applied with find (name-based), not rm on a
    # literal path.
    assert 'find "$STAGE/$NAME" -name "$d"' in text, (
        "ship.sh must remove forbidden directories by name via find, so that "
        "nesting depth cannot defeat the scrub"
    )


def test_no_cub_state_directory_would_be_shipped():
    """The specific artifact that leaked: a cub state.db anywhere in the tree."""
    text = SHIP_SH.read_text()
    assert ".cub" in text, "ship.sh must scrub .cub directories"
