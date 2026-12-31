"""Convert a GitHub repository by building a new one next to it."""

import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal

from . import convert as engine
from . import github, ui
from .github_models import Account, ActionsPermissions, RepoHashAlgorithm, RepoInfo
from .mirror import Mirror, lost_items
from .models import HashAlgorithm, Model
from .proc import CliError, git, run

EXCLUDE = ("refs/pull/", "refs/replace/", "refs/stash")


class Options(Model):
    repo: str
    target: HashAlgorithm
    strategy: Literal["replace", "sibling"] = "replace"
    delete_backup: bool = False
    submodule_maps: tuple[str, ...] = ()
    yes: bool = False
    dry_run: bool = False


class Plan(Model):
    info: RepoInfo
    source_format: HashAlgorithm
    owner: str
    name: str
    new_name: str
    backup_name: str | None
    scopes: frozenset[str] | None

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"


def parse_repo(value: str) -> str:
    match = re.fullmatch(
        r"(?:(?:https://|ssh://git@|git@)github\.com[/:])?([\w.-]+)/([\w.-]+?)(?:\.git)?/?", value
    )
    if not match:
        raise CliError(f"expected OWNER/REPO or a github.com URL, got {value!r}")
    return f"{match[1]}/{match[2]}"


def _exists(repo: str) -> bool:
    try:
        found = github.get(RepoInfo, f"repos/{repo}")
    except CliError as error:
        if "HTTP 404" in str(error):
            return False
        raise
    # A renamed repository redirects to its new name, which leaves the old name free.
    return found.full_name.lower() == repo.lower()


def _preflight(options: Options) -> Plan:
    requested = parse_repo(options.repo)
    github.require_login()
    info = github.get(RepoInfo, f"repos/{requested}")
    owner, name = info.owner.login, info.name
    full = f"{owner}/{name}"
    if not info.permissions.admin:
        raise CliError(f"admin permission on {full} is required")
    if info.archived:
        raise CliError(f"{full} is archived; unarchive it first")
    source_format = github.get(RepoHashAlgorithm, f"repos/{full}/hash-algorithm").hash_algorithm
    if source_format == options.target:
        raise CliError(f"{full} already uses {options.target}")
    if info.owner.type == "User" and github.get(Account, "user").login != owner:
        raise CliError("repositories of another user cannot be converted")

    sibling = options.strategy == "sibling"
    new_name = f"{name}-{options.target}" if sibling else f"{name}-hashconv-tmp"
    backup_name = None if sibling else f"{name}-{source_format}-backup"
    for candidate in filter(None, (new_name, backup_name)):
        if _exists(f"{owner}/{candidate}"):
            raise CliError(f"{owner}/{candidate} already exists; rename or delete it first")

    scopes = github.token_scopes()
    if scopes is not None:
        needed = {"repo"} | ({"delete_repo"} if options.delete_backup else set())
        if missing := needed - scopes:
            raise CliError(f"token lacks scope(s); run `gh auth refresh -s {','.join(sorted(missing))}`")
    return Plan(
        info=info, source_format=source_format, owner=owner, name=name, new_name=new_name,
        backup_name=backup_name, scopes=None if scopes is None else frozenset(scopes),
    )


def _clone(repo: str, directory: Path) -> None:
    run(["git", *github.git_auth(), "clone", "--quiet", "--mirror", github.git_url(repo), str(directory)])


def _uses_lfs(git_dir: Path, tips: list[str]) -> bool:
    if not tips:
        return False
    try:
        git(git_dir, "grep", "-q", "filter=lfs", *tips, "--", ".gitattributes", "*/.gitattributes")
    except CliError:
        return False
    return True


def _has_workflows(git_dir: Path, tips: list[str]) -> bool:
    return any(git(git_dir, "ls-tree", "--name-only", tip, ".github/workflows/") for tip in tips)


def _report(options: Options, plan: Plan, repo: engine.Repo) -> None:
    ui.info(f"{plan.full}: {plan.source_format} -> {options.target}, {repo.commit_count} commits, {len(repo.refs)} refs")
    if options.strategy == "replace":
        ui.info(f"a new repository takes the name {plan.full}; the original is renamed to {plan.backup_name}")
    else:
        ui.info(f"a new repository {plan.owner}/{plan.new_name} is created; the original is untouched")
    ui.warn("every commit ID will change; open clones must be re-cloned")
    if repo.signed_count:
        ui.warn(f"{repo.signed_count} signed commit(s)/tag(s) will lose their signature")
    ui.warn("the following will NOT be copied:")
    for line in lost_items(plan.full, plan.info):
        ui.warn(f"  - {line}")
    if plan.info.fork:
        ui.warn("the new repository will not be a fork of the upstream repository")
    if options.delete_backup:
        old = f"{plan.owner}/{plan.backup_name}"
        ui.warn(f"{old} will be PERMANENTLY DELETED, including its issues and pull requests")
        if plan.info.private and plan.info.forks_count:
            ui.warn("deleting a private repository also deletes its private forks")


def _create(plan: Plan, target: str) -> str:
    body = {"name": plan.new_name, "private": True, "hash_algorithm": target}
    path = "user/repos" if plan.info.owner.type == "User" else f"orgs/{plan.owner}/repos"
    github.api("POST", path, body)
    return f"{plan.owner}/{plan.new_name}"


def _push(source: Path, converted: Path, plan: Plan, new: str, lfs: bool, work: Path) -> None:
    ui.info(f"pushing to {new}...")
    url = github.git_url(new)
    git(converted, *github.git_auth(), "push", "--quiet", "--mirror", url)
    if lfs:
        ui.info("uploading LFS objects...")
        shutil.copytree(source / "lfs", converted / "lfs", dirs_exist_ok=True)
        git(converted, *github.git_auth(), "lfs", "push", "--all", url)

    check = work / "check.git"
    _clone(new, check)
    if engine.list_refs(check, EXCLUDE)[0] != engine.list_refs(converted, EXCLUDE)[0]:
        raise CliError(f"verification failed: refs on {new} differ from the converted repository")


