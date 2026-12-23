"""Tests for leftovers.py, the cleanup skill's branch and folder helper.

Every test runs the script as a subprocess against a throwaway repository, a
bare repository standing in for the server, and a throwaway HOME. ``gh`` is a
small fake that answers the one call the script makes the way the real program
does. ``git`` is the real program; a wrapper can log its calls.

The script deletes nothing, so the tests look at what it says. Most of them are
rows of a table: one world is built with every row in it, and each row says what
``list`` makes of the item:

- ``safe``, ``held``, and ``delete`` or ``keep`` for the advice of ``ask``;
- ``unsaved``: advice to keep, and to commit or remove files first;
- ``unsure``: anything that is not ``safe`` and gives no advice to delete.

The server's ``main`` is the line ``base - sub - norules - merged - main``. The
user's checkout sits on ``base``.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import time
import typing
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "leftovers.py"
REAL_GIT = shutil.which("git") or "git"
SESSION = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-8888-7777-6666-555555555555"
LONG_AGO = 1_577_836_800
HOUR = 3600
NO_COMMIT = "0" * 40
OUTPUT = ["target", "node_modules", ".venv", "dist", "build", ".next", ".turbo"]
OUTPUT += ["__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"]
TOOLS = ["sh", "lsof", "ps", "sed", "cat", "uname", "basename", "dirname", "env"]
OPERATIONS = ["rebase-merge/", "rebase-apply/", "sequencer/", "MERGE_HEAD"]
OPERATIONS += ["MERGE_AUTOSTASH", "CHERRY_PICK_HEAD", "REVERT_HEAD"]
OPERATIONS += ["BISECT_START", "BISECT_LOG"]
ID = "[0-9a-f]{40,64}"
ITEM = re.compile(
    rf"(?:(safe|held) |ask  )(folder:.+?@{ID}(?:\+[0-9a-f]+)?|(?:branch|remote):.+?@{ID})  "
    r"(?:(delete|keep): )?(.+?)(?:, deferred by (\S+))?"
)
LEFT = re.compile(
    rf"((?:branch|folder|files):.+?@{ID}(?:\+[0-9a-f]+)?|path:/\S*[^\s:])"
)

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


class Item(typing.NamedTuple):
    """What ``list`` says about one item."""

    kind: str
    reason: str
    deferred: str


@dataclass(frozen=True)
class Done:
    """What one run of the script printed and returned."""

    code: int
    out: str
    err: str
    root: str

    @property
    def text(self) -> str:
        """Return all output without the test's own folder, whose name is noise."""
        return (self.out + self.err).replace(self.root, "")

    def naming(self, *words: str) -> list[str]:
        """Return the printed lines that hold every one of ``words``."""
        wanted = [x.replace(self.root, "") for x in words]
        return [x for x in self.text.splitlines() if all(w in x for w in wanted)]

    @property
    def items(self) -> dict[str, Item]:
        """Return what ``list`` printed, by key; the kind of ``ask`` has its advice."""
        found: dict[str, Item] = {}
        for line in self.out.splitlines():
            match = ITEM.fullmatch(line)
            assert match or not line.startswith(("safe", "ask", "held")), line
            if match:
                sure, key, advice, reason, by = match.groups()
                assert bool(sure) != bool(advice), f"class and advice clash: {line}"
                assert key not in found, f"listed twice: {line}"
                found[key] = Item(sure or f"ask {advice}", reason, by or "")
        return found

    @property
    def left(self) -> dict[str, str]:
        """Return what ``check`` printed, by key, without the test's own folder."""
        matches = [(LEFT.match(x), x) for x in self.out.splitlines()]
        return {m[1]: x[m.end() :].replace(self.root, "") for m, x in matches if m}


@dataclass(frozen=True)
class Helper:
    """What one helper left: its id, session, folder, first branch and commit."""

    id: str
    session: str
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
        self.git_dir = self.repo / ".git"
        self.server = root / "server.git"
        self.home = root / "home"
        self.fakes = root / "fakes"
        self.count = itertools.count(1)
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

    # ----- building -----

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

    def id(self, name: str) -> str:
        """Return the commit id of one of the starting points."""
        return self.git("rev-parse", f"refs/start/{name}^{{commit}}")

    def commit(self, name: str, parent: str = "", tree: str = "work^{tree}") -> str:
        """Make a commit that no ref holds; its files differ from main's."""
        parent = parent or self.id("merged")
        return self.git("commit-tree", "-p", parent, "-m", name, tree)

    def key(self, folder: Path) -> str:
        """Return a folder's key at the commit it stands on now."""
        return f"folder:{folder}@{self.git('rev-parse', 'HEAD', at=folder)}"

    def admin(self, folder: Path) -> Path:
        """Return the folder git keeps about a linked folder, or the main one."""
        name = "worktrees/" + folder.name
        return self.git_dir if folder == self.repo else self.git_dir / name

    def record(self, helper: str, session: str = SESSION, **fields: typing.Any) -> Path:
        """Write a helper's record under the throwaway home."""
        folder = self.home / ".claude" / "projects" / "demo" / session / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"agent-{helper}.meta.json"
        path.write_text(json.dumps(fields))
        return path

    def helper(
        self,
        head: str = "",
        *,
        session: str = SESSION,
        folder: bool = True,
        finished: object = True,
        hours: int = 0,
    ) -> Helper:
        """Make what a helper leaves: a branch, a record, and a folder if asked.

        Its last trace is ``hours`` old, or years when that is not given.
        """
        name = f"a{next(self.count):05x}"
        head = head or self.id("merged")
        path = self.repo / ".claude" / "worktrees" / f"agent-{name}"
        made = Helper(name, session, path, f"worktree-agent-{name}", head)
        when = int(time.time()) - hours * HOUR if hours else LONG_AGO
        words = ["branch", "--no-track", made.branch, head]
        if folder:
            words = ["worktree", "add", "-q", "-b", made.branch, str(path), head]
        self.git(*words, when=when)
        names = {"worktreePath": str(path), "worktreeBranch": made.branch}
        self.record(name, session, finished=finished, **names)
        self.touch(made, when)
        return made

    def touch(self, helper: Helper, when: float = LONG_AGO, *names: str) -> None:
        """Date git's own files about a helper, or only the named ones."""
        admin = self.admin(helper.folder)
        files = [admin / x for x in names or ("HEAD", "index", "logs/HEAD")]
        if not names:
            files.append(self.git_dir / "logs" / "refs" / "heads" / helper.branch)
        for path in files:
            if path.exists():
                os.utime(path, (when, when))

    def desk(self, name: str = "desk") -> Path:
        """Make the linked folder that the calling session works in."""
        path = self.repo / ".claude" / "worktrees" / name
        words = ("-b", f"topic/{name}", str(path), self.id("merged"))
        self.git("worktree", "add", "-q", *words)
        return path

    def theirs(self, name: str, head: str = "") -> Path:
        """Make a linked folder of the user's, outside the repository."""
        path = self.root / name
        words = ("-b", f"user/{name}", str(path), head or self.id("merged"))
        self.git("worktree", "add", "-q", *words)
        return path

    def make(self, folder: Path, name: str, start: str = "") -> str:
        """Make a branch in a folder, go back, and return the branch's key."""
        back = self.git("branch", "--show-current", at=folder)
        start = start or self.id("merged")
        self.git("checkout", "-q", "-b", name, start, at=folder)
        self.git("checkout", "-q", back, at=folder)
        return f"branch:{name}@{start}"

    def leave(self, folder: Path, commit: str = "", *, orphan: bool = False) -> str:
        """Stand on a commit without a branch, then go back to the branch."""
        back = self.git("branch", "--show-current", at=folder)
        commit = commit or self.commit(f"left in {folder.name}")
        self.git("checkout", "-q", "--detach", commit, at=folder)
        if orphan:
            self.git("checkout", "-q", "--orphan", "fresh", at=folder)
        self.git("checkout", "-q", "-f", back, at=folder)
        return commit

    def settings(self, raw: str = "", **values: object) -> None:
        """Write the settings file into the main checkout."""
        path = self.repo / ".claude" / "simplicity-cleanup.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(raw or json.dumps(values))

    def put(self, branch: str, commit: str, server: Path | None = None) -> None:
        """Set a branch on a server without this clone's refs noticing.

        Git also moves its own copy when the address is written as a remote's is.
        """
        where = f"{server or self.server}/."
        self.git("push", "-q", "-f", where, f"{commit}:refs/heads/{branch}")

    def add_server(self, name: str, *how: str) -> Path:
        """Make a second bare server and its remote; ``how`` goes to the remote."""
        path = self.root / f"{name}.git"
        self.git("init", "-q", "--template=", "--bare", "-b", "main", str(path))
        self.git("remote", "add", *how, name, str(path))
        return path

    def pulls(self, *pulls: Json, base: str = "main") -> None:
        """Set the pull requests merged into ``base`` that the fake ``gh`` knows."""
        (self.fakes / f"merged-{base}.json").write_text(json.dumps(pulls))

    def watch_git(self, before: str = "") -> None:
        """Log the script's git calls, and run a shell script before each."""
        path = self.fakes / "bin" / "git"
        path.unlink(missing_ok=True)
        path.write_text(GIT_WRAPPER.format(git=REAL_GIT))
        path.chmod(0o755)
        hook = self.fakes / "before-git"
        hook.write_text(f"#!/bin/sh\nPATH=/usr/bin:/bin\ngit='{REAL_GIT}'\n{before}\n")
        hook.chmod(0o755)

    # ----- running and looking -----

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
            timeout=120,
        )
        assert "Traceback" not in done.stderr, done.stderr
        return Done(done.returncode, done.stdout, done.stderr, str(self.root))

    def printed(self, keys: dict[str, str], at: Path | None = None) -> dict[str, str]:
        """Return keys as ``list`` prints them: a folder's may end in a hash."""
        listed = self.run("list", "--all", at=at).items
        whole = {re.sub(rf"(@{ID})\+[0-9a-f]+$", r"\1", x): x for x in listed}
        return {case: whole.get(key, key) for case, key in keys.items()}

    def branches(self, where: Path | None = None) -> dict[str, str]:
        """Return each branch and its commit, here or on a server."""
        shape = "--format=%(refname:lstrip=2) %(objectname)"
        lines = self.git("for-each-ref", shape, "refs/heads", at=where).splitlines()
        return dict(typing.cast("tuple[str, str]", x.split(" ")) for x in lines)

    def there(self) -> set[str]:
        """Return the names of the branches and folders git still knows."""
        listed = self.git("worktree", "list", "--porcelain").splitlines()
        folders = {f"folder:{x[9:]}" for x in listed if x.startswith("worktree ")}
        return folders | {f"branch:{x}" for x in self.branches()}

    def files(self) -> dict[str, tuple[int, bytes]]:
        """Return every file with its time and bytes, the fakes' logs left out."""
        found = [x for x in self.root.rglob("*") if x.is_file()]
        found = [x for x in found if self.fakes not in x.parents]
        return {str(x): (x.stat().st_mtime_ns, x.read_bytes()) for x in found}

    def notes(self, name: str) -> list[Json]:
        """Return the lines of one of the script's own files."""
        path = self.git_dir / "simplicity" / name
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(x) for x in lines]

    def calls(self, program: str) -> list[str]:
        """Return the logged calls of ``git`` or ``gh``."""
        log = self.fakes / f"{program}.log"
        return log.read_text().splitlines() if log.exists() else []


def pull(head: str, cross: object = False) -> Json:
    """Build a merged pull request as ``gh`` knows it."""
    names = {"number": 7, "headRefName": "worktree-agent-a00001", "headRefOid": head}
    return names | {"isCrossRepository": cross}


