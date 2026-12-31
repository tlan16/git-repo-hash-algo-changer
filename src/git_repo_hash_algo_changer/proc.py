"""Subprocess helpers."""

import os
import subprocess
from pathlib import Path


class CliError(Exception):
    """An expected failure that is reported to the user without a traceback."""


# Keep the user's environment from redirecting git to another repo or rewriting objects.
_UNSET = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR")


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _UNSET}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def run(args: list[str], *, data: bytes | None = None, cwd: Path | None = None, env: dict[str, str] | None = None) -> bytes:
    try:
        result = subprocess.run(args, input=data, cwd=cwd, env=env or git_env(), capture_output=True)
    except FileNotFoundError as error:
        raise CliError(f"required tool not found: {args[0]}") from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise CliError(f"`{' '.join(args)}` failed: {detail}")
    return result.stdout


def git(git_dir: Path, *args: str, data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    return run(["git", f"--git-dir={git_dir}", *args], data=data, env=env)


def git_text(git_dir: Path, *args: str) -> str:
    return git(git_dir, *args).decode(errors="surrogateescape").strip()
