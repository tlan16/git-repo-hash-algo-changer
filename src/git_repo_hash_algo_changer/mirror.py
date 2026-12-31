"""Copy GitHub metadata from one repository to another.

Every step is best effort: a failure is warned about and recorded, never fatal,
because the git data is already safe by the time any of this runs.
"""

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import github, ui
from .convert import Rewriter
from .github_models import (
    ActionsPermissions, Actors, Autolink, Branch, BranchPolicy, BranchProtection, Collaborator, DeployKey,
    Environment, Hook, Label, Milestone, Pages, Release, ReleaseTag, RepoInfo, Ruleset, RulesetSummary,
    Secret, SelectedActions, Team, Variable, WorkflowPermissions,
)
from .models import Model
from .proc import CliError

SETTINGS = {
    "description", "homepage", "has_issues", "has_projects", "has_wiki", "has_pull_requests",
    "pull_request_creation_policy", "is_template", "allow_squash_merge", "allow_merge_commit",
    "allow_rebase_merge", "allow_auto_merge", "delete_branch_on_merge", "allow_update_branch",
    "squash_merge_commit_title", "squash_merge_commit_message", "merge_commit_title",
    "merge_commit_message", "web_commit_signoff_required", "default_branch",
}

PROTECTION_FLAGS = (
    "required_linear_history", "allow_force_pushes", "allow_deletions", "block_creations",
    "required_conversation_resolution", "lock_branch", "allow_fork_syncing",
)


def _fields(model: Model, *names: str) -> dict:
    """The named fields as a JSON request body, omitting unset ones."""
    return model.model_dump(mode="json", include=set(names), exclude_none=True)


def _actors(holder: Actors) -> dict:
    return {
        "users": [user.login for user in holder.users],
        "teams": [team.slug for team in holder.teams],
        "apps": [app.slug for app in holder.apps],
    }