def build(root: Path, *shape: str) -> World:
    """Build the starting repository, server and fakes."""
    w = World(root)
    for folder in (w.repo / "tools" / "build", w.home, w.fakes / "bin"):
        folder.mkdir(parents=True)
    (w.repo / "tools" / "lib").mkdir()
    for name in ("tracked.txt", "tools/build/run.py", "tools/lib/public.pem"):
        (w.repo / name).write_text("one\n")
    rules = [*(f"{x}/" for x in OUTPUT), "/plain/dist", ".env", ""]
    (w.repo / ".gitignore").write_text("\n".join(rules))
    w.git("init", "-q", "--template=", "-b", "main", *shape)
    (w.git_dir / "info").mkdir()
    (w.git_dir / "info" / "exclude").write_text(
        ".claude/\nprivate/\n*.bak/\nBuild/\n*.csv\n*.sqlite\n"
    )
    w.git("config", "core.fsync", "none")
    w.git("config", "maintenance.auto", "false")  # it forgets old, removed folders
    w.git("add", "-f", ".")
    w.git("commit", "-q", "-m", "base")
    empty, plain = w.git("hash-object", "-w", os.devnull), "HEAD^{tree}"
    trees = {"sub": f"160000,{w.git('rev-parse', 'HEAD')},sub"}
    trees |= {"norules": f"100644,{empty},dist/keep.txt"}
    w.git("update-ref", "refs/start/base", "HEAD")
    last = "HEAD"
    for name in ("sub", "norules", "merged", "main"):
        tree = plain
        if name in trees:
            w.git("update-index", "--add", "--cacheinfo", trees[name])
            if name == "norules":
                w.git("update-index", "--force-remove", ".gitignore")
            tree = w.git("write-tree")
            w.git("read-tree", "HEAD")
        last = w.git("commit-tree", "-p", last, "-m", name, tree)
        w.git("update-ref", f"refs/start/{name}", last)
    w.git("update-index", "--add", "--cacheinfo", f"100644,{empty},work.txt")
    w.git("tag", "work", w.git("commit-tree", "-m", "work", w.git("write-tree")))
    w.git("reset", "-q", "--hard")

    bare = ("--template=", "--bare", "-b", "main", *shape)
    w.git("init", "-q", *bare, str(w.server))
    w.git("remote", "add", "origin", str(w.server))
    w.git("push", "-q", "origin", "refs/start/main:refs/heads/main")
    w.git("fetch", "-q", "origin")
    w.git("remote", "set-head", "origin", "main")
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


def copy(template: Path, root: Path) -> World:
    """Give a test its own copy of the starting state."""
    shutil.copytree(template, root, symlinks=True)
    config = root / "demo repo" / ".git" / "config"
    config.write_text(config.read_text().replace(str(template), str(root)))
    return World(root)


@pytest.fixture
def w(template: Path, tmp_path: Path) -> World:
    return copy(template, tmp_path / "w")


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


# ---------- tables: one world, every row in it ----------

VERDICTS = {
    "safe": {"safe"},
    "delete": {"ask delete"},
    "keep": {"ask keep"},
    "unsaved": {"ask keep"},
    "held": {"held"},
    "unsure": {"ask keep", "held"},
}


class Found(typing.NamedTuple):
    """What ``list`` says of one row, and whether it does so without ``--all``."""

    kind: str
    reason: str
    listed: bool


def judge(
    w: World, keys: dict[str, str], at: Path | None = None, **settings: typing.Any
) -> dict[str, Found]:
    """Return what ``list`` makes of each row of a world."""
    w.settings(**settings)
    keys = w.printed(keys, at)
    scope, everything = w.run("list", at=at).items, w.run("list", "--all", at=at).items
    unlisted = Item("not listed", "", "")
    return {
        case: Found(*everything.get(key, unlisted)[:2], key in scope)
        for case, key in keys.items()
    }


def assert_verdict(found: Found, verdict: str) -> None:
    """Check a row's class, its advice and, where files are at stake, the reason."""
    assert found.kind in VERDICTS[verdict], found
    assert found.reason, found
    if verdict in ("keep", "unsaved"):
        assert ("commit or remove" in found.reason) == (verdict == "unsaved"), found


# ---------- what makes a helper's folder safe ----------

Change = Callable[[World, Helper], object]


def write(name: str, text: str = "made\n") -> Change:
    """Write a file in the helper's folder."""

    def change(w: World, h: Helper) -> None:
        path = h.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    return change


def git(*words: str, ok: bool = True) -> Change:
    """Run git in the helper's folder."""
    return lambda w, h: w.git(*words, at=h.folder, ok=ok)


def both(*changes: Change) -> Change:
    """Do several things in turn."""
    return lambda w, h: [change(w, h) for change in changes]


def edit_same_size_and_time(w: World, h: Helper) -> None:
    path = h.folder / "tracked.txt"
    os.utime(path, (LONG_AGO, LONG_AGO))
    w.git("update-index", "--refresh", at=h.folder)
    before = int(path.stat().st_ctime)
    while int(path.stat().st_ctime) == before:  # git compares whole seconds
        path.write_text("two\n")
        os.utime(path, (LONG_AGO, LONG_AGO))
        time.sleep(0.05)


def init_repository(place: str, *how: str) -> Change:
    def change(w: World, h: Helper) -> None:
        (h.folder / place).mkdir(parents=True, exist_ok=True)
        w.git("init", "-q", "--template=", *how, at=h.folder / place)

    return change


def add_inner_worktree(w: World, h: Helper) -> None:
    w.git("worktree", "add", "-q", "--detach", str(h.folder / "build" / "inner"))


def start(name: str) -> Change:
    """Leave the trace of an operation in progress."""

    def change(w: World, h: Helper) -> None:
        path = w.admin(h.folder) / name
        path.mkdir() if name.endswith("/") else path.write_text(f"{w.id('merged')}\n")

    return change


def commit_more(w: World, h: Helper) -> None:
    w.git("commit", "-q", "--allow-empty", "-m", "more", at=h.folder)


def own_ref(name: str, what: str = "") -> Change:
    def change(w: World, h: Helper) -> None:
        value = what or w.commit(name)
        w.git("update-ref", f"refs/{name}", value, at=h.folder)

    return change


def vanish(w: World, h: Helper) -> None:
    commit = w.leave(h.folder)
    (w.git_dir / "objects" / commit[:2] / commit[2:]).unlink()


def jump_unlogged(w: World, h: Helper) -> None:
    """Stand on a commit, then go back in a way that the log doesn't show."""
    w.leave(h.folder)
    log = w.admin(h.folder) / "logs" / "HEAD"
    log.write_text("".join(log.read_text().splitlines(True)[:-1]))


def merge_what_it_left(w: World, h: Helper) -> None:
    w.leave(h.folder, w.git("rev-parse", "refs/pulled/left"))


def damage_log(line: str) -> Change:
    """Put a bad line at the start of the folder's log."""

    def change(w: World, h: Helper) -> None:
        log = w.admin(h.folder) / "logs" / "HEAD"
        text = line.replace("ID", w.id("merged")).replace("ZERO", NO_COMMIT)
        log.write_text(f"{text}\n{log.read_text()}")

    return change


def move_away(w: World, h: Helper) -> None:
    h.folder.rename(w.root / f"moved-{h.id}")


def link_away(w: World, h: Helper) -> None:
    move_away(w, h)
    h.folder.symlink_to(w.root / f"moved-{h.id}")


def remove(w: World, h: Helper) -> None:
    shutil.rmtree(h.folder)


def shut(w: World, h: Helper) -> None:
    write("target/shut/made.o")(w, h)
    (h.folder / "target" / "shut").chmod(0)


def second_record(**fields: typing.Any) -> Change:
    """Add another helper's record that names this folder."""

    def change(w: World, h: Helper) -> None:
        w.record(f"{h.id}f", inheritedWorktreePath=str(h.folder), **fields)
        w.touch(h, time.time())

    return change


def resumed_elsewhere(w: World, h: Helper) -> None:
    names = {"worktreePath": str(h.folder), "worktreeBranch": h.branch}
    w.record(h.id, OTHER, finished=False, **names)
    w.touch(h, time.time())


def record_through_a_link(w: World, h: Helper) -> None:
    (w.root / "link").symlink_to(w.repo)
    path = w.root / "link" / h.folder.relative_to(w.repo)
    names = {"worktreePath": str(path), "worktreeBranch": h.branch}
    w.record(h.id, finished=True, **names)


WHO = "Demo <demo@example.com>"
WHEN = f"{LONG_AGO} +0000"
MOVE = "\tcheckout: moving from a to b"
PACK = "node_modules/pkg/deep"
MODIFY = write("tracked.txt", "two\n")
# Row: what the script should make of it, and what was done to the folder.
FOLDERS: dict[str, tuple[str, Change]] = {
    "untouched": ("safe", git("status")),
    # files
    "modified": ("unsaved", MODIFY),
    "staged": ("unsaved", both(MODIFY, git("add", "."))),
    "untracked": ("unsaved", write("notes.txt")),
    "other-case": ("unsaved", write("TRACKED.txt")),
    "same-size-and-time": ("unsaved", edit_same_size_and_time),
    "ignored-by-the-user": ("unsaved", write("mine.private")),
    "assume-unchanged": (
        "unsaved",
        both(git("update-index", "--assume-unchanged", "tracked.txt"), MODIFY),
    ),
    "skip-worktree": (
        "unsaved",
        both(git("update-index", "--skip-worktree", "tracked.txt"), MODIFY),
    ),
    "sparse": (
        "safe",
        both(
            git("update-index", "--skip-worktree", "tracked.txt"),
            lambda w, h: (h.folder / "tracked.txt").unlink(),
        ),
    ),
    # ignored files
    **{f"output-{name}": ("safe", write(f"{name}/a/made")) for name in OUTPUT},
    "output-nested": ("safe", write("pkg/node_modules/made.js")),
    "output-near-names": (
        "safe",
        both(*(write(f"target/{x}") for x in (".envrc", "env", "monkey", "x.keys"))),
    ),
    "packages-deep-secret": ("safe", write(f"{PACK}/.env")),
    "packages-deep-certificate": ("safe", write(".venv/lib/cacert.pem")),
    "ignored-settings": ("unsaved", write(".env")),
    "ignored-folder": ("unsaved", write("private/data.txt")),
    "output-in-ignored-folder": ("unsaved", write("private/build/made.o")),
    "beside-a-tracked-file": ("unsaved", write("tools/build/made.o")),
    "file-named-like-output": ("unsaved", write("plain/dist")),
    "looks-like-output": ("unsaved", write("node_modules.bak/made.js")),
    "output-in-capitals": ("unsaved", write("Build/made.o")),
    "secret-env": ("unsaved", write("target/.env")),
    "secret-env-local": ("unsaved", write("dist/.env.local")),
    "secret-pem": ("unsaved", write("build/certs/server.pem")),
    "secret-key": ("unsaved", write(".next/id.key")),
    "secret-in-capitals": ("unsaved", write(".turbo/ID.KEY")),
    "secret-deep": ("unsaved", write("target/a/b/c/.env")),
    "packages-top-secret": ("unsaved", write("node_modules/.env.production")),
    "packages-top-certificate": ("unsaved", write(".venv/my.pem")),
    "unreadable-subfolder": ("unsure", shut),
    # repositories inside
    "repository-in-tracked-folder": ("unsaved", init_repository("tools/lib")),
    "repository-in-ignored-folder": ("unsaved", init_repository("private/copy")),
    "repository-in-output": ("unsaved", init_repository("build/lib")),
    "repository-in-packages": ("unsaved", init_repository(PACK)),
    "repository-bare": ("unsaved", init_repository("build/b.git", "--bare")),
    "repository-bare-in-packages": ("unsaved", init_repository(PACK, "--bare")),
    "repository-another-worktree": ("unsaved", add_inner_worktree),
    "repository-git-file": ("unsaved", write("target/sub/.git", "gitdir: /nowhere\n")),
    # operations
    **{f"operation-{x.strip('/')}": ("held", start(x)) for x in OPERATIONS},
    "operation-with-edit-set-aside": (
        "held",
        both(
            MODIFY,
            git("rebase", "-f", "--autostash", "-x", "false", "HEAD~1", ok=False),
        ),
    ),
    "submodule-folder": (
        "held",
        lambda w, h: (w.admin(h.folder) / "modules" / "sub").mkdir(parents=True),
    ),
    "locked": ("held", git("worktree", "lock", ".")),
    # commits
    "ref-worktree": ("keep", own_ref("worktree/mine")),
    "ref-worktree-deep": ("keep", own_ref("worktree/deep/down")),
    "ref-bisect": ("keep", own_ref("bisect/bad")),
    "ref-rewritten": ("keep", own_ref("rewritten/onto")),
    "ref-to-a-file": ("unsure", own_ref("worktree/file", "work:work.txt")),
    "ref-kept": ("safe", own_ref("worktree/mine", "refs/start/main")),
    "head-loose": ("keep", git("checkout", "-q", "--detach", "refs/pulled/loose")),
    "head-detached-kept": ("safe", git("checkout", "-q", "--detach")),
    "left-commit": ("keep", lambda w, h: w.leave(h.folder)),
    "left-by-orphan": ("keep", lambda w, h: w.leave(h.folder, orphan=True)),
    "left-unlogged": ("keep", jump_unlogged),
    "left-and-vanished": ("unsure", vanish),
    "left-kept-commit": ("safe", lambda w, h: w.leave(h.folder, w.id("main"))),
    "left-merged-by-pull": ("safe", merge_what_it_left),
    "reset-to-a-merged-commit": (
        "safe",
        both(commit_more, git("reset", "-q", "--hard", "refs/pulled/left")),
    ),
    "log-missing": (
        "unsure",
        lambda w, h: (w.admin(h.folder) / "logs" / "HEAD").unlink(),
    ),
    "log-empty": (
        "unsure",
        lambda w, h: (w.admin(h.folder) / "logs" / "HEAD").write_text(""),
    ),
    "log-words": ("unsure", damage_log("this is no log line")),
    "log-cut-short": ("unsure", damage_log("ZERO ID Demo <de")),
    "log-one-id": ("unsure", damage_log(f"ZERO {WHO} {WHEN}{MOVE}")),
    "log-short-id": ("unsure", damage_log(f"ZERO abc1234 {WHO} {WHEN}{MOVE}")),
    "log-no-time": ("unsure", damage_log(f"ZERO ID {WHO}{MOVE}")),
    "log-time-in-words": ("unsure", damage_log(f"ZERO ID {WHO} today +0000{MOVE}")),
    "log-conflict-mark": ("unsure", damage_log("<<<<<<< HEAD")),
    "log-zero-bytes": ("unsure", damage_log("\0" * 80)),
    # nothing at its path
    "removed": ("keep", remove),
    "removed-after-staging": ("keep", both(MODIFY, git("add", "."), remove)),
    "moved": ("keep", move_away),
    "a-link": ("unsure", link_away),
    # records
    "also-used-by-running": ("held", second_record(finished=False)),
    "also-used-by-ended": ("safe", second_record(finished=True)),
    "resumed-in-another-session": ("held", resumed_elsewhere),
    "record-through-a-link": ("safe", record_through_a_link),
}
NO_RULES: dict[str, tuple[str, Change]] = {
    "cache-that-ignores-itself": (
        "safe",
        both(write(".pytest_cache/.gitignore", "*\n"), write(".pytest_cache/made")),
    ),
    # an ignored file whose folder has an output's name but is not ignored itself
    "table-in-an-unignored-output": (
        "unsaved",
        write("analysis/target/measurements.csv"),
    ),
    "database-in-an-unignored-output": ("unsaved", write("build/results.sqlite")),
    "ignored-folder-in-an-unignored-output": (
        "unsaved",
        write("build/private/notes.txt"),
    ),
    "beside-a-tracked-file-at-the-top": ("unsaved", write("dist/.gitignore", "*\n")),
    "submodule-entry": ("held", git("status")),
}
HOSTILE = {
    "status.showUntrackedFiles": "no",
    "core.ignoreCase": "true",
    "core.trustctime": "false",
    "core.checkStat": "minimal",
    "color.ui": "always",
    "color.status": "always",
    "column.ui": "always",
}


