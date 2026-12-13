"""`trio setup` and `trio doctor`: install trio into the three tools, and check it.

This is the only part of trio that changes things outside its repo and state folder.
Every path comes from the `home` argument or from `triolib.paths`; every external
command runs without a shell, with stdin from /dev/null and a time limit, and a failure
is one line of output, never a traceback.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import DEFAULT_CONFIG_TOML, TOOLS, ConfigError, load_config
from .paths import config_path, state_home

TIMEOUT = 30
REPO = Path(__file__).resolve().parent.parent
SIGN_IN = {"claude": ["auth", "status"], "codex": ["login", "status"],
           "antigravity": ["usage"]}
_UNSHOWN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")   # control characters but \t and \n
_NOT_REGISTERED = re.compile(
    r"\b(?:not\s+registered|no\s+such\s+server|already\s+removed"
    r"|does\s+not\s+exist|not\s+configured)\b"
    r"|\bno\b.*\b(?:mcp\s+)?server\b.*\bfound\b"
    r"|\b(?:mcp\s+)?server\b.*\bnot\s+found\b",
    re.IGNORECASE,
)


def _clean_line(text: str) -> str:
    return _UNSHOWN.sub("?", text.replace("\r", "")).replace("\n", " ").strip()


def _bin(config: dict, tool: str) -> str:
    return config["tools"][tool]["bin"]


def register_commands(repo: Path, config: dict) -> list[list[str]]:
    t = str(repo / "trio")
    claude = json.dumps({"type": "stdio", "command": t, "args": ["mcp"],
                         "env": {"TRIO_CALLER": "claude"}})
    return [
        [_bin(config, "claude"), "mcp", "add-json", "--scope", "user", "trio", claude],
        [_bin(config, "codex"), "mcp", "add", "trio", "--env", "TRIO_CALLER=codex", "--",
         t, "mcp"],
        [_bin(config, "antigravity"), "mcp", "add", "--env", "TRIO_CALLER=antigravity",
         "trio", t, "mcp"],
    ]


def unregister_commands(config: dict) -> list[list[str]]:
    return [
        [_bin(config, "claude"), "mcp", "remove", "--scope", "user", "trio"],
        [_bin(config, "codex"), "mcp", "remove", "trio"],
        [_bin(config, "antigravity"), "mcp", "remove", "trio"],
    ]


def skill_dirs(home: Path) -> dict[str, Path]:
    return {
        "claude": home / ".claude" / "skills" / "trio",
        "codex": home / ".codex" / "skills" / "trio",
        "antigravity": home / ".gemini" / "config" / "skills" / "trio",
    }


def _link(home: Path) -> Path:
    return home / ".local" / "bin" / "trio"


def _run(cmd: list[str]) -> tuple[bool, str]:
    """Run one command; return (ok, stdout) or (False, a one-line reason)."""
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {TIMEOUT} seconds"
    except OSError as e:
        return False, _why(e)
    if p.returncode != 0:
        lines = [_clean_line(x) for x in p.stderr.splitlines() if _clean_line(x)]
        return False, lines[-1] if lines else f"exit code {p.returncode}"
    return True, p.stdout


def _why(e: OSError) -> str:
    """A short reason for an OS error, never "None" or empty."""
    return e.strerror or str(e) or type(e).__name__


def _linked_skill(tool: str, folder: Path, out) -> bool:
    """Never write or delete through a skill folder, or its SKILL.md, that is a link."""
    for kind, path in (("folder", folder), ("file", folder / "SKILL.md")):
        if path.is_symlink():
            out(f"✗ {tool}: skill {kind} {path} is a link; left alone")
            return True
    return False


def _links_to(link: Path, target: Path) -> bool:
    """Whether the link at `link` leads to `target` (trio's own launcher)."""
    return os.path.realpath(link) == os.path.realpath(target)


def _load(out):
    try:
        return load_config()
    except ConfigError as e:
        out(f"✗ config: {e}")
        return None


def _same_file_text(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _found(config: dict) -> dict[str, bool]:
    return {tool: shutil.which(_bin(config, tool)) is not None for tool in TOOLS}


def setup(repo: Path, home: Path, remove: bool = False, out=print) -> int:
    if remove:
        return _remove(repo, home, out)
    ok = True
    path = config_path()
    try:
        dangling = path.is_symlink() and not path.exists()
        present = path.exists()
    except OSError as e:   # e.g. a folder on its path that may not be searched
        out(f"✗ config: cannot read {path} ({_why(e)})")
        return 1
    if dangling:
        out(f"✗ config: {path} is a dangling link; fix or remove it")
        return 1
    if present:
        out(f"✓ config: kept {path}")
    else:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(DEFAULT_CONFIG_TOML)
        except OSError as e:
            out(f"✗ config: cannot write {path} ({_why(e)})")
            return 1
        out(f"✓ config: wrote the defaults to {path}")
    config = _load(out)
    if config is None:
        return 1

    found = _found(config)
    for tool in TOOLS:
        if not found[tool]:
            out(f"✗ {tool}: {_bin(config, tool)} not found; skipped")
            ok = False
    unregister = dict(zip(TOOLS, unregister_commands(config)))
    register = dict(zip(TOOLS, register_commands(repo, config)))
    for tool in TOOLS:
        if found[tool]:
            _run(unregister[tool])   # nothing to remove is fine
    registered = set()
    for tool in TOOLS:
        if not found[tool]:
            continue
        done, reason = _run(register[tool])
        if done:
            registered.add(tool)
            out(f"✓ {tool}: registered the trio MCP server with {_bin(config, tool)}")
        else:
            out(f"✗ {tool}: {reason}")
            ok = False

    source = repo / "skill" / "SKILL.md"
    for tool, folder in skill_dirs(home).items():
        if not found[tool]:
            continue
        if tool not in registered:
            out(f"✗ {tool}: skill not copied (registration failed)")
            continue
        if _linked_skill(tool, folder, out):
            ok = False
            continue
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, folder / "SKILL.md")
        except OSError as e:
            out(f"✗ {tool}: cannot copy the skill to {folder} ({_why(e)})")
            ok = False
            continue
        out(f"✓ {tool}: copied the skill to {folder / 'SKILL.md'}")

    link, target = _link(home), repo / "trio"
    if link.exists() and not link.is_symlink():
        out(f"✗ link: {link} exists and is not a link; remove it yourself")
        ok = False
    elif link.is_symlink() and not _links_to(link, target):
        out(f"✗ link: {link} points to {os.readlink(link)}, not this repo's trio; "
            "left alone; remove it yourself if it is stale")
        ok = False
    else:
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink():
                link.unlink()
            link.symlink_to(target)
            out(f"✓ link: {link} → {target}")
        except OSError as e:
            out(f"✗ link: cannot link {link} ({_why(e)})")
            ok = False
    out("Run `trio doctor` to check the installation.")
    return 0 if ok else 1


def _remove(repo: Path, home: Path, out) -> int:
    ok = True
    config = _load(out)
    if config is None:
        return 1
    found = _found(config)
    for tool, cmd in zip(TOOLS, unregister_commands(config)):
        if found[tool]:
            done, reason = _run(cmd)
            removed = done or _NOT_REGISTERED.search(reason)
            if not removed:
                listed, listing = _run([cmd[0], "mcp", "list"])
                removed = listed and not re.search(r"(?m)^[ \t]*trio(?:[:\s]|$)", listing)
            if removed:
                out(f"✓ {tool}: asked {_bin(config, tool)} to remove the trio MCP server")
            else:
                out(f"✗ {tool}: {reason[:200]}")
                ok = False
        else:
            out(f"✗ {tool}: {_bin(config, tool)} not found; remove its trio MCP server yourself")
            ok = False

    for tool, folder in skill_dirs(home).items():
        if _linked_skill(tool, folder, out):
            ok = False
            continue
        skill = folder / "SKILL.md"
        try:
            if skill.is_file():
                skill.unlink()
                out(f"✓ {tool}: removed {skill}")
            if folder.is_dir():
                if any(folder.iterdir()):
                    out(f"{tool}: left {folder}, which holds other files")
                else:
                    folder.rmdir()
                    out(f"✓ {tool}: removed {folder}")
        except OSError as e:
            out(f"✗ {tool}: cannot remove the skill in {folder} ({_why(e)})")
            ok = False

    link = _link(home)
    if link.is_symlink() and not _links_to(link, repo / "trio"):
        out(f"✗ link: {link} points to {os.readlink(link)}, not this repo's trio; "
            "left alone; remove it yourself if it is stale")
        ok = False
    elif link.is_symlink():
        try:
            link.unlink()
            out(f"✓ link: removed {link}")
        except OSError as e:
            out(f"✗ link: cannot remove {link} ({_why(e)})")
            ok = False
    elif link.exists():
        out(f"✗ link: {link} exists and is not a link; remove it yourself")
        ok = False

    out(f"Kept the config: {config_path()}")
    out(f"Kept the state folder: {state_home()}")
    out("Delete them yourself if you no longer want them.")
    return 0 if ok else 1


def _current_registration(listing: str) -> bool:
    """True when a line of `mcp list` runs this repo's launcher, not through an interpreter."""
    launcher = re.compile(r"(?<![\w./-])" + re.escape(str(REPO / "trio")) + r"(?![\w./-])")
    for line in listing.splitlines():
        found = launcher.search(line)
        if found and not any("python" in word.lower() for word in line[:found.start()].split()):
            return True
    return False


def _state_problem(state: Path) -> "str | None":
    """Why the state folder could not be used, found without creating or writing anything."""
    if os.path.lexists(state):
        if not os.path.isdir(state):
            return f"{state} is not a folder"
        if not os.access(state, os.W_OK | os.X_OK):
            return f"{state} is not writable"
        return None
    parent = state.parent
    while not os.path.lexists(parent) and parent != parent.parent:
        parent = parent.parent
    if not (os.path.isdir(parent) and os.access(parent, os.W_OK | os.X_OK)):
        return f"{state} cannot be created ({parent} is not writable)"
    return None


def doctor(home: Path, out=print) -> int:
    path = config_path()
    try:
        present = path.exists()
    except OSError:   # there but cannot be looked at: loading it says why
        present = True
    out(f"config: {path}" + ("" if present else " (not written yet; defaults in use)"))
    config = _load(out)
    if config is None:
        return 1
    state = state_home()
    problem = _state_problem(state)
    out(f"✗ state: {problem}" if problem else f"state: {state}")

    ok = problem is None

    def check(tool, name, passed, detail=""):
        nonlocal ok
        ok = ok and passed
        out(f"{'✓' if passed else '✗'} {tool} {name}" + (f": {detail}" if detail else ""))

    found = _found(config)
    for tool in TOOLS:
        b = _bin(config, tool)
        if not found[tool]:
            check(tool, "found", False, f"{b} not found")
            for name in ("version", "signed in", "trio registered", "skill installed"):
                check(tool, name, False, "not checked")
            continue
        check(tool, "found", True, shutil.which(b))
        done, text = _run([b, "--version"])
        first = _clean_line(text.replace("\r", "").strip().splitlines()[0]) if text.strip() else ""
        check(tool, "version", done, first)
        done, text = _run([b] + SIGN_IN[tool])
        check(tool, "signed in", done, "" if done else text)
        done, text = _run([b, "mcp", "list"])
        if done and "trio" not in text:
            done, text = False, "run trio setup"
        elif done and not _current_registration(text):
            done, text = False, "registered with another command; run trio setup"
        check(tool, "trio registered", done, "" if done else text)
        skill = skill_dirs(home)[tool] / "SKILL.md"
        if not skill.is_file():
            check(tool, "skill installed", False, f"{skill} missing; run trio setup")
        elif not _same_file_text(skill, REPO / "skill" / "SKILL.md"):
            check(tool, "skill installed", False, f"{skill} is out of date; run trio setup")
        else:
            check(tool, "skill installed", True, str(skill))

    link = _link(home)
    if link.is_symlink():
        if _links_to(link, REPO / "trio"):
            out(f"✓ link: {link} → this repo")
        else:
            out(f"✗ link: {link} → {os.path.realpath(link)}, not this repo")
            ok = False
    elif link.exists():
        out(f"✗ link: {link} is not a link")
        ok = False
    else:
        out(f"✗ link: {link} missing; run trio setup")
        ok = False
    return 0 if ok else 1