class Mirror:
    def __init__(self, source: str, target: str, info: RepoInfo, sibling: bool) -> None:
        self.source = source
        self.target = target
        self.info = info
        self.sibling = sibling
        self.failures: list[str] = []

    def attempt(self, description: str, action: Callable[[], Any]) -> None:
        try:
            action()
        except CliError as error:
            self.failures.append(description)
            ui.warn(f"could not copy {description}: {error}")

    def _get[T](self, model: type[T], path: str) -> T:
        return github.get(model, f"repos/{self.source}/{path}")

    def _list[T](self, model: type[T], path: str, key: str | None = None) -> tuple[T, ...]:
        return github.paginate(model, f"repos/{self.source}/{path}", key)

    def _send(self, method: str, path: str, body: Any = None) -> bytes:
        return github.api(method, f"repos/{self.target}/{path}".rstrip("/"), body)

    def before_swap(self, rewriter: Rewriter) -> None:
        """Steps that are safe while the new repository is still private and unused."""
        steps = {
            "settings": self.settings,
            "topics": lambda: self._send("PUT", "topics", {"names": list(self.info.topics)}),
            "security settings": self.security,
            "labels": self.labels,
            "milestones": self.milestones,
            "autolinks": self.autolinks,
            "Actions variables": lambda: self.variables("actions/variables"),
            "environments": self.environments,
            "releases": lambda: self.releases(rewriter),
        }
        for description, step in steps.items():
            ui.info(f"copying {description}...")
            self.attempt(description, step)

    def after_swap(self, actions: ActionsPermissions) -> None:
        """Steps that depend on the final name, or would have outside effects too early."""
        visibility = self.info.visibility
        if visibility != "private":
            self.attempt(f"{visibility} visibility", lambda: self._send("PATCH", "", {"visibility": visibility}))
        steps = {
            "rulesets": self.rulesets,
            "branch protection": self.branch_protection,
            "teams": self.teams,
            "collaborators": self.collaborators,
            "webhooks": self.webhooks,
            "Pages": self.pages,
        }
        for description, step in steps.items():
            ui.info(f"copying {description}...")
            self.attempt(description, step)
        if self.sibling:
            ui.warn(f"GitHub Actions is left disabled on {self.target} to avoid duplicate runs")
        else:
            self.attempt("Actions permissions", lambda: self.actions(actions))

    def settings(self) -> None:
        self._send("PATCH", "", _fields(self.info, *SETTINGS))
        if self.info.allow_forking and self.info.owner.type == "Organization":
            self._send("PATCH", "", {"allow_forking": True})

    def security(self) -> None:
        analysis = {
            key: {"status": feature.status}
            for key, feature in (self.info.security_and_analysis or {}).items()
            if feature and feature.status == "enabled"
        }
        if analysis:
            self._send("PATCH", "", {"security_and_analysis": analysis})

    def labels(self) -> None:
        wanted = {label.name: label for label in self._list(Label, "labels")}
        existing = {label.name for label in github.paginate(Label, f"repos/{self.target}/labels")}
        for name in existing - set(wanted):
            self.attempt(f"label {name}", lambda: self._send("DELETE", f"labels/{quote(name, safe='')}"))
        for name, label in wanted.items():
            body = {"color": label.color, "description": label.description or ""}
            if name in existing:
                self.attempt(f"label {name}", lambda: self._send("PATCH", f"labels/{quote(name, safe='')}", body))
            else:
                self.attempt(f"label {name}", lambda: self._send("POST", "labels", body | {"name": name}))

    def milestones(self) -> None:
        for milestone in sorted(self._list(Milestone, "milestones?state=all"), key=lambda item: item.number):
            body = _fields(milestone, "title", "state", "description", "due_on")
            self.attempt(f"milestone {milestone.title}", lambda: self._send("POST", "milestones", body))

    def autolinks(self) -> None:
        for link in self._get(tuple[Autolink, ...], "autolinks"):
            self.attempt(f"autolink {link.key_prefix}", lambda: self._send("POST", "autolinks", link.model_dump()))

    def variables(self, path: str) -> None:
        for variable in self._list(Variable, path, "variables"):
            self.attempt(f"variable {variable.name}", lambda: self._send("POST", path, variable.model_dump()))

    def environments(self) -> None:
        for environment in self._list(Environment, "environments", "environments"):
            self.attempt(f"environment {environment.name}", lambda: self._environment(environment))

    def _environment(self, environment: Environment) -> None:
        base = f"environments/{quote(environment.name, safe='')}"
        policy = environment.deployment_branch_policy
        body: dict[str, Any] = {"deployment_branch_policy": policy and policy.model_dump()}
        for rule in environment.protection_rules:
            if rule.type == "wait_timer":
                body["wait_timer"] = rule.wait_timer
            elif rule.type == "required_reviewers":
                body["prevent_self_review"] = rule.prevent_self_review
                body["reviewers"] = [{"type": r.type, "id": r.reviewer.id} for r in rule.reviewers]
        self._send("PUT", base, body)
        if policy and policy.custom_branch_policies:
            for branch_policy in self._list(BranchPolicy, f"{base}/deployment-branch-policies", "branch_policies"):
                self._send("POST", f"{base}/deployment-branch-policies", _fields(branch_policy, "name", "type"))
        self.variables(f"{base}/variables")

    def releases(self, rewriter: Rewriter) -> None:
        releases = self._list(Release, "releases")[::-1]
        if not releases:
            return
        try:
            latest = self._get(ReleaseTag, "releases/latest").tag_name
        except CliError:
            latest = None  # only drafts or prereleases
        with ui.progress(len(releases), "releases", "release") as bar:
            for release in releases:
                self.attempt(f"release {release.tag_name}", lambda: self._release(release, rewriter, latest))
                bar.update()

    def _release(self, release: Release, rewriter: Rewriter, latest: str | None) -> None:
        body = _fields(release, "tag_name", "name", "draft", "prerelease")
        body["body"] = rewriter.rewrite((release.body or "").encode()).decode()
        commitish = release.target_commitish.encode()
        body["target_commitish"] = rewriter.map.get(commitish, commitish).decode()
        body["make_latest"] = "true" if release.tag_name == latest and not release.draft else "false"
        created = github.parse(ReleaseTag, self._send("POST", "releases", body), "releases")
        for asset in release.assets:
            with tempfile.TemporaryDirectory() as directory:
                file = Path(directory) / Path(asset.name).name
                github.download_asset(self.source, asset.id, file)
                github.upload_asset(self.target, created.tag_name, file, asset.label)

    def rulesets(self) -> None:
        try:
            summaries = self._list(RulesetSummary, "rulesets?includes_parents=false")
        except CliError as error:
            if "Upgrade to GitHub" in str(error):
                return  # the plan has no rulesets for this repository, so there are none to copy
            raise
        for summary in summaries:
            def copy() -> None:
                ruleset = self._get(Ruleset, f"rulesets/{summary.id}")
                self._send("POST", "rulesets", ruleset.model_dump(mode="json", exclude_none=True))

            self.attempt(f"ruleset {summary.name}", copy)

    def branch_protection(self) -> None:
        for branch in self._list(Branch, "branches?protected=true"):
            path = f"branches/{quote(branch.name, safe='')}/protection"
            # A branch can be "protected" by a ruleset alone, which has no classic protection.
            if branch.protection and branch.protection.enabled:
                self.attempt(f"protection of {branch.name}", lambda: self._protect(path))

    def _protect(self, path: str) -> None:
        current = self._get(BranchProtection, path)
        body: dict[str, Any] = {
            flag: value.enabled for flag in PROTECTION_FLAGS if (value := getattr(current, flag))
        }
        body["enforce_admins"] = bool(current.enforce_admins and current.enforce_admins.enabled)
        checks = current.required_status_checks
        body["required_status_checks"] = checks and {
            "strict": checks.strict,
            "checks": [_fields(check, "context", "app_id") for check in checks.checks],
        }
        reviews = current.required_pull_request_reviews
        copied = None
        if reviews:
            copied = _fields(
                reviews, "dismiss_stale_reviews", "require_code_owner_reviews",
                "required_approving_review_count", "require_last_push_approval",
            )
            for key in ("dismissal_restrictions", "bypass_pull_request_allowances"):
                if holder := getattr(reviews, key):
                    copied[key] = _actors(holder)
        body["required_pull_request_reviews"] = copied
        body["restrictions"] = _actors(current.restrictions) if current.restrictions else None
        self._send("PUT", path, body)
        if current.required_signatures and current.required_signatures.enabled:
            self._send("POST", f"{path}/required_signatures")

    def teams(self) -> None:
        if self.info.owner.type != "Organization":
            return
        org = self.info.owner.login
        for team in self._list(Team, "teams"):
            path = f"orgs/{org}/teams/{team.slug}/repos/{self.target}"
            self.attempt(f"team {team.slug}", lambda: github.api("PUT", path, {"permission": team.permission}))

    def collaborators(self) -> None:
        for user in self._list(Collaborator, "collaborators?affiliation=direct"):
            if user.login == self.info.owner.login:
                continue
            path = f"collaborators/{user.login}"
            self.attempt(f"collaborator {user.login}", lambda: self._send("PUT", path, {"permission": user.role_name}))

    def webhooks(self) -> None:
        for hook in self._list(Hook, "hooks"):
            config = hook.model_dump(mode="json")["config"]
            if config.pop("secret", None):
                ui.warn(f"webhook {config.get('url')}: set its secret again manually")
            body = {"config": config, "events": list(hook.events), "active": hook.active and not self.sibling}
            self.attempt(f"webhook {config.get('url')}", lambda: self._send("POST", "hooks", body))

    def pages(self) -> None:
        if not self.info.has_pages:
            return
        pages = self._get(Pages, "pages")
        self._send("POST", "pages", _fields(pages, "build_type", "source"))
        if pages.cname and not self.sibling:
            # A custom domain can only be claimed by one repository.
            github.api("DELETE", f"repos/{self.source}/pages")
            self._send("PUT", "pages", {"cname": pages.cname})

    def actions(self, permissions: ActionsPermissions) -> None:
        self._send("PUT", "actions/permissions", _fields(permissions, "enabled", "allowed_actions", "sha_pinning_required"))
        if permissions.allowed_actions == "selected":
            selected = self._get(SelectedActions, "actions/permissions/selected-actions")
            self._send("PUT", "actions/permissions/selected-actions", selected.model_dump(mode="json", exclude_none=True))
        workflow = self._get(WorkflowPermissions, "actions/permissions/workflow")
        self._send("PUT", "actions/permissions/workflow", workflow.model_dump())


def lost_items(repo: str, info: RepoInfo) -> list[str]:
    """Describe what exists on the source that cannot be copied."""
    lines = []
    counts = {
        "open issues/pull requests (plus all closed ones)": info.open_issues_count,
        "stars": info.stargazers_count,
        "watchers": info.subscribers_count,
        "forks (they stay attached to the old repository)": info.forks_count,
    }
    lines += [f"{count} {label}" for label, count in counts.items() if count]
    listings = {
        "deploy keys": (DeployKey, "keys", None),
        "Actions secrets": (Secret, "actions/secrets", "secrets"),
        "Dependabot secrets": (Secret, "dependabot/secrets", "secrets"),
    }
    for label, (model, path, key) in listings.items():
        try:
            items = github.paginate(model, f"repos/{repo}/{path}", key)
        except CliError:
            lines.append(f"{label}: could not be listed")
            continue
        if items:
            names = (item.title if isinstance(item, DeployKey) else item.name for item in items)
            lines.append(f"{label}: {', '.join(names)}")
    lines.append("issues, pull requests, discussions, projects, environment secrets and Actions run history")
    return lines