@pytest.fixture(scope="session")
def folder_rows(
    template: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Found]:
    """Judge every row of the folder tables in one world with hostile settings."""
    w = copy(template, tmp_path_factory.mktemp("folders") / "w")
    pulled = w.commit("merged by a pull request")
    w.pulls(pull(pulled))
    w.git("update-ref", "refs/pulled/left", pulled)
    w.git("update-ref", "refs/pulled/loose", w.commit("loose"))
    made = {}
    for case, (_, change) in (FOLDERS | NO_RULES).items():
        head = "norules" if case in NO_RULES else "merged"
        made[case] = w.helper(w.id("sub" if case == "submodule-entry" else head))
        change(w, made[case])
    keys = {case: h.folder_key for case, h in made.items()}
    for case in ("head-loose", "reset-to-a-merged-commit"):
        keys[case] = w.key(made[case].folder)
    (w.root / "rules").write_text("*.private\n")
    w.git("config", "core.excludesFile", str(w.root / "rules"))
    for name, value in HOSTILE.items():
        w.git("config", name, value)
    found = judge(w, keys)
    (made["unreadable-subfolder"].folder / "target" / "shut").chmod(0o755)
    return found


@pytest.mark.parametrize("case", [*FOLDERS, *NO_RULES])
def test_helpers_folder(folder_rows: dict[str, Found], case: str) -> None:
    if case == "unreadable-subfolder" and os.geteuid() == 0:
        pytest.skip("root reads every folder, so none is unreadable")
    assert_verdict(folder_rows[case], (FOLDERS | NO_RULES)[case][0])


# Row: the repository's rules, an output folder's own ignored rules, and a file.
OWN_RULES = {
    "own-rules-for-some-files": ("", "build", ".gitignore\n*.sqlite", "d.sqlite"),
    "own-rules-for-a-cache": (".*\n*.csv", "analysis/target", "cache/", "d.csv"),
    "own-rules-for-objects": (
        "private/\n.gitignore",
        "build",
        "*.o",
        "private/n.txt",
    ),
}


@pytest.mark.parametrize("case", OWN_RULES)
def test_output_folder_whose_own_rules_spare_something_is_not_all_output(
    w: World, case: str
) -> None:
    rules, folder, own, file = OWN_RULES[case]
    (w.git_dir / "info" / "exclude").write_text(f".claude/\n{rules}\n")
    helper = w.helper(w.id("norules"))
    write(f"{folder}/.gitignore", f"{own}\n")(w, helper)
    write(f"{folder}/{file}")(w, helper)
    assert w.git("status", "--porcelain", at=helper.folder) == ""
    assert_verdict(judge(w, {"folder": helper.folder_key})["folder"], "unsaved")


@pytest.mark.parametrize("tie", ["cwd", "stdin"])
def test_folder_a_process_uses_is_held(w: World, tie: str) -> None:
    helper = w.helper()
    write("target/made")(w, helper)
    with (helper.folder / "tracked.txt").open("rb") as handle:
        used: Json = {"cwd": helper.folder / "target", "stdin": handle}
        with subprocess.Popen(["sleep", "120"], **{tie: used[tie]}) as process:
            try:
                found = judge(w, {"folder": helper.folder_key})
            finally:
                process.kill()
    assert_verdict(found["folder"], "held")


def test_folder_is_held_when_processes_cannot_be_listed(
    w: World, blind: list[str]
) -> None:
    helper, control = w.helper(), w.helper(folder=False)
    listed = w.run("list", under=blind)
    assert listed.items[helper.folder_key].kind == "held"
    assert listed.items[control.branch_key].kind == "safe"


def test_file_monitor_cannot_hide_an_edit(w: World) -> None:
    helper = w.helper()
    monitor = w.root / "monitor"
    monitor.write_text("#!/bin/sh\nprintf 'now\\0'\n")
    monitor.chmod(0o755)
    w.git("config", "core.fsmonitor", str(monitor))
    both(git("update-index", "--fsmonitor"), git("status"), git("status"))(w, helper)
    MODIFY(w, helper)
    assert w.git("status", "--porcelain", at=helper.folder) == ""
    assert_verdict(judge(w, {"folder": helper.folder_key})["folder"], "unsaved")


def test_path_that_cannot_be_looked_at_is_not_called_gone(w: World) -> None:
    helper = w.helper()
    helper.folder.parent.chmod(0)
    unreadable = not os.access(helper.folder, os.F_OK)
    listed = w.run("list").items.get(helper.folder_key)
    helper.folder.parent.chmod(0o755)
    if not unreadable:
        pytest.skip("root reads every folder, so none is unreadable")
    assert listed is None or listed.kind == "held"


def test_index_named_by_the_caller_is_not_used(w: World) -> None:
    helper = w.helper()
    both(MODIFY, git("add", "tracked.txt"))(w, helper)
    index = w.root / "index"
    shutil.copy(w.admin(helper.folder) / "index", index)
    git("reset", "-q")(w, helper)
    for name in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE"):
        value = str(index if name == "GIT_INDEX_FILE" else w.admin(helper.folder))
        done = w.run("list", under=("env", f"{name}={value}"))
        assert done.items[helper.folder_key].kind == "ask keep", (name, done.text)


@pytest.mark.parametrize("way", ["replace", "graft"])
def test_history_that_was_rewritten_only_here_proves_nothing(
    w: World, way: str
) -> None:
    helper, main = w.helper(w.commit("work"), folder=False), w.id("main")
    if way == "replace":
        tree = "refs/start/main^{tree}"
        fake = w.git("commit-tree", "-p", helper.head, "-m", "fake", tree)
        w.git("replace", main, fake)
    else:
        (w.git_dir / "info" / "grafts").write_text(f"{main} {helper.head}\n")
    assert w.git("merge-base", helper.head, "refs/start/main") == helper.head
    assert_verdict(judge(w, {"branch": helper.branch_key})["branch"], "keep")


# ---------- what makes a branch safe ----------


def ref(name: str) -> Change:
    """Let another ref hold the branch's commit."""
    return lambda w, h: w.git("update-ref", name.replace("ID", h.id), h.head)


def on_server(branch: str, server: str = "server") -> Change:
    return lambda w, h: w.put(branch, h.head, w.root / f"{server}.git")


def second_helper(name: str) -> Change:
    """Let another ended helper's branch hold the commit, or a later one."""

    def change(w: World, h: Helper) -> None:
        w.helper(w.commit("later", h.head) if name == "later" else h.head, folder=False)

    return change


def stand_in(what: str) -> Change:
    """Use the branch in a folder of the user's."""

    def change(w: World, h: Helper) -> None:
        folder = w.theirs(f"yours-{h.id}")
        admin = w.admin(folder)
        if what == "checkout":
            w.git("checkout", "-q", h.branch, at=folder)
        elif what == "bisect":
            w.git("checkout", "-q", h.branch, at=folder)
            w.git("bisect", "start", h.branch, w.id("base"), at=folder)
        elif what == "stack":
            top = w.commit("top", h.head)
            w.git("checkout", "-q", "-B", f"top-{h.id}", top, at=folder)
            words = ("-q", "-f", "--update-refs", "-x", "false", f"{h.head}~1")
            w.git("rebase", *words, at=folder, ok=False)
            assert h.branch in (admin / "rebase-merge" / "update-refs").read_text()
        else:
            (admin / what).mkdir()
            (admin / what / "head-name").write_text(f"refs/heads/{h.branch}\n")

    return change


def alias(w: World, h: Helper) -> None:
    w.git("branch", "real", h.head)
    w.git("symbolic-ref", f"refs/heads/{h.branch}", "refs/heads/real")


def nothing(w: World, h: Helper) -> None:
    """Leave the helper as it is."""


# Row: the verdict, the branch's commit ("" for one of its own), and the rest.
BRANCHES: dict[str, tuple[str, str, Change]] = {
    "merged": ("safe", "merged", nothing),
    "the-newest-on-main": ("safe", "main", nothing),
    "unmerged": ("keep", "", nothing),
    # who else has the commit
    "in-a-local-branch": ("keep", "", ref("refs/heads/mine-ID")),
    "in-a-tag": ("keep", "", ref("refs/tags/v-ID")),
    "in-a-stale-server-ref": ("keep", "", ref("refs/remotes/origin/gone-ID")),
    "in-another-server-branch": ("keep", "", on_server("feature")),
    "in-a-mirror-backup": ("keep", "", on_server("copy", "backup")),
    "in-an-ended-helpers-branch": ("keep", "", second_helper("same")),
    "below-an-ended-helpers-branch": ("keep", "", second_helper("later")),
    "in-a-distant-servers-main": ("safe", "", on_server("main", "second")),
    "in-a-borrowing-servers-main": ("keep", "", on_server("main", "borrower")),
    "in-one-borrowing-by-address": ("keep", "", on_server("main", "lent out")),
    "in-the-sessions-branch": ("safe", "in-session", nothing),
    # pull requests
    "pull-merged-here": ("safe", "pull False", nothing),
    "pull-from-a-fork": ("keep", "pull True", nothing),
    "pull-of-unknown-origin": ("keep", "pull None", nothing),
    "pull-origin-as-text": ("keep", "pull 'false'", nothing),
    "pull-origin-as-number": ("keep", "pull 0", nothing),
    "pull-of-another-commit": ("keep", "below-pull", nothing),
    "pull-into-another-branch": ("keep", "pull-next", nothing),
    # in use
    "checked-out-elsewhere": ("held", "merged", stand_in("checkout")),
    "being-rebased": ("held", "merged", stand_in("rebase-merge")),
    "being-rebased-by-patches": ("held", "merged", stand_in("rebase-apply")),
    "in-a-rebased-stack": ("held", "", stand_in("stack")),
    "being-bisected": ("held", "main", stand_in("bisect")),
    "another-name-for-a-branch": ("held", "merged", alias),
}


