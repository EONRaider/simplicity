"""Tests for leftovers.py, the cleanup skill's branch and folder helper.

Every test runs the script as a subprocess against a throwaway repository, a
throwaway bare repository standing in for the server, and a throwaway HOME.
``gh`` is a small fake that answers the way the real program does for the one
call the script makes. ``git`` is the real program behind a wrapper that logs
each call and can run a hook first, so a test can change something between the
moment the script judges an item and the moment it deletes it.

Commits on the server's ``main`` form the line ``base - merged - main``. The
user's checkout sits on ``base``, so what the server confirms and what the
checked-out branch holds stay two separate facts.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import typing
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "leftovers.py"
SESSION = "11111111-2222-3333-4444-555555555555"
OTHER_SESSION = "99999999-8888-7777-6666-555555555555"
FIRST, SECOND, CONTROL = "a81c0de1", "a82c0de2", "a80c0de0"
LONG_AGO = 1_577_836_800
HOUR = 3600
NO_COMMIT = "0" * 40
BUILD_OUTPUT = [
    "target",
    "node_modules",
    ".venv",
    "dist",
    "build",
    ".next",
    ".turbo",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
]
TOOLS = [
    "sh",
    "lsof",
    "ps",
    "du",
    "sed",
    "cat",
    "uname",
    "basename",
    "dirname",
    "env",
    "sleep",
]

GIT_WRAPPER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKES/git.log"
if [ -x "$FAKES/before-git" ]; then "$FAKES/before-git" "$@" || exit 1; fi
exec '{git}' "$@"
"""
GH_FAKE = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKES/gh.log"
if [ -f "$FAKES/gh-fails" ]; then echo 'HTTP 503: no answer' >&2; exit 1; fi
if [ "$1 $2" != 'pr list' ]; then echo 'unknown command' >&2; exit 1; fi
shift 2
while [ $# -gt 1 ]; do
  case "$1" in
    --state) state=$2 ;; --base) base=$2 ;; --json) fields=$2 ;; --limit) ;;
    *) echo "unknown flag: $1" >&2; exit 1 ;;
  esac
  shift 2
done
if [ "$fields" != number,headRefName,headRefOid,isCrossRepository ]; then exit 1; fi
answer="$FAKES/$state-$base.json"
if [ -f "$answer" ]; then cat "$answer"; else echo '[]'; fi
"""

Json = dict[str, typing.Any]


@dataclass(frozen=True)
class Done:
    """What one run of the script printed and returned."""

    code: int
    out: str
    err: str
    root: str

    @property
    def text(self) -> str:
        return self.out + self.err

    def plain(self, text: str) -> str:
        """Drop the test's own folder, whose name could hold any word."""
        return text.replace(self.root, "")

    def naming(self, *words: str) -> list[str]:
        """Return the printed lines that hold every one of ``words``."""
        lines, wanted = (
            self.plain(self.text).splitlines(),
            [self.plain(x) for x in words],
        )
        return [x for x in lines if all(word in x for word in wanted)]

    def item(self, key: str) -> tuple[str, str]:
        """Return an item's class and what is said about it, both empty if unlisted."""
        shape = re.compile(rf"\W*(safe|ask|held)\b(.*?){re.escape(key)}(?![\w/.-])(.*)")
        found = [m for x in self.out.splitlines() if (m := shape.match(x))]
        assert len(found) <= 1, f"{key} is listed {len(found)} times:\n{self.out}"
        return (
            (found[0][1], self.plain(found[0][2] + found[0][3])) if found else ("", "")
        )

    def kind(self, key: str) -> str:
        """Return the class on the item's line."""
        return self.item(key)[0]

    def line(self, key: str) -> str:
        """Return what the item's line says besides its key."""
        return self.item(key)[1]

    def every_key(self) -> list[str]:
        """Return the key each printed line starts its item with."""
        shape = r"(?:branch|folder|files|remote):.*?@[0-9a-f]{40,64}|path:/\S*[^\s:]"
        return [m[0] for x in self.out.splitlines() if (m := re.search(shape, x))]


@dataclass(frozen=True)
class Helper:
    """A helper's id, folder, first branch and the commit both stand on."""

    id: str
    folder: Path
    branch: str
    head: str

    @property
    def branch_key(self) -> str:
        return f"branch:{self.branch}@{self.head}"

    @property
    def folder_key(self) -> str:
        return f"folder:{self.folder}@{self.head}"


