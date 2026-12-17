#!/usr/bin/env bash
# For repository admins: guard every branch of the github.com/GSA/falcon-*
# mirrors you name with --repo (or, with --all, every mirror in your repos file
# that you administer) against PR merges. Changes land on Helix and reach GitHub
# only through the sync, so a PR must not be merged on GitHub. Everyone who can
# push bypasses the rule, so any teammate's `pull`/`land` still fast-forwards;
# a PR merge needs a deliberate bypass (`gh pr merge --admin`, or the web box).
# Safe to re-run: a matching rule is left alone, a changed one is reset.
#
# Usage: ./protect-mirrors.sh (--repo NAME ... | --all) [--yes]
source "$(dirname "$0")/common.sh"

case "${1:-}" in
    -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac

check_prerequisites "$GITHUB_DEST_HOST"
python3 "$KIT_DIR/helix_repos.py" protect "$@"