@pytest.fixture(scope="session")
def branch_rows(
    template: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Found]:
    """Judge every row of the branch table in one world with several servers."""
    w = copy(template, tmp_path_factory.mktemp("branches") / "w")
    w.add_server("backup", "--mirror=push")
    second = w.add_server("second")
    (w.root / "ssh").write_text('#!/bin/sh\nshift\nexec sh -c "$*"\n')
    (w.root / "ssh").chmod(0o755)
    w.git("config", "core.sshCommand", str(w.root / "ssh"))
    w.git("config", "ssh.variant", "simple")
    w.git("remote", "set-url", "second", f"distant:{second}")
    for name in ("borrower", "lent out"):
        borrower = w.add_server(name.replace(" ", "-"))
        borrower = borrower.rename(w.root / f"{name}.git")
        lent = f"{w.git_dir}/objects\n"
        (borrower / "objects" / "info" / "alternates").write_text(lent)
    w.git("remote", "set-url", "lent-out", f"file://{w.root}/lent%20out.git")
    w.git("checkout", "-q", "-b", "mine", w.commit("the session's own"))
    heads = {"in-session": w.id("base"), "pull-next": w.commit("next")}
    heads["in-session"] = w.git("rev-parse", "mine")
    crossing = {"False": False, "True": True, "None": None, "'false'": "false", "0": 0}
    pulls = {f"pull {x}": (w.commit(f"pull {x}"), y) for x, y in crossing.items()}
    heads |= {name: head for name, (head, _) in pulls.items()}
    heads["below-pull"] = w.commit("below")
    above = w.commit("above", heads["below-pull"])
    w.pulls(pull(above), *(pull(head, cross) for head, cross in pulls.values()))
    w.pulls(pull(heads["pull-next"]), base="next")
    made = {}
    for case, (_, start_at, change) in BRANCHES.items():
        named = heads.get(start_at) or (w.id(start_at) if start_at else "")
        made[case] = w.helper(named or w.commit(case), folder=False)
        change(w, made[case])
    found = judge(w, {case: h.branch_key for case, h in made.items()})
    assert "real" in w.branches(), "a branch went together with its other name"
    return found


@pytest.mark.parametrize("case", BRANCHES)
def test_helpers_branch(branch_rows: dict[str, Found], case: str) -> None:
    assert_verdict(branch_rows[case], BRANCHES[case][0])


def test_unmerged_branch_is_said_to_be_on_no_branch_that_stays(
    branch_rows: dict[str, Found],
) -> None:
    for case in ("unmerged", "in-a-local-branch"):
        said = branch_rows[case].reason
        assert "no branch that will be kept has this commit" in said


@pytest.mark.parametrize("at", ["detached", "another-folder"])
def test_only_the_branch_in_the_sessions_folder_vouches(w: World, at: str) -> None:
    helper = w.helper(w.commit("work"), folder=False)
    where = w.desk() if at == "another-folder" else w.repo
    words = ["--detach"] if at == "detached" else ["-b", "mine"]
    w.git("checkout", "-q", *words, helper.head)
    assert w.run("list", at=where).items[helper.branch_key].kind == "ask keep"


def test_plain_folder_in_another_repository_is_not_that_repository(w: World) -> None:
    """Git reads ``<root>/outer/proj.git`` where the address says ``proj``."""
    helper = w.helper(w.commit("work"), folder=False)
    outer = w.root / "outer"
    (outer / "proj").mkdir(parents=True)
    w.git("init", "-q", "--template=", str(outer))
    w.git("clone", "-q", "-s", "--bare", str(w.repo), str(outer / "proj.git"))
    w.put("main", helper.head, outer / "proj.git")
    w.git("remote", "add", "odd", str(outer / "proj"))
    ceiling = ("env", "GIT_CEILING_DIRECTORIES=")
    assert w.run("list", under=ceiling).items[helper.branch_key].kind == "ask keep"


def test_local_server_that_borrows_nothing_counts(w: World) -> None:
    helper = w.helper(folder=False)
    (w.server / "objects" / "info").mkdir(exist_ok=True)
    assert w.run("list").items[helper.branch_key].kind == "safe"


GARBAGE = {"words": "<html>", "no-fields": '[{"number": 7}]', "numbers": "[5]"}
GARBAGE |= {"very-deep": "[" * 100_000}


@pytest.mark.parametrize("fault", ["absent", "fails", *GARBAGE, "server", "no-remote"])
def test_what_gives_no_answer_proves_nothing_and_is_named(w: World, fault: str) -> None:
    merged, pulled = w.helper(w.id("main")), w.helper(w.commit("pulled"))
    w.pulls(pull(pulled.head))
    before = w.run("list").text.splitlines()
    if fault == "absent":
        (w.fakes / "bin" / "gh").unlink()
    elif fault == "fails":
        (w.fakes / "gh-fails").touch()
    elif fault in GARBAGE:
        (w.fakes / "merged-main.json").write_text(GARBAGE[fault])
    elif fault == "server":
        shutil.move(w.server, w.root / "away")
    else:
        w.git("remote", "remove", "origin")
    done = w.run("list")
    assert done.code == 0
    of_gh = fault not in ("server", "no-remote")
    assert done.items[pulled.folder_key].kind == "ask keep" or not of_gh
    assert done.items[merged.folder_key].kind == "ask keep" or of_gh
    word = r"\bgh\b" if of_gh else "server|remote"
    new = [x for x in done.text.splitlines() if x not in before]
    new = [x for x in new if not ITEM.fullmatch(x) and "local branches" not in x]
    assert [x for x in new if re.search(word, x)], done.text


# ---------- who made a branch ----------

PROTECTED = ["master", "develop", "dev", "staging", "production", "release/1.0"]
MADE: dict[str, tuple[str, int]] = {
    "same-second": ("safe", 0),
    "two-seconds": ("safe", 2),
    "three-seconds": ("delete", 3),
    "an-hour-before": ("delete", HOUR),
    "again-an-hour-later": ("delete", -HOUR),
}


@pytest.fixture(scope="session")
def made_rows(
    template: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Found]:
    """Judge branches that an ended helper made in its folder, or did not make."""
    w = copy(template, tmp_path_factory.mktemp("made") / "w")
    h, head = w.helper(), w.id("merged")
    logs = w.git_dir / "logs" / "refs" / "heads"
    for case, (_, gap) in MADE.items():
        w.git("branch", case, head)
        for name in (case, h.branch):
            w.git("checkout", "-q", name, at=h.folder, when=LONG_AGO + gap)
    names = [*PROTECTED, "keep-me", "tmp/x", "wip/y", "mainline", "no-log", "old-log"]
    keys = {name: w.make(h.folder, name) for name in names}
    (logs / "no-log").unlink()
    entry = (logs / "old-log").read_text().replace(NO_COMMIT, w.id("base"))
    (logs / "old-log").write_text(entry)
    ended = LONG_AGO + 2 * HOUR
    w.git("checkout", "-q", "-b", "after-the-end", at=h.folder, when=ended + HOUR)
    w.git("checkout", "-q", h.branch, at=h.folder, when=ended + HOUR)
    record = w.home / ".claude/projects/demo" / SESSION / "subagents"
    os.utime(record / f"agent-{h.id}.meta.json", (ended, ended))
    keys |= {case: f"branch:{case}@{head}" for case in (*MADE, "after-the-end")}
    prefixes, names = ["tmp/", "wip/"], ["x", "keep-me"]
    return judge(w, keys, temporary_prefixes=prefixes, protected_branches=names)


@pytest.mark.parametrize(
    ("case", "verdict"),
    [
        *((case, verdict) for case, (verdict, _) in MADE.items()),
        *((name, "held") for name in [*PROTECTED, "keep-me", "tmp/x", "wip/y"]),
        ("mainline", "safe"),
        ("no-log", "delete"),
        ("old-log", "delete"),
        ("after-the-end", "delete"),
    ],
)
def test_branch_made_in_a_helpers_folder(
    made_rows: dict[str, Found], case: str, verdict: str
) -> None:
    assert_verdict(made_rows[case], verdict)
    listed = {"safe": {True}, "delete": {False}, "held": {True, False}}[verdict]
    assert made_rows[case].listed in listed


def test_default_branch_known_only_from_before_is_protected(w: World) -> None:
    helper = w.helper()
    w.git("checkout", "-q", "-b", "mine", w.id("main"))
    w.git("update-ref", "refs/remotes/origin/trunk", w.id("main"))
    w.git("remote", "set-head", "origin", "trunk")
    shutil.move(w.server, w.root / "away")
    key = w.make(helper.folder, "trunk")
    assert_verdict(judge(w, {"trunk": key})["trunk"], "held")


@pytest.mark.parametrize("name", ["main", "release", "trunk"])
def test_protected_branch_alone(w: World, name: str) -> None:
    helper = w.helper()
    if name == "trunk":
        w.put("trunk", w.id("main"))
        w.git("symbolic-ref", "HEAD", "refs/heads/trunk", at=w.server)
    if name == "main":
        w.git("checkout", "-q", "-b", "desk")
        w.git("branch", "-D", "main")
    key = w.make(helper.folder, name)
    assert_verdict(judge(w, {name: key})[name], "held")


# ---------- owners and states ----------

RECENT = 12


def push_branch(w: World, h: Helper) -> None:
    w.git("push", "-q", "origin", h.branch)


def stand_on_no_branch(w: World, h: Helper) -> None:
    both(git("checkout", "-q", "--detach"), commit_more)(w, h)


# Row: the verdict for this session's helper, for another's, and what happened.
STATES: dict[str, tuple[str, str, Json, Change]] = {
    "clean": ("safe", "safe", {}, nothing),
    "unmerged": ("keep", "keep", {"head": "loose"}, nothing),
    "pushed-unmerged": ("keep", "keep", {"head": "loose"}, push_branch),
    "work-on-no-branch": ("keep", "keep", {}, stand_on_no_branch),
    "left-a-commit": ("keep", "keep", {}, lambda w, h: w.leave(h.folder)),
    "unsaved": ("unsaved", "unsaved", {}, MODIFY),
    "removed": ("keep", "keep", {}, remove),
    "running": ("held", "held", {"finished": False, "hours": RECENT}, nothing),
    "running-unsaved": ("held", "held", {"finished": False, "hours": 12}, MODIFY),
    "running-unmerged": (
        "held",
        "held",
        {"head": "loose", "finished": False, "hours": RECENT},
        nothing,
    ),
    "stopped-6-days-ago": ("held", "held", {"finished": False, "hours": 144}, nothing),
    "no-end-in-8-days": ("keep", "keep", {"finished": False, "hours": 192}, nothing),
    "no-end-unsaved": (
        "unsaved",
        "unsaved",
        {"finished": False, "hours": 192},
        write("private/data.txt"),
    ),
    "ended-lately": ("safe", "held", {"hours": RECENT}, nothing),
    "ended-lately-unsaved": ("unsaved", "held", {"hours": RECENT}, MODIFY),
}
# The same states for a branch whose folder never was there.
ALONE = ["clean", "unmerged", "running", "running-unmerged", "no-end-in-8-days"]
ALONE += ["ended-lately"]


class Village(typing.NamedTuple):
    """One world with every owner and state, and the folder the session is in."""

    w: World
    desk: Path
    keys: dict[str, str]