class World:
    """A throwaway repository, its server, a home folder and the fakes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = root / "demo repo"
        self.server = root / "server.git"
        self.home = root / "home"
        self.fakes = root / "fakes"
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.fakes / "bin"),
            "FAKES": str(self.fakes),
            "LANG": "C.UTF-8",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(root),
            "GIT_TERMINAL_PROMPT": "0",
        }
        for who in ("AUTHOR", "COMMITTER"):
            self.env[f"GIT_{who}_NAME"] = "Demo"
            self.env[f"GIT_{who}_EMAIL"] = "demo@example.com"

    def git(
        self, *args: str, at: Path | None = None, when: int = LONG_AGO, ok: bool = True
    ) -> str:
        """Run the real git, with its log entries dated ``when``."""
        date = f"@{when} +0000"
        done = subprocess.run(
            [REAL_GIT, *args],
            cwd=at or self.repo,
            env=self.env | {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0 or not ok, f"git {args}: {done.stderr}"
        return done.stdout.strip()

    def commit(self, name: str, parent: str = "", tree: str = "work^{tree}") -> str:
        """Make a commit that no ref holds; its files differ from main's."""
        parent = parent or self.id("merged")
        return self.git("commit-tree", "-p", parent, "-m", name, tree)

    def id(self, name: str) -> str:
        """Return the commit id of one of the tagged starting points."""
        return self.git("rev-parse", f"refs/start/{name}^{{commit}}")

    def record(
        self, helper: str, session: str = OTHER_SESSION, **fields: object
    ) -> Path:
        """Write a helper's record under the throwaway home."""
        folder = self.home / ".claude" / "projects" / "demo" / session / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"agent-{helper}.meta.json"
        path.write_text(json.dumps(fields))
        return path

    def helper(
        self,
        helper: str = FIRST,
        head: str = "",
        *,
        session: str = OTHER_SESSION,
        folder: bool = False,
        finished: object = True,
        when: int = LONG_AGO,
    ) -> Helper:
        """Make what a helper leaves behind: a branch, and its folder if asked."""
        head = head or self.id("merged")
        branch = f"worktree-agent-{helper}"
        path = self.repo / ".claude" / "worktrees" / f"agent-{helper}"
        if folder:
            self.git("worktree", "add", "-q", "-b", branch, str(path), head, when=when)
        else:
            self.git("branch", "--no-track", branch, head, when=when)
        names = {"worktreePath": str(path), "worktreeBranch": branch}
        self.record(helper, session, finished=finished, **names)
        self.age()
        return Helper(helper, path, branch, head)

    def own_tree(self, name: str = "desk", head: str = "") -> Path:
        """Make a linked folder for the calling session to work in."""
        path = self.root / name
        head = head or self.id("merged")
        self.git("worktree", "add", "-q", "-b", f"topic/{name}", str(path), head)
        return path

    def age(self, when: float = LONG_AGO) -> None:
        """Set git's own files for every folder and branch to an old time."""
        git = self.repo / ".git"
        found = [
            *git.glob("worktrees/*/HEAD"),
            *git.glob("worktrees/*/index"),
            *git.glob("worktrees/*/logs/HEAD"),
            *(p for p in git.glob("logs/refs/heads/**/*") if p.is_file()),
        ]
        for path in found:
            os.utime(path, (when, when))

    def settings(self, raw: str = "", **values: object) -> None:
        """Write the settings file into the main checkout."""
        path = self.repo / ".claude" / "simplicity-cleanup.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(raw or json.dumps(values))

    def make(self, folder: Path, *names: str, start: str = "") -> None:
        """Make branches in a folder, then go back to what it was on."""
        back = self.git("branch", "--show-current", at=folder)
        for name in names:
            self.git(
                "checkout", "-q", "-b", name, *([start] if start else []), at=folder
            )
        self.git("checkout", "-q", back, at=folder)
        self.age()

    def commit_with(self, name: str, *paths: str, link: str = "") -> str:
        """Make a commit on ``merged`` that adds files, and a submodule if asked."""
        index = {**self.env, "GIT_INDEX_FILE": str(self.root / "index")}
        blob = self.git("rev-parse", "work:work.txt")
        entries = [f"100644 {blob}\t{x}" for x in paths]
        entries += [f"160000 {self.id('base')}\t{link}"] if link else []

        def step(*words: str) -> str:
            return subprocess.check_output(
                [REAL_GIT, *words],
                cwd=self.repo,
                env=index,
                input="\n".join(entries),
                text=True,
            ).strip()

        step("read-tree", self.id("merged"))
        step("update-index", "--add", "--index-info")
        return self.commit(name, tree=step("write-tree"))

    def key(self, folder: Path) -> str:
        """Return a folder's key at the commit it stands on now."""
        return f"folder:{folder}@{self.git('rev-parse', 'HEAD', at=folder)}"

    def put(self, branch: str, commit: str, server: Path | None = None) -> None:
        """Set a branch on the server without this clone's refs noticing.

        Git also moves its own copy when the address is written as a remote's is.
        """
        where = f"{server or self.server}/."
        self.git("push", "-q", "-f", where, f"{commit}:refs/heads/{branch}")

    def pulls(self, *pulls: Json, base: str = "main") -> None:
        """Set the pull requests merged into ``base`` that the fake ``gh`` knows."""
        (self.fakes / f"merged-{base}.json").write_text(json.dumps(pulls))

    def watch_git(self) -> None:
        """Put the logging wrapper in front of git for the script's own calls."""
        path = self.fakes / "bin" / "git"
        path.unlink()
        path.write_text(GIT_WRAPPER.format(git=REAL_GIT))
        path.chmod(0o755)

    def before_git(self, script: str) -> None:
        """Run a shell script before each git call the product makes."""
        self.watch_git()
        path = self.fakes / "before-git"
        path.write_text(f"#!/bin/sh\nPATH=/usr/bin:/bin\ngit='{REAL_GIT}'\n{script}\n")
        path.chmod(0o755)

    def run(
        self,
        *args: str,
        at: Path | None = None,
        session: str = SESSION,
        under: Sequence[str] = (),
        **env: str,
    ) -> Done:
        """Run the script the way the skill does, ``under`` another program if given."""
        assert SCRIPT.is_file(), f"{SCRIPT} is missing"
        done = subprocess.run(
            [*under, sys.executable, str(SCRIPT), *args],
            cwd=at or self.repo,
            env=self.env | {"CLAUDE_CODE_SESSION_ID": session} | env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert "Traceback" not in done.stderr, done.stderr
        return Done(done.returncode, done.stdout, done.stderr, str(self.root))

    def notes(self) -> set[str]:
        """Return what ``list`` says besides its items, numbers blanked out."""
        done = self.run("list")
        lines = done.plain(done.text).splitlines()
        lines = [x for x in lines if not re.match("safe|ask|held", x)]
        return {re.sub(r"\d+", "#", x) for x in lines if x.strip()}

    def branches(self, where: Path | None = None) -> dict[str, str]:
        """Return each branch and its commit, here or on the server."""
        shape = "--format=%(refname:lstrip=2) %(objectname)"
        lines = self.git("for-each-ref", shape, "refs/heads", at=where).splitlines()
        return dict(typing.cast("tuple[str, str]", x.split(" ")) for x in lines)

    def holds(self, key: str) -> bool:
        """Say whether the branch or folder a key names still exists."""
        kind, _, rest = key.partition(":")
        name, _, commit = rest.rpartition("@")
        if kind == "folder":
            return (Path(name) / ".git").is_file()
        return self.branches().get(name) == commit

    def files(self) -> dict[str, tuple[int, bytes]]:
        """Return every file with its time and bytes, the fakes' logs left out."""
        return {
            str(path.relative_to(self.root)): (
                path.stat().st_mtime_ns,
                path.read_bytes(),
            )
            for path in self.root.rglob("*")
            if path.is_file() and self.fakes not in path.parents
        }

    def deferred(self) -> list[Json]:
        """Return the lines of the deferred items, in order."""
        log = self.repo / ".git" / "simplicity" / "deferred.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return [json.loads(x) for x in lines]

    def calls(self, program: str) -> list[str]:
        """Return the logged calls of ``git`` or ``gh``."""
        log = self.fakes / f"{program}.log"
        return log.read_text().splitlines() if log.exists() else []


REAL_GIT = shutil.which("git") or "git"


def pull(head: str, *, fork: bool = False) -> Json:
    """Build a merged pull request as ``gh`` knows it."""
    return {
        "number": 7,
        "headRefName": f"worktree-agent-{FIRST}",
        "headRefOid": head,
        "isCrossRepository": fork,
    }


def build(root: Path, *shape: str) -> World:
    """Build the starting repository, server and fakes."""
    w = World(root)
    for folder in (w.repo, w.home, w.fakes / "bin"):
        folder.mkdir(parents=True)
    ignored = [f"{name}/" for name in BUILD_OUTPUT]
    (w.repo / ".gitignore").write_text("\n".join([*ignored, ".env", ".claude/", ""]))
    (w.repo / "tracked.txt").write_text("one\n")
    w.git("init", "-q", "--template=", "-b", "main", *shape)
    w.git("add", ".")
    w.git("commit", "-q", "-m", "base")
    w.git("update-ref", "refs/start/base", "HEAD")
    for name in ("merged", "main"):
        w.git("commit", "-q", "--allow-empty", "-m", name)
        w.git("update-ref", f"refs/start/{name}", "HEAD")
    (w.repo / "work.txt").write_text("work\n")
    w.git("add", ".")
    w.git("tag", "work", w.git("commit-tree", "-m", "work", w.git("write-tree")))
    bare = ("--template=", "--bare", "-b", "main", *shape)
    w.git("init", "-q", *bare, str(w.server))
    for top in (w.repo, w.server):
        w.git("config", "core.fsync", "none", at=top)
    w.git("remote", "add", "origin", str(w.server))
    w.git("push", "-q", "origin", "main")
    w.git("remote", "set-head", "origin", "main")
    w.git("reset", "-q", "--hard", "refs/start/base")

    tools = w.fakes / "bin"
    for tool in TOOLS:
        if found := shutil.which(tool):
            (tools / tool).symlink_to(found)
    (tools / "git").symlink_to(REAL_GIT)
    (tools / "gh").write_text(GH_FAKE)
    (tools / "gh").chmod(0o755)
    return w


@pytest.fixture(scope="session")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the starting state once."""
    return build(tmp_path_factory.mktemp("template")).root


@pytest.fixture
def w(template: Path, tmp_path: Path) -> World:
    """Give each test its own copy of the starting state."""
    root = tmp_path / "w"
    shutil.copytree(template, root, symlinks=True)
    config = root / "demo repo" / ".git" / "config"
    config.write_text(config.read_text().replace(str(template), str(root)))
    return World(root)


@pytest.fixture
def armed(w: World) -> World:
    """Turn the setting on and add a control branch that must be deleted."""
    w.settings(delete_without_asking=True)
    w.helper(CONTROL)
    return w


@pytest.fixture
def busy() -> Iterator[Callable[..., None]]:
    """Start processes that live until the test ends."""
    started: list[subprocess.Popen[bytes]] = []

    def start(**where: typing.Any) -> None:
        started.append(subprocess.Popen(["sleep", "120"], **where))

    yield start
    for process in started:
        process.kill()
        process.wait()


@pytest.fixture
def blind(w: World) -> list[str]:
    """Return what to run the script under so that it can't list processes."""
    (w.fakes / "bin" / "lsof").unlink(missing_ok=True)
    if sys.platform == "darwin":
        return []
    apart = [shutil.which("unshare") or "unshare", "--user", "--map-root-user"]
    hide = f'{shutil.which("mount")} -t tmpfs none /proc && exec "$@"'
    under = [*apart, "--mount", "/bin/sh", "-c", hide, "sh"]
    try:
        subprocess.run([*under, "/bin/true"], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("this machine does not let a test hide its processes")
    return under


def assert_kept(w: World, key: str, *kinds: str, args: tuple[str, ...] = ()) -> None:
    """Check an item's class, and that ``apply`` leaves it while it works."""
    listed = w.run("list", *args)
    assert listed.kind(key) in kinds, f"{key} should be {kinds}:\n{listed.text}"
    done = w.run("apply", *args)
    assert done.code == 0, done.text
    assert w.holds(key), f"{key} was deleted:\n{done.text}"
    control = f"worktree-agent-{CONTROL}"
    assert control not in w.branches(), f"nothing was deleted at all:\n{done.text}"


def assert_all_kept(w: World, keys: dict[str, str], kind: str) -> Done:
    """Check that one run gives every item a class and leaves them all."""
    listed = w.run("list")
    found = {case: listed.kind(key) for case, key in keys.items()}
    assert found == dict.fromkeys(keys, kind), listed.text
    done = w.run("apply")
    assert done.code == 0, done.text
    assert [case for case, key in keys.items() if not w.holds(key)] == [], done.text
    control = f"worktree-agent-{CONTROL}"
    assert control not in w.branches(), f"nothing was deleted at all:\n{done.text}"
    return listed


def folders(w: World, cases: Sequence[str], head: str = "") -> dict[str, Path]:
    """Make one ended helper's folder per case."""
    made = {x: w.helper(f"c{n}", head, folder=True) for n, x in enumerate(cases)}
    return {case: helper.folder for case, helper in made.items()}


def git_folder(w: World, folder: Path) -> Path:
    """Return the folder git keeps about a linked folder."""
    return w.repo / ".git" / "worktrees" / folder.name


def refused(w: World, key: str) -> Done:
    """Pick an item, and check it is refused, named and still there."""
    done = w.run("apply", "--all", "--pick", key)
    assert done.code == 1, done.text
    assert done.naming(key), f"{key} is not named:\n{done.text}"
    assert w.holds(key), f"{key} was deleted:\n{done.text}"
    return done


# ---------- the fakes ----------


def test_fake_gh_answers_only_for_the_asked_base_and_state(w: World) -> None:
    w.pulls(pull("aaa"), base="next")
    fields = "number,headRefName,headRefOid,isCrossRepository"

    def ask(*words: str) -> str:
        command = [str(w.fakes / "bin" / "gh"), "pr", "list", "--json", fields]
        return subprocess.check_output([*command, *words], env=w.env, text=True)

    assert json.loads(ask("--state", "merged", "--base", "next")) == [pull("aaa")]
    assert json.loads(ask("--state", "merged", "--base", "main")) == []
    assert json.loads(ask("--state", "open", "--base", "next")) == []


def test_put_moves_only_the_server(w: World) -> None:
    refs = w.git("for-each-ref")
    w.put("main", w.id("base"))
    w.put("new", w.id("base"))
    assert w.branches(w.server) == dict.fromkeys(("main", "new"), w.id("base"))
    assert w.git("for-each-ref") == refs


# ---------- what is safe ----------


def test_ended_helpers_folder_and_all_its_branches_go(armed: World) -> None:
    helper = armed.helper(folder=True)
    armed.git("checkout", "-q", "-b", "extra", at=helper.folder)
    armed.age()
    listed = armed.run("list")
    assert listed.kind(helper.folder_key) == "safe"
    assert listed.kind(helper.branch_key) == "safe"
    done = armed.run("apply")
    assert done.code == 0, done.text
    assert not helper.folder.exists()
    assert str(helper.folder) not in armed.git("worktree", "list")
    assert set(armed.branches()) == {"main"}


@pytest.mark.parametrize("stays", ["server-main", "server-branch", "second-server"])
def test_branch_whose_commit_a_server_holds_goes(w: World, stays: str) -> None:
    w.settings(delete_without_asking=True)
    commit = w.commit("work")
    if stays == "server-main":
        commit = w.id("main")
    elif stays == "server-branch":
        w.put("kept", w.commit("later", commit))
    else:
        backup = w.root / "backup.git"
        w.git("init", "-q", "--bare", str(backup))
        w.git("remote", "add", "backup", str(backup))
        w.put("kept", commit, backup)
    helper = w.helper(head=commit)
    assert w.run("list").kind(helper.branch_key) == "safe"
    assert w.run("apply").code == 0
    assert not w.holds(helper.branch_key)


def test_branch_held_by_the_sessions_checked_out_branch_goes(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.git("checkout", "-q", "-b", "mine", armed.commit("later", helper.head))
    assert armed.run("apply").code == 0
    assert not armed.holds(helper.branch_key)
    assert "mine" in armed.branches()


def test_only_the_sessions_own_folders_branch_vouches(w: World) -> None:
    w.settings(delete_without_asking=True)
    here = w.helper(FIRST, w.commit("here"))
    there = w.helper(SECOND, w.commit("there"))
    desk = w.own_tree("desk", here.head)
    w.git("checkout", "-q", "-b", "mine", there.head)
    assert w.run("apply", at=desk).code == 0
    assert not w.holds(here.branch_key)
    assert w.holds(there.branch_key)


def test_sessions_detached_commit_does_not_vouch(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.git("checkout", "-q", "--detach", helper.head)
    assert_kept(armed, helper.branch_key, "ask")


def test_what_stays_is_read_once_for_the_whole_run(w: World) -> None:
    w.settings(delete_without_asking=True)
    commit = w.commit("work")
    first, second = w.helper(FIRST, commit), w.helper(SECOND, commit)
    w.put("kept", commit)
    drop = f"--git-dir='{w.server}' update-ref -d refs/heads/kept"
    w.before_git(f'case "$*" in *update-ref*) "$git" {drop};; esac')
    assert w.run("apply").code == 0
    assert set(w.branches(w.server)) == {"main"}
    assert not {first.branch, second.branch} & set(w.branches())


def test_branch_merged_by_a_pull_request_at_its_commit_goes(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.pulls(pull(helper.head))
    assert armed.run("list").kind(helper.branch_key) == "safe"
    assert armed.run("apply").code == 0
    assert not armed.holds(helper.branch_key)


def test_folder_on_a_confirmed_commit_with_no_branch_goes(armed: World) -> None:
    helper = armed.helper(folder=True)
    armed.git("checkout", "-q", "--detach", at=helper.folder)
    armed.age()
    assert armed.run("apply").code == 0
    assert not helper.folder.exists()


def test_build_output_and_absent_sparse_files_do_not_keep_a_folder(
    armed: World,
) -> None:
    helper = armed.helper(folder=True)
    for name in BUILD_OUTPUT:
        (helper.folder / name).mkdir(parents=True)
        (helper.folder / name / "made").write_text("output")
    for name in OUTPUT_FILES:
        (helper.folder / name).parent.mkdir(parents=True, exist_ok=True)
        (helper.folder / name).write_text("output")
    armed.git("update-index", "--skip-worktree", "tracked.txt", at=helper.folder)
    (helper.folder / "tracked.txt").unlink()
    armed.age()
    assert armed.run("list").kind(helper.folder_key) == "safe"
    assert armed.run("apply").code == 0
    assert not helper.folder.exists()


# ---------- a branch that would lose something ----------


def test_unmerged_branch_is_asked(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    assert_kept(armed, helper.branch_key, "ask")
    assert "keep" in armed.run("list").line(helper.branch_key)


@pytest.mark.parametrize("second", ["same-commit", "later-commit"])
def test_two_ended_helpers_never_vouch_for_each_other(
    armed: World, second: str
) -> None:
    first = armed.helper(FIRST, armed.commit("work"))
    later = armed.commit("later", first.head)
    other = armed.helper(SECOND, first.head if second == "same-commit" else later)
    assert armed.run("list").kind(other.branch_key) == "ask"
    assert_kept(armed, first.branch_key, "ask")
    assert armed.holds(other.branch_key)


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param("refs/heads/mine", id="local-branch"),
        pytest.param("refs/tags/v1", id="tag"),
        pytest.param("refs/remotes/origin/gone", id="stale-server-ref"),
    ],
)
def test_ref_that_no_server_confirms_does_not_count(armed: World, ref: str) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.git("update-ref", ref, helper.head)
    assert_kept(armed, helper.branch_key, "ask")


def test_server_branch_under_a_temporary_prefix_does_not_count(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.put("tmp/copy", helper.head)
    armed.settings(delete_without_asking=True, temporary_prefixes=["tmp/"])
    assert_kept(armed, helper.branch_key, "ask")


def test_server_commit_missing_here_does_not_count(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    clone = armed.root / "clone"
    armed.put("shared", helper.head)
    armed.git("clone", "-q", "-b", "shared", str(armed.server), str(clone))
    armed.git("commit", "-q", "--allow-empty", "-m", "newer", at=clone)
    armed.git("push", "-q", "origin", "shared", at=clone)
    assert_kept(armed, helper.branch_key, "ask")


@pytest.mark.parametrize("fault", ["another-commit", "from-a-fork", "another-base"])
def test_pull_request_that_does_not_fit_does_not_count(
    armed: World, fault: str
) -> None:
    helper = armed.helper(head=armed.commit("work"))
    if fault == "another-commit":
        armed.pulls(pull(armed.commit("earlier")))
    elif fault == "from-a-fork":
        armed.pulls(pull(helper.head, fork=True))
    else:
        armed.pulls(pull(helper.head), base="next")
    assert_kept(armed, helper.branch_key, "ask")


def test_same_files_on_the_server_do_not_count(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.put("main", armed.commit("squash", armed.id("main")))
    assert_kept(armed, helper.branch_key, "ask")


@pytest.mark.parametrize("at", ["main-checkout", "linked-folder"])
def test_remote_that_is_this_repository_vouches_for_nothing(w: World, at: str) -> None:
    helper = w.helper(head=w.commit("work"))
    where = w.own_tree() if at == "linked-folder" else w.repo
    w.git("worktree", "add", "-q", "--detach", str(w.root / "yours"))
    (w.root / "link").symlink_to(w.repo)
    w.git("config", f"url.{w.repo}.insteadOf", "self:demo")
    addresses = {
        "dot": ".",
        "path": str(w.repo),
        "git-folder": str(w.repo / ".git"),
        "file-form": f"file://{w.repo}",
        "file-form-encoded": f"file://{w.repo}".replace(" ", "%20"),
        "another-folder": str(w.root / "yours"),
        "relative": "../demo repo",
        "link": str(w.root / "link"),
        "renamed-by-a-setting": "self:demo",
    }
    for name, address in addresses.items():
        w.git("remote", "add", f"to-{name}", address)
    listed = w.run("list", "--all", at=where)
    assert listed.kind(helper.branch_key) == "ask", listed.text
    named = {x for x in addresses if listed.naming(f"to-{x}")}
    assert named == set(addresses), "each remote that is skipped should be named"
    assert not [x for x in listed.every_key() if x.startswith("remote:to-")]
    w.settings(delete_without_asking=True)
    assert w.run("apply", at=where).code == 0
    assert w.holds(helper.branch_key)


def test_repository_with_no_server_confirms_nothing(w: World) -> None:
    w.settings(delete_without_asking=True)
    helper, control = w.helper(FIRST), w.helper(CONTROL, w.id("base"))
    w.git("remote", "remove", "origin")
    assert w.run("list").kind(helper.branch_key) == "ask"
    assert w.run("apply").code == 0
    assert w.holds(helper.branch_key)
    assert not w.holds(control.branch_key)


@pytest.mark.parametrize("fault", ["absent", "fails", "garbage"])
def test_without_gh_the_pull_request_does_not_count(armed: World, fault: str) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.pulls(pull(helper.head))
    healthy = armed.notes()
    if fault == "absent":
        (armed.fakes / "bin" / "gh").unlink()
    elif fault == "fails":
        (armed.fakes / "gh-fails").touch()
    else:
        (armed.fakes / "merged-main.json").write_text("<html>")
    said = [x for x in armed.notes() - healthy if re.search(r"\bgh\b", x)]
    assert said, "one line should say gh gave no answer"
    assert_kept(armed, helper.branch_key, "ask")


def test_without_a_server_only_the_checked_out_branch_counts(w: World) -> None:
    w.settings(delete_without_asking=True)
    merged = w.helper(FIRST)
    held = w.helper(SECOND, w.id("base"))
    shutil.move(w.server, w.root / "away")
    listed = w.run("list")
    assert listed.kind(merged.branch_key) == "ask"
    assert w.run("apply").code == 0
    assert w.holds(merged.branch_key)
    assert not w.holds(held.branch_key)


def test_missing_server_and_missing_gh_are_told_apart(w: World) -> None:
    healthy = w.notes()
    (w.fakes / "gh-fails").touch()
    no_gh = w.notes() - healthy
    (w.fakes / "gh-fails").unlink()
    shutil.move(w.server, w.root / "away")
    no_server = w.notes() - healthy
    assert no_gh
    assert no_server
    assert not no_gh & no_server


@pytest.mark.parametrize("where", ["main-checkout", "another-folder"])
def test_branch_checked_out_elsewhere_is_kept(armed: World, where: str) -> None:
    helper = armed.helper()
    if where == "main-checkout":
        armed.git("checkout", "-q", helper.branch)
    else:
        path = str(armed.root / "elsewhere")
        armed.git("worktree", "add", "-q", path, helper.branch)
    armed.age()
    assert_kept(armed, helper.branch_key, "ask", "held")


def test_branch_being_rebased_is_kept(armed: World) -> None:
    helper = armed.helper()
    path = armed.root / "elsewhere"
    armed.git("worktree", "add", "-q", str(path), helper.branch)
    base = armed.id("base")
    armed.git("rebase", "-q", "-f", "-x", "false", base, at=path, ok=False)
    armed.age()
    assert armed.git("branch", "--show-current", at=path) == ""
    assert_kept(armed, helper.branch_key, "ask", "held")


@pytest.mark.parametrize("way", ["apply", "stack"])
def test_branch_a_rebase_will_write_is_kept(armed: World, way: str) -> None:
    helper = armed.helper(head=armed.id("main"))
    path = armed.root / "elsewhere"
    top = armed.commit("top", helper.head)
    armed.git("worktree", "add", "-q", "-b", "top", str(path), top)
    state = git_folder(armed, path)
    if way == "stack":
        words = ("-q", "-f", "--update-refs", "-x", "false", armed.id("merged"))
        armed.git("rebase", *words, at=path, ok=False)
        assert helper.branch in (state / "rebase-merge" / "update-refs").read_text()
    else:
        (state / "rebase-apply").mkdir()
        name = f"refs/heads/{helper.branch}\n"
        (state / "rebase-apply" / "head-name").write_text(name)
    armed.age()
    assert_kept(armed, helper.branch_key, "ask", "held")


def test_branch_behind_another_name_is_not_deleted(armed: World) -> None:
    helper = armed.helper()
    armed.git("branch", "mine", helper.head)
    alias = f"refs/heads/{helper.branch}"
    armed.git("symbolic-ref", alias, "refs/heads/mine")
    armed.age()
    done = armed.run("apply", "--pick", helper.branch_key)
    assert armed.branches().get("mine") == helper.head, done.text
    assert f"worktree-agent-{CONTROL}" not in armed.branches()


def test_branch_being_bisected_is_kept(armed: World) -> None:
    helper = armed.helper(head=armed.id("main"))
    armed.git("checkout", "-q", helper.branch)
    armed.git("bisect", "start", helper.branch, armed.id("base"))
    armed.age()
    assert armed.git("branch", "--show-current") == ""
    assert_kept(armed, helper.branch_key, "ask", "held")


@pytest.mark.parametrize("release", ["release", "release/1.0"])
def test_protected_names_are_never_deleted_or_offered(
    armed: World, release: str
) -> None:
    armed.git("checkout", "-q", "-b", "desk")
    built_in = ["master", "develop", "dev", "staging", "production"]
    names = [*built_in, release, "keep-me"]
    armed.settings(delete_without_asking=True, protected_branches=["keep-me"])
    helper = armed.helper(folder=True)
    armed.make(helper.folder, *names, "mainline")
    listed = armed.run("list", "--all")
    keys = [f"branch:{x}@{armed.id('merged')}" for x in names]
    keys.append(f"branch:main@{armed.id('base')}")
    assert {listed.kind(key) for key in keys} <= {"", "held"}, listed.text
    picks = [word for key in keys for word in ("--pick", key)]
    done = armed.run("apply", *picks)
    assert set(armed.branches()) == {*names, "main", "desk"}, done.text


@pytest.mark.parametrize("known", ["here", "on-the-server-only"])
def test_default_branch_is_protected_whatever_its_name(
    armed: World, known: str
) -> None:
    armed.put("trunk", armed.id("main"))
    armed.git("symbolic-ref", "HEAD", "refs/heads/trunk", at=armed.server)
    armed.git("remote", "set-head", "origin", "--delete")
    if known == "here":
        armed.git("fetch", "-q", "origin")
        armed.git("remote", "set-head", "origin", "trunk")
    helper = armed.helper(folder=True)
    armed.make(helper.folder, "trunk")
    done = armed.run("apply", "--pick", f"branch:trunk@{helper.head}")
    assert "trunk" in armed.branches(), done.text
    assert f"worktree-agent-{CONTROL}" not in armed.branches()


# ---------- who made it ----------


@pytest.mark.parametrize(
    ("gap", "made"),
    [
        pytest.param(0, True, id="same-second"),
        pytest.param(2, True, id="two-seconds"),
        pytest.param(3, False, id="three-seconds"),
        pytest.param(HOUR, False, id="switched-to-an-hour-later"),
        pytest.param(-HOUR, False, id="made-again-an-hour-later"),
    ],
)
def test_branch_is_the_helpers_only_if_made_at_the_checkout(
    armed: World, gap: int, made: bool
) -> None:
    helper = armed.helper(folder=True)
    armed.git("branch", "side", helper.head)
    armed.git("checkout", "-q", "side", at=helper.folder, when=LONG_AGO + gap)
    armed.git("checkout", "-q", helper.branch, at=helper.folder, when=LONG_AGO + gap)
    armed.age()
    listed = armed.run("list")
    assert listed.kind(f"branch:side@{helper.head}") == ("safe" if made else "")
    assert armed.run("apply").code == 0
    assert ("side" not in armed.branches()) == made


def test_users_branch_stays_and_is_asked_only_with_all(armed: World) -> None:
    armed.git("branch", "mine", armed.id("merged"))
    key = f"branch:mine@{armed.id('merged')}"
    assert armed.run("list").kind(key) == ""
    assert_kept(armed, key, "ask", args=("--all",))


def test_branch_without_a_log_is_not_the_helpers(armed: World) -> None:
    helper = armed.helper(folder=True)
    armed.git("checkout", "-q", "-b", "side", at=helper.folder)
    armed.git("checkout", "-q", helper.branch, at=helper.folder)
    (armed.repo / ".git" / "logs" / "refs" / "heads" / "side").unlink()
    armed.age()
    assert_kept(armed, f"branch:side@{helper.head}", "ask", args=("--all",))


@pytest.mark.parametrize("folder", [False, True], ids=["branch", "folder"])
def test_helper_like_name_without_a_record_is_not_proof(
    armed: World, folder: bool
) -> None:
    helper = armed.helper(folder=folder)
    next(armed.home.rglob(f"agent-{FIRST}.meta.json")).unlink()
    key = helper.folder_key if folder else helper.branch_key
    assert_kept(armed, key, "ask", args=("--all",))
    assert armed.holds(helper.branch_key)


@pytest.mark.parametrize("at", ["main-checkout", "linked-folder"])
def test_branch_the_session_made(armed: World, at: str) -> None:
    linked = at == "linked-folder"
    where = armed.own_tree() if linked else armed.repo
    armed.settings(delete_without_asking=True)
    back = armed.git("branch", "--show-current", at=where)
    armed.git("checkout", "-q", "-b", "side", armed.id("merged"), at=where)
    armed.git("checkout", "-q", back, at=where)
    armed.age()
    key = f"branch:side@{armed.id('merged')}"
    for scope in ((), ("--own",)):
        listed = armed.run("list", *scope, at=where)
        assert listed.kind(key) == ("safe" if linked else "ask"), scope
    assert armed.run("apply", at=where).code == 0
    assert armed.holds(key) != linked
    assert back in armed.branches()


def test_records_are_found_in_nested_folders(w: World) -> None:
    helper = w.helper()
    record = next(w.home.rglob("agent-*.meta.json"))
    nested = record.parent / "flows" / "run-1"
    nested.mkdir(parents=True)
    record.rename(nested / record.name)
    assert w.run("list").kind(helper.branch_key) == "safe"


def test_records_are_read_from_the_configured_folder(w: World) -> None:
    helper = w.helper()
    moved = w.root / "config"
    (w.home / ".claude").rename(moved)
    assert w.run("list").kind(helper.branch_key) == ""
    done = w.run("list", CLAUDE_CONFIG_DIR=str(moved))
    assert done.kind(helper.branch_key) == "safe"


def test_broken_records_prove_nothing_and_are_counted(armed: World) -> None:
    helper = armed.helper(folder=True)
    broken = ["", "{", "[]", "null", '"text"', "\x00", "[" * 100_000]
    paths = [armed.record(FIRST), *(armed.record(f"d{n}") for n in range(6))]
    for path, text in zip(paths, broken, strict=True):
        path.write_text(text)
    listed = armed.run("list", "--all")
    lines = listed.plain(listed.text).splitlines()
    assert [x for x in lines if re.search(r"\b7\b", x)], listed.text
    assert_kept(armed, helper.folder_key, "ask", "held", args=("--all",))


def test_unreadable_record_folder_is_skipped_and_counted(armed: World) -> None:
    folder = armed.record("d0", SESSION, finished=True).parent
    before = armed.notes()
    folder.chmod(0)
    readable = os.access(folder, os.R_OK)
    said = armed.notes() - before
    folder.chmod(0o755)
    if readable:
        pytest.skip("root reads every folder, so none is unreadable")
    assert [x for x in said if "read" in x], "one line should say it was not read"


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("REPO", id="main-checkout"),
        pytest.param("", id="empty"),
        pytest.param(".", id="dot"),
        pytest.param("../yours", id="relative"),
        pytest.param(None, id="null"),
        pytest.param(5, id="number"),
        pytest.param(["REPO"], id="list"),
        pytest.param("/a\0b", id="control-character"),
    ],
)
def test_record_with_a_wrong_folder_claims_no_folder(w: World, path: object) -> None:
    def rows(**fields: typing.Any) -> list[str]:
        w.record(FIRST, finished=True, **fields)
        done = w.run("list")
        assert done.code == 0, done.text
        return [x for x in done.out.splitlines() if re.match("safe|ask|held", x)]

    w.git("worktree", "add", "-q", "--detach", str(w.root / "yours"))
    where = str(w.repo) if path == "REPO" else path
    assert rows(worktreePath=where) == rows()


def test_record_that_names_anothers_folder_or_branch_proves_nothing(
    armed: World,
) -> None:
    keys = {}
    for number, name in enumerate(("yours", f"agent-{SECOND}")):
        path = armed.root / name
        words = ("-b", f"u{number}", str(path), armed.id("merged"))
        armed.git("worktree", "add", "-q", *words)
        armed.record(f"d{number}", finished=True, worktreePath=str(path))
        keys[name] = armed.key(path)
    values = {
        "yours": "mine",
        "another-helpers": f"worktree-agent-{SECOND}",
        "full-ref": "refs/heads/worktree-agent-b2",
        "space-after": "worktree-agent-b3 ",
        "newline-after": "worktree-agent-b4\n",
        "upper-case": "WORKTREE-AGENT-B5",
        "pattern": "worktree-agent-*",
        "id-only": "b7",
        "empty": "",
        "null": None,
        "number": 10,
        "list": ["worktree-agent-b11"],
    }
    whose = {"yours": "mine", "another-helpers": f"worktree-agent-{SECOND}"}
    for number, (case, value) in enumerate(values.items()):
        name = whose.get(case, f"worktree-agent-b{number}")
        armed.git("branch", name, armed.id("merged"))
        armed.record(f"b{number}", finished=True, worktreeBranch=value)
        keys[case] = f"branch:{name}@{armed.id('merged')}"
    armed.age()
    listed = armed.run("list")
    assert {x: listed.kind(k) for x, k in keys.items()} == dict.fromkeys(keys, "")
    listed = armed.run("list", "--all")
    assert {x: listed.kind(k) for x, k in keys.items()} == dict.fromkeys(keys, "ask")
    assert armed.run("apply", "--all").code == 0
    assert [x for x, key in keys.items() if not armed.holds(key)] == []


# ---------- when a helper counts as ended ----------


@pytest.mark.parametrize("session", [SESSION, OTHER_SESSION], ids=["own", "another"])
def test_only_a_true_finished_field_ends_a_helper(armed: World, session: str) -> None:
    values = [False, None, "true", "", 1, 0, 1.5, [], [True], {"finished": True}]
    kept = [
        armed.helper(f"e{number}", session=session, finished=value)
        for number, value in enumerate(values)
    ]
    absent = armed.helper("f0", session=session)
    armed.record("f0", session, worktreeBranch=absent.branch)
    kept.append(absent)
    listed = armed.run("list")
    assert {x.branch: listed.kind(x.branch_key) for x in kept} == {
        x.branch: "held" for x in kept
    }
    assert armed.run("apply").code == 0
    assert set(armed.branches()) == {"main", *(x.branch for x in kept)}


@pytest.mark.parametrize("ended", [True, False], ids=["this", "the-other"])
def test_every_record_of_a_helper_has_to_say_it_ended(
    armed: World, ended: bool
) -> None:
    helper = armed.helper(folder=True, finished=ended)
    names = {"worktreePath": str(helper.folder), "worktreeBranch": helper.branch}
    other = f"00000000{OTHER_SESSION[8:]}"
    armed.record(FIRST, other, finished=not ended, **names)
    assert_kept(armed, helper.folder_key, "held")
    assert armed.run("list").kind(helper.branch_key) == "held"


@pytest.mark.parametrize("name", ["HEAD", "index", "logs/HEAD"])
def test_folder_git_touched_lately_is_held(armed: World, name: str) -> None:
    helper = armed.helper(folder=True)
    os.utime(armed.repo / ".git" / "worktrees" / helper.folder.name / name)
    assert_kept(armed, helper.folder_key, "held")


def test_branch_moved_lately_is_held_once_its_folder_is_gone(armed: World) -> None:
    helper = armed.helper(when=int(time.time()))
    os.utime(armed.repo / ".git" / "logs" / "refs" / "heads" / helper.branch)
    assert_kept(armed, helper.branch_key, "held")


def test_branch_with_no_readable_time_is_held(armed: World) -> None:
    helper = armed.helper()
    (armed.repo / ".git" / "logs" / "refs" / "heads" / helper.branch).unlink()
    assert_kept(armed, helper.branch_key, "held")


def test_own_sessions_ended_helper_needs_no_wait(armed: World) -> None:
    helper = armed.helper(folder=True, session=SESSION)
    armed.age(time.time())
    assert armed.run("list").kind(helper.folder_key) == "safe"
    assert armed.run("apply").code == 0
    assert not helper.folder.exists()
    assert not armed.holds(helper.branch_key)


def test_helper_from_before_a_clear_waits_like_any_other_sessions(
    armed: World,
) -> None:
    folder, helper = armed.own_tree(), armed.helper(folder=True, session=OTHER_SESSION)
    git, an_hour_ago = armed.repo / ".git", time.time() - HOUR
    kept = git_folder(armed, helper.folder)
    for path in (kept / "HEAD", kept / "index", kept / "logs" / "HEAD"):
        os.utime(path, (an_hour_ago, an_hour_ago))
    os.utime(git / "logs" / "refs" / "heads" / helper.branch, (an_hour_ago,) * 2)

    before_the_clear = armed.run("check", at=folder, session=OTHER_SESSION)
    assert before_the_clear.code == 1, "its own session still has to clear it"

    after_the_clear = armed.run("check", at=folder, session=SESSION)
    assert after_the_clear.code == 0, after_the_clear.text
    listed = armed.run("list", at=folder)
    assert listed.kind(helper.folder_key) == "held", listed.text
    assert listed.kind(helper.branch_key) == "held", listed.text
    assert armed.run("apply", at=folder).code == 0
    picks = ("--pick", helper.folder_key, "--pick", helper.branch_key)
    assert armed.run("apply", *picks, at=folder).code == 1
    assert armed.holds(helper.folder_key)
    assert armed.holds(helper.branch_key)
    assert f"worktree-agent-{CONTROL}" not in armed.branches()


@pytest.mark.parametrize(
    ("setting", "hours_ago", "gone"),
    [
        pytest.param({}, 48, True, id="default-past"),
        pytest.param({}, 12, False, id="default-within"),
        pytest.param({"quiet_hours": 96}, 48, False, id="longer"),
        pytest.param({"quiet_hours": 0}, 0, True, id="lowest"),
        pytest.param({"quiet_hours": 8760}, 9000, True, id="highest"),
    ],
)
def test_quiet_hours_setting_sets_the_wait(
    w: World, setting: Json, hours_ago: int, gone: bool
) -> None:
    helper = w.helper(folder=True)
    w.age(time.time() - hours_ago * HOUR)
    w.settings(delete_without_asking=True, **setting)
    done = w.run("apply")
    assert (done.code, done.err) == (0, "")
    assert helper.folder.exists() != gone


# ---------- a folder that would lose something ----------


def modify(w: World, folder: Path) -> None:
    (folder / "tracked.txt").write_text("two\n")


def stage(w: World, folder: Path) -> None:
    modify(w, folder)
    w.git("add", "tracked.txt", at=folder)


def add_untracked(w: World, folder: Path) -> None:
    w.git("config", "status.showUntrackedFiles", "no")
    (folder / "notes.txt").write_text("mine\n")


def add_ignored(w: World, folder: Path) -> None:
    (folder / ".env").write_text("NAME=value\n")
    (folder / "target").mkdir()


def assume_unchanged(w: World, folder: Path) -> None:
    w.git("update-index", "--assume-unchanged", "tracked.txt", at=folder)
    modify(w, folder)


def skip_worktree(w: World, folder: Path) -> None:
    w.git("update-index", "--skip-worktree", "tracked.txt", at=folder)
    modify(w, folder)


UNSAVED = pytest.mark.parametrize(
    "spoil",
    [modify, stage, add_untracked, add_ignored, assume_unchanged, skip_worktree],
)
Spoil = Callable[[World, Path], None]


@UNSAVED
def test_folder_with_unsaved_files_is_asked_with_keep(
    armed: World, spoil: Spoil
) -> None:
    helper = armed.helper(folder=True)
    spoil(armed, helper.folder)
    armed.age()
    assert_kept(armed, helper.folder_key, "ask")
    assert "keep" in armed.run("list").line(helper.folder_key)


@UNSAVED
def test_picked_folder_with_unsaved_files_is_refused(w: World, spoil: Spoil) -> None:
    helper = w.helper(folder=True)
    spoil(w, helper.folder)
    w.age()
    refused(w, helper.folder_key)


KEPT_FILES = {
    "beside-a-tracked-file": "tools/build/made.o",
    "settings": "target/.env",
    "settings-for-one-place": "dist/.env.local",
    "certificate": "build/certs/server.pem",
    "key": ".next/id.key",
    "settings-in-capitals": ".turbo/.ENV",
    "key-in-capitals": "target/SIGN.KEY",
    "settings-deep-down": "target/a/b/c/.env",
    "settings-of-packages": "node_modules/.env.production",
    "certificate-of-packages": ".venv/my.pem",
    "settings-of-nested-packages": "pkg/node_modules/.env",
    "another-ignored-folder": "private/data.txt",
    "output-in-another-ignored-folder": "private/build/made.o",
    "file-with-an-output-name": "dist",
    "name-that-only-looks-alike": "node_modules.bak/made.js",
    "name-in-capitals": "Build/made.o",
}
OUTPUT_FILES = [
    "node_modules/pkg/.env",
    "node_modules/pkg/deep/cert.pem",
    ".venv/lib/site/x.key",
    ".venv/lib/cacert.pem",
    "target/.envrc",
    "target/environment",
    "dist/keys.txt",
    "build/monkey",
    "build/pem",
    "pkg/node_modules/made.js",
]


def ignore(w: World, *rules: str) -> None:
    """Add ignore rules that no commit holds."""
    (w.repo / ".git" / "info").mkdir(exist_ok=True)
    (w.repo / ".git" / "info" / "exclude").write_text("\n".join([*rules, ""]))


def test_ignored_files_that_are_not_build_output_keep_a_folder(armed: World) -> None:
    head = armed.commit_with("tools", "tools/build/run.py")
    armed.put("tools", head)
    ignore(armed, "/dist", "private/", "*.bak/", "Build/")
    made = folders(armed, [*KEPT_FILES], head)
    for case, folder in made.items():
        path = folder / KEPT_FILES[case]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("made\n")
        assert armed.git("status", "--porcelain", at=folder) == "", case
    keys = {case: armed.key(folder) for case, folder in made.items()}
    armed.age()
    listed = assert_all_kept(armed, keys, "ask")
    assert {x for x, key in keys.items() if "keep" in listed.line(key)} == set(keys)


def test_ignored_file_in_an_output_folder_that_is_not_ignored_itself(
    armed: World,
) -> None:
    head = armed.commit_with("no rules", ".gitignore")
    armed.put("no-rules", head)
    ignore(armed, "*.log")
    helper = armed.helper(folder=True, head=head)
    (helper.folder / "dist").mkdir()
    (helper.folder / "dist" / "run.log").write_text("made\n")
    armed.age()
    assert_kept(armed, helper.folder_key, "ask")


def test_repository_inside_a_folder_keeps_it(armed: World) -> None:
    head = armed.commit_with("tools", "tools/lib/run.py")
    armed.put("tools", head)
    ignore(armed, "private/")
    places = {
        "in-a-tracked-folder": "tools/lib",
        "in-an-ignored-folder": "private/copy",
        "in-build-output": "build/lib",
        "in-packages": "node_modules/pkg/deep/down",
        "in-an-environment": ".venv/src/lib",
    }
    made = folders(armed, [*places, "another-folder", "git-file"], head)
    for case, place in places.items():
        (made[case] / place).mkdir(parents=True, exist_ok=True)
        armed.git("init", "-q", "--template=", at=made[case] / place)
    inner = made["another-folder"] / "build" / "inner"
    armed.git("worktree", "add", "-q", "--detach", str(inner))
    (made["git-file"] / "target" / "sub").mkdir(parents=True)
    (made["git-file"] / "target" / "sub" / ".git").write_text("gitdir: /nowhere\n")
    armed.age()
    keys = {case: armed.key(folder) for case, folder in made.items()}
    listed = assert_all_kept(armed, keys, "ask")
    assert {x for x, key in keys.items() if "keep" in listed.line(key)} == set(keys)


OPERATIONS = [
    "rebase-merge/",
    "rebase-apply/",
    "sequencer/",
    "MERGE_HEAD",
    "MERGE_AUTOSTASH",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_START",
    "BISECT_LOG",
]


def start_operation(w: World, where: Path, name: str) -> Path:
    """Leave the trace of an operation in progress in a git folder."""
    path = where / name
    if name.endswith("/"):
        path.mkdir()
    else:
        path.write_text(f"{w.id('merged')}\n")
    return path


def test_folder_with_an_operation_in_progress_is_held(armed: World) -> None:
    made = folders(armed, OPERATIONS)
    for name, folder in made.items():
        start_operation(armed, git_folder(armed, folder), name)
    keys = {name: armed.key(folder) for name, folder in made.items()}
    assert_all_kept(armed, keys, "held")


@pytest.mark.parametrize("operation", ["rebase", "merge"])
def test_edit_that_git_set_aside_is_not_lost(armed: World, operation: str) -> None:
    folder = armed.helper(folder=True).folder
    modify(armed, folder)
    apart = ("--no-ff", "--no-commit", "-s", "ours", "--allow-unrelated-histories")
    words = {
        "rebase": ("-q", "-f", "--autostash", "-x", "false", armed.id("base")),
        "merge": ("-q", "--autostash", *apart, "work"),
    }[operation]
    armed.git(operation, *words, at=folder, ok=False)
    assert armed.git("status", "--porcelain", at=folder) == ""
    armed.age()
    assert_kept(armed, armed.key(folder), "held")


def test_refs_of_a_folders_own_have_to_be_kept_too(armed: World) -> None:
    loose, blob = armed.commit("loose"), armed.git("rev-parse", "work:work.txt")
    refs = {
        "refs/worktree/mine": loose,
        "refs/worktree/deep/down": loose,
        "refs/bisect/bad": loose,
        "refs/worktree/file": blob,
    }
    made = folders(armed, [*refs])
    for ref, value in refs.items():
        armed.git("update-ref", ref, value, at=made[ref])
    kept = armed.helper(folder=True)
    armed.git("update-ref", "refs/worktree/mine", armed.id("merged"), at=kept.folder)
    armed.age()
    keys = {ref: armed.key(folder) for ref, folder in made.items()}
    assert_all_kept(armed, keys, "ask")
    assert not kept.folder.exists()


def overlook_new_files(w: World, folder: Path) -> None:
    w.git("config", "status.showUntrackedFiles", "no")
    (folder / "notes.txt").write_text("mine\n")


def overlook_case(w: World, folder: Path) -> None:
    w.git("config", "core.ignoreCase", "true")
    (folder / "TRACKED.txt").write_text("mine\n")


def overlook_by_monitor(w: World, folder: Path) -> None:
    monitor = w.root / "monitor"
    monitor.write_text("#!/bin/sh\nprintf 'now\\0'\n")
    monitor.chmod(0o755)
    w.git("config", "core.fsmonitor", str(monitor))
    w.git("update-index", "--fsmonitor", at=folder)
    w.git("status", at=folder)
    w.git("status", at=folder)
    modify(w, folder)


def overlook_by_rule(w: World, folder: Path) -> None:
    (w.root / "rules").write_text("notes.txt\n")
    w.git("config", "core.excludesFile", str(w.root / "rules"))
    (folder / "notes.txt").write_text("mine\n")


@pytest.mark.parametrize(
    "hide",
    [overlook_new_files, overlook_case, overlook_by_monitor, overlook_by_rule],
)
def test_git_settings_cannot_hide_a_file(armed: World, hide: Spoil) -> None:
    helper = armed.helper(folder=True)
    hide(armed, helper.folder)
    assert armed.git("status", "--porcelain", at=helper.folder) == ""
    armed.age()
    assert_kept(armed, helper.folder_key, "ask")


def test_file_written_just_before_the_delete_is_not_lost(w: World) -> None:
    helper = w.helper(folder=True)
    w.git("config", "status.showUntrackedFiles", "no")
    late = helper.folder / "late.txt"
    w.before_git(f"case \"$*\" in *worktree*remove*) echo mine > '{late}';; esac")
    done = w.run("apply", "--pick", helper.folder_key)
    assert done.code == 1, done.text
    assert late.is_file()


def test_colour_and_column_settings_change_nothing(armed: World) -> None:
    for name in ("color.ui", "color.status", "color.branch", "column.ui"):
        armed.git("config", name, "always")
    clean, dirty = armed.helper(FIRST, folder=True), armed.helper(SECOND, folder=True)
    modify(armed, dirty.folder)
    (clean.folder / "target").mkdir()
    (clean.folder / "target" / "made.o").touch()
    armed.age()
    assert_kept(armed, dirty.folder_key, "ask")
    assert not clean.folder.exists()


def test_folder_is_held_when_processes_cannot_be_listed(
    armed: World, blind: list[str]
) -> None:
    helper = armed.helper(folder=True)
    listed = armed.run("list", under=blind)
    assert listed.kind(helper.folder_key) == "held", listed.text
    assert armed.run("apply", under=blind).code == 0
    assert armed.holds(helper.folder_key)
    assert f"worktree-agent-{CONTROL}" not in armed.branches()


def test_folder_on_an_unmerged_commit_is_asked(armed: World) -> None:
    helper = armed.helper(folder=True, head=armed.commit("work"))
    assert_kept(armed, helper.folder_key, "ask")
    assert armed.holds(helper.branch_key)


def test_folder_with_loose_commits_on_no_branch_is_asked(armed: World) -> None:
    helper = armed.helper(folder=True)
    loose = armed.commit("loose")
    armed.git("checkout", "-q", "--detach", loose, at=helper.folder)
    armed.age()
    assert_kept(armed, f"folder:{helper.folder}@{loose}", "ask")


def leave_detached_commit(w: World, folder: Path, *, orphan: bool = False) -> str:
    """Commit on a detached HEAD in a folder, then go back to its branch."""
    back = w.git("branch", "--show-current", at=folder)
    commit = w.commit("left behind")
    w.git("checkout", "-q", "--detach", commit, at=folder)
    if orphan:
        w.git("checkout", "-q", "--orphan", "fresh", at=folder)
    w.git("checkout", "-q", "-f", back, at=folder)
    w.age()
    return commit


@pytest.mark.parametrize("orphan", [False, True], ids=["switched", "orphan"])
def test_folder_that_left_a_detached_commit_behind_is_asked(
    armed: World, orphan: bool
) -> None:
    helper = armed.helper(folder=True)
    commit = leave_detached_commit(armed, helper.folder, orphan=orphan)
    assert_kept(armed, helper.folder_key, "ask")
    line = armed.run("list").line(helper.folder_key)
    assert "keep" in line
    assert commit[:7] in line, f"the commit left behind is not named:\n{line}"


@pytest.mark.parametrize("orphan", [False, True], ids=["switched", "orphan"])
@pytest.mark.parametrize("kept", ["on-the-server", "merged-pull-request"])
def test_detached_visit_to_a_kept_commit_does_not_keep_a_folder(
    armed: World, kept: str, orphan: bool
) -> None:
    helper = armed.helper(folder=True)
    commit = leave_detached_commit(armed, helper.folder, orphan=orphan)
    if kept == "on-the-server":
        armed.put("kept", commit)
    else:
        armed.pulls(pull(commit))
    assert armed.run("list").kind(helper.folder_key) == "safe"
    assert armed.run("apply").code == 0
    assert not helper.folder.exists()


def test_commit_left_behind_that_no_longer_exists_does_not_pass(armed: World) -> None:
    helper = armed.helper(folder=True)
    commit = leave_detached_commit(armed, helper.folder)
    (armed.repo / ".git" / "objects" / commit[:2] / commit[2:]).unlink()
    assert_kept(armed, helper.folder_key, "ask")


def test_commit_left_behind_is_seen_with_long_commit_ids(tmp_path: Path) -> None:
    w = build(tmp_path / "w", "--object-format=sha256")
    w.settings(delete_without_asking=True)
    w.helper(CONTROL)
    helper = w.helper(folder=True)
    commit = leave_detached_commit(w, helper.folder)
    assert len(commit) == 64
    assert_kept(w, helper.folder_key, "ask")


def test_folder_without_a_head_log_is_asked(armed: World) -> None:
    helper = armed.helper(folder=True, session=SESSION)
    git = armed.repo / ".git" / "worktrees" / helper.folder.name
    (git / "logs" / "HEAD").unlink()
    assert_kept(armed, helper.folder_key, "ask")
    assert "keep" in armed.run("list").line(helper.folder_key)


def test_folder_with_a_damaged_head_log_is_asked(armed: World) -> None:
    good, who = f"{NO_COMMIT} {armed.id('merged')}", "Demo <demo@example.com>"
    short = f"{NO_COMMIT} {armed.id('merged')[:7]}"
    text = "\tcheckout: moving from a to b"
    lines = {
        "words": "this is no log line",
        "cut-short": f"{good} Demo <de",
        "one-id": f"{NO_COMMIT} {who} {LONG_AGO} +0000{text}",
        "short-id": f"{short} {who} {LONG_AGO} +0000{text}",
        "no-time": f"{good} {who}{text}",
        "time-in-words": f"{good} {who} yesterday +0000{text}",
        "conflict-mark": "<<<<<<< HEAD",
        "zero-bytes": "\0" * 80,
    }
    made = folders(armed, [*lines, "empty"])
    for case, line in lines.items():
        log = git_folder(armed, made[case]) / "logs" / "HEAD"
        log.write_text(f"{line}\n{log.read_text()}")
    (git_folder(armed, made["empty"]) / "logs" / "HEAD").write_text("")
    armed.age()
    keys = {case: armed.key(folder) for case, folder in made.items()}
    listed = assert_all_kept(armed, keys, "ask")
    assert {x for x, key in keys.items() if "keep" in listed.line(key)} == set(keys)


def test_folder_removed_by_hand_is_asked_and_can_be_picked(armed: World) -> None:
    clean = armed.helper("c0", folder=True)
    unmerged = armed.helper("c1", armed.commit("work"), folder=True)
    behind = armed.helper("c2", folder=True)
    leave_detached_commit(armed, behind.folder)
    running = armed.helper("c3", folder=True, finished=False)
    gone = [clean, unmerged, behind, running]
    for helper in gone:
        shutil.rmtree(helper.folder)
    listed = armed.run("list")
    for helper, advice in zip(gone, ["delete", "keep", "keep", "keep"], strict=True):
        assert listed.kind(helper.folder_key) == "ask", listed.text
        assert advice in listed.line(helper.folder_key), listed.text
    assert armed.run("apply").code == 0
    known = armed.git("worktree", "list")
    assert [x.id for x in gone if str(x.folder) not in known] == []
    done = armed.run("apply", "--pick", clean.folder_key, "--pick", unmerged.folder_key)
    assert done.code == 0, done.text
    known = armed.git("worktree", "list")
    assert [x.id for x in gone if str(x.folder) in known] == [behind.id, running.id]


def test_locked_folder_is_held(armed: World) -> None:
    helper = armed.helper(folder=True)
    armed.git("worktree", "lock", str(helper.folder))
    assert_kept(armed, helper.folder_key, "held")


@pytest.mark.parametrize("trace", ["index-entry", "modules-folder"])
def test_folder_with_a_submodule_is_held(armed: World, trace: str) -> None:
    head = armed.commit_with("sub", link="sub") if trace == "index-entry" else ""
    armed.put("with-sub", head or armed.id("merged"))
    helper = armed.helper(folder=True, head=head)
    if trace == "modules-folder":
        modules = armed.repo / ".git" / "worktrees" / helper.folder.name / "modules"
        (modules / "sub").mkdir(parents=True)
    assert_kept(armed, helper.folder_key, "held")


@pytest.mark.parametrize("tie", ["working-folder", "open-file"])
def test_folder_a_process_uses_is_held(
    armed: World, busy: Callable[..., None], tie: str
) -> None:
    helper = armed.helper(folder=True)
    (helper.folder / "target").mkdir()
    if tie == "working-folder":
        busy(cwd=helper.folder / "target")
    else:
        with (helper.folder / "tracked.txt").open("rb") as handle:
            busy(stdin=handle)
    assert_kept(armed, helper.folder_key, "held")


def test_folder_reached_through_a_link_is_kept(armed: World) -> None:
    helper = armed.helper(folder=True)
    real = armed.root / "real"
    helper.folder.rename(real)
    helper.folder.symlink_to(real)
    assert_kept(armed, helper.folder_key, "ask", "held")
    assert (real / "tracked.txt").is_file()
    assert helper.folder.is_symlink()


@pytest.mark.parametrize("inside", ["", "target", "from-outside"])
def test_sessions_own_folder_is_never_removed(w: World, inside: str) -> None:
    own, control = w.helper(folder=True, session=SESSION), w.helper(CONTROL)
    (own.folder / "target").mkdir()
    picks = ("--pick", own.folder_key, "--pick", control.branch_key)
    at, where = own.folder / inside, ("--repo", ".")
    if inside == "from-outside":
        at, where = w.root, ("--repo", str(own.folder))
    done = w.run("apply", *where, *picks, at=at)
    assert w.holds(own.folder_key), done.text
    assert own.branch in w.branches()
    assert not w.holds(control.branch_key)


# ---------- apply ----------


def test_nothing_unpicked_goes_while_the_setting_is_off(w: World) -> None:
    helper = w.helper(folder=True)
    before = w.branches()
    assert w.run("list").kind(helper.folder_key) == "safe"
    assert w.run("apply").code == 0
    assert w.branches() == before
    assert w.holds(helper.folder_key)


def test_only_the_picked_items_go(w: World) -> None:
    picked = w.helper(FIRST, w.commit("work"), folder=True)
    left = w.helper(SECOND)
    keys = (picked.branch_key, picked.folder_key)
    done = w.run("apply", "--pick", keys[0], "--pick", keys[1])
    assert done.code == 0, done.text
    assert not picked.folder.exists()
    assert set(w.branches()) == {"main", left.branch}


def test_picking_a_folder_leaves_its_branches(w: World) -> None:
    w.settings(delete_without_asking=False)
    helper = w.helper(folder=True)
    w.make(helper.folder, "side")
    assert w.run("apply", "--pick", helper.folder_key).code == 0
    assert not helper.folder.exists()
    assert set(w.branches()) == {"main", helper.branch, "side"}


def test_picked_branch_of_the_users_goes(w: World) -> None:
    w.git("branch", "mine", w.commit("work"))
    key = f"branch:mine@{w.branches()['mine']}"
    assert w.run("apply", "--all", "--pick", key).code == 0
    assert set(w.branches()) == {"main"}


def test_deleted_branch_loses_its_config_section(w: World) -> None:
    helper = w.helper()
    w.git("config", f"branch.{helper.branch}.remote", "origin")
    w.git("config", "branch.main.remote", "origin")
    assert w.run("apply", "--pick", helper.branch_key).code == 0
    config = w.git("config", "--local", "--list")
    assert f"branch.{helper.branch}." not in config
    assert "branch.main.remote=origin" in config


def test_each_refused_pick_has_its_own_reason_and_the_rest_go(w: World) -> None:
    moved = w.helper(FIRST)
    held = w.helper(SECOND, finished=False)
    good = w.helper(CONTROL)
    w.git("update-ref", f"refs/heads/{moved.branch}", w.id("main"))
    unknown = f"branch:never-was@{w.id('merged')}"
    refusals = [moved.branch_key, held.branch_key, unknown]
    picks = [x for key in [*refusals, good.branch_key] for x in ("--pick", key)]
    done = w.run("apply", *picks)
    assert done.code == 1
    reasons = [
        {x.replace(done.plain(key), "") for x in done.naming(key)} for key in refusals
    ]
    assert all(reasons), f"a refused pick is not named:\n{done.text}"
    for one, two in itertools.combinations(reasons, 2):
        assert not one & two, f"two failures read the same:\n{done.text}"
    assert w.branches()[moved.branch] == w.id("main")
    assert held.branch in w.branches()
    assert good.branch not in w.branches()


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("", id="empty"),
        pytest.param(" ", id="blank"),
        pytest.param("{name}", id="bare-name"),
        pytest.param("branch:{name}", id="no-commit"),
        pytest.param("branch:{name}@", id="empty-commit"),
        pytest.param("branch:{name}@{short}", id="short-commit"),
        pytest.param("branch:{name}@{upper}", id="upper-case-commit"),
        pytest.param("branch:{name}@{id}0", id="overlong-commit"),
        pytest.param("branch:{name}@{none}", id="zero-commit"),
        pytest.param("branch:{name}@@{id}", id="doubled-separator"),
        pytest.param("branch:{name}@HEAD", id="ref-for-commit"),
        pytest.param("branch:*@{id}", id="pattern"),
        pytest.param("branch:refs/heads/{name}@{id}", id="full-ref"),
        pytest.param("Branch:{name}@{id}", id="wrong-case-kind"),
        pytest.param("tag:{name}@{id}", id="unknown-kind"),
        pytest.param("folder:{name}@{id}", id="other-kind"),
        pytest.param(" branch:{name}@{id}", id="space-before"),
        pytest.param("branch:{name}@{id} ", id="space-after"),
        pytest.param("branch:{name}@{id}\n", id="newline-after"),
        pytest.param("branch:{long}@{id}", id="very-long"),
        pytest.param("remote:origin/main@{main}", id="server-branch"),
        pytest.param("files:{repo}@{id}", id="files-of-a-folder"),
        pytest.param("path:{repo}", id="path"),
    ],
)
def test_wrong_pick_key_deletes_nothing(w: World, shape: str) -> None:
    helper = w.helper(head=w.id("merged"))
    key = shape.format(
        name=helper.branch,
        id=helper.head,
        short=helper.head[:12],
        upper=helper.head.upper(),
        none=NO_COMMIT,
        main=w.id("main"),
        repo=w.repo,
        long="x" * 50_000,
    )
    done = w.run("apply", "--pick", key)
    assert done.code == 1, done.text
    assert w.holds(helper.branch_key), done.text


def test_branch_that_moves_before_the_delete_survives(w: World) -> None:
    moving, other = w.helper(FIRST), w.helper(SECOND)
    w.settings(delete_without_asking=True)
    ref, later = f"refs/heads/{moving.branch}", w.commit("later")
    w.before_git(
        f'case "$*" in *update-ref*{ref}*) "$git" update-ref {ref} {later};; esac'
    )
    done = w.run("apply")
    assert done.code == 1, done.text
    assert done.naming(moving.branch)
    assert w.branches().get(moving.branch) == later
    assert other.branch not in w.branches()


def test_folder_is_judged_again_right_before_its_delete(w: World) -> None:
    first, second = w.helper(FIRST, folder=True), w.helper(SECOND, folder=True)
    w.settings(delete_without_asking=True)
    w.before_git(
        'case "$*" in *worktree*remove*) ;; *) exit 0;; esac\n'
        f'case "$*" in *{first.folder.name}*) other="{second.folder}";;'
        f' *) other="{first.folder}";; esac\n'
        'if mkdir "$FAKES/once" 2>/dev/null; then echo A=1 > "$other/.env"; fi'
    )
    done = w.run("apply")
    left = [x for x in (first, second) if x.folder.exists()]
    assert len(left) == 1, done.text
    assert (left[0].folder / ".env").is_file()
    assert done.naming(str(left[0].folder))


RESUME = (
    'printf \'{"finished": false, "worktreePath": "%s", "worktreeBranch": "%s"}\' '
    '"$folder" "worktree-agent-$other" > "$record"'
)
CHECK_OUT = '"$git" worktree add -q "$folder.new" "worktree-agent-$other"'


@pytest.mark.parametrize(
    ("folder", "change"),
    [
        pytest.param(True, 'echo A=1 > "$folder/.env"', id="folder-gets-settings"),
        pytest.param(True, RESUME, id="folders-helper-resumes"),
        pytest.param(False, RESUME, id="branchs-helper-resumes"),
        pytest.param(False, CHECK_OUT, id="branch-gets-checked-out"),
    ],
)
def test_picked_item_that_changes_during_the_run_is_left(
    w: World, folder: bool, change: str
) -> None:
    pair = [w.helper(x, folder=folder, session=SESSION) for x in (FIRST, SECOND)]
    keys = [x.folder_key if folder else x.branch_key for x in pair]
    records = w.home / ".claude" / "projects" / "demo" / SESSION / "subagents"
    w.before_git(
        'case "$*" in *worktree*remove*|*update-ref*) ;; *) exit 0;; esac\n'
        f'case "$*" in *{FIRST}*) other={SECOND};; *) other={FIRST};; esac\n'
        f'folder="{w.repo}/.claude/worktrees/agent-$other"\n'
        f'record="{records}/agent-$other.meta.json"\n'
        f'mkdir "$FAKES/once" 2>/dev/null || exit 0\n{change}'
    )
    done = w.run("apply", "--pick", keys[0], "--pick", keys[1])
    left = [key for key in keys if w.holds(key)]
    assert len(left) == 1, done.text
    assert done.code == 1, done.text
    assert done.naming(left[0])


def test_failed_delete_is_named_and_the_rest_go_on(w: World) -> None:
    stuck, other = w.helper(FIRST, folder=True), w.helper(SECOND, folder=True)
    w.settings(delete_without_asking=True)
    w.before_git(
        f'case "$*" in *worktree*remove*{stuck.folder.name}*)'
        ' echo "fatal: the disk said no" >&2; exit 1;; esac'
    )
    done = w.run("apply")
    assert done.code == 1
    assert done.naming(str(stuck.folder))
    assert "the disk said no" in done.text
    assert w.holds(stuck.folder_key)
    assert w.holds(stuck.branch_key)
    assert not other.folder.exists()
    assert other.branch not in w.branches()


def test_deleted_branch_whose_config_stays_is_not_called_failed(w: World) -> None:
    moving, gone = w.helper(FIRST), w.helper(SECOND)
    for helper in (moving, gone):
        w.git("config", f"branch.{helper.branch}.remote", "origin")
    ref, later = f"refs/heads/{moving.branch}", w.commit("later")
    move = f'"$git" update-ref {ref} {later}'
    w.before_git(f'case "$*" in *update-ref*{ref}*) {move};; esac')
    (w.repo / ".git" / "config.lock").touch()
    done = w.run("apply", "--pick", moving.branch_key, "--pick", gone.branch_key)
    assert w.branches().get(moving.branch) == later
    assert gone.branch not in w.branches()
    said = [
        {x.replace(helper.branch_key, "") for x in done.naming(helper.branch_key)}
        for helper in (moving, gone)
    ]
    assert all(said), done.text
    assert not said[0] & said[1], f"both read the same:\n{done.text}"
    words = [{re.split(r"\W+", x.strip())[0] for x in lines} for lines in said]
    assert not words[0] & words[1], f"both start with the same word:\n{done.text}"


def test_each_delete_leaves_a_line_to_restore_it_from(w: World) -> None:
    helper = w.helper(folder=True, head=w.commit("work"))
    picks = ("--pick", helper.folder_key, "--pick", helper.branch_key)
    assert w.run("apply", *picks).code == 0
    log = w.repo / ".git" / "simplicity" / "restore.jsonl"
    entries = [list(json.loads(x).values()) for x in log.read_text().splitlines()]
    assert len(entries) == 2
    assert all(helper.head in entry for entry in entries)
    assert str(helper.folder) in entries[0]
    assert helper.branch in entries[1]
    w.git("branch", "again", helper.head)


def test_nothing_goes_when_the_restore_line_cannot_be_written(w: World) -> None:
    helper, branch_only = w.helper(FIRST, folder=True), w.helper(SECOND)
    w.settings(delete_without_asking=True)
    (w.repo / ".git" / "simplicity" / "restore.jsonl").mkdir(parents=True)
    done = w.run("apply")
    assert done.code == 1, done.text
    assert w.holds(helper.folder_key)
    assert w.holds(helper.branch_key)
    assert w.holds(branch_only.branch_key)


def test_counts_are_printed_before_and_after(w: World) -> None:
    helper = w.helper(folder=True)
    for name in ("one", "two"):
        w.git("worktree", "add", "-q", "--detach", str(w.root / name))
    news = "".join(f"create refs/heads/u{n} {helper.head}\n" for n in range(38))
    (w.root / "news").write_text(news)
    for where in (w.repo, w.server):
        command = [REAL_GIT, "update-ref", "--stdin"]
        text = news if where == w.repo else news[: news.index("create refs/heads/u20 ")]
        subprocess.run(command, cwd=where, env=w.env, input=text, text=True, check=True)

    def numbers(done: Done) -> set[int]:
        text = done.plain(done.out)
        return {int(x) for x in re.findall(r"(?<![\w.-])\d+(?![\w.-])", text)}

    listed = numbers(w.run("list"))
    assert {40, 21} <= listed
    done = w.run("apply", "--pick", helper.folder_key, "--pick", helper.branch_key)
    assert {40, 39, 21} <= numbers(done), done.text
    assert {3, 2} <= numbers(done), done.text


@pytest.mark.parametrize("prefix", ["", "agent-"])
def test_helper_option_limits_the_run_to_that_helper(w: World, prefix: str) -> None:
    chosen, other = w.helper(FIRST, folder=True), w.helper(SECOND, folder=True)
    w.settings(delete_without_asking=True)
    done = w.run("apply", "--helper", prefix + FIRST, "--pick", other.branch_key)
    assert not chosen.folder.exists(), done.text
    assert not w.holds(chosen.branch_key)
    assert w.holds(other.folder_key)
    assert w.holds(other.branch_key)


@pytest.mark.parametrize(
    "session",
    [
        pytest.param(" ", id="blank"),
        pytest.param("*", id="pattern"),
        pytest.param("?" * 36, id="letter-pattern"),
        pytest.param(OTHER_SESSION[:8], id="cut-short"),
        pytest.param(f"{OTHER_SESSION} ", id="space-after"),
        pytest.param(f"../demo/{OTHER_SESSION}", id="path-escape"),
    ],
)
def test_wrong_session_id_does_not_skip_the_wait(armed: World, session: str) -> None:
    helper = armed.helper(folder=True)
    armed.age(time.time())
    armed.settings(delete_without_asking=True)
    done = armed.run("apply", "--session", session)
    assert armed.holds(helper.folder_key), done.text


# ---------- the server ----------


def test_listed_server_branch_still_vouches(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.put("kept", helper.head)
    listed = armed.run("list", "--all")
    assert listed.kind(f"remote:origin/kept@{helper.head}") == "ask"
    assert listed.kind(helper.branch_key) == "safe"
    assert armed.run("apply", "--all").code == 0
    assert not armed.holds(helper.branch_key)


IN_DEFAULT = "its commit is in the default branch"
WAS_MERGED = "it was the head of a merged pull request"
NEITHER = "neither in the default branch nor the head of a merged pull request"


def test_server_branches_are_listed_with_their_reason(w: World) -> None:
    newer, merged = w.commit("newer", w.id("main")), w.commit("merged by pull")
    w.put("main", newer)
    w.pulls(pull(merged), pull(w.commit("fork"), fork=True))
    w.pulls(pull(w.commit("other base")), base="next")
    clone = w.root / "clone"
    w.git("clone", "-q", str(w.server), str(clone))
    w.git("commit", "-q", "--allow-empty", "-m", "not here", at=clone)
    w.git("push", "-q", "origin", "HEAD:refs/heads/not-here", at=clone)
    w.settings(temporary_prefixes=["tmp/"], protected_branches=["keep-me"])
    wanted = {
        "older": (w.id("base"), "ask", "delete", IN_DEFAULT),
        "newest": (newer, "ask", "delete", IN_DEFAULT),
        "squashed": (merged, "ask", "delete", WAS_MERGED),
        "on-top": (w.commit("on top", merged), "ask", "keep", NEITHER),
        "from-a-fork": (w.commit("fork"), "ask", "keep", NEITHER),
        "other-base": (w.commit("other base"), "ask", "keep", NEITHER),
        "tmp/x": (merged, "held", "", ""),
        "keep-me": (merged, "held", "", ""),
        "release/2": (merged, "held", "", ""),
    }
    for name, (commit, *_) in wanted.items():
        w.put(name, commit)
    wanted["main"] = (newer, "held", "", "")
    not_here = w.branches(w.server)["not-here"]
    wanted["not-here"] = (not_here, "ask", "keep", NEITHER)
    listed = w.run("list", "--all")
    for name, (commit, kind, advice, reason) in wanted.items():
        found, said = listed.item(f"remote:origin/{name}@{commit}")
        assert found == kind, f"{name}:\n{listed.text}"
        assert reason in said, f"{name}:\n{listed.text}"
        assert advice in said.replace(reason, ""), f"{name}:\n{listed.text}"


def test_default_branch_is_the_one_of_the_same_server(w: World) -> None:
    backup, commit = w.root / "backup.git", w.id("main")
    w.git("init", "-q", "--bare", "-b", "main", str(backup))
    w.git("remote", "add", "backup", str(backup))
    w.put("main", w.id("base"), backup)
    for server in (w.server, backup):
        w.put("same", commit, server)
    listed = w.run("list", "--all")
    assert IN_DEFAULT in listed.line(f"remote:origin/same@{commit}")
    assert NEITHER in listed.line(f"remote:backup/same@{commit}")


def test_default_branch_is_read_from_the_server_not_from_here(w: World) -> None:
    w.put("main", w.id("base"))
    w.put("ahead", w.id("main"))
    listed = w.run("list", "--all")
    assert NEITHER in listed.line(f"remote:origin/ahead@{w.id('main')}")


def test_script_changes_nothing_on_the_server(armed: World) -> None:
    helper = armed.helper(head=armed.commit("work"))
    armed.git("push", "-q", "-u", "origin", helper.branch)
    armed.pulls(pull(helper.head))
    armed.watch_git()
    before = armed.branches(armed.server)
    key = f"remote:origin/{helper.branch}@{helper.head}"
    done = armed.run("apply", "--all", "--pick", key)
    assert done.code == 1, "a server branch can never be picked"
    assert done.naming(key)
    assert armed.branches(armed.server) == before, done.text
    assert not armed.holds(helper.branch_key)
    assert not [x for x in armed.calls("git") if "push " in x]
    assert "git push" not in done.text + armed.run("list", "--all").text


# ---------- list ----------


def test_list_all_adds_every_branch_folder_and_server_branch(w: World) -> None:
    head = w.id("merged")
    folder = w.root / "elsewhere"
    w.git("branch", "mine", head)
    w.git("worktree", "add", "-q", "-b", "yours", str(folder), head)
    w.put("theirs", head)
    listed, everything = w.run("list"), w.run("list", "--all")
    names = [
        f"branch:mine@{head}",
        f"folder:{folder}@{head}",
        f"remote:origin/theirs@{head}",
    ]
    assert [listed.kind(key) for key in names] == ["", "", ""]
    assert [everything.kind(key) for key in names] == ["ask", "ask", "ask"]


def test_own_option_leaves_out_other_sessions_helpers(w: World) -> None:
    mine = w.helper(FIRST, session=SESSION, folder=True)
    other = w.helper(SECOND, folder=True)
    w.settings(delete_without_asking=True)
    listed = w.run("list", "--own")
    assert listed.kind(mine.folder_key) == "safe"
    assert listed.kind(mine.branch_key) == "safe"
    assert listed.kind(other.folder_key) == ""
    assert listed.kind(other.branch_key) == ""
    done = w.run("apply", "--own", "--pick", other.folder_key)
    assert not mine.folder.exists(), done.text
    assert not w.holds(mine.branch_key)
    assert w.holds(other.folder_key)
    assert w.holds(other.branch_key)


def test_list_changes_no_file(w: World) -> None:
    helper = w.helper(folder=True)
    for path in (w.repo, helper.folder):
        os.utime(path / "tracked.txt", (LONG_AGO, LONG_AGO))
    before = w.files()
    assert w.run("list", "--all").code == 0
    assert w.files() == before


# ---------- check: a session ----------


@pytest.mark.parametrize("where", ["main-checkout", "linked-folder"])
def test_check_passes_when_nothing_is_left(w: World, where: str) -> None:
    w.helper(folder=True, session=OTHER_SESSION)
    at = w.own_tree() if where == "linked-folder" else w.repo
    done = w.run("check", at=at)
    assert done.code == 0, done.text


def test_branches_made_in_the_main_checkout_are_not_left_over(w: World) -> None:
    w.make(w.repo, "side")
    assert w.run("check").code == 0


def test_check_counts_commits_in_a_repository_with_no_server(w: World) -> None:
    for name in ("remote", "remove", "origin"), ("commit", "--allow-empty", "-qm", "x"):
        w.git(*name)
    done = w.run("check")
    assert done.code == 1
    assert done.every_key(), done.text


@pytest.mark.parametrize("shape", ["git-folder-apart", "bare-with-folders"])
def test_check_and_list_work_in_other_layouts(w: World, shape: str) -> None:
    at = w.repo
    if shape == "git-folder-apart":
        apart = ("init", "-q", "--separate-git-dir", str(w.root / "apart"))
        w.git(*apart)
    else:
        bare, at = w.root / "bare.git", w.root / "desk"
        w.git("clone", "-q", "--bare", str(w.server), str(bare))
        w.git("worktree", "add", "-q", "-b", "topic", str(at), "main", at=bare)
    listed, done = w.run("list", at=at), w.run("check", at=at)
    assert listed.code == 0, listed.text
    keys = done.every_key()
    assert done.code == (1 if keys else 0), done.text
    picks = [x for key in keys for x in ("--defer", key)]
    assert w.run("apply", *picks, at=at).code == 0
    assert w.run("check", at=at).code == 0


@pytest.mark.parametrize("at", ["main-checkout", "linked-folder"])
def test_check_fails_while_an_operation_is_in_progress(w: World, at: str) -> None:
    folder = w.own_tree() if at == "linked-folder" else w.repo
    where = git_folder(w, folder) if at == "linked-folder" else w.repo / ".git"
    for name in OPERATIONS:
        path = start_operation(w, where, name)
        done = w.run("check", at=folder)
        assert (name, done.code) == (name, 1), done.text
        assert done.every_key(), f"{name} can't be deferred:\n{done.text}"
        path.rmdir() if path.is_dir() else path.unlink()
    assert w.run("check", at=folder).code == 0


@pytest.mark.parametrize("orphan", [False, True], ids=["switched", "orphan"])
@pytest.mark.parametrize("at", ["main-checkout", "linked-folder"])
def test_check_names_commits_left_on_a_detached_head(
    w: World, at: str, orphan: bool
) -> None:
    folder = w.own_tree() if at == "linked-folder" else w.repo
    commit = leave_detached_commit(w, folder, orphan=orphan)
    done = w.run("check", at=folder)
    assert done.code == 1, done.text
    assert done.naming(commit[:7]), done.text


@pytest.mark.parametrize("ref", ["refs/heads/mine", "refs/remotes/origin/mine"])
def test_check_passes_when_a_ref_holds_the_detached_commit(w: World, ref: str) -> None:
    folder = w.own_tree()
    w.git("update-ref", ref, leave_detached_commit(w, folder))
    done = w.run("check", at=folder)
    assert done.code == 0, done.text


def fill_own_folder(w: World, state: str, name: str) -> Path:
    """Put something, or nothing, at a path the settings name."""
    place = w.home / "work" / name
    place.parent.mkdir(exist_ok=True)
    if state == "a-link":
        (w.home / "empty").mkdir()
        place.symlink_to(w.home / "empty")
    elif state != "missing":
        place.mkdir()
    if state == "a-file-inside":
        (place / "note.md").touch()
    if state == "a-link-inside":
        (place / "link").symlink_to("nowhere")
    return place


@pytest.mark.parametrize("whose", ["session", "helper"])
@pytest.mark.parametrize(
    ("state", "left"),
    [
        ("missing", False),
        ("empty", False),
        ("a-file-inside", True),
        ("a-link-inside", True),
        ("a-link", True),
    ],
)
def test_own_folders_must_be_empty(
    w: World, whose: str, state: str, left: bool
) -> None:
    w.record(FIRST, SESSION, finished=False)
    name = {"session": SESSION, "helper": FIRST}[whose]
    place = fill_own_folder(w, state, name)
    w.settings(own_folders=[f"~/work/{{{whose}}}"])
    words = () if whose == "session" else ("--helper", FIRST)
    done = w.run("check", *words)
    assert done.code == left, done.text
    assert (f"path:{place}" in done.every_key()) == left, done.text
    other = ("--helper", FIRST) if whose == "session" else ()
    assert not w.run("check", *other).naming(str(place))


def test_own_folders_are_neither_listed_nor_deleted(armed: World) -> None:
    place = fill_own_folder(armed, "a-file-inside", SESSION)
    armed.settings(delete_without_asking=True, own_folders=["~/work/{session}"])
    assert not armed.run("list", "--all").naming(str(place))
    assert armed.run("apply").code == 0
    assert (place / "note.md").is_file()


def test_check_reads_only_the_calling_sessions_records(w: World) -> None:
    before = w.run("check")
    w.record(FIRST).write_text("{")
    assert w.run("check") == before
    w.record(SECOND, SESSION).write_text("{")
    done = w.run("check")
    assert done.code == 0, done.text
    assert done.text != before.text, "the session's own broken record is not reported"


def commit_unpushed(w: World, folder: Path) -> str:
    w.git("reset", "-q", "--hard", w.commit("work"), at=folder)
    return "topic/desk"


def commit_detached(w: World, folder: Path) -> str:
    commit = w.commit("work")
    w.git("checkout", "-q", "--detach", commit, at=folder)
    return commit[:7]


def push_as_temporary(w: World, folder: Path) -> str:
    commit_unpushed(w, folder)
    w.git("push", "-q", "origin", "topic/desk:refs/heads/tmp/desk", at=folder)
    w.settings(temporary_prefixes=["tmp/"])
    return "topic/desk"


def make_branch(w: World, folder: Path) -> str:
    w.git("checkout", "-q", "-b", "side", at=folder)
    w.git("checkout", "-q", "topic/desk", at=folder)
    return "side"


def edit_file(w: World, folder: Path) -> str:
    modify(w, folder)
    return "tracked.txt"


def stage_file(w: World, folder: Path) -> str:
    stage(w, folder)
    return "tracked.txt"


def new_file(w: World, folder: Path) -> str:
    add_untracked(w, folder)
    return "notes.txt"


def helper_branch(w: World, folder: Path) -> str:
    return w.helper(session=SESSION).branch


def helper_folder(w: World, folder: Path) -> str:
    return str(w.helper(session=SESSION, folder=True).folder)


@pytest.mark.parametrize(
    ("leave", "names_it"),
    [
        (edit_file, False),
        (stage_file, False),
        (new_file, False),
        (commit_unpushed, False),
        (commit_detached, False),
        (push_as_temporary, False),
        (make_branch, True),
        (helper_branch, True),
        (helper_folder, True),
    ],
)
def test_check_fails_for_each_thing_a_session_leaves(
    w: World, leave: Callable[[World, Path], str], names_it: bool
) -> None:
    folder = w.own_tree()
    w.age()
    assert w.run("check", at=folder).code == 0
    name = leave(w, folder)
    done = w.run("check", at=folder)
    assert done.code == 1, done.text
    assert done.out.strip()
    assert not names_it or done.naming(name), f"{name} is not named:\n{done.text}"


def test_check_names_an_unfinished_helper_as_running(w: World) -> None:
    helper = w.helper(session=SESSION, folder=True, finished=False)
    done = w.run("check")
    assert done.code == 1
    assert done.naming(helper.id, "running")


def follow(w: World, line: str, at: Path) -> None:
    """Run the command that a line of ``check`` ends with."""
    found = re.search(r"(?:leftovers\.py|git) .*", line)
    assert found, f"no command to run in: {line}"
    program, *words = shlex.split(found[0].rstrip("`"))
    if program == "git":
        w.git(*words, at=at, ok=False)
    else:
        w.run(*words, at=at)


def test_steps_that_check_prints_for_a_session_clear_everything(w: World) -> None:
    folder = w.own_tree()
    w.make(folder, "side")
    w.helper("c0", session=SESSION)
    w.helper("c1", w.commit("work"), session=SESSION)
    w.helper("c2", session=SESSION, folder=True)
    for number, head in enumerate(("", w.commit("other"))):
        gone = w.helper(f"d{number}", head, session=SESSION, folder=True)
        shutil.rmtree(gone.folder)
    first = w.run("check", at=folder)
    assert (first.code, len(first.every_key())) == (1, 9), first.text
    for line in first.out.splitlines() + w.run("check", at=folder).out.splitlines():
        follow(w, line, folder)
    done = w.run("check", at=folder)
    assert done.code == 0, done.text


@pytest.mark.parametrize("spoil", [modify, add_untracked])
def test_step_for_a_helpers_unsaved_files_is_not_a_pick(
    w: World, spoil: Callable[[World, Path], None]
) -> None:
    helper = w.helper(session=SESSION, folder=True)
    spoil(w, helper.folder)
    done = w.run("check")
    assert done.code == 1
    lines = done.naming(str(helper.folder))
    assert not [x for x in lines if "--pick" in x], done.text
    assert [x for x in lines if re.search("commit or remove", x)], done.text


def test_every_key_that_check_and_list_print_can_be_deferred(w: World) -> None:
    folder = w.own_tree()
    w.git("reset", "-q", "--hard", w.commit("work"), at=folder)
    w.make(folder, "side")
    leave_detached_commit(w, folder)
    modify(w, folder)
    start_operation(w, git_folder(w, folder), "MERGE_HEAD")
    w.helper("c0", session=SESSION)
    w.helper("c1", session=SESSION, folder=True, finished=False)
    modify(w, w.helper("c2", session=SESSION, folder=True).folder)
    shutil.rmtree(w.helper("c3", session=SESSION, folder=True).folder)
    w.put("theirs", w.id("merged"))
    w.git("branch", "mine", w.id("merged"))
    fill_own_folder(w, "a-file-inside", SESSION)
    w.settings(own_folders=["~/work/{session}"])
    done = w.run("check", at=folder)
    lines = [x for x in done.out.splitlines() if x.strip()]
    assert done.code == 1
    assert len(done.every_key()) == len(lines), f"a line has no key:\n{done.text}"
    listed = w.run("list", "--all", at=folder).every_key()
    assert {x.partition(":")[0] for x in listed} == {"branch", "folder", "remote"}
    keys = {*done.every_key(), *listed}
    before = (w.branches(), w.git("worktree", "list"))
    deferring = w.run("apply", *(x for k in keys for x in ("--defer", k)), at=folder)
    assert deferring.code == 0, deferring.text
    assert (w.branches(), w.git("worktree", "list")) == before
    assert {x["key"] for x in w.deferred()} == keys
    done = w.run("check", at=folder)
    assert done.code == 0, done.text


def test_check_takes_the_session_from_the_option(w: World) -> None:
    w.helper(session=OTHER_SESSION)
    assert w.run("check").code == 0
    assert w.run("check", "--session", OTHER_SESSION).code == 1


# ---------- check: one helper ----------


def test_check_hands_a_helpers_folder_and_branch_to_the_parent(w: World) -> None:
    helper = w.helper(folder=True, head=w.commit("work"), finished=False)
    done = w.run("check", "--helper", FIRST, at=helper.folder, session="")
    assert done.code == 0, done.text
    assert done.naming("handed to the parent", str(helper.folder))
    assert done.naming("handed to the parent", helper.branch)


@pytest.mark.parametrize("path", [False, True], ids=["no-folder", "folder-gone"])
def test_check_passes_for_a_helper_that_left_nothing(w: World, path: bool) -> None:
    fields = {"worktreePath": "/gone", "worktreeBranch": "gone"} if path else {}
    w.record(FIRST, SESSION, **fields)
    done = w.run("check", "--helper", f"agent-{FIRST}")
    assert done.code == 0, done.text


def test_check_judges_a_helper_whose_folder_was_removed_by_hand(w: World) -> None:
    helper = w.helper(folder=True)
    shutil.rmtree(helper.folder)
    done = w.run("check", "--helper", FIRST)
    assert done.code != 2, done.text
    assert done.naming(str(helper.folder)), done.text


def test_step_that_check_prints_for_a_helpers_branch_clears_it(w: World) -> None:
    helper = w.helper(folder=True, finished=False)
    w.make(helper.folder, "side")
    done = w.run("check", "--helper", FIRST, at=helper.folder)
    (line,) = [x for x in done.out.splitlines() if "branch:side@" in x]
    follow(w, line, helper.folder)
    done = w.run("check", "--helper", FIRST, at=helper.folder)
    assert done.code == 0, done.text


def switch_away(w: World, folder: Path) -> str:
    w.git("checkout", "-q", "--detach", at=folder)
    return f"worktree-agent-{FIRST}"


def make_helper_branch(w: World, folder: Path) -> str:
    w.git("checkout", "-q", "-b", "side", at=folder)
    w.git("checkout", "-q", f"worktree-agent-{FIRST}", at=folder)
    return "side"


@pytest.mark.parametrize(
    ("leave", "names_it"),
    [
        (edit_file, False),
        (stage_file, False),
        (new_file, False),
        (switch_away, True),
        (make_helper_branch, True),
    ],
)
def test_check_fails_for_each_thing_a_helper_leaves(
    w: World, leave: Callable[[World, Path], str], names_it: bool
) -> None:
    helper = w.helper(folder=True, finished=False)
    name = leave(w, helper.folder)
    done = w.run("check", "--helper", FIRST, at=helper.folder)
    assert done.code == 1, done.text
    left = [x for x in done.naming(name) if "handed to the parent" not in x]
    assert not names_it or left, f"{name} is not named as left:\n{done.text}"


# ---------- check: could not judge ----------


@pytest.mark.parametrize(
    "helper",
    [
        pytest.param("", id="empty"),
        pytest.param(" ", id="blank"),
        pytest.param("agent-", id="prefix-only"),
        pytest.param("a99c0de9", id="unknown"),
        pytest.param(FIRST[:4], id="cut-short"),
        pytest.param(FIRST + "0", id="one-digit-more"),
        pytest.param(FIRST.upper(), id="upper-case"),
        pytest.param(f"agent-agent-{FIRST}", id="doubled-prefix"),
        pytest.param(f" {FIRST}", id="space-before"),
        pytest.param(f"{FIRST} ", id="space-after"),
        pytest.param("*", id="pattern"),
        pytest.param("a8?c0de1", id="one-letter-pattern"),
        pytest.param(f"x/../agent-{FIRST}", id="path-escape"),
        pytest.param(f"{FIRST}\n", id="newline-after"),
        pytest.param("a" * 50_000, id="very-long"),
    ],
)
def test_wrong_helper_id_cannot_be_judged(w: World, helper: str) -> None:
    w.helper(session=SESSION)
    done = w.run("check", "--helper", helper)
    assert done.code == 2, done.text


@pytest.mark.parametrize("command", ["list", "apply", "check"])
@pytest.mark.parametrize("repo", ["", "missing", "a-file", "plain", "x" * 5000])
def test_wrong_repository_cannot_be_run_on(w: World, command: str, repo: str) -> None:
    (w.root / "plain").mkdir()
    (w.root / "a-file").touch()
    done = w.run(command, "--repo", repo, at=w.root)
    assert done.code == 2, done.text


def test_repository_option_replaces_the_current_folder(w: World) -> None:
    helper = w.helper()
    done = w.run("list", "--repo", str(w.repo), at=w.root)
    assert done.kind(helper.branch_key) == "safe"


def test_check_without_a_session_or_a_helper_cannot_judge(w: World) -> None:
    assert w.run("check", session="").code == 2


@pytest.mark.parametrize(
    "words",
    [
        "",
        "tidy",
        "Apply",
        "apply --force",
        "apply --pick",
        "list --pick x",
        "check --all",
        "check --own",
        "list --own --all",
        "apply --all --own",
    ],
)
def test_wrong_arguments_stop_the_run(armed: World, words: str) -> None:
    before = armed.branches()
    assert armed.run(*words.split()).code == 2
    assert armed.branches() == before


# ---------- check: what it costs and touches ----------


def test_check_uses_no_network(w: World) -> None:
    folder = w.own_tree()
    w.watch_git()
    shutil.move(w.server, w.root / "away")
    assert w.run("check", at=folder).code == 0
    make_branch(w, folder)
    assert w.run("check", at=folder).code == 1
    assert w.calls("gh") == []
    assert w.calls("git")
    network = re.compile(
        r"\b(ls-remote(?! --get-url)|fetch|pull|push|remote update|remote show)\b"
    )
    assert [x for x in w.calls("git") if network.search(x)] == []


def test_check_changes_no_file(w: World) -> None:
    folder = w.own_tree()
    helper = w.helper(folder=True, session=SESSION)
    for path in (folder, helper.folder):
        os.utime(path / "tracked.txt", (LONG_AGO, LONG_AGO))
    before = w.files()
    assert w.run("check", at=folder).code == 1
    assert w.run("check", "--helper", FIRST, at=helper.folder).code == 0
    assert w.files() == before


def test_check_runs_as_many_git_calls_for_60_branches_as_for_5(w: World) -> None:
    folder = w.own_tree()
    w.watch_git()

    def calls_with(first: int, last: int) -> int:
        for number in range(first, last):
            w.git("checkout", "-q", "-b", f"side{number}", at=folder)
        w.git("checkout", "-q", "topic/desk", at=folder)
        before = len(w.calls("git"))
        done = w.run("check", at=folder)
        assert (done.code, len(done.naming("side"))) == (1, last)
        return len(w.calls("git")) - before

    few = calls_with(0, 5)
    assert few > 0
    assert calls_with(5, 60) == few


def test_at_most_four_folders_are_looked_at_at_a_time(w: World) -> None:
    folders(w, [str(number) for number in range(10)])
    w.before_git(
        'case "$*" in *status*) ;; *) exit 0;; esac\n'
        'mkdir "$FAKES/now.$$"; sleep 0.2\n'
        'ls -d "$FAKES"/now.* | wc -l >> "$FAKES/together"; rmdir "$FAKES/now.$$"'
    )
    assert w.run("list").code == 0
    together = [int(x) for x in (w.fakes / "together").read_text().split()]
    assert len(together) >= 10
    assert max(together) <= 4


@pytest.mark.parametrize("command", ["list", "apply", "check"])
def test_too_old_git_stops_the_run_and_says_so(armed: World, command: str) -> None:
    armed.watch_git()
    (armed.fakes / "bin" / "git").write_text(
        "#!/bin/sh\n"
        'case "$*" in *version*) echo "git version 2.20.1"; exit 0;; esac\n'
        'case "$*" in *--path-format*) echo "--path-format=absolute"; echo .git;; esac\n'
        'echo "error: unknown option" >&2; exit 129\n'
    )
    done = armed.run(command)
    assert done.code == 2, done.text
    assert re.search(r"git\b.*(old|\d\.\d+|newer|later|needs)", done.err), done.text
    assert f"worktree-agent-{CONTROL}" in armed.branches()


# ---------- deferred items ----------


def test_deferred_item_passes_check_until_its_commit_changes(w: World) -> None:
    helper = w.helper(session=SESSION)
    assert w.run("apply", "--defer", helper.branch_key).code == 0
    assert w.holds(helper.branch_key)
    done = w.run("check")
    assert done.code == 0, done.text
    assert done.naming(f"deferred by {SESSION}", helper.branch)
    assert "deferred" in w.run("list", "--all").line(helper.branch_key)
    w.git("update-ref", f"refs/heads/{helper.branch}", w.id("main"))
    assert w.run("check").code == 1


def test_deferral_is_shared_by_every_folder_of_the_repository(w: World) -> None:
    folder = w.own_tree()
    helper = w.helper(session=SESSION, folder=True)
    keys = ("--defer", helper.branch_key, "--defer", helper.folder_key)
    assert w.run("apply", *keys, at=folder).code == 0
    assert (w.repo / ".git" / "simplicity" / "deferred.jsonl").is_file()
    assert w.run("check").code == 0
    assert w.holds(helper.folder_key)


def test_deferring_adds_one_line_with_key_time_and_session(w: World) -> None:
    first, second = w.helper(FIRST), w.helper(SECOND)
    for helper in (first, second):
        assert w.run("apply", "--defer", helper.branch_key).code == 0
    lines = w.deferred()
    assert [x["key"] for x in lines] == [first.branch_key, second.branch_key]
    assert all(SESSION in x.values() for x in lines)
    assert all(len(x) >= 3 for x in lines), "the time is missing"


def test_deferring_alone_deletes_nothing_whatever_the_settings(w: World) -> None:
    deferred, other = w.helper(FIRST, folder=True), w.helper(SECOND)
    w.settings(delete_without_asking=True)
    assert w.run("apply", "--defer", deferred.branch_key).code == 0
    assert w.holds(deferred.folder_key)
    assert w.holds(other.branch_key)


def test_picking_and_deferring_in_one_run_do_both(w: World) -> None:
    picked, deferred = w.helper(FIRST), w.helper(SECOND)
    words = ("--pick", picked.branch_key, "--defer", deferred.branch_key)
    assert w.run("apply", *words).code == 0
    assert set(w.branches()) == {"main", deferred.branch}
    assert [x["key"] for x in w.deferred()] == [deferred.branch_key]


def test_deferred_item_outlives_a_later_run_that_deletes(armed: World) -> None:
    helper = armed.helper()
    assert armed.run("apply", "--defer", helper.branch_key).code == 0
    assert armed.run("apply").code == 0
    assert set(armed.branches()) == {"main", helper.branch}


def test_runs_at_the_same_time_lose_no_deferral(w: World) -> None:
    keys = [w.helper(f"c{n}").branch_key for n in range(8)]
    with ThreadPoolExecutor(len(keys)) as pool:
        done = [*pool.map(lambda key: w.run("apply", "--defer", key), keys)]
    assert [x.code for x in done] == [0] * len(keys)
    assert sorted(x["key"] for x in w.deferred()) == sorted(keys)


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("KEY", id="words"),
        pytest.param('{"key": "KEY", "time": "now", "sess', id="cut-short"),
        pytest.param('["KEY"]', id="list"),
        pytest.param('"KEY"', id="text"),
        pytest.param("null", id="null"),
        pytest.param('{"kez": "KEY", "time": "now", "session": "s"}', id="no-key"),
        pytest.param('{"key": ["KEY"], "time": "now", "session": "s"}', id="key-list"),
        pytest.param('{"key": null, "time": "now", "session": "s"}', id="key-null"),
        pytest.param("\0\0\0\0", id="zero-bytes"),
        pytest.param("\udcff", id="not-utf-8"),
        pytest.param("[" * 100_000, id="very-deep"),
    ],
)
def test_damaged_deferred_line_warns_and_defers_nothing(w: World, line: str) -> None:
    good, bad = w.helper(FIRST, session=SESSION), w.helper(SECOND, session=SESSION)
    assert w.run("apply", "--defer", good.branch_key).code == 0
    log = w.repo / ".git" / "simplicity" / "deferred.jsonl"
    text = line.replace("KEY", bad.branch_key) + "\n" + log.read_text()
    log.write_text(text, errors="surrogateescape")
    done = w.run("check")
    assert done.code == 1, done.text
    assert done.err.strip(), "a damaged line should give a warning"
    assert done.naming("deferred by", good.branch)
    assert not done.naming("deferred by", bad.branch)
    w.git("branch", "-D", bad.branch)
    assert w.run("check").code == 0, "a damaged line must not fail the check itself"


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("", id="empty"),
        pytest.param(" ", id="blank"),
        pytest.param("{name}", id="bare-name"),
        pytest.param("branch:{name}", id="no-commit"),
        pytest.param("branch:{name}@", id="empty-commit"),
        pytest.param("branch:{name}@{short}", id="short-commit"),
        pytest.param("branch:{name}@HEAD", id="ref-for-commit"),
        pytest.param("tag:{name}@{id}", id="unknown-kind"),
        pytest.param("Branch:{name}@{id}", id="wrong-case-kind"),
        pytest.param(" branch:{name}@{id}", id="space-before"),
        pytest.param("branch:{name}@{id} ", id="space-after"),
        pytest.param("path:notes", id="relative-path"),
        pytest.param("path:", id="empty-path"),
    ],
)
def test_wrong_defer_key_is_refused_and_defers_nothing(w: World, shape: str) -> None:
    helper = w.helper(session=SESSION)
    short = helper.head[:12]
    key = shape.format(name=helper.branch, id=helper.head, short=short)
    assert w.run("apply", "--defer", key).code != 0
    assert w.deferred() == []
    assert w.run("check").code == 1


