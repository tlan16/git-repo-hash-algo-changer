"""GitHub access, entirely through the `gh` CLI."""

import json
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from .proc import CliError, run

HOST = "github.com"


def api(method: str, path: str, body: Any = None) -> bytes:
    args = ["gh", "api", "--hostname", HOST, "--method", method, path]
    data = None
    if body is not None:
        args += ["--input", "-"]
        data = json.dumps(body).encode()
    return run(args, data=data)


def parse[T](model: type[T], content: bytes, path: str) -> T:
    """Validate a JSON response; strict mode needs JSON input to accept arrays as tuples."""
    try:
        return TypeAdapter(model).validate_json(content)
    except ValidationError as error:
        raise CliError(f"unexpected response from GitHub for {path}: {error}") from error


def get[T](model: type[T], path: str) -> T:
    return parse(model, api("GET", path), path)


def paginate[T](model: type[T], path: str, key: str | None = None) -> tuple[T, ...]:
    """Return all items; `key` names the list for endpoints that wrap it in an object."""
    separator = "&" if "?" in path else "?"
    output = run(["gh", "api", "--hostname", HOST, "--paginate", "--slurp", f"{path}{separator}per_page=100"])
    items = [item for page in json.loads(output) for item in (page[key] if key else page)]
    return parse(tuple[model, ...], json.dumps(items).encode(), path)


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