def settle(template: Path, root: Path) -> Village:
    """Build one item for every owner and state."""
    w = copy(template, root)
    desk, keys = w.desk(), {}
    for who, session in (("mine", SESSION), ("another", OTHER)):
        for state, (_, _, facts, change) in STATES.items():
            how = {
                **facts,
                "head": w.commit(f"{who} {state}") if "head" in facts else "",
            }
            h = w.helper(session=session, **how)
            hours = how.get("hours", 0)
            change(w, h)
            w.touch(h, time.time() - hours * HOUR if hours else LONG_AGO)
            keys[f"{who}, {state}"] = h.folder_key
            if h.folder.exists():
                keys[f"{who}, {state}"] = w.key(h.folder)
        for state in ALONE:
            facts = STATES[state][2]
            head = w.commit(f"{who} {state} alone") if "head" in facts else ""
            h = w.helper(session=session, folder=False, **{**facts, "head": head})
            keys[f"{who}, {state}, branch"] = h.branch_key
    loose = w.commit("a loose one")
    keys["session, merged branch"] = w.make(desk, "side")
    keys["session, unmerged branch"] = w.make(desk, "side-work", loose)
    yours, dirty = w.theirs("yours"), w.theirs("dirty")
    keys["user, merged branch"] = w.make(yours, "mine")
    keys["user, unmerged branch"] = w.make(w.repo, "mine-work", loose)
    keys["user, folder"] = w.key(yours)
    (dirty / "notes.txt").touch()
    keys["user, unsaved folder"] = w.key(dirty)
    lost, stray = w.helper(folder=False), w.helper()
    keys["unknown, branch"] = lost.branch_key
    keys["unknown, folder"] = stray.folder_key
    for h in (lost, stray):
        w.record(h.id).unlink()
    away = w.helper(folder=False)
    names: Json = {"worktreeBranch": away.branch, "finished": True}
    w.record(away.id, worktreePath=f"/elsewhere/agent-{away.id}", **names)
    keys["helper of another repository, branch"] = away.branch_key
    w.git("config", "status.showUntrackedFiles", "no")
    return Village(w, desk, w.printed(keys, desk))


OWNERS = {
    **{f"mine, {state}": row[0] for state, row in STATES.items()},
    **{f"another, {state}": row[1] for state, row in STATES.items()},
    **{f"mine, {state}, branch": STATES[state][0] for state in ALONE},
    **{f"another, {state}, branch": STATES[state][1] for state in ALONE},
    "session, merged branch": "delete",
    "session, unmerged branch": "keep",
    "user, merged branch": "delete",
    "user, unmerged branch": "keep",
    "user, folder": "delete",
    "user, unsaved folder": "unsaved",
    "unknown, branch": "delete",
    "unknown, folder": "delete",
    "helper of another repository, branch": "delete",
}


@pytest.fixture(scope="session")
def owner_rows(
    template: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Found]:
    village = settle(template, tmp_path_factory.mktemp("owners") / "w")
    return judge(village.w, village.keys, village.desk)


@pytest.mark.parametrize("case", OWNERS)
def test_owner_and_state(owner_rows: dict[str, Found], case: str) -> None:
    found = owner_rows[case]
    assert_verdict(found, OWNERS[case])
    assert found.listed == case.startswith(("mine", "another", "session"))


def test_own_scope_leaves_out_other_sessions(template: Path, tmp_path: Path) -> None:
    w, desk, keys = settle(template, tmp_path / "w")
    listed = w.run("list", "--own", at=desk).items
    whose = {case.partition(",")[0] for case, key in keys.items() if key in listed}
    assert whose == {"mine", "session"}


@pytest.mark.parametrize("name", ["HEAD", "index", "logs/HEAD"])
def test_any_recent_trace_means_another_sessions_helper_is_not_quiet(
    w: World, name: str
) -> None:
    helper = w.helper(session=OTHER)
    w.touch(helper, time.time(), name)
    assert w.run("list").items[helper.folder_key].kind == "held"


def test_no_readable_time_means_not_quiet(w: World) -> None:
    helper = w.helper(session=OTHER, folder=False)
    (w.git_dir / "logs" / "refs" / "heads" / helper.branch).unlink()
    assert w.run("list").items[helper.branch_key].kind == "held"


@pytest.mark.parametrize(
    ("settings", "hours", "kind"),
    [
        ({}, 48, "safe"),
        ({"quiet_hours": 96}, 48, "held"),
        ({"quiet_hours": 0}, 1, "safe"),
        ({"quiet_hours": 8760}, 9000, "safe"),
    ],
)
def test_quiet_hours_setting(w: World, settings: Json, hours: int, kind: str) -> None:
    helper = w.helper(session=OTHER, hours=hours)
    w.settings(**settings)
    done = w.run("list")
    assert (done.items[helper.folder_key].kind, done.err) == (kind, "")


@pytest.mark.parametrize("value", [False, None, "true", "", 1, 0, 1.5, [], [True], {}])
def test_only_true_says_that_a_helper_ended(w: World, value: object) -> None:
    helper = w.helper(finished=value, hours=RECENT)
    assert_verdict(judge(w, {"folder": helper.folder_key})["folder"], "held")


@pytest.mark.parametrize("inside", ["", "tools", "from-outside"])
def test_sessions_own_folder_is_held(w: World, inside: str) -> None:
    own = w.helper()
    at, where = own.folder / inside, ("--repo", ".")
    if inside == "from-outside":
        at, where = w.root, ("--repo", str(own.folder))
    listed = w.run("list", *where, at=at).items
    assert listed[own.folder_key].kind == "held"
    assert listed[own.branch_key].kind == "held"


def test_branches_made_in_a_users_folder_are_the_users(w: World) -> None:
    yours = w.theirs("yours")
    keys = [w.make(yours, "side"), w.make(w.repo, "main-side")]
    assert not {*keys} & w.run("list", at=yours).items.keys()
    assert w.run("check", at=yours).code == 0
    assert w.run("check").code == 0


def test_helper_from_before_a_clear_waits_like_any_other_sessions(w: World) -> None:
    desk, helper = w.desk(), w.helper(session=OTHER, hours=1)
    assert w.run("check", at=desk, session=OTHER).code == 1
    assert w.run("check", at=desk).code == 0
    assert w.run("list", at=desk).items[helper.folder_key].kind == "held"


def test_folders_key_tells_which_commits_it_left_behind(w: World) -> None:
    helper = w.helper()
    seen: list[str] = []
    for commit in ("", w.id("main"), w.commit("one"), w.commit("two"), w.id("main")):
        if commit:
            w.leave(helper.folder, commit)
        key = w.printed({"folder": helper.folder_key})["folder"]
        assert key in w.run("check").left, "check prints another key than list"
        seen.append(key.removeprefix(helper.folder_key))
    assert seen[0] == "", "nothing was left behind"
    assert all(re.fullmatch(r"\+[0-9a-f]+", x) for x in seen[1:]), seen
    assert len({*seen}) == 4, f"each new commit changes the key: {seen}"
    assert seen[-1] == seen[-2], "the same commits give the same key"


def test_deferral_of_a_folder_ends_when_it_leaves_another_commit(w: World) -> None:
    helper = w.helper()
    w.leave(helper.folder, w.commit("one"))
    words = [x for key in w.run("check").left for x in ("--defer", key)]
    assert w.run("apply", *words).code == 0
    assert w.run("check").code == 0
    w.leave(helper.folder, w.commit("two"))
    done = w.run("check")
    assert done.code == 1, done.text
    assert "deferred by" in done.left[helper.branch_key]


def test_default_branch_that_moves_back_no_longer_keeps_a_commit(w: World) -> None:
    helper = w.helper(w.id("main"))
    assert w.run("list").items[helper.folder_key].kind == "safe"
    w.put("main", w.id("base"))
    assert w.run("list").items[helper.folder_key].kind == "ask keep"


# ---------- keys and counts ----------


def test_branch_a_running_helper_made_after_its_record_is_its_own(w: World) -> None:
    helper = w.helper(finished=False, hours=RECENT)
    for path in w.home.rglob("agent-*.meta.json"):
        os.utime(path, (LONG_AGO - HOUR, LONG_AGO - HOUR))
    key = w.make(helper.folder, "side")
    assert w.run("list").items[key].kind == "held"


def test_counts_come_last(w: World) -> None:
    w.helper()
    w.theirs("one")
    w.put("extra", w.id("base"))
    counts = "now: 3 local branches, 2 folders, 2 server branches"
    assert w.run("list").text.splitlines()[-1] == counts


# ---------- server branches ----------

IN_DEFAULT = "its commit is in the default branch"
WAS_MERGED = "it was the head of a merged pull request"
NEITHER = "neither in the default branch nor the head of a merged pull request"


def test_server_branches_are_listed_with_their_reason(w: World) -> None:
    newer, merged = w.commit("newer", w.id("main")), w.commit("merged by pull")
    second = w.add_server("second")
    w.put("main", w.id("base"), second)
    w.put("same", w.id("main"), second)
    w.put("main", newer)
    w.pulls(pull(merged))
    clone = w.root / "clone"
    w.git("clone", "-q", str(w.server), str(clone))
    w.git("commit", "-q", "--allow-empty", "-m", "not here", at=clone)
    w.git("push", "-q", "origin", "HEAD:refs/heads/not-here", at=clone)
    w.settings(temporary_prefixes=["tmp/"], protected_branches=["keep-me"])
    wanted = {
        "older": (w.id("base"), "ask delete", IN_DEFAULT),
        "newest": (newer, "ask delete", IN_DEFAULT),
        "squashed": (merged, "ask delete", WAS_MERGED),
        "on-top": (w.commit("on top", merged), "ask keep", NEITHER),
    }
    held = {x: (merged, "held", "") for x in ("tmp/x", "keep-me", "release/2")}
    for name, (commit, *_) in (wanted | held).items():
        w.put(name, commit)
    keys = {f"origin/{x}@{y[0]}": y[1:] for x, y in (wanted | held).items()}
    keys[f"origin/main@{newer}"] = ("held", "")
    keys[f"origin/not-here@{w.branches(w.server)['not-here']}"] = ("ask keep", NEITHER)
    keys[f"second/same@{w.id('main')}"] = ("ask keep", NEITHER)
    assert not [x for x in w.run("list").items if x.startswith("remote:")]
    listed = w.run("list", "--all").items
    for name, (kind, reason) in keys.items():
        found = listed[f"remote:{name}"]
        assert (name, found.kind) == (name, kind)
        assert reason in ("", found.reason), name


# ---------- nothing is changed ----------


@pytest.mark.parametrize("command", ["list --all", "check", "check --helper ID"])
def test_command_that_only_looks_changes_no_file(w: World, command: str) -> None:
    helper = w.helper()
    for path in (w.repo, helper.folder):
        os.utime(path / "tracked.txt", (LONG_AGO, LONG_AGO))
    before = w.files()
    assert w.run(*command.replace("ID", helper.id).split()).code in (0, 1)
    assert w.files() == before


def test_no_command_changes_anything_but_the_notes_of_deferred_items(
    template: Path, tmp_path: Path
) -> None:
    w, desk, _ = settle(template, tmp_path / "w")
    fill_place(w, desk)
    w.settings(own_folders=["~/work/{session}"], delete_without_asking=True)
    before, there = w.files(), w.there()
    listed, checked = w.run("list", "--all", at=desk), w.run("check", at=desk)
    keys = {*listed.items, *checked.left}
    kinds = {"branch", "folder", "remote", "files", "path"}
    assert {x.partition(":")[0] for x in keys} == kinds
    words = [x for key in sorted(keys) for x in ("--defer", key)]
    assert w.run("apply", *words, at=desk).code == 0
    assert w.run("check", at=desk).code == 0
    after = w.files()
    assert after.keys() - before.keys() == {
        str(w.git_dir / "simplicity" / "deferred.jsonl")
    }
    assert {x: after.get(x) for x in before} == before
    assert w.there() == there


# ---------- check: a session ----------

HANDED = "handed to the session that started it"


def is_merged(text: str) -> bool:
    """Say whether a line calls its item merged and leaves the rest to the user."""
    known = "as far as this computer knows; remove it yourself if nobody needs it"
    return known in text and "keep it for now with" in text and "--defer" in text


def is_unmerged(text: str) -> bool:
    """Say whether a line calls work unmerged and names every way out."""
    ways = ("; push and merge it", "leftovers.py list", "keep it for now with")
    return all(x in text for x in (*ways, "--defer"))


def no_delete_command(done: Done) -> bool:
    """Say whether nothing printed is a command that deletes, or an old option."""
    words = r"--pick|git branch -[dD]|worktree remove|update-ref|--delete|\brm "
    return not re.search(words, done.text)


CHECKED = {
    "mine, clean": is_merged,
    "mine, unmerged": is_unmerged,
    "mine, pushed-unmerged": is_unmerged,
    "mine, work-on-no-branch": is_unmerged,
    "mine, left-a-commit": is_unmerged,
    "mine, unsaved": lambda text: "commit or remove" in text,
    "mine, removed": lambda text: "nothing is at" in text or "--defer" in text,
    "mine, running": lambda text: "still running" in text,
    "mine, running-unmerged": lambda text: "still running" in text,
    "mine, stopped-6-days-ago": lambda text: "still running" in text,
    "mine, running-unsaved": lambda text: "still running" in text,
    "mine, no-end-unsaved": lambda text: "commit or remove" in text,
    "mine, no-end-in-8-days": lambda text: "no end recorded" in text,
    "mine, ended-lately": is_merged,
    "mine, ended-lately-unsaved": lambda text: "commit or remove" in text,
    "mine, clean, branch": is_merged,
    "mine, unmerged, branch": is_unmerged,
    "mine, running, branch": lambda text: "still running" in text,
    "mine, no-end-in-8-days, branch": lambda text: "no end recorded" in text,
    "session, merged branch": is_merged,
    "session, unmerged branch": is_unmerged,
}


