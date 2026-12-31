import json
import subprocess
from pathlib import Path

import pytest

from git_repo_hash_algo_changer import cli, github
from git_repo_hash_algo_changer.github_models import Permissions
from git_repo_hash_algo_changer.proc import CliError


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def isolate_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[user]\nname=T\nemail=t@example.com\n[init]\ndefaultBranch=main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def commit(repo: Path, file: str, content: str, message: str) -> str:
    (repo / file).write_text(content)
    git(repo, "add", file)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def make_repo(path: Path, object_format: str = "sha1") -> Path:
    """History with an empty root commit, a merge, ID references, tags and notes."""
    subprocess.run(["git", "init", "-q", f"--object-format={object_format}", str(path)], check=True)
    git(path, "commit", "-q", "--allow-empty", "-m", "root")
    first = commit(path, "a", "1", "add a")
    git(path, "switch", "-qc", "side")
    commit(path, "b", "2", f"follow up {first[:8]}")
    git(path, "switch", "-q", "main")
    commit(path, "c", "3", f"see {first}")
    git(path, "merge", "-q", "--no-ff", "side", "-m", "merge")
    git(path, "tag", "-am", f"release of {first[:7]}", "v1")
    git(path, "tag", "light")
    git(path, "notes", "add", "-m", "a note", first)
    git(path, "notes", "append", "-m", "more", first)
    return path


def run_cli(*args: object) -> int:
    return cli.main([str(arg) for arg in args])


def test_local_conversion_rewrites_references_and_can_round_trip(tmp_path, monkeypatch):
    isolate_git(monkeypatch, tmp_path)
    source = make_repo(tmp_path / "src")
    destination, back = tmp_path / "sha256", tmp_path / "sha1"

    assert run_cli("local", source, destination, "--to", "sha256", "--yes") == 0

    assert git(destination, "rev-parse", "--show-object-format") == "sha256"
    first = git(destination, "rev-parse", "main~2")
    assert git(destination, "log", "-1", "--format=%s", "main~1") == f"see {first}"
    assert git(destination, "log", "-1", "--format=%s", "side") == f"follow up {first[:8]}"
    assert f"release of {first[:7]}" in git(destination, "cat-file", "tag", "v1")
    assert git(destination, "notes", "show", first) == "a note\n\nmore"
    assert git(source, "rev-parse", "--show-object-format") == "sha1"

    assert run_cli("local", destination, back, "--to", "sha1", "--yes") == 0
    assert git(back, "rev-parse", "main") == git(source, "rev-parse", "main")


def test_local_conversion_keeps_working_state_and_deletes_source(tmp_path, monkeypatch):
    isolate_git(monkeypatch, tmp_path)
    source = make_repo(tmp_path / "src")
    (source / "a").write_text("stashed")
    git(source, "stash", "push", "-qm", "first stash")
    (source / "c").write_text("stashed too")
    git(source, "stash", "push", "-qm", "second stash")
    (source / ".gitignore").write_text(".env\n")
    (source / ".env").write_text("SECRET")
    (source / "staged").write_text("staged")
    git(source, "add", "staged")
    (source / "staged").write_text("then modified")
    (source / "intent").write_text("later")
    git(source, "add", "--intent-to-add", "intent")
    git(source, "config", "custom.key", "value")
    git(source, "checkout", "-q", "--detach")
    detached_only = commit(source, "d", "4", "only on detached HEAD")
    status = git(source, "status", "--porcelain", "--ignored")
    destination = tmp_path / "out"

    assert run_cli("local", source, destination, "--to", "sha256", "--delete-source", "--yes") == 0

    assert not source.exists()
    assert git(destination, "status", "--porcelain", "--ignored") == status
    assert git(destination, "show", ":staged") == "staged"
    assert (destination / ".env").read_text() == "SECRET"
    assert git(destination, "config", "custom.key") == "value"
    stashes = git(destination, "stash", "list", "--format=%gs").splitlines()
    assert [line.split(": ")[-1] for line in stashes] == ["second stash", "first stash"]
    assert git(destination, "log", "-1", "--format=%s") == "only on detached HEAD"
    assert git(destination, "for-each-ref", "refs/hashconv") == ""
    mapping = (destination / ".git" / "hash-map.txt").read_text()
    assert f"{detached_only} {git(destination, 'rev-parse', 'HEAD')}" in mapping


@pytest.mark.parametrize("arguments", [["--dry-run"], []], ids=["dry-run", "unconfirmed-non-interactive"])
def test_local_conversion_writes_nothing_without_confirmation(tmp_path, monkeypatch, arguments):
    isolate_git(monkeypatch, tmp_path)
    source = make_repo(tmp_path / "src")
    destination = tmp_path / "out"

    run_cli("local", source, destination, "--to", "sha256", *arguments)

    assert not destination.exists()


def test_submodules_require_a_map_which_rewrites_the_gitlink(tmp_path, monkeypatch):
    isolate_git(monkeypatch, tmp_path)
    source = make_repo(tmp_path / "src")
    old, new = "1" * 40, "2" * 64
    git(source, "update-index", "--add", "--cacheinfo", f"160000,{old},lib")
    git(source, "commit", "-qm", "add submodule")
    (source / "lib").mkdir()
    mapfile = tmp_path / "lib.map"
    mapfile.write_text(f"{old} {new}\n")
    destination = tmp_path / "out"

    assert run_cli("local", source, destination, "--to", "sha256", "--yes") == 1
    assert not destination.exists()

    assert run_cli("local", source, destination, "--to", "sha256", "--yes", "--submodule-map", f"lib={mapfile}") == 0
    assert git(destination, "ls-tree", "HEAD", "lib").split()[2] == new


