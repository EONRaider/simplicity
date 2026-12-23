#!/usr/bin/env python3
"""List, delete and check the branches and folders Claude's work leaves behind.

``list`` and ``check`` change nothing, and ``check`` uses no network. ``apply``
deletes picked items, and the ones that lose nothing if the project's settings
say so. Nothing is ever pushed, forced or pruned.

Exit codes: ``list`` and ``apply`` return 0 when done, 1 when an action failed or
a key was refused, 2 when they could not run. ``check`` returns 0 when nothing is
left, 1 when something is, 2 when it could not judge.

Needs git 2.31 or later. Not looked at: commits that only a reflog holds, apart
from those a detached HEAD left behind, and what a git filter strips from a file
that git calls unchanged.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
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
OWN_REFS = ("refs/worktree", "refs/bisect", "refs/rewritten")
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OLDEST_GIT = (2, 31)
NETWORK_SECONDS = 60
NEWEST_PULLS = "1000"
# Variables that would point git at another repository, index or history.
MISLEADING = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
MISLEADING |= {"GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_SHALLOW_FILE"}
MISLEADING |= {"GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG"}
ENVIRONMENT = {k: v for k, v in os.environ.items() if k not in MISLEADING}
ENVIRONMENT |= {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
ENVIRONMENT |= {"GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1"}
# Settings that could hide a file from git or change what it prints.
OVERRIDES = ["core.fsmonitor=false", "core.ignoreCase=false", "core.checkStat=default"]
OVERRIDES += ["core.trustctime=true", "status.showUntrackedFiles=all"]
OVERRIDES += ["color.ui=false", "color.status=false", "color.branch=false"]
OVERRIDES += ["column.ui=never", "advice.graftFileDeprecated=false"]


class CommandError(ChildProcessError):
    """A program could not be run, took too long or reported a failure."""


class DamagedFileError(OSError):
    """A file was read, but what it holds makes no sense."""


class CannotRunError(RuntimeError):
    """The whole run can't start or can't judge: exit code 2."""


@dataclass(frozen=True)
class Record:
    """What Claude Code wrote down about one helper.

    ``folder`` and ``branch`` are empty unless they carry the helper's own id.
    """

    source: Path
    id: str
    session: str
    folder: str
    branch: str
    finished: bool


@dataclass(frozen=True)
class Folder:
    """One entry of ``git worktree list``."""

    path: str
    head: str
    branch: str
    locked: bool

    @property
    def key(self) -> str:
        return f"folder:{self.path}@{self.head}"


@dataclass(frozen=True)
class State:
    """The folders and refs as git reports them at one moment."""

    own: Folder
    main: Folder
    linked: dict[str, Folder]
    git_folders: dict[str, list[Path]]
    branches: dict[str, str]
    busy: dict[str, str]
    tracking: dict[tuple[str, str], str]
    defaults: dict[str, str]

    def key(self, name: str) -> str:
        return f"branch:{name}@{self.branches[name]}"

    def git_folder(self, path: str) -> Path:
        """Return the folder git keeps about a linked folder."""
        found = self.git_folders.get(path, [])
        if len(found) != 1:
            raise DamagedFileError(f"{len(found)} git folders name {path}")
        if not missing(path):
            text = os.fsdecode((Path(path) / ".git").read_bytes())
            named = Path(path, text.removeprefix("gitdir: ").rstrip("\n"))
            if not named.samefile(found[0]):
                raise DamagedFileError(f"{path} belongs to another repository")
        return found[0]


@dataclass(frozen=True)
class Verdict:
    """An item's class. ``fixed`` marks one that a pick can't delete either."""

    kind: str
    reason: str
    advice: str = "-"
    fixed: bool = False


def held(reason: str) -> Verdict:
    return Verdict("held", reason, fixed=True)


def keep(reason: str, *, fixed: bool = False) -> Verdict:
    return Verdict("ask", reason, "keep", fixed)


def say(text: str) -> None:
    """Print one line, with characters that could break or fake one escaped."""
    print("".join(c if c.isprintable() else ascii(c)[1:-1] for c in text), flush=True)


def warn(text: str) -> None:
    print(f"warning: {text}", file=sys.stderr)


def pick(key: str) -> str:
    return f"leftovers.py apply --pick {shlex.quote(key)}"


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


def read_record(path: Path, session: str) -> Record:
    """Read one helper's record."""
    values = read_object(path)
    name = path.name.removesuffix(".meta.json")
    folder, branch = str(values.get("worktreePath")), values.get("worktreeBranch")
    return Record(
        source=path,
        id=name.removeprefix("agent-"),
        session=session,
        folder=folder if folder.rpartition("/")[2] == name else "",
        branch=f"worktree-{name}" if branch == f"worktree-{name}" else "",
        finished=values.get("finished") is True,
    )


