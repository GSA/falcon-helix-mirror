#!/usr/bin/env bash
# Check your synced repositories on Helix and commercial GitHub (github.com/GSA),
# show what is new on each side (branches, commits, PRs, authors, dates), and
# ask which way to copy:
#   - Helix -> commercial GitHub: fast-forward the GSA mirrors and ~/falcon clones.
#   - Commercial GitHub -> Helix: send ready (non-draft) mirror PRs to Helix; merge PRs approved on Helix.
# Without a terminal (cron), it only copies Helix -> commercial GitHub.
# Checks privacy of each synced mirror, never scans for new Helix repositories,
# and never creates GSA repositories. Pass a repository name (or --repo) to
# update only a single repository without checking the rest.
#
# Usage: ./update.sh [--repo NAME ...] [NAME ...]
#                    [--copy helix-to-github|github-to-helix|both|none] [--yes]
#                    [--squash|--rebase] [--dry-run]
source "$(dirname "$0")/common.sh"

repo_args=()
SYNC_COMMAND=update
SYNC_ARGS=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --repo) repo_args+=(--repo "${2:?--repo needs a value}"); shift 2 ;;
        --copy) SYNC_ARGS+=(--copy "${2:?--copy needs a value}"); shift 2 ;;
        --yes|-y|--squash|--rebase|--merge|--dry-run|-v|--verbose) SYNC_ARGS+=("$1"); shift ;;
        -h|--help) show_help "$0"; exit 0 ;;
        -*) die "unknown option: $1" ;;
        *) repo_args+=(--repo "$1"); shift ;;
    esac
done

[ -f "$REPOS_FILE" ] || die "no repos file at $REPOS_FILE; run ./install.sh first"
check_prerequisites
sync_mirrors ${repo_args[@]+"${repo_args[@]}"}