# ---------- settings ----------


def assert_defaults(w: World, raw: str) -> None:
    """Check a bad file gives defaults, one warning and the same exit code."""
    helper = w.helper()
    w.settings(raw)
    done = w.run("apply")
    assert done.code == 0, done.text
    assert w.holds(helper.branch_key), f"{raw[:80]} was acted on:\n{done.text}"
    warnings = [x for x in done.err.splitlines() if x.strip()]
    assert len(warnings) == 1, f"{raw[:80]} should give one warning:\n{done.err}"


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(" ", id="blank"),
        pytest.param('{"delete_without_asking": true', id="cut-short"),
        pytest.param('{"delete_without_asking": true,}', id="trailing-comma"),
        pytest.param('{"delete_without_asking": True}', id="python-word"),
        pytest.param('{"delete_without_asking": true} {}', id="two-documents"),
        pytest.param("null", id="null"),
        pytest.param('[{"delete_without_asking": true}]', id="list"),
        pytest.param('"delete_without_asking"', id="string"),
        pytest.param("true", id="true"),
        pytest.param("[" * 100_000, id="very-deep"),
    ],
)
def test_settings_file_that_is_not_an_object(w: World, raw: str) -> None:
    assert_defaults(w, raw)


@pytest.mark.parametrize("kind", ["empty", "not-utf-8", "folder", "unreadable"])
def test_settings_file_that_cannot_be_read(w: World, kind: str) -> None:
    helper = w.helper()
    path = w.repo / ".claude" / "simplicity-cleanup.json"
    path.parent.mkdir(exist_ok=True)
    if kind == "folder":
        path.mkdir()
    else:
        text = b"" if kind == "empty" else b'{"delete_without_asking": true}'
        path.write_bytes(text + (b"\xff" if kind == "not-utf-8" else b""))
    if kind == "unreadable":
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("root reads every file, so none is unreadable")
    done = w.run("apply")
    assert (done.code, len(done.err.splitlines())) == (0, 1), done.text
    assert w.holds(helper.branch_key)