def read_records(session: str | None, helper: str | None) -> tuple[list[Record], int]:
    """Return helpers' records, and how many could not be read.

    Args:
        session: Read only this session's records, if given.
        helper: Read only this helper's records, if given.
    """
    config = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    projects = Path(config) / "projects"
    records: list[Record] = []
    unread: list[OSError] = []
    for top, folders, files in os.walk(projects, onerror=unread.append):
        parts = Path(top).relative_to(projects).parts
        if len(parts) == 1 and session is not None:
            folders[:] = [x for x in folders if x == session]
        if len(parts) == 2:
            folders[:] = [x for x in folders if x == "subagents"]
        for name in files if len(parts) > 2 else []:
            if not name.startswith("agent-") or not name.endswith(".meta.json"):
                continue
            if helper is None or name == f"agent-{helper}.meta.json":
                try:
                    records.append(read_record(Path(top) / name, parts[1]))
                except OSError as error:
                    unread.append(error)
    return records, sum(not isinstance(x, FileNotFoundError) for x in unread)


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
    found |= {x[1] for x, old in zip(entries, following) if x[1] != old}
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


def git_in(path: str, git_folder: Path, *args: str) -> list[str]:
    """Run git on exactly this folder, even if a setting names another one."""
    return git(path, f"--git-dir={git_folder}", f"--work-tree={path}", *args, "-z")


def unsaved(path: str, git_folder: Path) -> tuple[list[str], list[str]]:
    """Return a folder's uncommitted or untracked files, and its ignored ones."""
    words = ("--porcelain", "--no-renames", "--untracked-files=all")
    lines = git_in(path, git_folder, "status", *words, "--ignored=matching")
    changed = [x[3:] for x in lines if not x.startswith("!!")]
    return changed, [x[3:] for x in lines if x.startswith("!!")]


def look_inside(path: str, outputs: set[str]) -> str:
    """Name what a folder holds that git's own lists don't show, if anything.

    Args:
        path: The folder.
        outputs: The build output folders in it, which may still hold secrets.
    """
    unseen, output = {*outputs}, ""
    for top, folders, files in os.walk(path, onerror=fail):
        names = {*folders, *files}
        if top != path and (".git" in names or {"HEAD", "objects", "refs"} <= names):
            return f"another repository is in {top}"
        if top in outputs:
            unseen.remove(top)
            output = top
        packages = os.path.basename(output) in ("node_modules", ".venv")
        if top == output or (not packages and top.startswith(f"{output}/")):
            for name in names if output else ():
                if SECRET.fullmatch(name):
                    return f"{top}/{name} may be found nowhere else"
    return f"{min(unseen)} could not be looked at" if unseen else ""


