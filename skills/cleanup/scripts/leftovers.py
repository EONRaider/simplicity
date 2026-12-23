#!/usr/bin/env python3
"""List, delete and check the branches and folders Claude's work leaves behind.

- ``list`` prints every item with its class, key and reason: ``safe`` loses
  nothing, ``ask`` may hold something found nowhere else, ``held`` is in use,
  protected or can't be judged. It changes nothing.
- ``apply`` deletes the ``--pick`` items, and the ``safe`` ones too when the
  project turned ``delete_without_asking`` on. ``--defer`` records an item to
  keep for now.
- ``check`` says whether a session, or one helper, left anything. It changes
  nothing and uses no network.

Exit codes: ``list`` and ``apply`` return 0 when done, 1 when an action failed
or a key was refused, 2 when they could not run. ``check`` returns 0 when
nothing is left, 1 when something is, 2 when it could not judge.

Helpers' records are ``agent-<id>.meta.json`` files under
``~/.claude/projects/<project>/<session>/subagents`` (``$CLAUDE_CONFIG_DIR``
replaces ``~/.claude``). Settings are ``.claude/simplicity-cleanup.json`` at the
top of the calling folder, else of the main checkout. ``apply`` writes
``restore.jsonl`` and ``deferred.json`` to ``simplicity/`` in the repository's
common git folder; ``git branch <name> <commit>`` restores a branch from the
first. The script never pushes: it prints the command that deletes merged
branches on a server. It needs git 2.36 or later.

Limit: apart from commits a detached HEAD left behind, commits that only a
reflog holds (amended, reset or rebased-away versions) are not looked at.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "delete_without_asking": False,
    "quiet_hours": 24,
    "temporary_prefixes": [],
    "protected_branches": [],
    "notes_folders": [],
    "temp_folders": [],
}
BUILD_OUTPUT = {"target", "node_modules", ".venv", "dist", "build", ".next", ".turbo"}
BUILD_OUTPUT |= {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
PROTECTED = {"main", "master", "develop", "dev", "staging", "production", "release"}
IN_PROGRESS = ["rebase-merge/head-name", "rebase-merge/update-refs"]
IN_PROGRESS += ["rebase-apply/head-name", "BISECT_START"]
LOG_LINE = re.compile(
    r"([0-9a-f]{40,64}) [0-9a-f]{40,64} [^\t]*> (\d+) [+-]\d+(?:\t(.*))?"
)
MOVED = re.compile(r"checkout: moving from (\S+) to (.+)")
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
NETWORK_SECONDS = 60
NEWEST_PULLS = "1000"
# Variables that would point git at another repository, index or history.
MISLEADING = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
MISLEADING |= {"GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_SHALLOW_FILE"}
MISLEADING |= {"GIT_ALTERNATE_OBJECT_DIRECTORIES"}
ENVIRONMENT = {k: v for k, v in os.environ.items() if k not in MISLEADING}
ENVIRONMENT |= {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
ENVIRONMENT |= {"GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1"}


class CommandError(ChildProcessError):
    """A program could not be run, took too long or reported a failure."""


class DamagedFileError(OSError):
    """A file was read, but what it holds makes no sense."""


class CannotRunError(RuntimeError):
    """The whole run can't start or can't judge: exit code 2."""


class RestoreError(RuntimeError):
    """The restore line could not be written, so nothing more may be deleted."""


@dataclass(frozen=True)
class Record:
    """What Claude Code wrote down about one helper."""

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
    branches: dict[str, str]
    busy: dict[str, str]
    tracking: dict[tuple[str, str], str]
    defaults: dict[str, str]

    def key(self, name: str) -> str:
        return f"branch:{name}@{self.branches[name]}"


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


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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
    argv = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args]
    text = run(argv, top, stdin, seconds)
    end = "\0" if "-z" in args else "\n"
    return text.removesuffix(end).split(end) if text else []


# ---------- files ----------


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
    texts = all(isinstance(x, str) and x and "\0" not in x for x in value)
    starts = ("/", "~/") if key.endswith("_folders") else ""
    return texts and all(x.startswith(starts) for x in value)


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
        print(f"warning: {problem}", file=sys.stderr)
    return DEFAULTS | values


def read_record(path: Path, session: str) -> Record:
    """Read one helper's record. A field of the wrong type counts as absent."""
    values = read_object(path)
    folder, branch = values.get("worktreePath"), values.get("worktreeBranch")
    return Record(
        source=path,
        id=path.name.removeprefix("agent-").removesuffix(".meta.json"),
        session=session,
        folder=folder if isinstance(folder, str) else "",
        branch=branch if isinstance(branch, str) else "",
        finished=values.get("finished") is True,
    )