def _wiki(plan: Plan, new: str, target: str, work: Path) -> bool:
    """Best effort: GitHub only creates a wiki repository after its first page is made in the UI."""
    source = work / "wiki.git"
    try:
        _clone(f"{plan.full}.wiki", source)
    except CliError:
        return True  # there is no wiki
    saved = Path.cwd() / f"{plan.name}.wiki.git"
    try:
        repo = engine.inspect_repo(source, EXCLUDE)
        converted = work / "wiki-converted.git"
        run(["git", "init", "--quiet", "--bare", "--template=", f"--object-format={target}", str(converted)])
        engine.verify(repo, converted, {}, engine.convert(repo, converted, {}, EXCLUDE))
        git(converted, *github.git_auth(), "push", "--quiet", "--mirror", github.git_url(f"{new}.wiki"))
    except CliError as error:
        shutil.copytree(source, saved, dirs_exist_ok=True)
        ui.warn(f"wiki was not copied; a mirror of it is saved in {saved}: {error}")
        return False
    return True


def _check_unchanged(plan: Plan, refs: dict[str, str], work: Path) -> None:
    output = run(["git", *github.git_auth(), "ls-remote", "--refs", github.git_url(plan.full)], cwd=work)
    current = {}
    for line in output.decode(errors="surrogateescape").splitlines():
        oid, name = line.split("\t")
        if name.startswith("refs/") and not name.startswith(EXCLUDE):
            current[name] = oid
    if current != refs:
        raise CliError(f"{plan.full} received new pushes during conversion; run again")


def _swap(plan: Plan) -> None:
    github.api("PATCH", f"repos/{plan.full}", {"name": plan.backup_name})
    try:
        github.api("PATCH", f"repos/{plan.owner}/{plan.new_name}", {"name": plan.name})
    except BaseException:
        github.api("PATCH", f"repos/{plan.owner}/{plan.backup_name}", {"name": plan.name})
        raise


def convert_remote(options: Options) -> None:
    plan = _preflight(options)
    with tempfile.TemporaryDirectory(prefix="hashconv-") as directory:
        _run(options, plan, Path(directory))


def _run(options: Options, plan: Plan, work: Path) -> None:
    source, converted = work / "source.git", work / "converted.git"
    ui.info(f"cloning {plan.full}...")
    _clone(plan.full, source)
    repo = engine.inspect_repo(source, EXCLUDE)
    submodules = engine.load_submodule_maps(repo, list(options.submodule_maps), options.target)
    branches = [name for name in repo.refs if name.startswith("refs/heads/")]
    if plan.scopes is not None and "workflow" not in plan.scopes and _has_workflows(source, branches):
        raise CliError("pushing workflow files needs a scope; run `gh auth refresh -s workflow`")
    lfs = _uses_lfs(source, branches)
    if lfs:
        if not shutil.which("git-lfs"):
            raise CliError("this repository uses Git LFS; install git-lfs first")
        ui.info("downloading LFS objects...")
        git(source, *github.git_auth(), "lfs", "fetch", "--all")

    _report(options, plan, repo)
    if options.dry_run:
        ui.success("dry run: nothing changed")
        return
    ui.confirm(options.yes)

    run(["git", "init", "--quiet", "--bare", "--template=", f"--object-format={options.target}", str(converted)])
    mapping = engine.convert(repo, converted, submodules, EXCLUDE)
    engine.verify(repo, converted, submodules, mapping)
    map_file = Path.cwd() / f"{plan.name}-{options.target}-hash-map.txt"
    engine.write_map(map_file, mapping)
    ui.info(f"old -> new ID map: {map_file}")

    new = _create(plan, options.target)
    try:
        sibling = options.strategy == "sibling"
        mirror = Mirror(plan.full, new, plan.info, sibling)
        actions = github.get(ActionsPermissions, f"repos/{plan.full}/actions/permissions")
        github.api("PUT", f"repos/{new}/actions/permissions", {"enabled": False})
        _push(source, converted, plan, new, lfs, work)

        rewriter = engine.Rewriter(list(mapping), engine.HEX_LENGTH[plan.source_format])
        for old_oid, new_oid in mapping.items():
            rewriter.add(old_oid, new_oid)
        mirror.before_swap(rewriter)
        if plan.info.has_wiki and not _wiki(plan, new, options.target, work):
            mirror.failures.append("wiki")

        if not sibling:
            _check_unchanged(plan, repo.refs, work)
            _swap(plan)
            mirror.source = f"{plan.owner}/{plan.backup_name}"
            mirror.target = plan.full
    except BaseException:
        ui.warn(f"the original repository was not replaced; delete the leftover with `gh repo delete {new}`")
        raise

    mirror.after_swap(actions)
    ui.success(f"converted repository: https://{github.HOST}/{mirror.target}")
    if not sibling:
        _finish_backup(options, mirror)
    if mirror.failures:
        ui.warn(f"copy these manually: {', '.join(mirror.failures)}")


def _finish_backup(options: Options, mirror: Mirror) -> None:
    backup = mirror.source
    if options.delete_backup and not mirror.failures:
        github.api("DELETE", f"repos/{backup}")
        ui.info(f"deleted {backup}")
        return
    if options.delete_backup:
        ui.warn(f"{backup} was kept because some metadata could not be copied")
    ui.info(f"backup: https://{github.HOST}/{backup}")
