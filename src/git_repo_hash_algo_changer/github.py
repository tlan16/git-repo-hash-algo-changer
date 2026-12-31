"""GitHub access, entirely through the `gh` CLI."""

import json
from pathlib import Path
from typing import Any

from .proc import CliError, run

HOST = "github.com"


def api(method: str, path: str, body: Any = None) -> Any:
    args = ["gh", "api", "--hostname", HOST, "--method", method, path]
    data = None
    if body is not None:
        args += ["--input", "-"]
        data = json.dumps(body).encode()
    output = run(args, data=data)
    return json.loads(output) if output.strip() else None


def paginate(path: str, key: str | None = None) -> list[Any]:
    """Return all items; `key` names the list for endpoints that wrap it in an object."""
    separator = "&" if "?" in path else "?"
    output = run(["gh", "api", "--hostname", HOST, "--paginate", "--slurp", f"{path}{separator}per_page=100"])
    return [item for page in json.loads(output) for item in (page[key] if key else page)]


def token_scopes() -> set[str] | None:
    """OAuth scopes of the active token, or None for tokens that do not report them."""
    headers = run(["gh", "api", "--hostname", HOST, "--include", "user"]).decode().split("\n\n")[0]
    for line in headers.splitlines():
        name, _, value = line.partition(":")
        if name.lower() == "x-oauth-scopes":
            return {scope.strip() for scope in value.split(",") if scope.strip()}
    return None


def git_url(repo: str) -> str:
    return f"https://{HOST}/{repo}.git"


def git_auth() -> list[str]:
    return ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]


def download_asset(repo: str, asset_id: int, destination: Path) -> None:
    content = run([
        "gh", "api", "--hostname", HOST, "-H", "Accept: application/octet-stream",
        f"repos/{repo}/releases/assets/{asset_id}",
    ])
    destination.write_bytes(content)


def upload_asset(repo: str, tag: str, file: Path, label: str | None) -> None:
    spec = f"{file}#{label}" if label else str(file)
    run(["gh", "release", "upload", tag, spec, "--repo", f"{HOST}/{repo}"])


def require_login() -> None:
    try:
        run(["gh", "auth", "status", "--hostname", HOST])
    except CliError as error:
        raise CliError(f"gh is not logged in to {HOST}; run `gh auth login`\n{error}") from error
