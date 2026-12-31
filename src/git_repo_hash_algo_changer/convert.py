"""Rewrite a repository's history into another object format.

`git fast-export` output is filtered and fed to `git fast-import`. The new ID of
each commit and tag is read back mid-stream, so later messages can be rewritten.
"""

import bisect
import hashlib
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import IO

from . import ui
from .models import FrozenMap, HashAlgorithm, Model
from .proc import CliError, git, git_env, git_text, run

HEX_LENGTH = {"sha1": 40, "sha256": 64}
GITLINK = b"160000"


class Repo(Model):
    """Facts about the source history, gathered before anything is changed."""

    git_dir: Path
    object_format: HashAlgorithm
    refs: FrozenMap[str, str]
    symrefs: FrozenMap[str, str]
    commit_count: int
    signed_count: int
    submodule_links: FrozenMap[str, frozenset[str]]


def object_format(git_dir: Path) -> str:
    return git_text(git_dir, "rev-parse", "--show-object-format")


def list_refs(git_dir: Path, exclude: tuple[str, ...]) -> tuple[dict[str, str], dict[str, str]]:
    output = git_text(git_dir, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)")
    refs: dict[str, str] = {}
    symrefs: dict[str, str] = {}
    for line in output.splitlines():
        name, oid, target = line.split("\0")
        if name.startswith(exclude):
            continue
        if target:
            symrefs[name] = target
        else:
            refs[name] = oid
    return refs, symrefs


def inspect_repo(git_dir: Path, exclude: tuple[str, ...], extra_commits: Iterable[str] = ()) -> Repo:
    refs, symrefs = list_refs(git_dir, exclude)
    tips = [*refs.values(), *extra_commits]
    for name, oid in refs.items():
        kind = git_text(git_dir, "cat-file", "-t", f"{oid}^{{}}")
        if kind != "commit":
            raise CliError(f"{name} points to a {kind}, not a commit; this is not supported")

    commits: list[str] = []
    signed = 0
    links: dict[str, set[str]] = {}
    if tips:
        stdin = "\n".join(tips).encode()
        commits = git(git_dir, "rev-list", "--stdin", data=stdin).decode().split()
        tags = [oid for oid in refs.values() if git_text(git_dir, "cat-file", "-t", oid) == "tag"]
        signed = _count_signed(git_dir, commits + tags)
        links = _submodule_links(git_dir, stdin)

    return Repo(
        git_dir=git_dir,
        object_format=object_format(git_dir),
        refs=refs,
        symrefs=symrefs,
        commit_count=len(commits),
        signed_count=signed,
        submodule_links={path: frozenset(oids) for path, oids in links.items()},
    )


def _count_signed(git_dir: Path, oids: list[str]) -> int:
    output = git(git_dir, "cat-file", "--batch", data="\n".join(oids).encode())
    count = position = 0
    while position < len(output):
        end = output.index(b"\n", position)
        _, kind, size = output[position:end].split()
        body = output[end + 1 : end + 1 + int(size)]
        if kind == b"commit":
            count += b"\ngpgsig" in body.split(b"\n\n", 1)[0]
        elif kind == b"tag":
            count += re.search(rb"^-----BEGIN [A-Z ]*(SIGNATURE|MESSAGE)-----$", body, re.MULTILINE) is not None
        position = end + int(size) + 2
    return count


def _submodule_links(git_dir: Path, tips: bytes) -> dict[str, set[str]]:
    """Map each submodule path to every commit ID it has ever pointed at."""
    output = git(
        git_dir, "log", "--stdin", "--raw", "--no-renames", "--no-abbrev", "-m", "--root", "-z", "--format=",
        data=tips,
    )
    links: dict[str, set[str]] = {}
    fields = output.split(b"\0")
    for index, entry in enumerate(fields[:-1]):
        entry = entry.lstrip(b"\n")
        if not entry.startswith(b":"):
            continue
        parts = entry.split()
        if parts[1] == GITLINK:
            path = fields[index + 1].decode(errors="surrogateescape")
            links.setdefault(path, set()).add(parts[3].decode())
    return links