def obstacle(path: str, git_folder: Path) -> Verdict | None:
    """Return why a folder can't go whoever made it, or ``None``."""
    kept = {*os.listdir(git_folder)}
    if kept & OPERATIONS:
        return held(f"{min(kept & OPERATIONS)} shows an operation in progress")
    lines = git_in(path, git_folder, "ls-files", "-v", "--stage")
    index = [(x[0], x.split()[1], x.partition("\t")[2]) for x in lines]
    if "modules" in kept or any(mode == "160000" for _, mode, _ in index):
        return held("it has a submodule")
    changed, ignored = unsaved(path, git_folder)
    if changed:
        return keep(f"commit or remove {some(changed)}", fixed=True)
    for entry in ignored:
        output = entry.endswith("/") and os.path.basename(entry[:-1]) in BUILD_OUTPUT
        if not output or any(name.startswith(entry) for _, _, name in index):
            return keep(f"{entry} is ignored and may be found nowhere else", fixed=True)
    for tag, _, name in index:
        if tag.islower() or (tag == "S" and not missing(f"{path}/{name}")):
            return keep(f"git was told to overlook changes in {name}", fixed=True)
    if found := look_inside(path, {f"{path}/{entry[:-1]}" for entry in ignored}):
        return keep(found, fixed=True)
    return None


def some(names: list[str]) -> str:
    return f"{len(names)} uncommitted or untracked files, such as {names[0]}"