@pytest.mark.parametrize("value", ['"true"', '"yes"', '""', "1", "0", "null", "[true]"])
def test_wrong_delete_without_asking(w: World, value: str) -> None:
    assert_defaults(w, f'{{"delete_without_asking": {value}}}')


@pytest.mark.parametrize(
    ("first", "last"),
    [("true", '"yes"'), ('"yes"', "true"), ("true", "false"), ("true", "null")],
)
def test_duplicate_setting_never_deletes_from_a_refused_file(
    w: World, first: str, last: str
) -> None:
    helper = w.helper()
    key = '"delete_without_asking"'
    w.settings(f"{{{key}: {first}, {key}: {last}}}")
    done = w.run("apply")
    assert done.code == 0, done.text
    may_go = last == "true" and not done.err
    assert w.holds(helper.branch_key) or may_go, done.text


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("-1", id="below"),
        pytest.param("8761", id="above"),
        pytest.param("1000000", id="far-above"),
        pytest.param(str(24 + 2**16), id="wraps-16"),
        pytest.param(str(24 + 2**32), id="wraps-32"),
        pytest.param(str(24 + 2**64), id="wraps-64"),
        pytest.param("9" * 400, id="huge"),
        pytest.param("24.5", id="decimal"),
        pytest.param("1e999", id="infinite"),
        pytest.param("NaN", id="not-a-number"),
        pytest.param("true", id="true"),
        pytest.param("null", id="null"),
        pytest.param("[24]", id="list"),
        pytest.param('"24"', id="text"),
        pytest.param('""', id="empty-text"),
        pytest.param('"24h"', id="letters"),
        pytest.param('" 24 "', id="spaces"),
        pytest.param('"+24"', id="sign"),
        pytest.param('"2_4"', id="underscore"),
        pytest.param('"\u0662\u0664"', id="other-digits"),
        pytest.param('"0x18"', id="base-prefix"),
        pytest.param('"2.4e1"', id="scientific"),
    ],
)
def test_wrong_quiet_hours(w: World, value: str) -> None:
    assert_defaults(w, f'{{"delete_without_asking": true, "quiet_hours": {value}}}')