def load_submodule_maps(repo: Repo, specs: list[str], target: str) -> dict[bytes, bytes]:
    """Load `PATH=MAPFILE` options and check that every submodule commit is covered."""
    maps: dict[str, dict[str, str]] = {}
    for spec in specs:
        path, separator, file = spec.partition("=")
        if not separator:
            raise CliError(f"--submodule-map expects PATH=MAPFILE, got {spec!r}")
        try:
            lines = Path(file).read_text().split("\n")
        except OSError as error:
            raise CliError(f"cannot read submodule map {file}: {error}") from error
        maps[path.rstrip("/")] = dict(line.split()[:2] for line in lines if line.strip())

    merged: dict[bytes, bytes] = {}
    problems = []
    for path, oids in sorted(repo.submodule_links.items()):
        known = maps.get(path, {})
        missing = [oid for oid in oids if len(known.get(oid, "")) != HEX_LENGTH[target]]
        if missing:
            problems.append(f"  {path}: {len(missing)} unmapped commit(s), e.g. {sorted(missing)[0]}")
        merged.update({oid.encode(): known[oid].encode() for oid in oids if oid in known})
    if problems:
        raise CliError(
            "submodules must be converted first, then passed as --submodule-map PATH=MAPFILE:\n" + "\n".join(problems)
        )
    return merged


class Rewriter:
    """Holds the old-to-new ID map and rewrites IDs found in text."""

    def __init__(self, source_oids: list[bytes], hex_length: int) -> None:
        self._source = sorted(source_oids)
        self._pattern = re.compile(rb"\b[0-9a-f]{7,%d}\b" % hex_length)
        self._new: list[bytes] = []
        self.map: dict[bytes, bytes] = {}

    def add(self, old: bytes, new: bytes) -> None:
        self.map[old] = new
        bisect.insort(self._new, new)

    def rewrite(self, text: bytes) -> bytes:
        return self._pattern.sub(self._replace, text)

    def _replace(self, match: re.Match[bytes]) -> bytes:
        prefix = match[0]
        index = bisect.bisect_left(self._source, prefix)
        matches = [oid for oid in self._source[index : index + 2] if oid.startswith(prefix)]
        if len(matches) != 1 or matches[0] not in self.map:
            return prefix
        new = self.map[matches[0]]
        if len(prefix) == len(matches[0]):
            return new
        length = len(prefix)
        while self._is_ambiguous(new[:length]):
            length += 1
        return new[:length]

    def _is_ambiguous(self, prefix: bytes) -> bool:
        index = bisect.bisect_left(self._new, prefix)
        return sum(oid.startswith(prefix) for oid in self._new[index : index + 2]) > 1


def _supports_signed_commits_flag() -> bool:
    result = subprocess.run(["git", "fast-export", "-h"], capture_output=True)
    return b"signed-commits" in result.stdout + result.stderr