def test_check_says_what_each_item_is(template: Path, tmp_path: Path) -> None:
    w, desk, keys = settle(template, tmp_path / "w")
    done = w.run("check", at=desk)
    assert done.code == 1
    for case, fits in CHECKED.items():
        assert fits(done.left[keys[case]]), f"{case}: {done.left[keys[case]]}"
        assert is_merged(done.left[keys[case]]) == (fits is is_merged), case
    whose = {case.partition(",")[0] for case, key in keys.items() if key in done.left}
    assert whose == {"mine", "session"}
    assert no_delete_command(done), done.text


@pytest.mark.parametrize("on_branch", [True, False], ids=["branch", "detached"])
def test_work_in_the_sessions_own_branch_is_called_merged(
    w: World, on_branch: bool
) -> None:
    helper, desk = w.helper(w.commit("work"), folder=False), w.desk()
    move = ("reset", "--hard") if on_branch else ("checkout", "--detach")
    w.git(*move, "-q", w.commit("merge", helper.head), at=desk)
    text = w.run("check", at=desk).left[helper.branch_key]
    assert is_merged(text) == on_branch, text


def edit_desk(w: World, desk: Path) -> None:
    (desk / "tracked.txt").write_text("two\n")


def add_to_desk(w: World, desk: Path) -> None:
    w.git("config", "status.showUntrackedFiles", "no")
    (desk / "notes.txt").touch()


def clean_desk(w: World, desk: Path) -> None:
    w.git("reset", "-q", "--hard", at=desk)
    w.git("clean", "-q", "-f", "-d", at=desk)


def commit_to_desk(w: World, desk: Path) -> None:
    w.git("commit", "-q", "--allow-empty", "-m", "more", at=desk)


def push_desk(w: World, desk: Path) -> None:
    w.git("push", "-q", "origin", "HEAD:refs/heads/pushed", at=desk)


def work_detached(w: World, desk: Path) -> None:
    """Commit on a detached HEAD, then go back to the branch."""
    back = w.git("branch", "--show-current", at=desk)
    w.git("checkout", "-q", "--detach", at=desk)
    commit_to_desk(w, desk)
    w.git("checkout", "-q", back, at=desk)


def branch_what_was_left(w: World, desk: Path) -> None:
    log = w.git("log", "-g", "-1", "--skip=1", "--format=%H", at=desk)
    w.git("branch", "kept", log)


def merge_begun(w: World, desk: Path) -> None:
    (w.admin(desk) / "MERGE_HEAD").write_text(f"{w.id('main')}\n")


def merge_ended(w: World, desk: Path) -> None:
    (w.admin(desk) / "MERGE_HEAD").unlink()


def left_helper(**facts: typing.Any) -> Callable[[World, Path], object]:
    return lambda w, desk: MODIFY(w, w.helper(**facts))


def clean_helper(w: World, desk: Path) -> None:
    for folder in w.repo.glob(".claude/worktrees/agent-*"):
        w.git("reset", "-q", "--hard", at=folder)


def fill_place(w: World, desk: Path) -> None:
    w.settings(own_folders=["~/work/{session}"])
    (w.home / "work" / SESSION).mkdir(parents=True)
    (w.home / "work" / SESSION / "note.md").touch()


def empty_place(w: World, desk: Path) -> None:
    (w.home / "work" / SESSION / "note.md").unlink()


# Row: what is left, a word the line must hold, and what that line tells to do.
STEPS: dict[str, tuple[typing.Any, str, typing.Any]] = {
    "edited-file": (edit_desk, "commit or remove", clean_desk),
    "new-file": (add_to_desk, "commit or remove", clean_desk),
    "own-commit": (commit_to_desk, "push", push_desk),
    "commit-on-no-branch": (work_detached, "branch", branch_what_was_left),
    "operation": (merge_begun, "MERGE_HEAD", merge_ended),
    "helpers-files": (left_helper(), "commit or remove", clean_helper),
    "full-place": (fill_place, "delete or move", empty_place),
}


@pytest.mark.parametrize("at", ["desk", "main-checkout"])
@pytest.mark.parametrize("case", STEPS)
def test_doing_what_a_line_says_clears_it(w: World, case: str, at: str) -> None:
    desk = w.desk() if at == "desk" else w.repo
    assert w.run("check", at=desk).code == 0
    leave, word, act = STEPS[case]
    leave(w, desk)
    done = w.run("check", at=desk)
    assert done.code == 1, done.text
    assert done.left, done.text
    assert [x for x in done.left.values() if word in x], done.text
    assert no_delete_command(done), done.text
    act(w, desk)
    done = w.run("check", at=desk)
    assert not [x for x in done.left.values() if word in x], done.text
    assert done.code == (case == "helpers-files"), done.text


WAYS = [("unmerged", "merge"), ("left-a-commit", "merge")]
WAYS += [(x, "defer") for x in ("unmerged", "left-a-commit", "no-end", "removed")]


@pytest.mark.parametrize(("state", "way"), WAYS)
def test_each_way_out_that_check_names_works(w: World, state: str, way: str) -> None:
    facts: Json = {"finished": False, "hours": 192} if state == "no-end" else {}
    work = w.commit("work")
    helper = w.helper(work if state == "unmerged" else "", **facts)
    if state == "left-a-commit":
        work = w.leave(helper.folder)
    if state == "removed":
        shutil.rmtree(helper.folder)
    before = w.run("check")
    assert not is_merged(before.left[w.printed({"": helper.folder_key})[""]])
    if way == "merge":
        w.put("main", w.commit("merge", work))
        w.git("fetch", "-q", "origin")
        done = w.run("check")
        assert all(map(is_merged, done.left.values())), done.text
    else:
        words = [x for key in before.left for x in ("--defer", key)]
        assert w.run("apply", *words).code == 0
        assert w.run("check").code == 0


def look_at_loose_commit(w: World, desk: Path) -> None:
    w.leave(desk)


def look_by_bisecting(w: World, desk: Path) -> None:
    for name in ("first", "second", "third"):
        w.git("commit-tree", "-p", "HEAD", "-m", name, "HEAD^{tree}", at=desk)
    w.git("bisect", "start", "refs/start/main", "refs/start/base", at=desk)
    w.git("bisect", "reset", at=desk)


def amend_and_push(w: World, desk: Path) -> None:
    commit_to_desk(w, desk)
    w.git("commit", "-q", "--amend", "--allow-empty", "-m", "better", at=desk)
    push_desk(w, desk)


def branch_detached_work(w: World, desk: Path) -> None:
    work_detached(w, desk)
    branch_what_was_left(w, desk)


def push_detached_work(w: World, desk: Path) -> None:
    branch_detached_work(w, desk)
    w.git("push", "-q", "origin", "kept")
    w.git("branch", "-D", "kept")


def show_worktrees(w: World, desk: Path) -> None:
    """Stop ignoring the folder that holds the linked folders."""
    (w.git_dir / "info" / "exclude").write_text("simplicity-cleanup.json\n")
    w.helper(session=OTHER)


def fill_others_place(w: World, desk: Path) -> None:
    fill_place(w, desk)
    empty_place(w, desk)
    (w.home / "work" / OTHER).mkdir()
    (w.home / "work" / OTHER / "note.md").touch()


@pytest.mark.parametrize(
    "act",
    [
        look_at_loose_commit,
        look_by_bisecting,
        amend_and_push,
        branch_detached_work,
        push_detached_work,
        show_worktrees,
        fill_others_place,
    ],
)
@pytest.mark.parametrize("at", ["desk", "main-checkout"])
def test_check_raises_no_false_alarm(w: World, act: typing.Any, at: str) -> None:
    desk = w.desk() if at == "desk" else w.repo
    act(w, desk)
    done = w.run("check", at=desk)
    assert done.code == 0, done.text


def test_file_next_to_the_linked_folders_is_still_reported(w: World) -> None:
    show_worktrees(w, w.repo)
    (w.repo / ".claude" / "worktrees" / "notes.txt").touch()
    assert w.run("check").code == 1


def test_every_operation_in_progress_is_reported(w: World) -> None:
    desk = w.desk()
    for name in OPERATIONS:
        path = w.admin(desk) / name
        path.mkdir() if name.endswith("/") else path.write_text(f"{w.id('main')}\n")
        done = w.run("check", at=desk)
        assert (name, done.code) == (name, 1), done.text
        path.rmdir() if path.is_dir() else path.unlink()
    assert w.run("check", at=desk).code == 0


def test_copy_under_a_temporary_prefix_is_no_server_copy(w: World) -> None:
    desk = w.desk()
    commit_to_desk(w, desk)
    w.git("push", "-q", "origin", "HEAD:refs/heads/tmp/desk", at=desk)
    assert w.run("check", at=desk).code == 0
    w.settings(temporary_prefixes=["wip/", "tmp/"])
    assert w.run("check", at=desk).code == 1


@pytest.mark.parametrize("layout", ["one-branch", "bare", "squashed", "no-server"])
def test_push_is_not_the_only_way_out_where_it_cannot_help(
    w: World, layout: str
) -> None:
    desk = w.root / "clone"
    if layout == "one-branch":
        w.git("clone", "-q", "--depth", "1", f"file://{w.server}", str(desk))
        w.git("checkout", "-q", "-b", "topic", at=desk)
    elif layout == "bare":
        bare = w.root / "bare.git"
        w.git("clone", "-q", "--bare", str(w.server), str(bare))
        w.git("worktree", "add", "-q", "-b", "topic", str(desk), "main", at=bare)
    else:
        desk = w.desk()
    commit_to_desk(w, desk)
    if layout == "no-server":
        w.git("remote", "remove", "origin")
    else:
        push_desk(w, desk)
    if layout == "squashed":
        w.git("push", "-q", "origin", "--delete", "pushed")
    assert w.run("list", at=desk).code == 0
    done = w.run("check", at=desk)
    assert done.code == 1, done.text
    (key,) = done.left
    assert "push" in done.left[key]
    assert "--defer" in done.left[key]
    assert not is_merged(done.left[key])
    assert w.run("apply", "--defer", key, at=desk).code == 0
    assert w.run("check", at=desk).code == 0


def own_folder_on_helpers_branch(w: World, h: Helper) -> Path:
    w.git("worktree", "remove", str(h.folder))
    desk = w.desk()
    w.git("checkout", "-q", h.branch, at=desk)
    commit_to_desk(w, desk)
    return desk


def moved_by_git(w: World, h: Helper) -> Path:
    w.git("worktree", "move", str(h.folder), str(w.root / "moved"))
    return w.repo


def bare_folder_again(w: World, h: Helper) -> Path:
    shutil.rmtree(h.folder)
    h.folder.mkdir()
    return w.repo


@pytest.mark.parametrize(
    "twist", [own_folder_on_helpers_branch, moved_by_git, bare_folder_again]
)
def test_item_in_an_odd_place_is_not_called_free_to_go(
    w: World, twist: typing.Any
) -> None:
    helper = w.helper()
    at = twist(w, helper)
    done = w.run("check", at=at)
    assert done.code == 1, done.text
    assert not any(map(is_merged, done.left.values())), done.text
    words = [x for key in done.left for x in ("--defer", key)]
    assert w.run("apply", *words, at=at).code == 0
    assert w.run("check", at=at).code == 0


def test_held_branch_is_not_called_free_to_go(w: World) -> None:
    helper = w.helper()
    keys = [w.make(helper.folder, x) for x in ("master", "tmp/x")]
    keys += [w.make(helper.folder, "stacked")]
    folder = w.theirs("yours")
    (w.admin(folder) / "rebase-merge").mkdir()
    (w.admin(folder) / "rebase-merge" / "head-name").write_text("refs/heads/stacked\n")
    w.settings(temporary_prefixes=["tmp/"])
    left = w.run("check").left
    assert not [key for key in keys if is_merged(left[key]) or HANDED in left[key]]