def read_records() -> tuple[list[Record], int]:
    """Return every helper's record, and how many could not be read."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    projects = Path(config) / "projects"
    records: list[Record] = []
    unread: list[OSError] = []
    for top, folders, files in os.walk(projects, onerror=unread.append):
        parts = Path(top).relative_to(projects).parts
        if len(parts) == 2:
            folders[:] = [x for x in folders if x == "subagents"]
        for name in files if len(parts) > 2 else []:
            if name.startswith("agent-") and name.endswith(".meta.json"):
                try:
                    records.append(read_record(Path(top) / name, parts[1]))
                except OSError as error:
                    unread.append(error)
    return records, sum(not isinstance(x, FileNotFoundError) for x in unread)


def read_log(path: Path) -> list[tuple[str, int, str]]:
    """Return a git log's entries as (previous commit, time, message)."""
    lines = os.fsdecode(path.read_bytes()).split("\n")
    found = [LOG_LINE.fullmatch(line) for line in lines if line]
    entries = [(x[1], int(x[2]), x[3] or "") for x in found if x]
    if not entries or len(entries) < len(found):
        raise DamagedFileError(f"{path} is empty or has a line that makes no sense")
    return entries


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


def unsaved(path: str) -> tuple[list[str], list[str]]:
    """Return a folder's uncommitted or untracked files, and its ignored ones.

    Build output folders are left out of the ignored files.
    """
    words = ("--porcelain", "-z", "--no-renames", "--untracked-files=all")
    lines = git(path, "status", *words, "--ignored=matching")
    changed = [x[3:] for x in lines if not x.startswith("!!")]
    ignored = [x[3:] for x in lines if x.startswith("!!")]
    return changed, [x for x in ignored if BUILD_OUTPUT.isdisjoint(x.split("/")[:-1])]


def describe(path: Path) -> str:
    """Return a path's use of disk, as ``du`` counts it, and what it looks like."""
    unread: list[OSError] = []
    sizes: dict[tuple[int, int], int] = {}
    inside = [] if path.is_symlink() else os.walk(path, onerror=unread.append)
    try:
        for name in [str(path), *(f"{x[0]}/{y}" for x in inside for y in x[1] + x[2])]:
            info = os.lstat(name)
            sizes[info.st_dev, info.st_ino] = info.st_blocks * 512
    except OSError as error:
        unread.append(error)
    text = f"{sum(sizes.values())} bytes"
    if any(not isinstance(x, NotADirectoryError) for x in unread):
        text = f"at least {text}"
    if path.is_symlink():
        return f"{text}, a symbolic link"
    if os.path.lexists(path / ".git"):
        text += ", copy of a repository"
    if path.name in BUILD_OUTPUT or os.path.lexists(path / "CACHEDIR.TAG"):
        text += ", build output"
    return text


