#!/usr/bin/env bash
# Set up your local Helix <-> GitHub workspace:
#   1. Checks that you are logged in to both Helix and github.com.
#   2. Asks which Helix organization(s) and repositories you want to keep synced,
#      saving your choices in ~/.config/helix-mirror/repos.txt.
#   3. Clones and syncs existing private GSA mirrors into ~/falcon.
#
# By default this script NEVER creates GSA repositories. If you cannot see a
# mirror, ask an admin to add your GSA GitHub account to 'falcon-devs'.
# Admins and tech leads pass --create-mirrors to create new mirrors, attach
# 'falcon-admins' and 'falcon-devs', and enable branch merge guards.
#
# Usage: ./install.sh [--org ORG ...] [--repo NAME ...] [--select] [--yes]
#        ./install.sh --create-mirrors [--org ORG ...] [--repo NAME ...] [--yes]
source "$(dirname "$0")/common.sh"

confirm=1
create_mirrors=0
discover_args=()
repo_args=()

while [ "$#" -gt 0 ]; do
    case "$1" in
        --yes|-y) confirm=0; discover_args+=(--yes); shift ;;
        --create-mirrors) create_mirrors=1; shift ;;
        --select) discover_args+=(--select); shift ;;
        --org) discover_args+=(--org "${2:?--org needs a value}"); shift 2 ;;
        --repo)
            val="${2:?--repo needs a value}"
            discover_args+=(--repo "$val")
            repo_args+=(--repo "$val")
            shift 2
            ;;
        -h|--help) show_help "$0"; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

check_prerequisites

mkdir -p "$CLI_BIN_DIR"
ln -sfn "$KIT_DIR/helix-sync" "$CLI_BIN_DIR/$HELIX_MIRROR_CLI"
case ":$PATH:" in
    *":$CLI_BIN_DIR:"*) say "Installed '$HELIX_MIRROR_CLI'. Run it any time to sync." ;;
    *) say "Installed $CLI_BIN_DIR/$HELIX_MIRROR_CLI. Add $CLI_BIN_DIR to PATH to run '$HELIX_MIRROR_CLI'." ;;
esac

if [ "$create_mirrors" -eq 1 ]; then
    say "Verifying admin rights in $GITHUB_DEST_HOST/$GITHUB_DEST_ORG"
    python3 "$KIT_DIR/helix_repos.py" check-admin
fi

say "Finding Helix organizations and repositories on $HELIX_HOST"
python3 "$KIT_DIR/helix_repos.py" discover --repos-file "$REPOS_FILE" \
    ${discover_args[@]+"${discover_args[@]}"}

if [ "$create_mirrors" -eq 1 ]; then
    create_and_sync_mirrors "$confirm" ${repo_args[@]+"${repo_args[@]}"}
else
    sync_mirrors ${repo_args[@]+"${repo_args[@]}"}
fi
