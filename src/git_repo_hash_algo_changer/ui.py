"""Terminal output: rich colours, tqdm progress and confirmation."""

import sys

from rich.console import Console
from rich.markup import escape
from tqdm import tqdm

from .proc import CliError

# rich disables colour by itself for non-terminals and honours NO_COLOR.
console = Console(highlight=False, soft_wrap=True)
err_console = Console(stderr=True, highlight=False, soft_wrap=True)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def progress(total: int, description: str, unit: str) -> tqdm:
    return tqdm(total=total, desc=description, unit=unit, disable=not sys.stderr.isatty())


def info(message: str) -> None:
    with tqdm.external_write_mode():
        console.print(escape(message))


def success(message: str) -> None:
    with tqdm.external_write_mode():
        console.print(f"[green]{escape(message)}[/green]")


def warn(message: str) -> None:
    with tqdm.external_write_mode():
        err_console.print(f"[yellow]warning:[/yellow] {escape(message)}")


def error(message: str) -> None:
    err_console.print(f"[bold red]error:[/bold red] {escape(message)}")


def confirm(assume_yes: bool) -> None:
    if assume_yes:
        return
    if not interactive():
        raise CliError("not an interactive shell; re-run with --yes to confirm")
    if console.input("[bold]Proceed? [y/N] [/bold]").strip().lower() not in ("y", "yes"):
        raise CliError("aborted by user")