LIST_FAULTS = {
    "text-for-list": '"/tmp/{session}"',
    "object-for-list": '{"/tmp/{session}": true}',
    "true-for-list": "true",
    "null-for-list": "null",
    "empty-text": '[""]',
    "number-inside": '["/tmp/{session}", 5]',
    "null-inside": "[null]",
    "list-inside": '[["/tmp/{session}"]]',
}


@pytest.mark.parametrize("value", LIST_FAULTS.values(), ids=LIST_FAULTS)
@pytest.mark.parametrize("key", ["temporary_prefixes", "protected_branches"])
def test_wrong_name_list(w: World, key: str, value: str) -> None:
    assert_defaults(w, f'{{"delete_without_asking": true, "{key}": {value}}}')


PATH_FAULTS = LIST_FAULTS | {
    "relative": '["notes/{session}"]',
    "dot-relative": '["./notes/{session}"]',
    "escape": '["../{session}"]',
    "blank": '[" "]',
    "space-before": '[" /tmp/{session}"]',
    "another-home": '["~other/{session}"]',
    "variable": '["$HOME/{session}"]',
    "placeholder-first": '["{session}"]',
    "no-placeholder": '["/tmp/work"]',
    "unknown-placeholder": '["/tmp/{user}"]',
    "wrong-case-placeholder": '["/tmp/{Session}"]',
    "one-without-placeholder": '["/tmp/{session}", "/tmp/work"]',
}