def test_unpushed_work_on_a_helpers_branch_is_not_hidden(w: World) -> None:
    desk = own_folder_on_helpers_branch(w, w.helper())
    assert [x for x in w.run("check", at=desk).left.values() if "push" in x]


# ---------- check: one helper ----------


HELPER_LEFT: dict[str, tuple[int, Change]] = {
    "nothing": (0, nothing),
    "commits-on-its-branch": (0, commit_more),
    "edited-file": (1, MODIFY),
    "new-file": (1, write("notes.txt")),
    "operation": (1, start("rebase-merge/")),
    "first-branch-put-aside": (1, git("checkout", "-q", "--detach")),
    "another-branch": (1, lambda w, h: w.make(h.folder, "side")),
}


@pytest.mark.parametrize("case", HELPER_LEFT)
def test_check_of_one_helper(w: World, case: str) -> None:
    helper = w.helper(finished=None, hours=1)
    code, change = HELPER_LEFT[case]
    change(w, helper)
    done = w.run("check", "--helper", helper.id, at=helper.folder, session="")
    assert done.code == code, done.text
    handed = [key for key, text in done.left.items() if HANDED in text]
    assert f"folder:{helper.folder}" in {x.rpartition("@")[0] for x in handed}
    assert len(handed) == (1 if case == "first-branch-put-aside" else 2)
    assert (len(done.left) > len(handed)) == bool(code)


def test_check_of_one_helper_leaves_out_the_calling_folder(w: World) -> None:
    helper = w.helper()
    (w.repo / "notes.txt").touch()
    assert w.run("check").code == 1
    assert w.run("check", "--helper", helper.id).code == 0


@pytest.mark.parametrize("path", ["/gone", ""])
def test_helper_with_no_folder_and_no_branch_left_nothing(w: World, path: str) -> None:
    w.record("a99", OTHER, worktreePath=path, worktreeBranch="worktree-agent-a99")
    assert w.run("check", "--helper", "agent-a99", session="").code == 0


def test_helper_whose_folder_is_empty_or_gone_can_be_judged(w: World) -> None:
    for twist in (remove, bare_folder_again):
        helper = w.helper()
        twist(w, helper)
        done = w.run("check", "--helper", helper.id)
        assert done.code in (0, 1), done.text
        assert w.run("apply", "--defer", helper.branch_key).code == 0


# ---------- check: could not judge ----------


@pytest.mark.parametrize("text", ["", "{", "[]", "null", "\0", "[" * 100_000])
def test_damaged_record_is_never_taken_for_nothing_left(w: World, text: str) -> None:
    helper = w.helper()
    w.record(helper.id).write_text(text)
    assert w.run("check").code == 2
    assert w.run("check", "--helper", helper.id).code == 2
    assert w.run("check", session=OTHER).code == 0
    listed = w.run("list", "--all")
    assert listed.code == 0
    assert listed.items[helper.folder_key].kind == "ask delete"


def test_unreadable_record_is_never_taken_for_nothing_left(w: World) -> None:
    path = w.record(w.helper().id)
    path.parent.chmod(0)
    readable = os.access(path.parent, os.R_OK)
    code = w.run("check").code
    path.parent.chmod(0o755)
    if readable:
        pytest.skip("root reads every folder, so none is unreadable")
    assert code == 2


def test_logs_in_another_format_are_not_called_clean(tmp_path: Path) -> None:
    probe = [REAL_GIT, "init", "-q", "--ref-format=reftable", str(tmp_path / "probe")]
    if subprocess.run(probe, capture_output=True, check=False).returncode:
        pytest.skip("this git keeps refs in files only")
    w = build(tmp_path / "w", "--ref-format=reftable")
    helper = w.helper()
    assert w.run("check").code == 2
    assert w.run("list").items[helper.folder_key].kind != "safe"


@pytest.mark.parametrize("place", ["flows/run-1", "."])
def test_records_are_found_at_any_depth_and_in_the_configured_folder(
    w: World, place: str
) -> None:
    helper = w.helper()
    record = next(w.home.rglob("agent-*.meta.json"))
    (record.parent / place).mkdir(parents=True, exist_ok=True)
    record.rename(record.parent / place / record.name)
    moved = w.root / "config"
    (w.home / ".claude").rename(moved)
    assert helper.folder_key not in w.run("list").items
    done = w.run("list", CLAUDE_CONFIG_DIR=str(moved))
    assert done.items[helper.folder_key].kind == "safe"


BAD_BRANCH: dict[str, object] = {
    "yours": "mine",
    "another-helpers": "worktree-agent-a77",
    "full-ref": "refs/heads/worktree-agent-ID",
    "space-after": "worktree-agent-ID ",
    "upper-case": "WORKTREE-AGENT-ID",
    "pattern": "worktree-agent-*",
    "empty": "",
    "null": None,
    "number": 10,
    "list": ["worktree-agent-ID"],
}
BAD_FOLDER: dict[str, object] = {
    "yours": "ROOT/yours",
    "another-helpers": "REPO/.claude/worktrees/agent-a77",
    "main-checkout": "REPO",
    "relative": ".claude/worktrees/agent-ID",
    "empty": "",
    "null": None,
    "number": 5,
    "list": ["REPO/.claude/worktrees/agent-ID"],
    "control-character": "REPO/.claude/worktrees/\0/agent-ID",
}


@pytest.mark.parametrize("case", [f"folder-{x}" for x in BAD_FOLDER] + [*BAD_BRANCH])
def test_record_with_a_wrong_name_proves_nothing(w: World, case: str) -> None:
    helper, yours = w.helper(), w.theirs("yours")
    w.git("branch", "mine", w.id("merged"))
    w.git("branch", "worktree-agent-a77", w.id("merged"))
    kind, _, name = case.partition("-")
    raw = json.dumps(BAD_FOLDER[name] if kind == "folder" else BAD_BRANCH[case])
    raw = raw.replace("REPO", str(w.repo)).replace("ROOT", str(w.root))
    value = json.loads(raw.replace("ID", helper.id))
    fields: Json = {"worktreePath": str(helper.folder), "worktreeBranch": helper.branch}
    fields["worktreePath" if kind == "folder" else "worktreeBranch"] = value
    if kind != "folder":
        shutil.rmtree(helper.folder)
        w.git("worktree", "prune")
    w.record(helper.id, finished=True, **fields)
    listed = w.run("list")
    assert listed.code == 0
    keys = [helper.folder_key, w.key(yours), helper.branch_key]
    assert not [x for x in keys if x in listed.items and listed.items[x].kind == "safe"]


BAD_HELPER = {
    "empty": "",
    "blank": " ",
    "prefix-only": "agent-",
    "unknown": "a99c0de9",
    "cut-short": "a0000",
    "one-digit-more": "a000010",
    "upper-case": "A00001",
    "doubled-prefix": "agent-agent-a00001",
    "space-before": " a00001",
    "space-after": "a00001 ",
    "newline-after": "a00001\n",
    "pattern": "*",
    "one-letter-pattern": "a0000?",
    "path-escape": "x/../agent-a00001",
    "very-long": "a" * 50_000,
}


@pytest.mark.parametrize("case", BAD_HELPER)
def test_wrong_helper_id_cannot_be_judged(w: World, case: str) -> None:
    assert w.helper().id == "a00001"
    assert w.run("check", "--helper", BAD_HELPER[case]).code == 2


@pytest.mark.parametrize("command", ["list", "apply", "check"])
@pytest.mark.parametrize("repo", ["", "missing", "a-file", "plain", "x" * 5000])
def test_wrong_repository_cannot_be_run_on(w: World, command: str, repo: str) -> None:
    (w.root / "plain").mkdir()
    (w.root / "a-file").touch()
    assert w.run(command, "--repo", repo, at=w.root).code == 2


@pytest.mark.parametrize(
    "words",
    [
        "",
        "tidy",
        "Apply",
        "apply",
        "apply --force",
        "apply --defer",
        "apply --pick KEY",
        "apply --pick-unmerged KEY",
        "apply --defer KEY --pick KEY",
        "apply --defer KEY --pick-unmerged KEY",
        "apply --defer KEY --helper a00001",
        "list --pick x",
        "check --all",
        "check --own",
        "list --own --all",
    ],
)
def test_wrong_arguments_stop_the_run_and_change_nothing(w: World, words: str) -> None:
    helper = w.helper()
    before = w.files()
    done = w.run(*(helper.folder_key if x == "KEY" else x for x in words.split()))
    assert done.code == 2, done.text
    assert w.files() == before


def test_check_without_a_session_or_a_helper_cannot_judge(w: World) -> None:
    assert w.run("check", session="").code == 2


@pytest.mark.parametrize("command", ["list", "apply --defer x", "check"])
def test_too_old_git_stops_the_run_and_says_so(w: World, command: str) -> None:
    w.watch_git()
    (w.fakes / "bin" / "git").write_text(
        "#!/bin/sh\n"
        'case "$*" in *version*) echo "git version 2.30.9"; exit 0;; esac\n'
        f"exec '{REAL_GIT}' \"$@\"\n"
    )
    done = w.run(*command.split())
    assert done.code == 2, done.text
    assert re.search(r"git\b.*\b2\.31\b", done.err), done.text


BAD_SESSION = [" ", "*", "?" * 36, OTHER[:8], f"{OTHER} ", f"../demo/{OTHER}"]


@pytest.mark.parametrize("session", BAD_SESSION)
def test_wrong_session_id_owns_no_helper(w: World, session: str) -> None:
    helper = w.helper(session=OTHER)
    done = w.run("list", "--own", "--session", session)
    assert helper.folder_key not in done.items, done.text


# ---------- check: what it costs ----------


def test_check_and_deferring_use_no_network(w: World) -> None:
    helper = w.helper()
    w.watch_git()
    assert w.run("check").code == 1
    assert w.run("apply", "--defer", helper.folder_key).code == 0
    assert w.calls("git")
    assert w.calls("gh") == []
    network = re.compile(r"\b(ls-remote(?! --get-url)|fetch|pull|push)\b")
    assert [x for x in w.calls("git") if network.search(x)] == []


def test_check_runs_as_many_git_calls_for_60_branches_as_for_5(w: World) -> None:
    desk = w.desk()
    w.watch_git()

    def calls_with(first: int, last: int) -> int:
        for number in range(first, last):
            w.git("checkout", "-q", "-b", f"side{number}", at=desk)
        w.git("checkout", "-q", "topic/desk", at=desk)
        before = len(w.calls("git"))
        assert len(w.run("check", at=desk).left) == last
        return len(w.calls("git")) - before

    few = calls_with(0, 5)
    assert few > 0
    assert calls_with(5, 60) == few


def test_at_most_four_folders_are_looked_at_at_a_time(w: World) -> None:
    for _ in range(10):
        w.helper()
    w.watch_git(
        'case "$*" in *status*) ;; *) exit 0;; esac\n'
        'mkdir "$FAKES/now.$$"; sleep 0.2\n'
        'ls -d "$FAKES"/now.* | wc -l >> "$FAKES/together"; rmdir "$FAKES/now.$$"'
    )
    assert w.run("list").code == 0
    together = [int(x) for x in (w.fakes / "together").read_text().split()]
    assert len(together) >= 10
    assert max(together) <= 4


# ---------- deferred items ----------


def test_every_printed_key_can_be_deferred_and_check_then_passes(
    template: Path, tmp_path: Path
) -> None:
    w, desk, _ = settle(template, tmp_path / "w")
    fill_place(w, desk)
    edit_desk(w, desk)
    work_detached(w, desk)
    merge_begun(w, desk)
    left = w.run("check", at=desk)
    listed = w.run("list", "--all", at=desk).items
    keys, before = {*left.left, *listed}, w.there()
    kinds = {"branch", "folder", "files", "path", "remote"}
    assert {x.partition(":")[0] for x in keys} == kinds
    assert w.run("apply", *(x for k in keys for x in ("--defer", k)), at=desk).code == 0
    assert w.there() == before
    assert {x["key"] for x in w.notes("deferred.jsonl")} == keys
    done = w.run("check", at=desk)
    assert done.code == 0, done.text
    assert all(f"deferred by {SESSION}" in x for x in done.left.values())
    listed = w.run("list", "--all", at=desk).items
    assert {x.deferred for x in listed.values()} == {SESSION}