class _Filter:
    def __init__(
        self, source: IO[bytes], sink: subprocess.Popen, rewriter: Rewriter,
        submodules: dict[bytes, bytes], notes: bool, bar,
    ) -> None:
        self.source = source
        self.sink = sink
        self.rewriter = rewriter
        self.submodules = submodules
        self.notes = notes
        self.bar = bar
        self.kind = b""
        self.mark = self.original = None
        self.has_data = False
        self.changes: list[bytes] = []

    def write(self, chunk: bytes) -> None:
        self.sink.stdin.write(chunk)

    def run(self) -> None:
        while line := self.source.readline():
            if line.startswith(b"data "):
                self._data(line)
            elif line == b"\n" and self.has_data and self.kind in (b"commit", b"tag"):
                self._end_object()
            elif line.startswith((b"blob", b"commit ", b"tag ", b"reset ")):
                self.kind = line.split()[0]
                self.mark = self.original = None
                self.has_data = False
                self.write(line)
            elif line.startswith(b"mark "):
                self.mark = line.split()[1]
                self.write(line)
            elif line.startswith(b"original-oid "):
                self.original = line.split()[1]
                self.write(line)
            elif self.kind == b"commit" and self.has_data and line.startswith((b"M ", b"D ", b"deleteall")):
                if self.notes:
                    self.changes.append(self._note_change(line))
                else:
                    self.write(self._gitlink_change(line))
            else:
                self.write(line)

    def _data(self, line: bytes) -> None:
        payload = self.source.read(int(line.split()[1]))
        if self.kind in (b"commit", b"tag"):
            payload = self.rewriter.rewrite(payload)
        self.write(b"data %d\n" % len(payload))
        self.write(payload)
        self.has_data = True
        if self.kind == b"commit":
            # fast-import swallows one LF after data; without this an empty root commit loses its terminator.
            self.write(b"\n")
        elif self.kind == b"blob" and self.notes:
            self.write(self.source.readline())
            self._record()

    def _end_object(self) -> None:
        # Deletions go first: a changed notes fan-out yields D and M for one flattened path.
        for change in sorted(self.changes, key=lambda change: not change.startswith(b"D ")):
            self.write(change)
        self.changes = []
        self.write(b"\n")
        if self.kind == b"commit":
            self.bar.update()
        self._record()
        self.kind = b""

    def _record(self) -> None:
        if not (self.mark and self.original):
            return
        self.write(b"get-mark %s\n" % self.mark)
        self.sink.stdin.flush()
        new = self.sink.stdout.readline().strip()
        if not new:
            raise BrokenPipeError
        self.rewriter.add(self.original, new)

    def _gitlink_change(self, line: bytes) -> bytes:
        if not line.startswith(b"M " + GITLINK + b" "):
            return line
        _, mode, oid, path = line.split(b" ", 3)
        if oid not in self.submodules:
            raise CliError(f"no submodule mapping for {oid.decode()}")
        return b" ".join((b"M", mode, self.submodules[oid], path))

    def _note_change(self, line: bytes) -> bytes:
        """Notes are stored under the annotated object's ID, so the path must change."""
        if line.startswith(b"M "):
            head, path = line.rstrip(b"\n").rsplit(b" ", 1)
        elif line.startswith(b"D "):
            head, path = b"D", line.rstrip(b"\n")[2:]
        else:
            return line
        annotated = path.replace(b"/", b"")
        new = self.rewriter.map.get(annotated)
        if new is None:
            ui.warn(f"note for unconverted object {annotated.decode(errors='replace')} kept under its old name")
            return line
        return head + b" " + new + b"\n"


