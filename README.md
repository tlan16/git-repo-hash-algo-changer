# git-repo-hash-algo-changer

Convert git repositories between SHA-1 and SHA-256, locally or on github.com.

> **Warning:** every commit ID changes and commit/tag signatures are removed.
> GitHub SHA-256 repositories are in public preview.

## Usage

```sh
uvx --from https://github.com/tlan16/git-repo-hash-algo-changer/archive/refs/heads/main.tar.gz git-repo-hash-algo-changer \
  local SRC DEST --to sha256 [--delete-source]

uvx --from https://github.com/tlan16/git-repo-hash-algo-changer/archive/refs/heads/main.tar.gz git-repo-hash-algo-changer \
  remote OWNER/REPO --to sha256 [--strategy replace|sibling] [--delete-backup]
```

Common options: `--dry-run`, `-y/--yes` (required when not interactive), `--submodule-map PATH=MAPFILE`.

Requirements: `git`; for `remote`, a logged-in [`gh`](https://cli.github.com) with admin rights on the repository
(`delete_repo` scope for `--delete-backup`, `workflow` scope if it has workflows); `git-lfs` for LFS repositories.

## What happens

Commit IDs mentioned in commit messages, tag messages and git notes are rewritten.
An `old new` ID map is saved (`DEST/.git/hash-map.txt`, or `./<repo>-<algo>-hash-map.txt` for `remote`).

### local

`DEST` must not exist or be empty. It gets the history, staged, unstaged, untracked and ignored files,
stashes, hooks and config. Reflogs are dropped. `SRC` is left alone unless `--delete-source` is given.

Not supported: shallow or partial clones, linked worktrees, unfinished merges/rebases, refs to trees or blobs.

### remote

`--strategy replace` (default) pushes to a temporary repository, verifies it, renames the original to
`<repo>-<old algo>-backup`, then gives the new repository the original name. The backup is kept unless
`--delete-backup` is given and all metadata was copied. `--strategy sibling` creates `<repo>-<new algo>`
with webhooks inactive and Actions disabled.

Copied: settings, visibility, topics, releases and assets, rulesets, branch protection, Actions settings and
variables, environments, webhooks (without secrets), collaborators, teams, labels, milestones, autolinks,
Pages, LFS objects, wiki (only if GitHub accepts the push; otherwise a mirror is saved locally).

**Not copied:** issues, pull requests, discussions, projects, secrets, deploy keys, stars, watchers, forks,
Actions history.

## Submodules

A submodule pointer must use the same algorithm as its parent. Convert each submodule first, then pass its map:

```sh
uvx --from https://github.com/tlan16/git-repo-hash-algo-changer/archive/refs/heads/main.tar.gz git-repo-hash-algo-changer \
  local lib lib-sha256 --to sha256

uvx --from https://github.com/tlan16/git-repo-hash-algo-changer/archive/refs/heads/main.tar.gz git-repo-hash-algo-changer \
  local app app-sha256 --to sha256 --submodule-map lib=lib-sha256/.git/hash-map.txt
```

## Development

```sh
uv run pytest
```