def test_github_response_with_wrong_type_is_rejected_as_cli_error():
    """Strict mode must not coerce, and the error must be one best-effort copying can catch."""
    with pytest.raises(CliError, match="unexpected response"):
        github.parse(Permissions, b'{"admin": "false"}', "repos/me/proj")


class FakeGitHub:
    """In-memory stand-in for `gh`; each repository is a local bare repository."""

    def __init__(self, root: Path, source: Path) -> None:
        self.root = root
        self.repos = {"me/proj": source}
        self.calls: list[tuple[str, str, object]] = []
        self.fail_on: str | None = None

    def url(self, repo: str) -> str:
        return str(self.repos.get(repo, self.root / "missing"))

    def api(self, method: str, path: str, body: object = None) -> bytes:
        self.calls.append((method, path, body))
        if self.fail_on and self.fail_on == f"{method} {path}":
            raise CliError("boom")
        return json.dumps(self._respond(method, path, body)).encode()

    def _respond(self, method: str, path: str, body: dict | None) -> object:
        parts = path.split("/")
        if method == "POST" and path == "user/repos":
            directory = self.root / f"{body['name']}.git"
            subprocess.run(
                ["git", "init", "-q", "--bare", f"--object-format={body['hash_algorithm']}", str(directory)], check=True
            )
            self.repos[f"me/{body['name']}"] = directory
            return None
        if path == "user":
            return {"login": "me"}
        repo = "/".join(parts[1:3])
        if method == "PATCH" and len(parts) == 3 and "name" in (body or {}):
            self.repos[f"me/{body['name']}"] = self.repos.pop(repo)
        elif method == "DELETE" and len(parts) == 3:
            del self.repos[repo]
        elif method == "GET" and len(parts) == 3:
            if repo not in self.repos:
                raise CliError("gh: Not Found (HTTP 404)")
            return {
                "name": parts[2], "full_name": repo, "owner": {"login": "me", "type": "User"},
                "permissions": {"admin": True}, "visibility": "public", "default_branch": "main", "topics": ["x"],
            }
        elif parts[3:] == ["hash-algorithm"]:
            return {"hash_algorithm": "sha1"}
        elif parts[3:] == ["actions", "permissions"] and method == "GET":
            return {"enabled": True, "allowed_actions": "all"}
        elif parts[3:] == ["actions", "permissions", "workflow"] and method == "GET":
            return {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
        elif parts[3:] == ["autolinks"] and method == "GET":
            return []
        return {}


def make_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    isolate_git(monkeypatch, tmp_path)
    work = make_repo(tmp_path / "work")
    origin = tmp_path / "proj.git"
    subprocess.run(["git", "clone", "-q", "--mirror", str(work), str(origin)], check=True)
    fake = FakeGitHub(tmp_path, origin)
    monkeypatch.setattr(github, "api", fake.api)
    monkeypatch.setattr(github, "paginate", lambda model, path, key=None: ())
    monkeypatch.setattr(github, "git_url", fake.url)
    monkeypatch.setattr(github, "git_auth", lambda: [])
    monkeypatch.setattr(github, "require_login", lambda: None)
    monkeypatch.setattr(github, "token_scopes", lambda: None)
    monkeypatch.chdir(tmp_path)
    return fake


def object_format(repo: Path) -> str:
    return subprocess.run(
        ["git", f"--git-dir={repo}", "rev-parse", "--show-object-format"], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], {"me/proj": "sha256", "me/proj-sha1-backup": "sha1"}),
        (["--delete-backup"], {"me/proj": "sha256"}),
        (["--strategy", "sibling"], {"me/proj": "sha1", "me/proj-sha256": "sha256"}),
    ],
    ids=["replace", "delete-backup", "sibling"],
)
def test_remote_strategies(tmp_path, monkeypatch, arguments, expected):
    fake = make_github(tmp_path, monkeypatch)

    assert run_cli("remote", "me/proj", "--to", "sha256", "--yes", *arguments) == 0

    assert {name: object_format(path) for name, path in fake.repos.items()} == expected
    assert (tmp_path / "proj-sha256-hash-map.txt").exists()


def test_remote_failed_swap_restores_original_name(tmp_path, monkeypatch):
    fake = make_github(tmp_path, monkeypatch)
    fake.fail_on = "PATCH repos/me/proj-hashconv-tmp"

    assert run_cli("remote", "me/proj", "--to", "sha256", "--yes") == 1

    assert object_format(fake.repos["me/proj"]) == "sha1"
    assert "me/proj-sha1-backup" not in fake.repos


def test_remote_backup_is_kept_when_metadata_copy_fails(tmp_path, monkeypatch):
    fake = make_github(tmp_path, monkeypatch)
    fake.fail_on = "PUT repos/me/proj-hashconv-tmp/topics"

    assert run_cli("remote", "me/proj", "--to", "sha256", "--yes", "--delete-backup") == 0

    assert "me/proj-sha1-backup" in fake.repos
