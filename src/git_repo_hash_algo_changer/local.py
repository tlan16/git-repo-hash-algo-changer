"""Convert a local repository into a new directory, keeping its working state."""

import shutil
import stat
from pathlib import Path

from . import convert as engine
from . import ui
from .models import HashAlgorithm, Model
from .proc import CliError, git, git_env, git_text, run

EXCLUDE = ("refs/replace/", "refs/stash")
TEMP_REFS = "refs/hashconv/"
INDEX_REF = TEMP_REFS + "index"


class Options(Model):
    source: Path
    destination: Path
    target: HashAlgorithm
    delete_source: bool = False
    submodule_maps: tuple[str, ...] = ()
    yes: bool = False
    dry_run: bool = False


def _preflight(options: Options) -> Path:
    source, destination = options.source.resolve(), options.destination.resolve()
    git_dir = source / ".git"
    if not git_dir.is_dir():
        raise CliError(f"{source} is not the root of a git repository with its own .git directory")
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise CliError(f"destination must not exist or be an empty directory: {destination}")
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise CliError("source and destination must not contain each other")
    if engine.object_format(git_dir) == options.target:
        raise CliError(f"repository already uses {options.target}")
    if git_text(git_dir, "rev-parse", "--is-shallow-repository") == "true":
        raise CliError("shallow clones are not supported; run `git fetch --unshallow` first")
    config = git_text(git_dir, "config", "--local", "--list").lower()
    if "extensions.partialclone=" in config or ".promisor=true" in config:
        raise CliError("partial clones are not supported; make a full clone first")
    if any((git_dir / "worktrees").glob("*")):
        raise CliError("linked worktrees are not supported; remove them with `git worktree remove` first")
    in_progress = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply")
    if found := [name for name in in_progress if (git_dir / name).exists()]:
        raise CliError(f"an operation is in progress ({', '.join(found)}); finish or abort it first")
    if git(git_dir, "ls-files", "--unmerged"):
        raise CliError("the index has unmerged entries; resolve them first")
    return git_dir


def _stashes(git_dir: Path) -> list[tuple[str, str]]:
    refs, _ = engine.list_refs(git_dir, ())
    if "refs/stash" not in refs:
        return []
    output = git_text(git_dir, "log", "-g", "--format=%H%x00%gs", "refs/stash")
    return [tuple(line.split("\0", 1)) for line in output.splitlines()]


def _head(git_dir: Path) -> tuple[str | None, str | None]:
    """Return (branch ref, None) or (None, commit) when detached."""
    try:
        return git_text(git_dir, "symbolic-ref", "-q", "HEAD"), None
    except CliError:
        return None, git_text(git_dir, "rev-parse", "HEAD")


def _has_commit(git_dir: Path) -> bool:
    try:
        git(git_dir, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    except CliError:
        return False
    return True


def _status(worktree: Path) -> bytes:
    return run([
        "git", "-C", str(worktree), "status", "--porcelain=v1", "-z", "--untracked-files=all",
        "--ignored", "--ignore-submodules=all",
    ])


def _ignore_special(directory: str, names: list[str]) -> list[str]:
    """Skip sockets and pipes (e.g. the fsmonitor socket), which cannot be copied."""
    special = []
    for name in names:
        mode = (Path(directory) / name).lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            special.append(name)
    return special


def _nul_paths(output: bytes) -> list[bytes]:
    return [item for item in output.split(b"\0") if item]


def _in_worktree(git_dir: Path, worktree: Path) -> list[str]:
    return ["git", "-C", str(worktree), f"--git-dir={git_dir}", f"--work-tree={worktree}"]


class _Index(Model):
    """Snapshot of the index, stored as a commit so it converts with the history."""

    commit: bytes
    intent_to_add: tuple[bytes, ...]
    assume_unchanged: tuple[bytes, ...]
    skip_worktree: tuple[bytes, ...]

    @classmethod
    def capture(cls, git_dir: Path, worktree: Path) -> "_Index":
        base = _in_worktree(git_dir, worktree)
        intent_to_add = _nul_paths(run([*base, "diff", "--name-only", "--diff-filter=A", "-z"]))
        entries = _nul_paths(run([*base, "ls-files", "-v", "-z"]))

        env = git_env() | {
            f"GIT_{role}_{key}": value
            for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "hashconv"), ("EMAIL", "hashconv@localhost"))
        }
        tree = git_text(git_dir, "write-tree")
        parent = ["-p", "HEAD"] if _has_commit(git_dir) else []
        commit = git(git_dir, "commit-tree", tree, *parent, "-m", "index snapshot", env=env).decode().strip()
        git(git_dir, "update-ref", INDEX_REF, commit)
        return cls(
            commit=commit.encode(),
            intent_to_add=tuple(intent_to_add),
            assume_unchanged=tuple(e[2:] for e in entries if e[:1].islower()),
            skip_worktree=tuple(e[2:] for e in entries if e[:1] in (b"S", b"s")),
        )

    def restore(self, git_dir: Path, worktree: Path) -> None:
        base = _in_worktree(git_dir, worktree)
        run([*base, "read-tree", INDEX_REF])
        run([*base, "update-index", "-q", "--refresh", "--unmerged", "--ignore-missing"])
        if self.intent_to_add:
            run([*base, "add", "--intent-to-add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul"],
                data=b"\0".join(self.intent_to_add))
        for flag, paths in (("--assume-unchanged", self.assume_unchanged), ("--skip-worktree", self.skip_worktree)):
            if paths:
                run([*base, "update-index", flag, "-z", "--stdin"], data=b"\0".join(paths) + b"\0")