class Cleanup:
    """One run over one repository."""

    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.session: str = options.session
        if not options.repo:
            raise CannotRunError("--repo is empty")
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
        self.records, unread = read_records()
        if unread:
            say(f"{unread} helper records, or folders of them, could not be read")
        if options.helper is not None:
            wanted = options.helper.removeprefix("agent-")
            self.records = [x for x in self.records if x.id == wanted]
            if not self.records:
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
                    made |= self.made_in(state, self.linked_git_folder(record.folder))
                except OSError as error:
                    say(f"what helper {record.id} made is not known: {error}")
            for name in made:
                if not self.is_protected(name):
                    self.makers[name].append(record)

        self.heads: dict[tuple[str, str], str] = {}
        self.merged: set[str] = set()
        self.stays: set[str] = set()
        self.known: dict[str, bool] = {}

    # ----- reading -----

    def read_deferred(self) -> dict[str, dict[str, str]]:
        """Return the items to keep for now, by key. A damaged file stops the run."""
        try:
            values = read_object(self.notes / "deferred.json")
        except FileNotFoundError:
            return {}
        if not all(isinstance(x, dict) and "session" in x for x in values.values()):
            raise DamagedFileError(f"{self.notes / 'deferred.json'} makes no sense")
        return values

    def read_state(self) -> State:
        """Read the folders and refs afresh."""
        folders: list[Folder] = []
        facts: dict[str, str] = {}
        for line in [*git(self.top, "worktree", "list", "--porcelain", "-z"), ""]:
            name, _, value = line.partition(" ")
            if name:
                facts[name] = value
            elif facts:
                branch = facts.get("branch", "").removeprefix("refs/heads/")
                head, locked = facts.get("HEAD", "0" * 40), "locked" in facts
                folders.append(Folder(facts["worktree"], head, branch, locked))
                facts = {}
        linked = {x.path: x for x in folders[1:]}
        own = folders[0] if self.on_main else linked.get(self.top)
        if own is None:
            raise CannotRunError(f"git does not list {self.top} as a folder of its own")

        state = State(own, folders[0], linked, {}, self.being_changed(), {}, {})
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

    def linked_git_folder(self, path: str) -> Path:
        """Return a linked folder's git folder, which must be this repository's."""
        text = os.fsdecode((Path(path) / ".git").read_bytes())
        found = Path(path, text.removeprefix("gitdir: ").rstrip("\n")).resolve()
        if found.parent != self.common / "worktrees":
            raise DamagedFileError(f"{path} belongs to another repository")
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
        for _, moved_at, text in entries:
            move = MOVED.fullmatch(text)
            if move and move[2] in state.branches:
                try:
                    before, made_at, _ = read_log(self.branch_log(move[2]))[0]
                except OSError:
                    continue
                if not before.strip("0") and abs(made_at - moved_at) <= 2:
                    made.add(move[2])
        return made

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

    # ----- what stays -----

    def settle(self) -> tuple[str, list[str]]:
        """Fix what stays for the whole run.

        Returns:
            How many branches the servers have, and the commands that delete
            merged ones there.
        """
        self.heads, online, total = self.ask_servers()
        defaults = self.state.defaults | online
        self.protected |= {*defaults.values()}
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

        going = self.deletable_on_servers()
        self.stays = {
            commit
            for place, commit in self.heads.items()
            if place not in going and not self.is_temporary(place[1])
        }
        if self.state.own.branch:
            self.stays.add(self.state.own.head)
        commands = []
        for remote in sorted({x[0] for x in going}):
            names = sorted(name for where, name in going if where == remote)
            words = [f"--force-with-lease={x}:{self.heads[remote, x]}" for x in names]
            words += [remote, *(f":refs/heads/{x}" for x in names)]
            commands.append(shlex.join(["git", "push", *words]))
        return total, commands

    def deletable_on_servers(self) -> set[tuple[str, str]]:
        """Return the server branches a delete command may be printed for."""
        found: set[tuple[str, str]] = set()
        shape = "--format=%(refname)%00%(push:remotename)"
        for line in git(self.top, "for-each-ref", shape, "refs/heads"):
            ref, remote = line.split("\0")
            name = ref.removeprefix("refs/heads/")
            place = (remote or "origin", name)
            makers = self.makers.get(name, [])
            proven = makers or (name in self.made_here and not self.on_main)
            if (
                place in self.heads
                and self.heads[place] in self.merged
                and (self.options.all or (proven and self.covers(name)))
                and not self.is_protected(name)
                and not self.is_temporary(name)
                and not self.not_ended(self.state, makers, name)
            ):
                try:
                    log = read_log(self.common.joinpath("logs/refs/remotes", *place))
                except OSError:
                    continue
                if any(text == "update by push" for _, _, text in log):
                    found.add(place)
        return found

    def is_temporary(self, name: str) -> bool:
        return name.startswith(tuple(self.settings["temporary_prefixes"]))

    def is_protected(self, name: str) -> bool:
        return name in self.protected or name.startswith("release/")

    def loose(self, ids: set[str], stays: set[str]) -> set[str]:
        """Return the ids that are missing here or in the history of no ``stays``."""
        shape = "--batch-check=%(objectname) %(objecttype)"
        asked = "\n".join([*ids, *stays, ""])
        answer = git(self.top, "cat-file", shape, stdin=asked)
        here = {x.split()[0] for x in answer if x.endswith(" commit")}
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
                    git_folder = self.linked_git_folder(record.folder)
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
        if os.path.realpath(path) != path:
            return held("its path goes through a symbolic link")
        git_folder = self.linked_git_folder(path)
        if reason := self.not_ended(state, makers):
            return held(reason)
        if not in_use:
            return held("running processes could not be listed")
        if any(f"{x}/".startswith(f"{path}/") for x in in_use):
            return held("a process is using it")
        lines = git(path, "ls-files", "-v", "--stage", "-z")
        index = [(x[0], x.split()[1], x.partition("\t")[2]) for x in lines]
        modules = (git_folder / "modules").exists()
        if modules or any(mode == "160000" for _, mode, _ in index):
            return held("it has a submodule")

        changed, ignored = unsaved(path)
        if changed:
            return keep(f"{len(changed)} uncommitted or untracked files", fixed=True)
        if ignored:
            return keep(f"ignored files such as {ignored[0]}", fixed=True)
        for tag, _, name in index:
            if tag.islower() or (tag == "S" and os.path.lexists(f"{path}/{name}")):
                return keep(f"git was told to overlook changes in {name}", fixed=True)
        if self.lost({folder.head}):
            return keep("its commit is in nothing that stays")
        try:
            moves = [MOVED.match(x[2]) for x in read_log(git_folder / "logs" / "HEAD")]
        except OSError:
            return keep("the log of what it had checked out can't be read")
        left = self.lost({x[1] for x in moves if x and COMMIT_ID.fullmatch(x[1])})
        if left:
            return keep(f"it left commits on no branch: {', '.join(sorted(left))}")
        if not makers:
            return Verdict("ask", "no record shows Claude made it", "delete")
        return Verdict("safe", "its helper has ended and its commit stays")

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
        everything = self.options.all and self.options.helper is None
        for (remote, name), commit in self.heads.items() if everything else ():
            advice = "delete" if commit in self.merged else "keep"
            verdict = Verdict("ask", "on a server, never deleted here", advice, True)
            if self.is_protected(name):
                verdict = held("its name is protected")
            items[f"remote:{remote}/{name}@{commit}"] = verdict
        records = [
            x
            for x in self.records
            if x.session == self.session or (x.finished and not self.options.own)
        ]
        for path in self.listed_paths(records):
            items[f"path:{path}"] = keep(describe(path), fixed=True)
        return items

    def listed_paths(self, records: list[Record], needed: str = "") -> list[Path]:
        """Return what the settings' folders hold.

        Args:
            records: The helpers that ``{helper}`` stands for.
            needed: Only settings with this placeholder in them count.
        """
        found: list[Path] = []
        for text in self.settings["notes_folders"] + self.settings["temp_folders"]:
            users = [(x.id, x.session) for x in records]
            if "{helper}" not in text:
                unknown = "{session}" in text and not self.session
                skip = unknown or self.options.helper is not None
                users = [] if skip else [("", self.session)]
            for helper, session in users if needed in text else []:
                place = text.replace("{helper}", helper).replace("{session}", session)
                folder = Path(place).expanduser()
                try:
                    found += sorted(folder.iterdir())
                except FileNotFoundError:
                    continue
                except OSError:
                    found.append(folder)
        return found

    # ----- the commands -----

    def count(self, when: str, servers: str) -> None:
        """Print how many branches and folders git reports at this moment."""
        state = self.read_state()
        here = f"{len(state.branches)} local branches, {len(state.linked)} folders"
        say(f"{when}: {here}, {servers} server branches")

    def show_list(self) -> int:
        """Print every item, the counts and the server delete commands."""
        total, commands = self.settle()
        for key, verdict in self.survey().items():
            mark = ""
            if key in self.deferred:
                mark = f", deferred by {self.deferred[key]['session']}"
            say(f"{verdict.kind:4} {key}  {verdict.advice}: {verdict.reason}{mark}")
        self.count("now", total)
        show(commands)
        return 0

    def apply(self) -> int:
        """Record the deferred items, then delete what may go."""
        total, commands = self.settle()
        items = self.survey()
        self.count("before", total)
        picks = dict.fromkeys(self.options.pick)
        failed = False
        for key in [*picks, *self.options.defer]:
            verdict = items.get(key)
            reason = ""
            if verdict is None:
                reason = "no such item here"
                if key.rpartition("@")[0] in {x.rpartition("@")[0] or x for x in items}:
                    reason = "it stands on another commit now, list it again"
            elif verdict.fixed and key in picks:
                reason = f"it can't be picked: {verdict.reason}"
            if reason:
                say(f"refused {key}: {reason}")
                failed = True

        going = [x for x in picks if x in items and not items[x].fixed]
        if self.settings["delete_without_asking"]:
            going += [
                key
                for key, verdict in items.items()
                if verdict.kind == "safe"
                and key not in {*self.deferred, *picks, *self.options.defer}
            ]
        try:
            self.defer([x for x in self.options.defer if x in items])
            for key in sorted(going, key=lambda x: not x.startswith("folder:")):
                failed |= not self.delete(key, picked=key in picks)
        except (RestoreError, OSError) as error:
            say(f"nothing more is deleted, a record could not be written: {error}")
            failed = True
        self.count("after", self.ask_servers()[2])
        show(commands)
        return int(failed)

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
            if verdict.fixed or not (picked or verdict.kind == "safe"):
                say(f"left {key}: {verdict.reason}")
                return not picked
            self.write_restore(kind, name, commit)
            if folder:
                git(self.top, "worktree", "remove", name)
            else:
                ref, section = f"refs/heads/{name}", f"branch.{name}"
                git(self.top, "update-ref", "--no-deref", "-d", ref, commit)
                words = ("config", "--local", "--name-only", "-z", "--list")
                if section in {x.rpartition(".")[0] for x in git(self.top, *words)}:
                    git(self.top, "config", "--local", "--remove-section", section)
        except (OSError, CannotRunError) as error:
            say(f"failed {key}: {error}")
            return False
        say(f"deleted {key}")
        return True

    def write_restore(self, kind: str, name: str, commit: str) -> None:
        """Put the line that lets a deleted item be restored on disk."""
        line = {"time": now(), "kind": kind, "name": name, "commit": commit}
        try:
            self.notes.mkdir(exist_ok=True)
            with (self.notes / "restore.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            raise RestoreError(str(error)) from error

    def defer(self, keys: list[str]) -> None:
        """Record items to keep at their present commit."""
        for key in keys:
            commit = "" if key.startswith("path:") else key.rpartition("@")[2]
            session = self.session or "an unnamed session"
            self.deferred[key] = {"commit": commit, "time": now(), "session": session}
        if keys:
            self.notes.mkdir(exist_ok=True)
            fresh = self.notes / f"deferred.{os.getpid()}"
            fresh.write_text(json.dumps(self.deferred, indent=1), encoding="utf-8")
            fresh.replace(self.notes / "deferred.json")
            say(f"deferred: {', '.join(keys)}")

    def check(self) -> int:
        """Print what a session or one helper left; return 1 if there is anything."""
        state, helper = self.state, self.options.helper
        if helper is None and not self.session:
            raise CannotRunError("there is no session id and no --helper")
        records = [x for x in self.records if helper or x.session == self.session]
        found: dict[str, str] = {}
        handed: set[str] = set()
        folders = [state.linked[x.folder] for x in records if x.folder in state.linked]
        for folder in folders if helper else [state.own]:
            if helper:
                handed |= {folder.key, f"branch:{folder.branch}@{folder.head}"}
            changed, _ = unsaved(folder.path)
            if changed:
                names = ", ".join(changed[:3])
                step = f"commit or remove {len(changed)} files, such as {names}"
                found[f"files:{folder.path}"] = step
        if not helper:
            own, sent = state.own, set()
            for (_, name), commit in state.tracking.items():
                if not self.is_temporary(name):
                    sent.add(commit)
            if own.head.strip("0") and self.loose({own.head}, sent):
                key = state.key(own.branch) if own.branch else own.key
                found[key] = "its commits are on no server branch, push them"
            for name in sorted(self.made_here - {own.branch}):
                found[state.key(name)] = pick(state.key(name))
        for record in records:
            wait = ""
            if not record.finished:
                wait = f"helper {record.id} is still running, wait for it or stop it"
            if record.folder in state.linked:
                key = state.linked[record.folder].key
                found[key] = wait or pick(key)
            for name, makers in self.makers.items():
                if record in makers:
                    key = state.key(name)
                    by_hand = f"git branch -d {shlex.quote(name)}"
                    found[key] = by_hand if helper else wait or pick(key)
        for path in self.listed_paths(records, "{helper}" if helper else "{session}"):
            found[f"path:{path}"] = "delete or move it"

        left = False
        for key, step in found.items():
            if key in handed:
                say(f"{key}: handed to the parent")
            elif key in self.deferred:
                say(f"{key}: deferred by {self.deferred[key]['session']}")
            else:
                left = True
                say(f"{key}: {step}")
        return int(left)


def pick(key: str) -> str:
    """Return the command that deletes one item."""
    return f"leftovers.py apply --pick {shlex.quote(key)}"


def show(commands: list[str]) -> None:
    """Print the commands that delete merged branches on the servers."""
    if commands:
        say("these branches were merged, so they can go from their server with:")
    for command in commands:
        say(command)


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