def _export_import(
    source: Path, target: Path, selection: list[str], rewriter: Rewriter,
    submodules: dict[bytes, bytes], notes: bool, bar,
) -> None:
    export_args = [
        "git", f"--git-dir={source}", "-c", "core.quotepath=true", "fast-export",
        "--show-original-ids", "--mark-tags", "--signed-tags=strip", "--reencode=no",
        "--fake-missing-tagger", "--use-done-feature",
    ]
    if _supports_signed_commits_flag():
        export_args.append("--signed-commits=strip")
    exporter = subprocess.Popen(
        [*export_args, "--date-order", *selection], stdout=subprocess.PIPE, env=git_env()
    )
    importer = subprocess.Popen(
        ["git", f"--git-dir={target}", "fast-import", "--quiet", "--force"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=git_env(),
    )
    completed = False
    try:
        _Filter(exporter.stdout, importer, rewriter, submodules, notes, bar).run()
        importer.stdin.close()
        completed = True
    except BrokenPipeError as error:
        raise CliError("git fast-import failed; see its output above") from error
    finally:
        if not completed:
            exporter.kill()
            importer.kill()
        exporter.wait()
        importer.wait()
    if exporter.returncode or importer.returncode:
        raise CliError("history conversion failed; see git output above")


def convert(repo: Repo, target: Path, submodules: dict[bytes, bytes], exclude: tuple[str, ...]) -> dict[bytes, bytes]:
    """Convert every non-excluded ref of `repo` into the empty repository `target`.

    Returns the old-to-new ID map for commits and tags.
    """
    source = repo.git_dir
    all_oids = git(source, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
    rewriter = Rewriter(all_oids, HEX_LENGTH[repo.object_format])
    patterns = [*(f"{prefix}*" for prefix in (*exclude, "refs/notes/")), *repo.symrefs]
    excluded = [f"--exclude={pattern}" for pattern in patterns]

    with ui.progress(repo.commit_count, "converting", "commit") as bar:
        _export_import(source, target, [*excluded, "--glob=refs/*"], rewriter, submodules, False, bar)
        # Notes go last so every annotated object already has its new ID.
        if any(name.startswith("refs/notes/") for name in repo.refs):
            _export_import(source, target, ["--glob=refs/notes/*"], rewriter, submodules, True, bar)

    for name, pointee in repo.symrefs.items():
        git(target, "symbolic-ref", name, pointee)
    return rewriter.map


class _Digests:
    """Content digests of blobs, read through one `cat-file --batch` process."""

    def __init__(self, git_dir: Path) -> None:
        self.process = subprocess.Popen(
            ["git", f"--git-dir={git_dir}", "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=git_env(),
        )
        self.cache: dict[bytes, bytes] = {}

    def __call__(self, oid: bytes) -> bytes:
        if oid not in self.cache:
            self.process.stdin.write(oid + b"\n")
            self.process.stdin.flush()
            size = int(self.process.stdout.readline().split()[2])
            self.cache[oid] = hashlib.sha256(self.process.stdout.read(size + 1)[:-1]).digest()
        return self.cache[oid]

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait()


def _tree(git_dir: Path, ref: str, digests: _Digests, submodules: dict[bytes, bytes]) -> list[tuple[bytes, ...]]:
    entries = []
    for entry in git(git_dir, "ls-tree", "-r", "-z", "--full-tree", ref).split(b"\0")[:-1]:
        meta, path = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        content = digests(oid) if kind == b"blob" else submodules.get(oid, oid)
        entries.append((path, mode, content))
    return entries


def verify(repo: Repo, target: Path, submodules: dict[bytes, bytes], mapping: dict[bytes, bytes]) -> None:
    ui.info("verifying converted repository...")
    run(["git", f"--git-dir={target}", "fsck", "--full", "--no-dangling"])
    converted, _ = list_refs(target, ())
    missing = sorted(set(repo.refs) - set(converted))
    if missing:
        raise CliError(f"verification failed: refs missing after conversion: {', '.join(missing[:5])}")

    old_digests, new_digests = _Digests(repo.git_dir), _Digests(target)
    try:
        with ui.progress(len(repo.refs), "verifying", "ref") as bar:
            for name, oid in repo.refs.items():
                if not name.startswith("refs/notes/"):
                    commit = git_text(repo.git_dir, "rev-parse", f"{oid}^{{commit}}").encode()
                    expected = mapping.get(commit, b"").decode()
                    if git_text(target, "rev-parse", f"{name}^{{commit}}") != expected:
                        raise CliError(f"verification failed: {name} points to the wrong commit")
                    if git_text(repo.git_dir, "rev-list", "--count", oid) != git_text(target, "rev-list", "--count", name):
                        raise CliError(f"verification failed: {name} has a different number of commits")
                    if _tree(repo.git_dir, oid, old_digests, submodules) != _tree(target, name, new_digests, {}):
                        raise CliError(f"verification failed: file contents of {name} differ")
                bar.update()
    finally:
        old_digests.close()
        new_digests.close()


def write_map(path: Path, mapping: dict[bytes, bytes]) -> None:
    path.write_bytes(b"".join(old + b" " + new + b"\n" for old, new in mapping.items()))