def _init(directory: Path, target: str) -> Path:
    run(["git", "init", "--quiet", "--template=", f"--object-format={target}", str(directory)])
    return directory / ".git"


def _carry_metadata(old: Path, new: Path) -> None:
    """Move hooks, config and other non-object data from the old git dir to the new one."""
    for name in ("hooks", "info", "description", "lfs", "modules", "config.worktree"):
        source = old / name
        if source.is_dir():
            shutil.copytree(source, new / name, symlinks=True, dirs_exist_ok=True, ignore=_ignore_special)
        elif source.exists():
            shutil.copy2(source, new / name)

    format_keys = r"^(extensions\.(objectformat|refstorage|compatobjectformat)|core\.repositoryformatversion)$"
    fresh = run(["git", "config", "--file", str(new / "config"), "--get-regexp", format_keys]).decode().splitlines()
    shutil.copy2(old / "config", new / "config")
    for key in ("extensions.objectformat", "extensions.refstorage", "extensions.compatobjectformat"):
        try:
            git(new, "config", "--file", str(new / "config"), "--unset-all", key)
        except CliError:
            pass  # key was not set
    for line in fresh:
        key, value = line.split(" ", 1)
        run(["git", "config", "--file", str(new / "config"), key, value])


def _build(options: Options, repo_facts: engine.Repo, submodules: dict[bytes, bytes]) -> None:
    source, destination = options.source.resolve(), options.destination.resolve()
    ui.info(f"copying {source} to {destination}...")
    shutil.copytree(source, destination, symlinks=True, dirs_exist_ok=True, ignore=_ignore_special)
    old = destination / ".git-hashconv-old"
    (destination / ".git").rename(old)

    head_ref, head_commit = _head(old)
    stashes = _stashes(old)
    index = _Index.capture(old, destination)

    for number, (oid, _) in enumerate(stashes):
        git(old, "update-ref", f"{TEMP_REFS}stash/{number}", oid)
    if head_commit:
        git(old, "update-ref", TEMP_REFS + "head", head_commit)

    repo = engine.inspect_repo(old, EXCLUDE)
    scratch = destination / ".git-hashconv-new"
    new = _init(scratch, options.target)
    mapping = engine.convert(repo, new, submodules, EXCLUDE)
    engine.verify(repo, new, submodules, mapping)

    _carry_metadata(old, new)
    new.rename(destination / ".git")
    shutil.rmtree(scratch)
    new = destination / ".git"

    if head_ref:
        git(new, "symbolic-ref", "HEAD", head_ref)
    else:
        git(new, "update-ref", "--no-deref", "HEAD", mapping[head_commit.encode()].decode())
    index.restore(new, destination)

    rewriter = engine.Rewriter(list(mapping), engine.HEX_LENGTH[repo_facts.object_format])
    for old_oid, new_oid in mapping.items():
        rewriter.add(old_oid, new_oid)
    for oid, message in reversed(stashes):
        rewritten = rewriter.rewrite(message.encode(errors="surrogateescape")).decode(errors="surrogateescape")
        git(new, "stash", "store", "-m", rewritten, mapping[oid.encode()].decode())

    temp_refs, _ = engine.list_refs(new, ())
    for name in temp_refs:
        if name.startswith(TEMP_REFS):
            git(new, "update-ref", "-d", name)

    mapping.pop(index.commit, None)
    engine.write_map(new / "hash-map.txt", mapping)
    shutil.rmtree(old)

    if _status(source) != _status(destination):
        raise CliError("verification failed: `git status` differs between source and destination")
    if len(_stashes(new)) != len(stashes):
        raise CliError("verification failed: stash entries were lost")


def convert_local(options: Options) -> None:
    git_dir = _preflight(options)
    stashes = _stashes(git_dir)
    head_commit = _head(git_dir)[1]
    extra = [oid for oid, _ in stashes] + ([head_commit] if head_commit else [])
    repo = engine.inspect_repo(git_dir, EXCLUDE, extra)
    submodules = engine.load_submodule_maps(repo, list(options.submodule_maps), options.target)

    ui.info(f"{repo.object_format} -> {options.target}: {repo.commit_count} commits, {len(repo.refs)} refs")
    ui.warn("every commit ID will change")
    if repo.signed_count:
        ui.warn(f"{repo.signed_count} signed commit(s)/tag(s) will lose their signature")
    ui.warn("reflogs are not carried over (stashes are)")
    if repo.submodule_links:
        ui.warn("submodule checkouts are copied as is; run `git submodule update` afterwards")
    remotes = git_text(git_dir, "remote")
    if remotes:
        ui.warn(f"remotes ({', '.join(remotes.split())}) still use {repo.object_format}; push/fetch fails until converted")
    if options.delete_source:
        ui.warn(f"{options.source.resolve()} will be PERMANENTLY DELETED after verification")
    if options.dry_run:
        ui.success("dry run: nothing changed")
        return
    ui.confirm(options.yes)

    try:
        _build(options, repo, submodules)
    except BaseException:
        ui.warn(f"source is untouched; {options.destination} is incomplete and safe to delete")
        raise

    if options.delete_source:
        shutil.rmtree(options.source.resolve())
        ui.info(f"deleted {options.source.resolve()}")
    ui.success(f"converted repository: {options.destination.resolve()}")
    ui.info(f"old -> new ID map: {options.destination.resolve() / '.git' / 'hash-map.txt'}")