@pytest.mark.parametrize("value", PATH_FAULTS.values(), ids=PATH_FAULTS)
def test_wrong_own_folders(w: World, value: str) -> None:
    assert_defaults(w, f'{{"delete_without_asking": true, "own_folders": {value}}}')


@pytest.mark.parametrize(
    "key", ["quite_hours", "Delete_Without_Asking", "", "notes_folders"]
)
def test_unknown_setting_warns_and_the_rest_applies(w: World, key: str) -> None:
    helper = w.helper()
    w.settings(json.dumps({key: False, "delete_without_asking": True}))
    done = w.run("apply")
    assert (done.code, len(done.err.splitlines())) == (0, 1), done.text
    assert not w.holds(helper.branch_key)


def test_missing_settings_file_is_silent(w: World) -> None:
    done = w.run("list")
    assert (done.code, done.err) == (0, "")


@pytest.mark.parametrize("own", [None, False, True], ids=["none", "off", "on"])
def test_settings_come_from_the_calling_folder_else_the_main_checkout(
    w: World, own: bool | None
) -> None:
    folder, helper = w.own_tree(), w.helper()
    w.settings(delete_without_asking=not own)
    if own is not None:
        (folder / ".claude").mkdir()
        path = folder / ".claude" / "simplicity-cleanup.json"
        path.write_text(json.dumps({"delete_without_asking": own}))
    assert w.run("apply", at=folder).code == 0
    assert w.holds(helper.branch_key) == (own is False)


@pytest.mark.parametrize("left", [0, 1])
def test_broken_settings_do_not_change_what_check_returns(w: World, left: int) -> None:
    folder = w.own_tree()
    if left:
        make_branch(w, folder)
    w.settings("{")
    done = w.run("check", at=folder)
    assert done.code == left, done.text
    assert done.err.strip()
