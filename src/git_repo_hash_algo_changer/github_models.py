"""The parts of GitHub REST API responses that are read."""

from pydantic import ConfigDict

from .models import FrozenJson, FrozenMap, HashAlgorithm, Model


class ApiModel(Model):
    # GitHub returns far more fields than are used, and adds new ones over time.
    model_config = ConfigDict(extra="ignore")


class Account(ApiModel):
    login: str
    type: str = "User"


class Permissions(ApiModel):
    admin: bool = False


class SecurityFeature(ApiModel):
    status: str | None = None


class RepoInfo(ApiModel):
    name: str
    full_name: str
    owner: Account
    visibility: str
    default_branch: str
    private: bool = False
    archived: bool = False
    fork: bool = False
    permissions: Permissions = Permissions()
    topics: tuple[str, ...] = ()
    has_pages: bool = False
    security_and_analysis: FrozenMap[str, SecurityFeature | None] | None = None
    open_issues_count: int = 0
    stargazers_count: int = 0
    subscribers_count: int = 0
    forks_count: int = 0
    description: str | None = None
    homepage: str | None = None
    has_issues: bool | None = None
    has_projects: bool | None = None
    has_wiki: bool | None = None
    has_pull_requests: bool | None = None
    pull_request_creation_policy: str | None = None
    is_template: bool | None = None
    allow_forking: bool | None = None
    allow_squash_merge: bool | None = None
    allow_merge_commit: bool | None = None
    allow_rebase_merge: bool | None = None
    allow_auto_merge: bool | None = None
    delete_branch_on_merge: bool | None = None
    allow_update_branch: bool | None = None
    squash_merge_commit_title: str | None = None
    squash_merge_commit_message: str | None = None
    merge_commit_title: str | None = None
    merge_commit_message: str | None = None
    web_commit_signoff_required: bool | None = None


class RepoHashAlgorithm(ApiModel):
    hash_algorithm: HashAlgorithm


class Label(ApiModel):
    name: str
    color: str
    description: str | None = None


class Milestone(ApiModel):
    number: int
    title: str
    state: str
    description: str | None = None
    due_on: str | None = None


class Autolink(ApiModel):
    key_prefix: str
    url_template: str
    is_alphanumeric: bool


class Variable(ApiModel):
    name: str
    value: str


class ReviewerIdentity(ApiModel):
    id: int


class Reviewer(ApiModel):
    type: str
    reviewer: ReviewerIdentity


class ProtectionRule(ApiModel):
    type: str
    wait_timer: int | None = None
    prevent_self_review: bool = False
    reviewers: tuple[Reviewer, ...] = ()


class DeploymentBranchPolicy(ApiModel):
    protected_branches: bool
    custom_branch_policies: bool


class Environment(ApiModel):
    name: str
    protection_rules: tuple[ProtectionRule, ...] = ()
    deployment_branch_policy: DeploymentBranchPolicy | None = None


class BranchPolicy(ApiModel):
    name: str
    type: str | None = None


class ReleaseAsset(ApiModel):
    id: int
    name: str
    label: str | None = None


class Release(ApiModel):
    tag_name: str
    target_commitish: str
    draft: bool
    prerelease: bool
    name: str | None = None
    body: str | None = None
    assets: tuple[ReleaseAsset, ...] = ()


class ReleaseTag(ApiModel):
    tag_name: str


class RulesetSummary(ApiModel):
    id: int
    name: str


class Ruleset(ApiModel):
    """The rule definitions are passed through to the new repository unread."""

    name: str
    enforcement: str
    target: str | None = None
    bypass_actors: FrozenJson = None
    conditions: FrozenJson = None
    rules: FrozenJson = None


class Enabled(ApiModel):
    enabled: bool = False


class Branch(ApiModel):
    name: str
    protection: Enabled | None = None


class Slug(ApiModel):
    slug: str


class Actors(ApiModel):
    users: tuple[Account, ...] = ()
    teams: tuple[Slug, ...] = ()
    apps: tuple[Slug, ...] = ()


class StatusCheck(ApiModel):
    context: str
    app_id: int | None = None


class StatusChecks(ApiModel):
    strict: bool = False
    checks: tuple[StatusCheck, ...] = ()


class Reviews(ApiModel):
    dismiss_stale_reviews: bool | None = None
    require_code_owner_reviews: bool | None = None
    required_approving_review_count: int | None = None
    require_last_push_approval: bool | None = None
    dismissal_restrictions: Actors | None = None
    bypass_pull_request_allowances: Actors | None = None


class BranchProtection(ApiModel):
    required_linear_history: Enabled | None = None
    allow_force_pushes: Enabled | None = None
    allow_deletions: Enabled | None = None
    block_creations: Enabled | None = None
    required_conversation_resolution: Enabled | None = None
    lock_branch: Enabled | None = None
    allow_fork_syncing: Enabled | None = None
    enforce_admins: Enabled | None = None
    required_signatures: Enabled | None = None
    required_status_checks: StatusChecks | None = None
    required_pull_request_reviews: Reviews | None = None
    restrictions: Actors | None = None


class Team(ApiModel):
    slug: str
    permission: str


class Collaborator(ApiModel):
    login: str
    role_name: str


class Hook(ApiModel):
    config: FrozenMap[str, FrozenJson]
    events: tuple[str, ...]
    active: bool


class PagesSource(ApiModel):
    branch: str
    path: str


class Pages(ApiModel):
    build_type: str | None = None
    source: PagesSource | None = None
    cname: str | None = None


class ActionsPermissions(ApiModel):
    enabled: bool
    allowed_actions: str | None = None
    sha_pinning_required: bool | None = None


class SelectedActions(ApiModel):
    github_owned_allowed: bool | None = None
    verified_allowed: bool | None = None
    patterns_allowed: tuple[str, ...] | None = None


class WorkflowPermissions(ApiModel):
    default_workflow_permissions: str
    can_approve_pull_request_reviews: bool


class DeployKey(ApiModel):
    title: str


class Secret(ApiModel):
    name: str