@pytest.mark.parametrize("whose", ["session", "helper"])
def test_files_added_after_a_deferral_are_reported(w: World, whose: str) -> None:
    folder = w.desk() if whose == "session" else w.helper().folder
    at = folder if whose == "session" else w.repo
    (folder / "first.txt").touch()
    keys = w.run("check", at=at).left
    assert w.run("apply", *(x for k in keys for x in ("--defer", k)), at=at).code == 0
    assert w.run("check", at=at).code == 0
    (folder / "second.txt").touch()
    assert w.run("check", at=at).code == 1


def test_deferral_ends_when_the_commit_changes(w: World) -> None:
    helper = w.helper(folder=False)
    assert w.run("apply", "--defer", helper.branch_key).code == 0
    assert w.run("check", at=w.desk()).code == 0
    w.git("branch", "-f", helper.branch, w.id("main"))
    assert w.run("check").code == 1


def test_runs_at_the_same_time_lose_no_deferral(w: World) -> None:
    keys = [w.helper(folder=False).branch_key for _ in range(8)]
    with ThreadPoolExecutor(len(keys)) as pool:
        done = [*pool.map(lambda key: w.run("apply", "--defer", key), keys)]
    assert [x.code for x in done] == [0] * len(keys)
    assert sorted(x["key"] for x in w.notes("deferred.jsonl")) == sorted(keys)


BAD_LINE = {
    "words": "KEY",
    "cut-short": '{"key": "KEY", "time": "now", "sess',
    "list": '["KEY"]',
    "text": '"KEY"',
    "null": "null",
    "no-key": '{"kez": "KEY", "time": "now", "session": "s"}',
    "key-list": '{"key": ["KEY"], "time": "now", "session": "s"}',
    "zero-bytes": "\0\0\0\0",
    "not-utf-8": "\udcff",
    "very-deep": "[" * 100_000,
}


@pytest.mark.parametrize("case", BAD_LINE)
def test_damaged_deferred_line_warns_and_defers_nothing(w: World, case: str) -> None:
    good, bad = w.helper(folder=False), w.helper(folder=False)
    assert w.run("apply", "--defer", good.branch_key).code == 0
    log = w.git_dir / "simplicity" / "deferred.jsonl"
    text = BAD_LINE[case].replace("KEY", bad.branch_key) + "\n" + log.read_text()
    log.write_text(text, errors="surrogateescape")
    done = w.run("check")
    assert (done.code, bool(done.err.strip())) == (1, True), done.text
    assert "deferred by" in done.left[good.branch_key]
    assert "deferred by" not in done.left[bad.branch_key]
    w.git("branch", "-D", bad.branch)
    assert w.run("check").code == 0, "a damaged line alone must not fail the check"


# ---------- wrong keys ----------

BAD_KEY = {
    "empty": "",
    "blank": " ",
    "bare-name": "{name}",
    "no-commit": "branch:{name}",
    "empty-commit": "branch:{name}@",
    "short-commit": "branch:{name}@{short}",
    "upper-case-commit": "branch:{name}@{upper}",
    "overlong-commit": "branch:{name}@{id}0",
    "zero-commit": f"branch:{{name}}@{NO_COMMIT}",
    "doubled-separator": "branch:{name}@@{id}",
    "ref-for-commit": "branch:{name}@HEAD",
    "pattern": "branch:*@{id}",
    "full-ref": "branch:refs/heads/{name}@{id}",
    "wrong-case-kind": "Branch:{name}@{id}",
    "unknown-kind": "tag:{name}@{id}",
    "other-kind": "folder:{name}@{id}",
    "space-before": " branch:{name}@{id}",
    "space-after": "branch:{name}@{id} ",
    "newline-after": "branch:{name}@{id}\n",
    "very-long": "branch:" + "x" * 50_000 + "@{id}",
    "relative-path": "path:notes",
    "empty-path": "path:",
}


@pytest.mark.parametrize("case", BAD_KEY)
def test_wrong_key_is_refused(w: World, case: str) -> None:
    h = w.helper(folder=False)
    short, upper = h.head[:12], h.head.upper()
    key = BAD_KEY[case].format(name=h.branch, id=h.head, short=short, upper=upper)
    assert w.run("apply", "--defer", key).code == 1
    assert w.notes("deferred.jsonl") == []


# ---------- settings ----------


PROTECT = '"protected_branches": ["worktree-agent-a00001"]'
PREFIX = '"temporary_prefixes": ["worktree-agent-"]'


def assert_defaults(w: World, raw: str) -> None:
    """Check that a bad file gives all defaults, one warning and no other exit code.

    The rest of the file would make the helper's branch ``held``.
    """
    helper = w.helper(folder=False)
    w.settings(raw)
    done = w.run("list")
    assert done.code == 0, done.text
    kind = done.items[helper.branch_key].kind
    assert kind == "safe", f"{raw[:80]} was acted on:\n{done.text}"
    assert len(done.err.splitlines()) == 1, f"{raw[:80]}: not one warning:\n{done.err}"


BAD_FILE = {
    "blank": " ",
    "cut-short": f"{{{PROTECT}",
    "trailing-comma": f"{{{PROTECT},}}",
    "two-documents": f"{{{PROTECT}}} {{}}",
    "null": "null",
    "list": f"[{{{PROTECT}}}]",
    "string": '"protected_branches"',
    "true": "true",
    "very-deep": "[" * 100_000,
}


@pytest.mark.parametrize("case", BAD_FILE)
def test_settings_file_that_is_not_an_object(w: World, case: str) -> None:
    assert_defaults(w, BAD_FILE[case])


@pytest.mark.parametrize("kind", ["empty", "not-utf-8", "folder", "unreadable"])
def test_settings_file_that_cannot_be_read(w: World, kind: str) -> None:
    helper = w.helper(folder=False)
    path = w.repo / ".claude" / "simplicity-cleanup.json"
    if kind == "folder":
        path.mkdir(parents=True)
    else:
        text = b"" if kind == "empty" else f"{{{PROTECT}}}".encode()
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text + (b"\xff" if kind == "not-utf-8" else b""))
    if kind == "unreadable":
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("root reads every file, so none is unreadable")
    done = w.run("list")
    assert (done.code, len(done.err.splitlines())) == (0, 1), done.text
    assert done.items[helper.branch_key].kind == "safe"


@pytest.mark.parametrize("last", ['"x"', "null", "[5]"])
def test_duplicate_setting_whose_last_value_is_wrong_is_refused(
    w: World, last: str
) -> None:
    assert_defaults(w, f'{{{PROTECT}, "protected_branches": {last}}}')


BAD_HOURS = {
    "below": "-1",
    "above": "8761",
    "far-above": "1000000",
    "wraps-16": str(24 + 2**16),
    "wraps-32": str(24 + 2**32),
    "wraps-64": str(24 + 2**64),
    "huge": "9" * 400,
    "decimal": "24.5",
    "infinite": "1e999",
    "not-a-number": "NaN",
    "true": "true",
    "null": "null",
    "list": "[24]",
    "text": '"24"',
    "empty-text": '""',
    "letters": '"24h"',
    "spaces": '" 24 "',
    "sign": '"+24"',
    "underscore": '"2_4"',
    "other-digits": '"\u0662\u0664"',
    "base-prefix": '"0x18"',
    "scientific": '"2.4e1"',
}


@pytest.mark.parametrize("case", BAD_HOURS)
def test_wrong_quiet_hours(w: World, case: str) -> None:
    hours = BAD_HOURS[case]
    assert_defaults(w, f'{{{PROTECT}, "quiet_hours": {hours}}}')


BAD_LIST = {
    "text-for-list": '"/tmp/{session}"',
    "object-for-list": '{"/tmp/{session}": true}',
    "true-for-list": "true",
    "null-for-list": "null",
    "empty-text": '[""]',
    "number-inside": '["/tmp/{session}", 5]',
    "null-inside": "[null]",
    "list-inside": '[["/tmp/{session}"]]',
}
BAD_PLACE = {
    "relative": '["notes/{session}"]',
    "dot-relative": '["./notes/{session}"]',
    "escape": '["../{session}"]',
    "blank": '[" "]',
    "space-before": '[" /tmp/{session}"]',
    "another-home": '["~other/{session}"]',
    "variable": '["$HOME/{session}"]',
    "no-placeholder": '["/tmp/work"]',
    "unknown-placeholder": '["/tmp/{user}"]',
    "wrong-case-placeholder": '["/tmp/{Session}"]',
    "one-without-placeholder": '["/tmp/{session}", "/tmp/work"]',
}
LISTS = ["temporary_prefixes", "protected_branches", "own_folders"]
BAD_LISTS = [(key, case) for key in LISTS for case in BAD_LIST]
BAD_LISTS += [("own_folders", case) for case in BAD_PLACE]


@pytest.mark.parametrize(("key", "case"), BAD_LISTS)
def test_wrong_list_setting(w: World, key: str, case: str) -> None:
    value = (BAD_LIST | BAD_PLACE)[case]
    rest = PREFIX if key == "protected_branches" else PROTECT
    assert_defaults(w, f'{{{rest}, "{key}": {value}}}')


UNKNOWN = ["delete_without_asking", "quite_hours", "Protected_Branches", ""]


@pytest.mark.parametrize("key", UNKNOWN)
def test_unknown_setting_warns_and_the_rest_applies(w: World, key: str) -> None:
    helper, free = w.helper(folder=False), w.helper(folder=False)
    before = w.there()
    w.settings(f'{{"{key}": true, {PROTECT}}}')
    done = w.run("list")
    assert (done.code, len(done.err.splitlines())) == (0, 1), done.text
    assert done.items[helper.branch_key].kind == "held"
    assert done.items[free.branch_key].kind == "safe"
    assert w.there() == before


@pytest.mark.parametrize("own", [None, False, True], ids=["none", "other", "same"])
def test_settings_come_from_the_calling_folder_else_the_main_checkout(
    w: World, own: bool | None
) -> None:
    desk, helper = w.desk(), w.helper(folder=False)
    names = {True: [helper.branch], False: ["another"]}
    w.settings(protected_branches=names[not own])
    if own is not None:
        (desk / ".claude").mkdir()
        path = desk / ".claude" / "simplicity-cleanup.json"
        path.write_text(json.dumps({"protected_branches": names[own]}))
    kind = w.run("list", at=desk).items[helper.branch_key].kind
    assert kind == ("safe" if own is False else "held")


@pytest.mark.parametrize("left", [0, 1])
def test_broken_settings_do_not_change_what_check_returns(w: World, left: int) -> None:
    for _ in range(left):
        w.helper()
    w.settings("{")
    done = w.run("check")
    assert (done.code, len(done.err.splitlines())) == (left, 1), done.text


@pytest.mark.parametrize("whose", ["session", "helper"])
@pytest.mark.parametrize(
    ("state", "left"),
    [
        ("missing", 0),
        ("empty", 0),
        ("file-inside", 1),
        ("broken-link-inside", 1),
        ("a-link", 1),
    ],
)
def test_own_folders_must_be_empty(w: World, whose: str, state: str, left: int) -> None:
    w.record("a88", finished=False)
    name = {"session": SESSION, "helper": "a88"}[whose]
    place = w.home / "work" / name
    place.parent.mkdir()
    (w.home / "empty").mkdir()
    if state == "a-link":
        place.symlink_to(w.home / "empty")
    elif state != "missing":
        place.mkdir()
    if state == "file-inside":
        (place / "note.md").touch()
    if state == "broken-link-inside":
        (place / "link").symlink_to("nowhere")
    w.settings(own_folders=[f"~/work/{{{whose}}}"])
    words = () if whose == "session" else ("--helper", "a88")
    other = ("--helper", "a88") if whose == "session" else ()
    done = w.run("check", *words)
    assert (done.code, f"path:{place}" in done.left) == (left, bool(left)), done.text
    assert w.run("check", *other).code == 0


# ---------- the tests' own helpers ----------


def test_fake_gh_answers_only_for_the_asked_base_and_state(w: World) -> None:
    w.pulls(pull("aaa"), base="next")
    fields = "number,headRefName,headRefOid,isCrossRepository"

    def ask(state: str, base: str) -> typing.Any:
        words = ["pr", "list", "--json", fields, "--state", state, "--base", base]
        command = [str(w.fakes / "bin" / "gh"), *words]
        return json.loads(subprocess.check_output(command, env=w.env, text=True))

    assert ask("merged", "next") == [pull("aaa")]
    assert ask("merged", "main") == []
    assert ask("open", "next") == []


def test_put_moves_only_the_server(w: World) -> None:
    refs = w.git("for-each-ref")
    w.put("main", w.id("base"))
    assert w.branches(w.server) == {"main": w.id("base")}
    assert w.git("for-each-ref") == refs
