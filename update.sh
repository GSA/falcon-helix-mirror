#!/usr/bin/env bash
# Fast-forward your synced GSA mirrors and local ~/falcon clones from Helix.
# Checks privacy of each synced mirror, never scans for new Helix repositories,
# and never creates GSA repositories. Pass a repository name (or --repo) to
# update only a single repository without checking the rest.
#
# Usage: ./update.sh [--repo NAME ...] [NAME ...]
source "$(dirname "$0")/common.sh"

repo_args=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --repo) repo_args+=(--repo "${2:?--repo needs a value}"); shift 2 ;;
        -h|--help) show_help "$0"; exit 0 ;;
        -*) die "unknown option: $1" ;;
        *) repo_args+=(--repo "$1"); shift ;;
    esac
done

[ -f "$REPOS_FILE" ] || die "no repos file at $REPOS_FILE; run ./install.sh first"
check_prerequisites
sync_mirrors ${repo_args[@]+"${repo_args[@]}"}