class Cleanup:
    """One run over one repository."""

    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.session: str = options.session
        if not options.repo:
            raise CannotRunError("--repo is empty")
        check_git()
        words = ("--show-toplevel", "--absolute-git-dir", "--git-common-dir")
        lines = git(options.repo, "rev-parse", "--path-format=absolute", *words)
        if len(lines) != 3:
            raise CannotRunError(f"git can't name the top of {options.repo}")
        self.top = lines[0]
        self.git_folder, self.common = (Path(x).resolve() for x in lines[1:])
        self.on_main = self.git_folder == self.common
        self.remotes = git(self.top, "remote")
        self.notes = self.common / "simplicity"
        self.deferred = self.read_deferred()
        whose, helper = None, options.helper
        if helper is not None:
            helper = helper.removeprefix("agent-")
        elif options.command == "check":
            whose = self.session
            if not whose:
                raise CannotRunError("there is no session id and no --helper")
        self.records, unread = read_records(whose, helper)
        if unread:
            say(f"{unread} helper records, or folders of them, could not be read")
        if helper is not None and not self.records:
            raise CannotRunError(f"no helper has the id {options.helper!r}")

        self.state = state = self.read_state()
        self.settings = read_settings([self.top, state.main.path])
        self.protected = PROTECTED | {*self.settings["protected_branches"]}
        self.protected |= {*state.defaults.values()}
        made = self.made_in(state, self.git_folder)
        self.made_here = {x for x in made if not self.is_protected(x)}
        self.makers: dict[str, list[Record]] = {x: [] for x in state.branches}
        for record in self.records:
            made = {record.branch} & state.branches.keys()
            if record.folder in state.linked:
                try:
                    made |= self.made_in(state, state.git_folder(record.folder))
                except OSError as error:
                    say(f"what helper {record.id} made is not known: {error}")
            for name in made:
                if not self.is_protected(name):
                    self.makers[name].append(record)

        self.heads: dict[tuple[str, str], str] = {}
        self.online: dict[str, str] = {}
        self.merged: set[str] = set()
        self.stays: set[str] = set()
        self.known: dict[str, bool] = {}
        self.landed: dict[str, set[str]] = {}

    # ----- reading -----

    def read_deferred(self) -> dict[str, str]:
        """Return the keys of the items to keep for now, and who deferred each."""
        found: dict[str, str] = {}
        damaged = 0
        try:
            lines = (self.notes / "deferred.jsonl").read_bytes().split(b"\n")
        except FileNotFoundError:
            return found
        for line in filter(None, lines):
            try:
                values = json.loads(line)
                key, session = values["key"], values["session"]
                if not isinstance(key, str) or not isinstance(session, str):
                    raise TypeError
                found[key] = session
            except (ValueError, TypeError, KeyError, RecursionError):
                damaged += 1
        if damaged:
            warn(f"{damaged} lines of deferred.jsonl can't be read and do not count")
        return found

    def append(self, name: str, line: dict[str, str]) -> None:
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
            if not path.startswith("/"):
                path = os.path.realpath(file.parent / path)
            git_folders.setdefault(path, []).append(file.parent)
        linked = {x.path: x for x in folders[1:]}
        own = linked.get(self.top)
        if self.on_main:
            own = replace(folders[0], path=self.top)
        if own is None:
            raise CannotRunError(f"git does not list {self.top} as a folder of its own")

        busy = self.being_changed()
        state = State(own, folders[0], linked, git_folders, {}, busy, {}, {})
        shape = "--format=%(refname)%00%(objectname)%00%(symref)"
        for line in git(self.top, "for-each-ref", shape, "refs/heads", "refs/remotes"):
            ref, commit, target = line.split("\0")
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

    def branch_log(self, name: str) -> Path:
        return self.common / "logs" / "refs" / "heads" / name

    def made_in(self, state: State, git_folder: Path) -> set[str]:
        """Return the branches whose first log entry is a checkout made there."""
        made: set[str] = set()
        try:
            entries = read_log(git_folder / "logs" / "HEAD")
        except OSError:
            return made
        for _, _, moved_at, text in entries:
            move = MOVED.fullmatch(text)
            if move and move[2] in state.branches:
                try:
                    before, _, made_at, _ = read_log(self.branch_log(move[2]))[0]
                except OSError:
                    continue
                if not before.strip("0") and abs(made_at - moved_at) <= 2:
                    made.add(move[2])
        return made

    def is_this(self, remote: str) -> bool:
        """Say whether a remote's address leads back to this repository."""
        address = "\n".join(git(self.top, "ls-remote", "--get-url", "--", remote))
        if address.startswith("file://"):
            address = "/" + address.removeprefix("file://").partition("/")[2]
            address = unquote(address, errors="surrogateescape")
        elif ":" in address.partition("/")[0]:
            return False
        for path in (address, f"{address}.git"):
            place = os.path.join(self.top, path)
            words = ("rev-parse", "--path-format=absolute", "--git-common-dir")
            try:
                return self.common.samefile("\n".join(git(place, *words)))
            except CommandError:
                continue
        raise CommandError(f"{address} is no repository that can be read")

    def ask_servers(self) -> tuple[dict[tuple[str, str], str], dict[str, str], str]:
        """Return the servers' branches, default branches, and how many there are."""
        heads: dict[tuple[str, str], str] = {}
        defaults: dict[str, str] = {}
        silent = ""
        for remote in self.remotes:
            words = ("ls-remote", "--symref", "--", remote, "HEAD", "refs/heads/*")
            try:
                if self.is_this(remote):
                    say(f"remote {remote} is this repository, nothing on it counts")
                    continue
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

    # ----- what stays -----

    def settle(self) -> str:
        """Fix what stays for the whole run; return how many server branches exist."""
        self.heads, online, total = self.ask_servers()
        defaults = self.state.defaults | online
        self.protected |= {*defaults.values()}
        self.online = {x: self.heads.get((x, name), "") for x, name in online.items()}
        base = defaults.get("origin") or next(iter(defaults.values()), "")
        if not self.remotes:
            say("this repository has no server, so only your own branch counts")
        elif not base:
            say("the default branch is not known, so gh was not asked")
        else:
            try:
                self.merged = self.ask_pulls(base)
            except CommandError as error:
                say(f"gh gave no answer, so no pull request counts: {error}")
        self.stays = {
            commit
            for (_, name), commit in self.heads.items()
            if not self.is_temporary(name)
        }
        if self.state.own.branch:
            self.stays.add(self.state.own.head)
        return total

    def is_temporary(self, name: str) -> bool:
        return name.startswith(tuple(self.settings["temporary_prefixes"]))

    def is_protected(self, name: str) -> bool:
        return name in self.protected or name.startswith("release/")

    def present(self, ids: set[str]) -> set[str]:
        """Return the ids of commits that this repository holds."""
        shape = "--batch-check=%(objectname) %(objecttype)"
        asked = "".join(f"{x}\n" for x in ids if x)
        answer = git(self.top, "cat-file", shape, stdin=asked)
        return {x.split()[0] for x in answer if x.endswith(" commit")}

    def loose(self, ids: set[str], stays: set[str]) -> set[str]:
        """Return the ids that are missing here or in the history of no ``stays``."""
        here = self.present(ids | stays)
        if not ids & here:
            return ids
        asked = "\n".join([*(ids & here), *(f"^{x}" for x in stays & here), ""])
        found = git(self.top, "rev-list", "--stdin", stdin=asked)
        return (ids - here) | (ids & {*found})

    def lost(self, ids: set[str]) -> set[str]:
        """Return the ids neither in what stays nor merged by a pull request."""
        new = ids - self.known.keys()
        if new:
            loose = self.loose(new, self.stays) - self.merged
            self.known |= {x: x not in loose for x in new}
        return {x for x in ids if not self.known[x]}

    # ----- judging -----

    def covers(self, name: str = "", folder: str = "") -> bool:
        """Say whether the options cover a branch or a folder."""
        by_anyone = self.options.all or name in self.made_here
        if by_anyone and self.options.helper is None:
            return True
        makers = self.makers.get(name, [])
        if folder:
            makers = [x for x in self.records if x.folder == folder]
        return any(not self.options.own or x.session == self.session for x in makers)

    def not_ended(self, state: State, makers: list[Record], name: str = "") -> str:
        """Say why a helper may still use a branch or its folder, if one may."""
        files = [self.branch_log(name)] if name else []
        times: list[float] = []
        try:
            for record in makers:
                if record.folder in state.linked:
                    git_folder = state.git_folder(record.folder)
                    files += [git_folder / x for x in ("HEAD", "index", "logs/HEAD")]
            times = [x.stat().st_mtime for x in files if x.exists()]
            makers = [read_record(x.source, x.session) for x in makers]
        except OSError as error:
            return f"its helper could not be judged: {error}"
        hours = self.settings["quiet_hours"]
        quiet = bool(times) and time.time() - max(times) >= hours * 3600
        for record in makers:
            if not record.finished:
                return f"helper {record.id} has not ended"
            if record.session != self.session and not quiet:
                return f"helper {record.id} was not quiet for {hours} hours"
        return ""

    def judge_folder(self, state: State, folder: Folder, in_use: set[str]) -> Verdict:
        """Judge a linked folder. One that can't be read is held."""
        try:
            return self.judge_readable_folder(state, folder, in_use)
        except OSError as error:
            return held(f"it could not be judged: {error}")

    def judge_readable_folder(
        self, state: State, folder: Folder, in_use: set[str]
    ) -> Verdict:
        path = folder.path
        makers = [x for x in self.records if x.folder == path]
        if path == self.top:
            return held("it is the calling session's own folder")
        if folder.locked:
            return held("it is locked")
        git_folder = state.git_folder(path)
        reason = self.not_ended(state, makers)
        if missing(path):
            kept = {*os.listdir(git_folder)} & {*OPERATIONS, "modules"}
            reason = reason or (f"git still keeps {min(kept)}" if kept else "")
            reason = reason or self.unkept(folder, git_folder)
            if not makers:
                reason = reason or "no record shows Claude made it"
            if reason:
                return keep(f"it was removed by hand, but {reason}")
            return Verdict("ask", "it was removed by hand, its commits stay", "delete")
        if reason:
            return held(reason)
        if os.path.realpath(path) != path:
            return held("its path goes through a symbolic link")
        if not in_use:
            return held("running processes could not be listed")
        if any(f"{x}/".startswith(f"{path}/") for x in in_use):
            return held("a process is using it")
        if verdict := obstacle(path, git_folder):
            return verdict
        if reason := self.unkept(folder, git_folder):
            return keep(reason)
        if not makers:
            return Verdict("ask", "no record shows Claude made it", "delete")
        return Verdict("safe", "its helper has ended and its commit stays")

    def unkept(self, folder: Folder, git_folder: Path) -> str:
        """Say which commit would go with a folder, or return an empty text."""
        if self.lost({folder.head}):
            return "its commit is in nothing that stays"
        try:
            left = self.lost(left_behind(git_folder, folder.head))
        except OSError:
            return "the log of what it had checked out can't be read"
        if left:
            return f"it left commits on no branch: {', '.join(sorted(left))}"
        words = ("for-each-ref", "--format=%(objectname)", *OWN_REFS)
        left = self.lost({*git(self.top, f"--git-dir={git_folder}", *words)})
        if left:
            return f"only refs of its own hold {', '.join(sorted(left))}"
        return ""

    def judge_branch(
        self, state: State, name: str, folders: dict[str, Verdict]
    ) -> Verdict:
        """Judge a branch, given the verdicts of the folders that can go first."""
        makers = self.makers.get(name, [])
        if self.is_protected(name):
            return held("its name is protected")
        if name in state.busy:
            return held(state.busy[name])
        for place in (state.main, *state.linked.values()):
            if place.branch == name:
                verdict = folders.get(place.path, held(""))
                where = f"it is checked out in {place.path}"
                if verdict.fixed:
                    return held(where)
                its_own = place.path in {x.folder for x in makers}
                if verdict.kind != "safe" or not its_own:
                    return keep(f"{where}, which has to go first")
        if reason := self.not_ended(state, makers, name):
            return held(reason)
        if self.lost({state.branches[name]}):
            return keep("its commit is in nothing that stays")
        if makers:
            return Verdict("safe", "its helper has ended and its commit stays")
        if name not in self.made_here:
            return Verdict("ask", "no record shows Claude made it", "delete")
        if self.on_main:
            return Verdict("ask", "made in the main checkout, maybe by you", "delete")
        return Verdict("safe", "this session made it and its commit stays")

    def survey(self) -> dict[str, Verdict]:
        """Judge everything the options cover, folders first."""
        state = self.state
        folders = [x for x in state.linked.values() if self.covers(folder=x.path)]
        names = [x for x in state.branches if self.covers(x)]
        self.lost({x.head for x in folders} | {state.branches[x] for x in names})
        in_use = open_paths()
        with ThreadPoolExecutor(max_workers=4) as pool:
            found = pool.map(lambda x: self.judge_folder(state, x, in_use), folders)
            verdicts = dict(zip([x.path for x in folders], found))
        items = {x.key: verdicts[x.path] for x in folders}
        items |= {state.key(x): self.judge_branch(state, x, verdicts) for x in names}
        if self.options.all and self.options.helper is None:
            for (remote, name), commit in self.heads.items():
                verdict = self.judge_server(remote, name, commit)
                items[f"remote:{remote}/{name}@{commit}"] = verdict
        return items

    def judge_server(self, remote: str, name: str, commit: str) -> Verdict:
        """Say what is known about a branch on a server. None can be picked."""
        if self.is_protected(name):
            return held("its name is protected")
        if self.is_temporary(name):
            return held("its name has a temporary prefix")
        if remote not in self.landed:
            ids = {x for (where, _), x in self.heads.items() if where == remote}
            self.landed[remote] = ids - self.loose(ids, {self.online.get(remote, "")})
        if commit in self.landed[remote]:
            reason = "its commit is in the default branch"
        elif commit in self.merged:
            reason = "it was the head of a merged pull request"
        else:
            reason = "neither in the default branch nor the head of a merged"
            return keep(f"{reason} pull request", fixed=True)
        return Verdict("ask", reason, "delete", fixed=True)

    # ----- the commands -----

    def count(self, when: str, servers: str) -> None:
        """Print how many branches and folders git reports at this moment."""
        state = self.read_state()
        here = f"{len(state.branches)} local branches, {len(state.linked)} folders"
        say(f"{when}: {here}, {servers} server branches")

    def show_list(self) -> int:
        """Print every item and the counts."""
        total = self.settle()
        for key, verdict in self.survey().items():
            mark = f", deferred by {self.deferred[key]}" if key in self.deferred else ""
            say(f"{verdict.kind:4} {key}  {verdict.advice}: {verdict.reason}{mark}")
        self.count("now", total)
        return 0

    def apply(self) -> int:
        """Record the deferred items, then delete what may go."""
        total = self.settle()
        picks, defers = self.options.pick, self.options.defer
        items = self.survey() if picks or not defers else {}
        self.count("before", total)
        refused: dict[str, str] = {}
        for key in picks:
            if key not in items:
                refused[key] = "no such item here"
                if key.rpartition("@")[0] in {x.rpartition("@")[0] for x in items}:
                    refused[key] = "it stands on another commit now, list it again"
            elif items[key].fixed:
                refused[key] = f"it can't be picked: {items[key].reason}"
        known = self.deferrable() if defers else set()
        refused |= {x: "nothing here has this key" for x in defers if x not in known}
        for key, reason in refused.items():
            say(f"refused {key}: {reason}")

        going = [x for x in dict.fromkeys(picks) if x not in refused]
        if self.settings["delete_without_asking"]:
            left = {*self.deferred, *picks, *defers}
            safe = [x for x, verdict in items.items() if verdict.kind == "safe"]
            going += [x for x in safe if x not in left]
        failed = bool(refused)
        try:
            for key in [x for x in dict.fromkeys(defers) if x in known]:
                session = self.session or "an unnamed session"
                self.append("deferred.jsonl", {"key": key, "session": session})
                say(f"deferred {key}")
            for key in sorted(going, key=lambda x: not x.startswith("folder:")):
                failed |= not self.delete(key, picked=key in picks)
        except OSError as error:
            say(f"stopped, a record could not be written: {error}")
            failed = True
        self.count("after", self.ask_servers()[2])
        return int(failed)

    def deferrable(self) -> set[str]:
        """Return every key that ``list`` or ``check`` could print now."""
        state = self.state
        found = {state.key(x) for x in state.branches}
        for folder in (state.own, *state.linked.values()):
            found |= {folder.key, folder.key.replace("folder", "files", 1)}
        found |= {f"remote:{x}/{y}@{commit}" for (x, y), commit in self.heads.items()}
        found |= {f"path:{x}" for x in self.own_paths(self.records)}
        return found | self.leftovers().keys()

    def delete(self, key: str, *, picked: bool) -> bool:
        """Judge one item again and delete it; return ``False`` for a failure."""
        kind, _, rest = key.partition(":")
        name, _, commit = rest.rpartition("@")
        verdict = held("it moved or went away since it was listed")
        try:
            state = self.read_state()
            folder = state.linked.get(name) if kind == "folder" else None
            if folder and folder.key == key:
                verdict = self.judge_folder(state, folder, open_paths())
            elif kind == "branch" and state.branches.get(name) == commit:
                verdict = self.judge_branch(state, name, {})
        except (OSError, CannotRunError) as error:
            verdict = held(f"it could not be judged again: {error}")
        if verdict.fixed or not (picked or verdict.kind == "safe"):
            say(f"left {key}: {verdict.reason}")
            return not picked
        self.append("restore.jsonl", {"kind": kind, "name": name, "commit": commit})
        ref, section = f"refs/heads/{name}", f"branch.{name}"
        try:
            if folder:
                git(self.top, "worktree", "remove", name)
            else:
                git(self.top, "update-ref", "--no-deref", "-d", ref, commit)
        except CommandError as error:
            say(f"failed {key}: {error}")
            return False
        try:
            words = ("config", "--local", "--name-only", "-z", "--list")
            settings = [] if folder else git(self.top, *words)
            if section in {x.rpartition(".")[0] for x in settings}:
                git(self.top, "config", "--local", "--remove-section", section)
        except CommandError as error:
            say(f"deleted {key}, but its config section is still there: {error}")
            return False
        say(f"deleted {key}")
        return True

    def check(self) -> int:
        """Print what a session or one helper left; return 1 if there is anything."""
        left = False
        for key, step in self.leftovers().items():
            if not step:
                say(f"{key}: handed to the parent")
            elif key in self.deferred:
                say(f"{key}: deferred by {self.deferred[key]}")
            else:
                say(f"{key}: {step}")
                left = True
        return int(left)

    def leftovers(self) -> dict[str, str]:
        """Return the keys of what is left, each with the step that clears it.

        An empty step marks what a helper hands to its parent.
        """
        state, helper = self.state, self.options.helper is not None
        records = [x for x in self.records if helper or x.session == self.session]
        found: dict[str, str] = {}
        if not helper:
            found |= unfinished(state.own, self.git_folder) | self.own_commits()
            if not self.on_main:
                made = sorted(self.made_here - {state.own.branch})
                found |= {state.key(x): pick(state.key(x)) for x in made}
        for record in records:
            wait = f"helper {record.id} is still running, wait for it or stop it"
            wait = "" if record.finished else wait
            folder = state.linked.get(record.folder)
            if folder and helper:
                found[folder.key] = ""
                if not missing(folder.path):
                    found |= unfinished(folder, state.git_folder(folder.path))
            elif folder:
                found[folder.key] = self.folder_step(folder, wait)
            for name in [x for x, makers in self.makers.items() if record in makers]:
                key = state.key(name)
                found[key] = wait or pick(key)
                if helper:
                    here = folder is not None and folder.branch == name
                    found[key] = "" if here else f"git branch -d {shlex.quote(name)}"
        needed = "{helper}" if helper else "{session}"
        paths = self.own_paths(records, needed)
        return found | {f"path:{x}": "delete or move it" for x in paths}

    def folder_step(self, folder: Folder, wait: str) -> str:
        """Return what clears a helper's folder that its session still has."""
        try:
            if missing(folder.path):
                return pick(folder.key)
            verdict = obstacle(folder.path, self.state.git_folder(folder.path))
        except OSError as error:
            return wait or f"it could not be judged: {error}"
        return wait or (verdict.reason if verdict else pick(folder.key))

    def own_commits(self) -> dict[str, str]:
        """Return the session's own commits that no server branch holds."""
        state, own = self.state, self.state.own
        found: dict[str, str] = {}
        sent: set[str] = set()
        mirrors: set[str] = set()
        for remote in self.remotes:
            with contextlib.suppress(CommandError):  # one that can't be read counts
                mirrors |= {remote} if self.is_this(remote) else set()
        for (remote, name), commit in state.tracking.items():
            if remote not in mirrors and not self.is_temporary(name):
                sent.add(commit)
        if own.head.strip("0") and self.loose({own.head}, sent):
            key = state.key(own.branch) if own.branch else own.key
            found[key] = "its commits are on no server branch, push them"
        try:
            left = left_behind(self.git_folder, own.head) - {own.head}
        except FileNotFoundError:  # HEAD never moved, or git was told to keep no log
            return found
        except OSError as error:
            found[own.key] = f"look for commits on no branch yourself: {error}"
            return found
        here = self.present(left) if left else left
        for commit in sorted(self.loose(here, sent | {*state.branches.values()})):
            step = f"on no branch, keep it with git branch kept-{commit[:12]} {commit}"
            found[f"folder:{own.path}@{commit}"] = step
        return found

    def own_paths(self, records: list[Record], needed: str = "") -> list[str]:
        """Return the settings' own folders that are not empty.

        Args:
            records: The helpers that ``{helper}`` stands for.
            needed: Only settings with this placeholder in them count.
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


def unfinished(folder: Folder, git_folder: Path) -> dict[str, str]:
    """Return a folder's files key with what is still to be finished in it."""
    steps = [
        f"finish or stop the {x} operation"
        for x in OPERATIONS & {*os.listdir(git_folder)}
    ]
    if changed := unsaved(folder.path, git_folder)[0]:
        steps.append(f"commit or remove {some(changed)}")
    key = folder.key.replace("folder", "files", 1)
    return {key: ", ".join(sorted(steps))} if steps else {}


def parse(argv: list[str]) -> argparse.Namespace:
    """Read the command line; argparse exits with 2 when it is wrong."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.set_defaults(own=False, all=False, helper=None, pick=[], defer=[])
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
        if name == "apply":
            command.add_argument("--pick", action="append", default=[], metavar="KEY")
            command.add_argument("--defer", action="append", default=[], metavar="KEY")
    options = parser.parse_args(argv)
    if both := {*options.pick} & {*options.defer}:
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
