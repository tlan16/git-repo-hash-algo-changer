"""Command line interface."""

import argparse
from pathlib import Path

from . import ui
from .local import Options as LocalOptions
from .local import convert_local
from .proc import CliError
from .remote import Options as RemoteOptions
from .remote import convert_remote


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--to", required=True, choices=["sha1", "sha256"], help="target hash algorithm")
    common.add_argument(
        "--submodule-map", action="append", default=[], metavar="PATH=MAPFILE",
        help="old->new ID map of an already converted submodule (repeatable)",
    )
    common.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    common.add_argument("--dry-run", action="store_true", help="report what would happen, change nothing")

    parser = argparse.ArgumentParser(
        prog="git-repo-hash-algo-changer", description="Convert git repositories between SHA-1 and SHA-256."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    local = commands.add_parser("local", parents=[common], help="convert a local repository into a new directory")
    local.add_argument("source", type=Path, metavar="SRC")
    local.add_argument("destination", type=Path, metavar="DEST", help="nonexistent or empty directory")
    local.add_argument("--delete-source", action="store_true", help="delete SRC after successful verification")

    remote = commands.add_parser("remote", parents=[common], help="convert a GitHub repository")
    remote.add_argument("repo", metavar="OWNER/REPO")
    remote.add_argument(
        "--strategy", choices=["replace", "sibling"], default="replace",
        help="replace: new repo takes the name, original becomes a backup (default); sibling: add REPO-<algo>",
    )
    remote.add_argument("--delete-backup", action="store_true", help="delete the renamed original afterwards")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    shared = {
        "target": args.to, "submodule_maps": tuple(args.submodule_map), "yes": args.yes, "dry_run": args.dry_run,
    }
    try:
        if args.command == "local":
            convert_local(LocalOptions(
                source=args.source, destination=args.destination, delete_source=args.delete_source, **shared
            ))
        else:
            if args.strategy == "sibling" and args.delete_backup:
                parser.error("--delete-backup only applies to --strategy replace")
            convert_remote(
                RemoteOptions(repo=args.repo, strategy=args.strategy, delete_backup=args.delete_backup, **shared)
            )
    except CliError as error:
        ui.error(str(error))
        return 1
    except KeyboardInterrupt:
        ui.error("interrupted")
        return 130
    return 0
