#!/usr/bin/env python3
"""List, delete and check the branches and folders Claude's work leaves behind.

``list`` and ``check`` change nothing, and ``check`` uses no network. ``apply``
deletes picked items and, with ``--own`` and the project's setting, what the
calling session's own helpers left and loses nothing. Nothing is ever pushed,
forced or pruned.

Exit codes: ``list`` and ``apply`` return 0 when done, 1 when an action failed or
a key was refused, 2 when they could not run. ``check`` returns 0 when nothing is
left, 1 when something is, 2 when it could not judge.

Needs git 2.31 or later. Not looked at: commits that only a reflog holds after an
amend, a reset, a rebase or a ref moved by a plumbing command, what a git filter
strips from a file that git calls unchanged, other users' processes, and stashes.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Container, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote

DEFAULTS: dict[str, Any] = {
    "delete_without_asking": False,
    "quiet_hours": 24,
    "temporary_prefixes": [],
    "protected_branches": [],
    "own_folders": [],
}
BUILD_OUTPUT = {"target", "node_modules", ".venv", "dist", "build", ".next", ".turbo"}
BUILD_OUTPUT |= {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
PACKAGES = {"node_modules", ".venv"}
PROTECTED = {"main", "master", "develop", "dev", "staging", "production", "release"}
# A file with one of these names may hold a secret that nothing else holds.
SECRET = re.compile(r"\.env|\.env\..*|.*\.pem|.*\.key", re.IGNORECASE | re.DOTALL)
OPERATIONS = {"rebase-merge", "rebase-apply", "sequencer", "MERGE_HEAD"}
OPERATIONS |= {"MERGE_AUTOSTASH", "CHERRY_PICK_HEAD", "REVERT_HEAD"}
OPERATIONS |= {"BISECT_START", "BISECT_LOG"}
IN_PROGRESS = ["rebase-merge/head-name", "rebase-merge/update-refs"]
IN_PROGRESS += ["rebase-apply/head-name", "BISECT_START"]
LOG_LINE = re.compile(
    r"([0-9a-f]{40,64}) ([0-9a-f]{40,64}) [^\t]*> (\d+) [+-]\d+(?:\t(.*))?"
)
MOVED = re.compile(r"checkout: moving from (\S+) to (.+)")
# Log entries that went to a commit which was there already.
VISIT = re.compile(r"(checkout|reset|clone): |$")
OWN_REFS = ("refs/worktree", "refs/bisect", "refs/rewritten")
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OLDEST_GIT = (2, 31)
NETWORK_SECONDS = 60
NEWEST_PULLS = "1000"
NO_END_HOURS = 7 * 24
HANDED = "handed to the session that started it"
# What ``list`` puts before the reason; any other kind gets ``keep``.
ADVICE = {"safe": "", "held": "", "delete": "delete: "}
FLAGS = ("--pick", "--pick-unmerged", "--defer")
# What each way of deleting takes, by the kind of verdict.
UNASKED = frozenset({"safe"})
PICKED = UNASKED | {"delete"}
PICKED_UNMERGED = PICKED | {"keep", "unmerged"}
LATER = "or keep it for now with `leftovers.py apply --defer` and this key"
UNMERGED = "not merged, no branch that will be kept has this commit"
# Variables that would point git at another repository, index or history.
MISLEADING = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
MISLEADING |= {"GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_SHALLOW_FILE"}
MISLEADING |= {"GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GH_REPO"}
ENVIRONMENT = {k: v for k, v in os.environ.items() if k not in MISLEADING}
ENVIRONMENT |= {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
ENVIRONMENT |= {"GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1"}
# Settings that could hide a file from git or change what it prints.
OVERRIDES = ["core.fsmonitor=false", "core.ignoreCase=false", "core.checkStat=default"]
OVERRIDES += ["core.trustctime=true", "status.showUntrackedFiles=all"]
OVERRIDES += ["advice.graftFileDeprecated=false"]


class CommandError(ChildProcessError):
    """A program could not be run, took too long or reported a failure."""


class DamagedFileError(OSError):
    """A file was read, but what it holds makes no sense."""


class CannotRunError(RuntimeError):
    """The whole run can't start or can't judge: exit code 2."""


@dataclass(frozen=True)
class Record:
    """What Claude Code wrote down about one helper.

    ``folder`` is where it started and ``uses`` also names a folder it shared, all
    with links resolved. ``branch`` is empty unless it carries the helper's own id.
    """

    source: Path
    id: str
    session: str
    folder: str
    uses: frozenset[str]
    branch: str
    finished: bool
    changed: float


@dataclass(frozen=True)
class Folder:
    """One entry of ``git worktree list``.

    ``mark`` is a hash of the commits it left behind, if it left any. It stays empty
    for the calling session's own folder and when the folder's log can't be read.
    """

    path: str
    head: str
    branch: str
    locked: bool
    mark: str = ""

    @property
    def key(self) -> str:
        """Name the folder at the commit it stands on, with its mark."""
        return f"folder:{self.path}@{self.head}{self.mark and '+'}{self.mark}"


@dataclass(frozen=True)
class State:
    """The folders and refs as git reports them at one moment.

    ``linked`` and ``git_folders`` have a folder's path with links resolved as key.
    """

    own: Folder
    main: Folder
    linked: dict[str, Folder]
    git_folders: dict[str, list[Path]]
    busy: dict[str, str]
    branches: dict[str, str]
    refs: set[str]
    tracking: dict[tuple[str, str], str]
    defaults: dict[str, str]

    def key(self, name: str) -> str:
        """Name a branch at the commit it stands on."""
        return f"branch:{name}@{self.branches[name]}"

    def git_folder(self, real: str) -> Path:
        """Return the folder git keeps about a linked folder."""
        found = self.git_folders.get(real, [])
        path = self.linked[real].path
        if len(found) != 1:
            raise DamagedFileError(f"{len(found)} git folders name {path}")
        if not missing(path):
            text = os.fsdecode((Path(path) / ".git").read_bytes())
            named = Path(path, text.removeprefix("gitdir: ").rstrip("\n"))
            if not named.samefile(found[0]):
                raise DamagedFileError(f"{path} belongs to another repository")
        return found[0]


class Verdict(NamedTuple):
    """What an item is, why, and which commits would go with it.

    The kinds are ``safe``, ``delete`` (kept elsewhere, but not a helper's),
    ``unmerged`` and ``keep`` (only ``--pick-unmerged`` takes these), and ``never``
    and ``held``, which no pick takes.
    """

    kind: str
    reason: str
    left: tuple[str, ...] = ()


def or_held(judge: Callable[..., Verdict], *args: object, **more: object) -> Verdict:
    """Judge one item; one that can't be read is held."""
    try:
        return judge(*args, **more)
    except OSError as error:
        return Verdict("held", f"it could not be judged: {error}")


def say(text: str) -> None:
    """Print one line, with characters that could break or fake one escaped."""
    print("".join(c if c.isprintable() else ascii(c)[1:-1] for c in text), flush=True)


def warn(text: str) -> None:
    """Print a warning that changes no exit code."""
    print(f"warning: {text}", file=sys.stderr)


def run(argv: list[str], top: str, stdin: str = "", seconds: int | None = None) -> str:
    """Run a program in a folder and return its output."""
    try:
        done = subprocess.run(
            argv,
            cwd=top,
            input=os.fsencode(stdin),
            capture_output=True,
            env=ENVIRONMENT,
            timeout=seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CommandError(f"{argv[0]}: {error}") from error
    if done.returncode:
        message = " ".join(os.fsdecode(done.stderr).split())
        raise CommandError(message or f"{argv[0]} failed with {done.returncode}")
    return os.fsdecode(done.stdout)


def git(top: str, *args: str, stdin: str = "", seconds: int | None = None) -> list[str]:
    """Run git in a folder without optional locks; return the lines it printed."""
    settings = [word for setting in OVERRIDES for word in ("-c", setting)]
    argv = ["git", "--no-optional-locks", *settings, *args]
    text = run(argv, top, stdin, seconds)
    end = "\0" if "-z" in args else "\n"
    return text.removesuffix(end).split(end) if text else []


def check_git() -> None:
    """Stop the run when git lacks an option that this script needs."""
    found = re.search(r"(\d+)\.(\d+)", run(["git", "version"], "/"))
    if not found or (int(found[1]), int(found[2])) < OLDEST_GIT:
        what = found[0] if found else "of an unknown version"
        raise CannotRunError(f"git {what} is too old, 2.31 or later is needed")


# ---------- files ----------


def missing(path: str) -> bool:
    """Say whether nothing is there; a path that can't be looked at raises."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def fail(error: OSError) -> None:
    """Let ``os.walk`` stop at a folder it can't read instead of skipping it."""
    raise error


def read_object(path: Path) -> dict[str, Any]:
    """Return the JSON object a file holds."""
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as error:
        raise DamagedFileError(f"{path} is not JSON: {error}") from error
    if not isinstance(values, dict):
        raise DamagedFileError(f"{path} does not hold a JSON object")
    return values


def fits(key: str, value: object) -> bool:
    """Say whether a setting has a value of the right kind."""
    if key == "delete_without_asking":
        return isinstance(value, bool)
    if key == "quiet_hours":
        return type(value) is int and 0 <= value <= 8760
    if not isinstance(value, list):
        return False
    if not all(isinstance(x, str) and x and "\0" not in x for x in value):
        return False
    return key != "own_folders" or all(
        x.startswith(("/", "~/")) and ("{session}" in x or "{helper}" in x)
        for x in value
    )


def read_settings(tops: list[str]) -> dict[str, Any]:
    """Read the first settings file there is; a bad one gives all the defaults."""
    values: dict[str, Any] = {}
    problem = ""
    for top in tops:
        path = Path(top) / ".claude" / "simplicity-cleanup.json"
        try:
            values = read_object(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            problem = f"defaults are used, {error}"
        unknown = sorted(values.keys() - DEFAULTS.keys())
        wrong = [x for x in values if x in DEFAULTS and not fits(x, values[x])]
        if wrong:
            values, problem = {}, f"defaults are used, {path} has a wrong {wrong}"
        elif unknown:
            problem = f"{path} has unknown settings {unknown}"
        break
    if problem:
        warn(problem)
    return DEFAULTS | values


def real_path(value: object) -> str:
    """Return an absolute path with its links resolved, or an empty text."""
    try:
        good = isinstance(value, str) and value.startswith("/")
        return os.path.realpath(str(value)) if good else ""
    except ValueError:  # it holds a character that no path can have
        return ""


def read_record(path: Path, session: str) -> Record:
    """Read one helper's record."""
    values = read_object(path)
    name = path.name.removesuffix(".meta.json")
    folder = real_path(values.get("worktreePath"))
    uses = {folder, real_path(values.get("inheritedWorktreePath"))}
    branch = f"worktree-{name}"
    return Record(
        source=path,
        id=name.removeprefix("agent-"),
        session=session,
        folder=folder,
        uses=frozenset(uses - {""}),
        branch=branch if values.get("worktreeBranch") == branch else "",
        finished=values.get("finished") is True,
        changed=path.stat().st_mtime,
    )


def read_records(
    session: str | None, helper: str | None
) -> tuple[list[Record], list[str]]:
    """Return one session's, one helper's or all records.

    The second value names the session of each one that can't be read.
    """
    config = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    projects = Path(config) / "projects"
    records: list[Record] = []
    unread: list[str] = []
    errors: list[OSError] = []
    for top, folders, files in os.walk(
        projects, onerror=errors.append, followlinks=True
    ):
        parts = Path(top).relative_to(projects).parts
        if len(parts) == 1 and session is not None:
            folders[:] = [x for x in folders if x == session]
        elif len(parts) == 2:
            folders[:] = [x for x in folders if x == "subagents"]
        elif len(parts) > 2:  # a link further down could lead in circles
            folders[:] = [x for x in folders if not Path(top, x).is_symlink()]
        for name in files if len(parts) > 2 else []:
            if not name.startswith("agent-") or not name.endswith(".meta.json"):
                continue
            if helper is None or name == f"agent-{helper}.meta.json":
                try:
                    records.append(read_record(Path(top) / name, parts[1]))
                except FileNotFoundError:
                    continue
                except OSError:
                    unread.append(parts[1])
    for error in errors:
        if not isinstance(error, FileNotFoundError):
            parts = Path(error.filename).relative_to(projects).parts
            unread.append("".join(parts[1:2]))
    return records, unread


def read_lines(path: Path, **kinds: type) -> tuple[list[dict[str, Any]], str]:
    """Return a file's lines that have these values, and what is wrong with others."""
    try:
        lines = [x for x in path.read_bytes().split(b"\n") if x]
    except FileNotFoundError:
        return [], ""
    found: list[dict[str, Any]] = []
    for line in lines:
        try:
            values = json.loads(line)
            if all(isinstance(values[x], kind) for x, kind in kinds.items()):
                found.append(values)
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
    damaged = len(lines) - len(found)
    return found, f"{damaged} damaged lines in {path} do not count" if damaged else ""


def read_log(path: Path) -> list[tuple[str, str, int, str]]:
    """Return a git log's entries as (old commit, new commit, time, message)."""
    lines = os.fsdecode(path.read_bytes()).split("\n")
    found = [LOG_LINE.fullmatch(line) for line in lines if line]
    entries = [(x[1], x[2], int(x[3]), x[4] or "") for x in found if x]
    if not entries or len(entries) < len(found):
        raise DamagedFileError(f"{path} is empty or has a line that makes no sense")
    return entries


def left_behind(git_folder: Path, head: str) -> set[str]:
    """Return the commits HEAD stood on without a branch before it moved away.

    A gap between two entries is such a move too: ``git checkout --orphan``
    writes no entry of its own.
    """
    entries = read_log(git_folder / "logs" / "HEAD")
    moves = [MOVED.match(text) for _, _, _, text in entries]
    found = {x[1] for x in moves if x and COMMIT_ID.fullmatch(x[1])}
    following = [old for old, _, _, _ in entries[1:]] + [head]
    found |= {x[1] for x, old in zip(entries, following, strict=True) if x[1] != old}
    return {x for x in found if x.strip("0")}


def open_paths() -> set[str]:
    """Return the paths processes work in or hold open; none if they can't be read."""
    if not Path("/proc/self/cwd").exists():
        try:
            lines = run(["lsof", "-n", "-P", "-w", "-F", "n"], "/").split("\n")
        except CommandError:
            return set()
        return {line[1:] for line in lines if line.startswith("n/")}
    found: set[str] = set()
    for process in Path("/proc").glob("[0-9]*"):
        try:
            found.add(os.readlink(process / "cwd"))
            found.update(os.readlink(x) for x in (process / "fd").iterdir())
        except OSError:  # it ended, or it belongs to another user
            continue
    return found


def mark_of(lines: list[str]) -> str:
    """Return a short hash of some lines of text."""
    return hashlib.sha256(os.fsencode("\n".join(lines))).hexdigest()[:12]


def git_in(path: str, git_folder: Path, *args: str) -> list[str]:
    """Run git on exactly this folder, even if a setting names another one."""
    return git(path, f"--git-dir={git_folder}", f"--work-tree={path}", *args, "-z")


def unsaved(
    path: str, git_folder: Path, linked: Container[str]
) -> tuple[list[str], list[str]]:
    """Return git's lines on uncommitted or untracked files, and the ignored names.

    Folders in ``linked`` belong to this repository and are no files of ``path``.
    """
    words = ("--porcelain", "--no-renames", "--untracked-files=all")
    lines = git_in(path, git_folder, "status", *words, "--ignored=matching")
    ignored = [x[3:] for x in lines if x.startswith("!!")]
    changed = [
        x
        for x in lines
        if not x.startswith("!!")
        and not (x.endswith("/") and os.path.realpath(f"{path}/{x[3:]}") in linked)
    ]
    return changed, ignored


def some(changed: list[str]) -> str:
    """Name the files of git's status lines, the first as an example."""
    return f"{len(changed)} uncommitted or untracked files, such as {changed[0][3:]}"


def output_of(path: str) -> str:
    """Return the outermost build output folder on a path, or an empty text."""
    parts = path.split("/")
    ends = [i + 1 for i, name in enumerate(parts) if name in BUILD_OUTPUT]
    return "/".join(parts[: ends[0]]) if ends else ""


def look_inside(path: str, tracked: set[str]) -> str:
    """Name what a folder holds that git's own lists don't show, if anything."""
    for top, folders, files in os.walk(path, onerror=fail):
        names = {*folders, *files}
        if top != path and (".git" in names or {"HEAD", "objects", "refs"} <= names):
            return f"another repository is in {top}, commit or remove what it holds"
        inner = top[len(path) + 1 :]
        output = output_of(inner)
        if not output or (inner != output and os.path.basename(output) in PACKAGES):
            continue
        for name in names:
            if SECRET.fullmatch(name) and f"{inner}/{name}" not in tracked:
                return f"move away or remove {top}/{name}, it may be found nowhere else"
    return ""


def obstacle(path: str, git_folder: Path, linked: Container[str]) -> Verdict | None:
    """Return why a folder can't go whoever made it, or ``None``."""
    lines = git_in(path, git_folder, "ls-files", "-v", "--stage")
    index = [(x[0], x.split()[1], x.partition("\t")[2]) for x in lines]
    if any(mode == "160000" for _, mode, _ in index):
        return Verdict("held", "it has a submodule")
    changed, ignored = unsaved(path, git_folder, linked)
    if changed:
        return Verdict("never", f"commit or remove {some(changed)}")
    tracked = {name for _, _, name in index}
    for entry in ignored:
        output = output_of(os.path.dirname(entry))
        if not output or any(name.startswith(f"{output}/") for name in tracked):
            reason = f"commit or remove {entry}, which git ignores"
            return Verdict("never", f"{reason}, it may be found nowhere else")
    for tag, _, name in index:
        if tag.islower() or (tag == "S" and not missing(f"{path}/{name}")):
            reason = f"commit or remove {name}, git was told to overlook its changes"
            return Verdict("never", reason)
    if found := look_inside(path, tracked):
        return Verdict("never", found)
    return None


def unknown(key: str, known: Iterable[str]) -> str:
    """Say what is wrong with a key that is not among the known ones."""
    if key.rpartition("@")[0] in {x.rpartition("@")[0] for x in known}:
        what = "its commit, or the commits it left behind"
        return f"it changed since it was listed ({what}), list it again"
    return "nothing within reach has this key"


class Cleanup:
    """One run over one repository."""

    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.session: str = options.session
        self.helper: str | None = options.helper
        if self.helper is not None:
            self.helper = self.helper.removeprefix("agent-")
        if not options.repo:
            raise CannotRunError("--repo is empty")
        check_git()
        words = ("--show-toplevel", "--absolute-git-dir", "--git-common-dir")
        lines = git(options.repo, "rev-parse", "--path-format=absolute", *words)
        if len(lines) != 3:
            raise CannotRunError(f"git can't name the top of {options.repo}")
        self.top = lines[0]
        self.git_folder, self.common = (Path(x).resolve() for x in lines[1:])
        self.remotes = git(self.top, "remote")
        self.notes = self.common / "simplicity"
        file = self.notes / "deferred.jsonl"
        deferred, problem = read_lines(file, key=str, session=str)
        if problem:
            warn(problem)
        self.deferred: dict[str, str] = {x["key"]: x["session"] for x in deferred}

        checking = options.command == "check"
        whose = self.session if checking and self.helper is None else None
        if whose == "":
            raise CannotRunError("there is no session id and no --helper")
        only = self.helper if checking else None
        self.records, self.unread = read_records(whose, only)
        if self.unread:
            text = f"{len(self.unread)} helper records could not be read"
            if checking:
                raise CannotRunError(text)
            say(text)
        if self.helper is not None and self.helper not in {x.id for x in self.records}:
            raise CannotRunError(f"no helper has the id {options.helper!r}")

        self.state = self.read_state()
        self.settings = read_settings([self.top, self.state.main.path])
        self.protected = PROTECTED | {*self.settings["protected_branches"]}
        self.protected |= {*self.state.defaults.values()}
        self.made_here = self.made_by_session()
        self.makers = self.find_makers()
        self.heads: dict[tuple[str, str], str] = {}
        self.online: dict[str, str] = {}
        self.merged: set[str] = set()
        self.stays: set[str] = set()
        self.known: dict[str, bool] = {}
        self.landed: dict[str, set[str]] = {}

    # ----- reading -----

    def append(self, name: str, line: dict[str, Any]) -> None:
        """Put a line at the end of one of this script's own files, on disk."""
        stamp = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        text = json.dumps(stamp | line) + "\n"
        self.notes.mkdir(exist_ok=True)
        with (self.notes / name).open("ab+", buffering=0) as handle:
            if handle.seek(0, os.SEEK_END):
                handle.seek(-1, os.SEEK_END)
                text = text if handle.read(1) == b"\n" else f"\n{text}"
            if handle.write(text.encode()) != len(text):
                raise OSError(f"{self.notes / name} took only a part of a line")
            os.fsync(handle.fileno())

    def read_state(self) -> State:
        """Read the folders and refs afresh."""
        folders: list[Folder] = []
        lead: list[str] = []
        facts: dict[str, str] = {}
        for line in git(self.top, "worktree", "list", "--porcelain"):
            if not facts and not re.fullmatch("bare|HEAD [0-9a-f]+", line):
                lead.append(line)  # the path, which may have line breaks in it
            elif line:
                name, _, value = line.partition(" ")
                facts[name] = value
            else:
                path = "\n".join(lead).removeprefix("worktree ")
                branch = facts.get("branch", "").removeprefix("refs/heads/")
                head = facts.get("HEAD", "0" * 40)
                folders.append(Folder(path, head, branch, "locked" in facts))
                lead, facts = [], {}
        git_folders: dict[str, list[Path]] = {}
        for file in (self.common / "worktrees").glob("*/gitdir"):
            path = os.fsdecode(file.read_bytes()).rstrip("\n").removesuffix("/.git")
            real = os.path.realpath(file.parent / path)
            git_folders.setdefault(real, []).append(file.parent)
        linked = {os.path.realpath(x.path): x for x in folders[1:]}
        here = os.path.realpath(self.top)
        for real in linked.keys() & git_folders.keys() - {here}:
            try:
                ids = left_behind(git_folders[real][0], linked[real].head)
            except OSError:  # judging the folder reads it again and says so
                continue
            if ids:
                linked[real] = replace(linked[real], mark=mark_of(sorted(ids)))
        own = linked.get(here)
        if self.git_folder == self.common:
            own = replace(folders[0], path=self.top)
        if own is None:
            raise CannotRunError(f"git does not list {self.top} as a folder of its own")

        busy = self.being_changed()
        state = State(own, folders[0], linked, git_folders, busy, {}, set(), {}, {})
        shape = "--format=%(refname)%00%(objectname)%00%(symref)"
        for line in git(self.top, "for-each-ref", shape):
            ref, commit, target = line.split("\0")
            state.refs.add(commit)
            if ref.startswith("refs/heads/"):
                name = ref.removeprefix("refs/heads/")
                state.branches[name] = commit
                if target:
                    state.busy[name] = "it is another name for a different branch"
            for remote in self.remotes:
                prefix = f"refs/remotes/{remote}/"
                if ref == f"{prefix}HEAD" and target:
                    state.defaults[remote] = target.removeprefix(prefix)
                elif ref.startswith(prefix):
                    state.tracking[remote, ref.removeprefix(prefix)] = commit
        return state

    def being_changed(self) -> dict[str, str]:
        """Return the branches a rebase or bisect in any folder is working on."""
        found: dict[str, str] = {}
        for git_folder in [self.common, *(self.common / "worktrees").glob("*")]:
            for name in IN_PROGRESS:
                try:
                    text = os.fsdecode((git_folder / name).read_bytes())
                except (FileNotFoundError, NotADirectoryError):
                    continue
                branches = [x.removeprefix("refs/heads/") for x in text.split()]
                found |= dict.fromkeys(branches, "a rebase or bisect is using it")
        return found

    # ----- who made it -----

    def branch_log(self, name: str) -> Path:
        """Return where git keeps a branch's log."""
        return self.common / "logs" / "refs" / "heads" / name

    def created(self, name: str) -> int | None:
        """Return when a branch was made, or ``None`` if its log doesn't tell."""
        try:
            before, _, moment, _ = read_log(self.branch_log(name))[0]
        except OSError:
            return None
        return None if before.strip("0") else moment

    def made_in(self, git_folder: Path, until: float = math.inf) -> dict[str, int]:
        """Return the branches that checkouts in a folder made until then, and when."""
        made: dict[str, int] = {}
        try:
            entries = read_log(git_folder / "logs" / "HEAD")
        except OSError:
            return made
        for _, _, moved_at, text in entries:
            move = MOVED.fullmatch(text)
            if move and move[2] in self.state.branches:
                made_at = self.created(move[2])
                if made_at is not None and abs(made_at - moved_at) <= 2:
                    made |= {move[2]: made_at} if made_at <= until else {}
        return made

    def made_by_session(self) -> set[str]:
        """Return the other branches this session made, if its folder is its own."""
        place = f"{os.path.realpath(self.state.main.path)}/.claude/worktrees/"
        if not os.path.realpath(self.top).startswith(place):
            return set()
        return self.made_in(self.git_folder).keys() - {self.state.own.branch}

    def made_by(self, record: Record) -> dict[str, int]:
        """Return the branches a helper made in its folder, and when."""
        until = record.changed if record.finished else math.inf
        return self.made_in(self.state.git_folder(record.folder), until)

    def find_makers(self) -> dict[str, list[Record]]:
        """Return the records that prove who made an item, by its key's name part.

        A record proves only what carries its helper's own id, in this repository.
        What a helper made in a folder that is gone is read from this script's note.
        """
        state = self.state
        makers: dict[str, list[Record]] = {}
        try:
            file = self.notes / "made.jsonl"
            notes, problem = read_lines(file, id=str, session=str, branches=dict)
        except OSError as error:
            notes, problem = [], str(error)
        if problem and self.options.command == "check":
            raise CannotRunError(f"a helper's branch may be missed: {problem}")
        if problem:
            warn(problem)
        below = f"{os.path.realpath(state.main.path)}/"
        for record in self.records:
            folder = state.linked.get(record.folder)
            path = folder.path if folder else record.folder
            if not path.endswith(f"/agent-{record.id}"):
                continue
            made = {record.branch}
            if folder:
                makers.setdefault(f"folder:{path}", []).append(record)
                try:
                    made |= self.made_by(record).keys()
                except OSError as error:
                    say(f"what helper {record.id} made is not known: {error}")
            elif not path.startswith(below):
                continue
            for note in notes:
                if (note["id"], note["session"]) == (record.id, record.session):
                    for name, moment in note["branches"].items():
                        if type(moment) is int and moment == self.created(name):
                            made.add(name)
            for name in made & state.branches.keys():
                makers.setdefault(f"branch:{name}", []).append(record)
        return makers

    # ----- what stays -----

    def ask_servers(self) -> tuple[dict[tuple[str, str], str], dict[str, str], str]:
        """Return the servers' branches, default branches, and how many there are."""
        heads: dict[tuple[str, str], str] = {}
        defaults: dict[str, str] = {}
        silent = ""
        for remote in self.remotes:
            words = ("ls-remote", "--symref", "--", remote, "HEAD", "refs/heads/*")
            try:
                lines = git(self.top, *words, seconds=NETWORK_SECONDS)
            except CommandError as error:
                say(f"server {remote} did not answer, nothing on it counts: {error}")
                silent = "an unknown number of"
                continue
            for line in lines:
                value, _, ref = line.partition("\t")
                if ref == "HEAD" and value.startswith("ref: refs/heads/"):
                    defaults[remote] = value.removeprefix("ref: refs/heads/")
                elif ref.startswith("refs/heads/"):
                    heads[remote, ref.removeprefix("refs/heads/")] = value
        return heads, defaults, silent or str(len(heads))

    def ask_pulls(self, base: str) -> set[str]:
        """Return the head commits of the pull requests merged into ``base``."""
        fields = "number,headRefName,headRefOid,isCrossRepository"
        words = ["--state", "merged", "--base", base, "--limit", NEWEST_PULLS]
        argv = ["gh", "pr", "list", *words, "--json", fields]
        try:
            pulls = json.loads(run(argv, self.top, seconds=NETWORK_SECONDS))
            return {x["headRefOid"] for x in pulls if x["isCrossRepository"] is False}
        except (ValueError, KeyError, TypeError, RecursionError) as error:
            raise CommandError(f"its answer makes no sense: {error}") from error

    def borrows(self, remote: str) -> bool:
        """Say whether a server on this computer takes objects from elsewhere.

        The address is tried with the endings that git tries, in git's order.
        """
        address = "\n".join(git(self.top, "ls-remote", "--get-url", "--", remote))
        if address.startswith("file://"):
            address = "/" + address.removeprefix("file://").partition("/")[2]
            address = unquote(address, errors="surrogateescape")
        elif ":" in address.partition("/")[0]:
            return False
        place = os.path.join(self.top, address.rstrip("/"))
        for end in ("/.git", "", ".git/.git", ".git"):
            words = ("--path-format=absolute", "--git-path", "objects/info/alternates")
            try:
                lines = git(self.top, f"--git-dir={place}{end}", "rev-parse", *words)
            except CommandError:
                continue
            return not missing("\n".join(lines))
        raise DamagedFileError(f"{address} is no repository that can be read")

    def settle(self) -> str:
        """Fix what stays for the whole run; return how many server branches exist."""
        self.heads, online, total = self.ask_servers()
        defaults = self.state.defaults | online
        self.protected |= {*defaults.values()}
        self.online = {x: self.heads.get((x, name), "") for x, name in online.items()}
        if not self.remotes:
            say("this repository has no server, so only your own branch counts")
        elif len({*defaults.values()}) != 1:
            say("no single default branch is known, so gh was not asked")
        else:
            try:
                self.merged = self.ask_pulls(next(iter(defaults.values())))
            except CommandError as error:
                say(f"gh gave no answer, so no pull request counts: {error}")
        kept = set()
        for remote, commit in self.online.items():
            try:
                if self.borrows(remote):
                    say(f"server {remote} borrows from a repository, it does not count")
                else:
                    kept.add(commit)
            except OSError as error:
                say(f"server {remote} does not count: {error}")
        self.keep(kept)
        return total

    def keep(self, commits: set[str]) -> None:
        """Set what stays: these commits, and the branch in the calling folder."""
        own = self.state.own
        self.stays = commits | ({own.head} if own.branch else set())

    def is_temporary(self, name: str) -> bool:
        """Say whether a branch has one of the settings' temporary prefixes."""
        return name.startswith(tuple(self.settings["temporary_prefixes"]))

    def spared(self, name: str) -> Verdict | None:
        """Return why no branch of this name goes, here or on a server."""
        if name in self.protected or name.startswith("release/"):
            return Verdict("held", "its name is protected")
        if self.is_temporary(name):
            return Verdict("held", "its name has a temporary prefix")
        return None

    def present(self, ids: set[str]) -> set[str]:
        """Return the commits that this repository holds; a tag gives its commit."""
        shape = "--batch-check=%(objectname) %(objecttype)"
        asked = "".join(f"{x}^{{commit}}\n" for x in ids if x)
        answer = git(self.top, "cat-file", shape, stdin=asked)
        return {x.split()[0] for x in answer if x.endswith(" commit")}

    def loose(self, ids: set[str], stays: set[str]) -> set[str]:
        """Return the ids that are missing here or in the history of no ``stays``."""
        here = self.present(ids)
        if not ids & here:
            return ids
        asked = "\n".join([*(ids & here), *(f"^{x}" for x in self.present(stays)), ""])
        found = git(self.top, "rev-list", "--stdin", stdin=asked)
        return (ids - here) | (ids & {*found})

    def lost(self, ids: set[str]) -> set[str]:
        """Return the ids neither in what stays nor merged by a pull request."""
        new = {x for x in ids if x not in self.known}
        if new:
            loose = self.loose(new, self.stays) - self.merged
            self.known |= {x: x not in loose for x in new}
        return {x for x in ids if not self.known[x]}

    # ----- judging -----

    def covers(self, item: str) -> bool:
        """Say whether the options cover an item, named by its key without a commit."""
        makers = self.makers.get(item, [])
        if self.helper is not None:
            makers = [x for x in makers if x.id == self.helper]
        elif self.options.all or item.removeprefix("branch:") in self.made_here:
            return True
        own = [x.session == self.session for x in makers]
        return bool(own) and (all(own) or not self.options.own)

    def waiting(self, folders: set[str], item: str) -> Verdict | None:
        """Say why a helper at work in ``folders`` may still use an item, if one may."""
        users = [x for x in self.records if folders & x.uses]
        makers = self.makers.get(item, [])
        if {x.source for x in makers} - {x.source for x in users}:
            return Verdict("held", "a record of its helper can't be read any more")
        kind, _, name = item.partition(":")
        files = [self.branch_log(name)] if kind == "branch" else []
        for folder in folders & self.state.linked.keys():
            git_folder = self.state.git_folder(folder)
            files += [git_folder / x for x in ("HEAD", "index", "logs/HEAD")]
        times = [x.stat().st_mtime for x in files if x.exists()]
        quiet = (time.time() - max(times)) / 3600 if times else -1
        running = [x.id for x in users if not x.finished]
        if running and quiet < NO_END_HOURS:
            reason = f"helper {running[0]} is still running, wait for it or stop it"
            return Verdict("held", reason)
        hours = self.settings["quiet_hours"]
        if quiet < hours and any(x.session != self.session for x in users):
            reason = f"another session's helper was not quiet for {hours} hours"
            return Verdict("held", reason)
        if running:
            return Verdict("keep", f"no end recorded for helper {running[0]}")
        if {x.session for x in users} & {*self.unread}:
            return Verdict("keep", "another record of its session can't be read")
        return None

    def judge_folder(self, real: str, in_use: set[str]) -> Verdict:
        """Judge a linked folder, named by its real path."""
        folder = self.state.linked[real]
        path, item = folder.path, f"folder:{folder.path}"
        if real == os.path.realpath(self.top):
            return Verdict("held", "it is the calling session's own folder")
        if folder.locked:
            return Verdict("held", "it is locked")
        waiting = self.waiting({real}, item)
        if waiting and waiting.kind == "held":
            return waiting
        git_folder = self.state.git_folder(real)
        kept = {*os.listdir(git_folder)}
        if kept & OPERATIONS:
            reason = f"finish or stop the {min(kept & OPERATIONS)} operation in it"
            return Verdict("held", reason)
        if "modules" in kept:
            return Verdict("held", "it has a submodule")
        reasons = [waiting.reason] if waiting else []
        if missing(path):
            reasons += ["nothing is at its path: it was removed, moved or not mounted"]
            reasons += ["what was staged in it goes too"]
        elif real != path:
            return Verdict("held", "its path goes through a symbolic link")
        elif not in_use:
            return Verdict("held", "running processes could not be listed")
        elif any(f"{x}/".startswith(f"{path}/") for x in in_use):
            return Verdict("held", "a process is using it")
        elif verdict := obstacle(path, git_folder, self.state.linked):
            return verdict
        more, left = self.commits_in(folder, git_folder)
        if reasons + more:
            kind = "unmerged" if left else "keep"
            return Verdict(kind, "; ".join(reasons + more), left)
        return self.free(item)

    def commits_in(
        self, folder: Folder, git_folder: Path
    ) -> tuple[list[str], tuple[str, ...]]:
        """Return why the commits a folder holds are not all kept, and which."""
        words = ("for-each-ref", "--format=%(objectname)", *OWN_REFS)
        ids = {folder.head, *git(self.top, f"--git-dir={git_folder}", *words)}
        reasons: list[str] = []
        try:
            ids |= left_behind(git_folder, folder.head)
        except OSError:
            reasons.append("the log of what it had checked out can't be read")
        left = sorted(self.lost(ids))
        if folder.head in left:
            reasons.append(f"it is {UNMERGED}")
        if others := ", ".join(x for x in left if x != folder.head):
            reasons.append(f"it left commits that are {UNMERGED}: {others}")
        return reasons, tuple(left)

    def judge_branch(self, name: str, folders: dict[str, Verdict]) -> Verdict:
        """Judge a branch, given the verdicts of the folders that can go first."""
        item = f"branch:{name}"
        if verdict := self.spared(name):
            return verdict
        if name in self.state.busy:
            return Verdict("held", self.state.busy[name])
        its_own = {x.folder for x in self.makers.get(item, [])}
        waiting = self.waiting(its_own, item)
        if waiting and waiting.kind == "held":
            return waiting
        reasons = [waiting.reason] if waiting else []
        for real, place in [("", self.state.main), *self.state.linked.items()]:
            if place.branch == name:
                where = f"it is checked out in {place.path}"
                kind = folders[real].kind if real in folders else "held"
                if real not in its_own or kind not in PICKED_UNMERGED:
                    return Verdict("held", where)
                if kind != "safe":
                    reasons.append(f"{where}, which has to go first")
        lost = self.lost({self.state.branches[name]})
        if lost:
            reasons.append(f"it is {UNMERGED}")
        if reasons:
            return Verdict("unmerged" if lost else "keep", "; ".join(reasons))
        return self.free(item)

    def free(self, item: str) -> Verdict:
        """Judge an item that would lose nothing, by who made it."""
        if item.removeprefix("branch:") in self.made_here:
            return Verdict("delete", "this session made it and its commit is kept")
        if not self.makers.get(item):
            return Verdict("delete", "no record shows Claude made it")
        return Verdict("safe", "its helper has ended and its commit is kept")

    def survey(self) -> dict[str, Verdict]:
        """Judge everything the options cover, by key; folders first."""
        state = self.state
        linked = state.linked.items()
        folders = {x: y for x, y in linked if self.covers(f"folder:{y.path}")}
        names = [x for x in state.branches if self.covers(f"branch:{x}")]
        # One question to git about all of them; the answers are remembered.
        self.lost(
            {x.head for x in folders.values()} | {state.branches[x] for x in names}
        )
        in_use = open_paths()
        with ThreadPoolExecutor(max_workers=4) as pool:
            judge = partial(or_held, self.judge_folder, in_use=in_use)
            verdicts = dict(zip(folders, pool.map(judge, folders), strict=True))
        items = {folders[x].key: verdicts[x] for x in folders}
        for name in names:
            items[state.key(name)] = or_held(self.judge_branch, name, verdicts)
        if self.options.all and self.helper is None:
            for (remote, name), commit in self.heads.items():
                verdict = self.judge_server_branch(remote, name, commit)
                items[f"remote:{remote}/{name}@{commit}"] = verdict
        return items

    def judge_server_branch(self, remote: str, name: str, commit: str) -> Verdict:
        """Say what is known about a branch on a server. No pick takes one."""
        if verdict := self.spared(name):
            return verdict
        if remote not in self.landed:
            ids = {x for (where, _), x in self.heads.items() if where == remote}
            self.landed[remote] = ids - self.loose(ids, {self.online.get(remote, "")})
        if commit in self.landed[remote]:
            return Verdict("delete", "its commit is in the default branch")
        if commit in self.merged:
            return Verdict("delete", "it was the head of a merged pull request")
        reason = "neither in the default branch nor the head of a merged pull request"
        return Verdict("keep", reason)

    # ----- the commands -----

    def count(self, when: str, servers: str) -> None:
        """Print how many branches and folders git reports at this moment."""
        state = self.read_state()
        here = f"{len(state.branches)} local branches, {len(state.linked)} folders"
        say(f"{when}: {here}, {servers} server branches")

    def show_list(self) -> int:
        """Print every item and the counts."""
        total = self.settle()
        for key, (kind, reason, _) in self.survey().items():
            mark = f", deferred by {self.deferred[key]}" if key in self.deferred else ""
            advice = ADVICE.get(kind, "keep: ")
            say(f"{'ask' if advice else kind:4} {key}  {advice}{reason}{mark}")
        self.count("now", total)
        return 0

    def apply(self) -> int:
        """Record the deferred items, then delete what may go."""
        options = self.options
        picks = dict.fromkeys(options.pick, PICKED)
        picks |= dict.fromkeys(options.pick_unmerged, PICKED_UNMERGED)
        deleting = bool(picks or not options.defer)
        items: dict[str, Verdict] = {}
        if deleting:
            total = self.settle()
            items = self.survey()
            self.count("before", total)
        refused = {x: self.refusal(x, items, kinds) for x, kinds in picks.items()}
        known = self.deferrable() if options.defer else set()
        defers = dict.fromkeys(options.defer)
        refused |= {x: "" if x in known else unknown(x, known) for x in defers}
        for key, reason in refused.items():
            if reason:
                say(f"refused {key}: {reason}")

        going = {x: kinds for x, kinds in picks.items() if not refused[x]}
        if options.own and self.settings["delete_without_asking"]:
            left = {*self.deferred, *picks, *defers}
            safe = [x for x, verdict in items.items() if verdict.kind == "safe"]
            going |= {x: UNASKED for x in safe if x not in left}
        failed = any(refused.values())
        try:
            for key in [x for x in defers if x in known]:
                session = self.session or "an unnamed session"
                self.append("deferred.jsonl", {"key": key, "session": session})
                say(f"deferred {key}")
            for key in sorted(going, key=lambda x: not x.startswith("folder:")):
                failed |= not self.delete(key, going[key])
        except OSError as error:
            say(f"stopped, a record could not be written: {error}")
            failed = True
        if deleting:
            self.count("after", self.ask_servers()[2])
        return int(failed)

    def refusal(
        self, key: str, items: dict[str, Verdict], kinds: frozenset[str]
    ) -> str:
        """Say why a pick that takes ``kinds`` can't have an item, if it can't."""
        if key not in items:
            return unknown(key, items)
        kind, reason, _ = items[key]
        if key.startswith("remote:"):
            return f"this script deletes nothing on a server: {reason}"
        if kind in kinds:
            return ""
        if kind in PICKED_UNMERGED:
            return f"only --pick-unmerged takes it: {reason}"
        return f"no pick takes it: {reason}"

    def deferrable(self) -> set[str]:
        """Return the asked keys' matches among what ``list`` or ``check`` prints.

        A server branch's key is taken as it is, since no server is asked.
        """
        state = self.state
        folders = [state.own, *state.linked.values()]
        found = {state.key(x) for x in state.branches} | {x.key for x in folders}
        found |= {f"path:{x}" for x in self.own_paths(self.records)}
        found |= self.own_commits().keys()
        for key in self.options.defer:
            name = key.rpartition("@")[0]
            for folder in folders:
                if name == f"files:{folder.path}":
                    found |= self.unfinished(folder).keys()
            remotes = [x for x in self.remotes if name.startswith(f"remote:{x}/")]
            if remotes and COMMIT_ID.fullmatch(key.rpartition("@")[2]):
                found.add(key)
        return found

    def judge_again(self, key: str) -> Verdict:
        """Judge one item from what git and the records say right now."""
        item, _, commit = key.rpartition("@")
        kind, _, name = item.partition(":")
        try:
            self.records, self.unread = read_records(None, None)
            self.state = self.read_state()
        except (OSError, CannotRunError) as error:
            return Verdict("held", f"it could not be judged again: {error}")
        if kind == "folder":
            real = os.path.realpath(name)
            folder = self.state.linked.get(real)
            if folder and folder.key == key:
                return or_held(self.judge_folder, real, in_use=open_paths())
        elif self.state.branches.get(name) == commit:
            return or_held(self.judge_branch, name, {})
        return Verdict("held", "it changed or went away since it was listed")

    def delete(self, key: str, kinds: frozenset[str]) -> bool:
        """Delete one item if its verdict is now one of ``kinds``.

        Returns ``False`` for a failure or a pick that was left.
        """
        item, _, commit = key.rpartition("@")
        kind, _, name = item.partition(":")
        verdict = self.judge_again(key)
        if verdict.kind not in kinds:
            say(f"left {key}: {verdict.reason}")
            return kinds == UNASKED
        for maker in self.makers.get(item, []) if kind == "folder" else []:
            if made := self.made_by(maker):
                line = {"id": maker.id, "session": maker.session, "branches": made}
                self.append("made.jsonl", line)
        head = commit.partition("+")[0]
        line = {"kind": kind, "name": name, "commit": head, "left": verdict.left}
        self.append("restore.jsonl", line | {"why": verdict.reason})
        section = f"branch.{name}"
        try:
            if kind == "folder":
                git(self.top, "worktree", "remove", name)
            else:
                ref = f"refs/heads/{name}"
                git(self.top, "update-ref", "--no-deref", "-d", ref, commit)
        except CommandError as error:
            say(f"failed {key}: {error}")
            return False
        try:
            words = ("config", "--local", "--name-only", "-z", "--list")
            settings = git(self.top, *words) if kind == "branch" else []
            if section in {x.rpartition(".")[0] for x in settings}:
                git(self.top, "config", "--local", "--remove-section", section)
        except CommandError as error:
            say(f"deleted {key}, but its config section is still there: {error}")
            return False
        say(f"deleted {key}")
        return True

    # ----- check -----

    def check(self) -> int:
        """Print what a session or one helper left; return 1 if there is anything."""
        words = ("config", "--default", "files", "--get", "extensions.refStorage")
        if git(self.top, *words) != ["files"]:
            raise CannotRunError("git keeps the logs here in a format it can't read")
        left = False
        for key, step in self.leftovers().items():
            if step != HANDED and key in self.deferred:
                say(f"{key}: deferred by {self.deferred[key]}")
            else:
                say(f"{key}: {step}")
                left |= step != HANDED
        return int(left)

    def leftovers(self) -> dict[str, str]:
        """Return the keys of what is left, each with what it is and what to do."""
        state = self.state
        self.keep({state.tracking.get(x, "") for x in state.defaults.items()})
        found = {x: self.step(x, verdict) for x, verdict in self.survey().items()}
        for folder in state.linked.values():
            if self.covers(f"folder:{folder.path}"):
                if self.helper is not None:
                    found[folder.key] = HANDED
                    if folder.branch in state.branches:
                        found[state.key(folder.branch)] = HANDED
                found |= self.unfinished(folder)
        if self.helper is None:
            found |= self.unfinished(state.own) | self.own_commits()
        needed = "{session}" if self.helper is None else "{helper}"
        for path in self.own_paths(self.records, needed):
            found[f"path:{path}"] = f"delete or move it, {LATER}"
        return found

    def step(self, key: str, verdict: Verdict) -> str:
        """Return what an item is and what to do about it."""
        kind, reason, _ = verdict
        if kind in PICKED:
            words = ["leftovers.py", "apply", "--pick", key]
            if self.options.repo != ".":
                words += ["--repo", self.top]
            if self.session != os.environ.get("CLAUDE_CODE_SESSION_ID", ""):
                words += ["--session", self.session]
            reason += ", as far as this computer knows"
            return f"{reason}; delete it with: {shlex.join(words)}"
        if kind in PICKED_UNMERGED:
            merge = "push and merge it, " if kind == "unmerged" else ""
            reason += f"; {merge}look with `leftovers.py list`, delete it anyway with "
            reason += "`leftovers.py apply --pick-unmerged` and this key"
        return f"{reason}, {LATER}"

    def unfinished(self, folder: Folder) -> dict[str, str]:
        """Return a folder's files key with what is still to be finished in it."""
        if folder != self.state.own and missing(folder.path):
            return {}
        try:
            git_folder = self.git_folder
            if folder != self.state.own:
                git_folder = self.state.git_folder(os.path.realpath(folder.path))
            operations = sorted(OPERATIONS & {*os.listdir(git_folder)})
            changed, _ = unsaved(folder.path, git_folder, self.state.linked)
        except OSError as error:
            return {folder.key: f"it could not be judged: {error}, {LATER}"}
        steps = [f"finish or stop the {x} operation" for x in operations]
        steps += [f"commit or remove {some(changed)}"] if changed else []
        key = f"files:{folder.path}@{folder.head}+{mark_of(operations + changed)}"
        return {key: f"{', '.join(steps)}, {LATER}"} if steps else {}

    def own_commits(self) -> dict[str, str]:
        """Return the calling folder's commits that no server or no ref holds."""
        state, own = self.state, self.state.own
        found: dict[str, str] = {}
        sent = {x for (_, y), x in state.tracking.items() if not self.is_temporary(y)}
        if own.head.strip("0") and self.loose({own.head}, sent):
            key = state.key(own.branch) if own.branch else own.key
            found[key] = (
                "its commits are on no server, push them. If they were merged already "
                "or this clone tracks only some branches, look with `leftovers.py "
                f"list`, {LATER}"
            )
        try:
            entries = read_log(self.git_folder / "logs" / "HEAD")
            made = {new for _, new, _, text in entries if not VISIT.match(text)}
            left = made & left_behind(self.git_folder, own.head) - {own.head}
        except FileNotFoundError:  # HEAD never moved, or git was told to keep no log
            return found
        except OSError as error:
            step = f"look for commits on no branch yourself: {error}, {LATER}"
            return {own.key: step} | found
        for commit in sorted(self.loose(self.present(left), state.refs)):
            step = f"no branch has it, `git branch kept-{commit[:12]} {commit}` does"
            found[f"folder:{own.path}@{commit}"] = f"{step} that, {LATER}"
        return found

    def own_paths(self, records: list[Record], needed: str = "") -> list[str]:
        """Return the settings' own folders, those with ``needed``, that hold things.

        The ``records`` are the helpers that ``{helper}`` stands for.
        """
        found: list[str] = []
        for text in self.settings["own_folders"]:
            users = [("", self.session)]
            if "{helper}" in text:
                users = [(x.id, x.session) for x in records]
            for helper, session in users if needed in text else []:
                path = text.replace("{helper}", helper).replace("{session}", session)
                path = os.path.expanduser(path)
                try:
                    if os.path.islink(path) or os.listdir(path):
                        found.append(path)
                except FileNotFoundError:
                    continue
                except OSError:  # a file, or a folder that can't be read
                    found.append(path)
        return found


def parse(argv: list[str]) -> argparse.Namespace:
    """Read the command line; argparse exits with 2 when it is wrong."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.set_defaults(own=False, all=False, helper=None)
    parser.set_defaults(pick=[], pick_unmerged=[], defer=[])
    commands = parser.add_subparsers(dest="command", required=True)
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    for name in ("list", "apply", "check"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--repo", default=".")
        command.add_argument("--session", default=session)
        if name != "check":
            scope = command.add_mutually_exclusive_group()
            scope.add_argument("--own", action="store_true")
            scope.add_argument("--all", action="store_true")
        if name != "list":
            command.add_argument("--helper")
        for flag in FLAGS if name == "apply" else ():
            command.add_argument(flag, action="append", default=[], metavar="KEY")
    options = parser.parse_args(argv)
    if both := {*options.pick, *options.pick_unmerged} & {*options.defer}:
        parser.error(f"picked and deferred at once: {sorted(both)}")
    return options


def main(argv: list[str]) -> int:
    """Run one command and return its exit code."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    options = parse(argv)
    try:
        cleanup = Cleanup(options)
        if options.command == "list":
            return cleanup.show_list()
        return cleanup.apply() if options.command == "apply" else cleanup.check()
    except (CannotRunError, OSError) as error:
        print(f"could not {options.command}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
