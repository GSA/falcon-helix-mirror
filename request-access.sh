#!/usr/bin/env bash
# Print (and, when $HELIX_MIRROR_ACCESS_REPO points to a private repository,
# file) instructions for requesting access to GSA mirrors your github.com
# account cannot see yet via the 'falcon-devs' team.
#
# Usage: ./request-access.sh
source "$(dirname "$0")/common.sh"

case "${1:-}" in
    -h|--help) show_help "$0"; exit 0 ;;
    "") ;;
    *) die "unknown option: $1" ;;
esac

check_prerequisites "$GITHUB_DEST_HOST"
python3 "$KIT_DIR/helix_repos.py" request-access --repos-file "$REPOS_FILE"
