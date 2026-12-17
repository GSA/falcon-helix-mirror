#!/usr/bin/env bash
# Verify that mirrored repositories on the destination hold exactly the same
# branch and tag tips as the source. Read-only: nothing is created or pushed.
#
# Usage mirrors mirror-helix-to-github.sh:
#   scripts/verify-mirror.sh --source-org FSS19-Cloud --dest-org GSA \
#       --repos-file mirror-repos.txt
#
# Options: --source-host, --source-org, --dest-host, --dest-org, --dest-prefix,
#          --protocol https|ssh, --repos-file, plus bare repo specs.
#
# Exit status is non-zero if any repository differs.

source "$(dirname "$0")/common.sh"

umask 0077

SOURCE_HOST="$HELIX_HOST"
SOURCE_ORG="${HELIX_ORG:-}"
DEST_HOST="$GITHUB_DEST_HOST"
DEST_ORG="$GITHUB_DEST_ORG"
DEST_PREFIX=""
PROTOCOL="https"
REPO_ARGS=()

log() { ts_log "$@"; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --source-host) SOURCE_HOST="${2:?}"; shift 2 ;;
        --source-org) SOURCE_ORG="${2:?}"; shift 2 ;;
        --dest-host) DEST_HOST="${2:?}"; shift 2 ;;
        --dest-org) DEST_ORG="${2:?}"; shift 2 ;;
        --dest-prefix) DEST_PREFIX="${2:?}"; shift 2 ;;
        --protocol) PROTOCOL="${2:?}"; shift 2 ;;
        --repos-file) read_repos_file "${2:?}"; shift 2 ;;
        -h|--help) show_help "$0"; exit 0 ;;
        -*) die "unknown option: $1" ;;
        *) REPO_ARGS+=("$1"); shift ;;
    esac
done

[ "${#REPO_ARGS[@]}" -gt 0 ] || die "no repositories given"
export GIT_TERMINAL_PROMPT=0

# Real refs only: annotated tags also emit a peeled "^{}" line.
tips() { git ls-remote --heads --tags "$1" | grep -v '\^{}$' | sort; }

verify_one_spec() {
    local spec="$1" spec_rc=0 src_url dest_url src_tips dest_tips ref_count
    parse_repo_spec "$spec" "$SOURCE_ORG" "$DEST_PREFIX" || spec_rc=$?
    case "$spec_rc" in
        1) die "too many path segments: $spec" ;;
        2) die "bare name '$spec' needs --source-org" ;;
    esac

    src_url="$(format_source_url "$PROTOCOL" "$SOURCE_HOST" "$SPEC_ORG" "$SPEC_REPO")"
    dest_url="https://$DEST_HOST/$DEST_ORG/$SPEC_DEST.git"

    if ! src_tips="$(tips "$src_url" 2>&1)"; then
        log "FAIL  $SPEC_ORG/$SPEC_REPO: cannot read source ($src_tips)"
        FAILED=$((FAILED + 1)); return 0
    fi
    if ! dest_tips="$(tips "$dest_url" 2>&1)"; then
        log "FAIL  $SPEC_DEST: cannot read destination ($dest_tips)"
        FAILED=$((FAILED + 1)); return 0
    fi

    if [ "$src_tips" = "$dest_tips" ]; then
        ref_count="$(printf '%s\n' "$src_tips" | wc -l | tr -d ' ')"
        log "OK    $SPEC_ORG/$SPEC_REPO -> $DEST_ORG/$SPEC_DEST  ($ref_count refs, identical tips)"
        return 0
    fi

    log "DIFF  $SPEC_ORG/$SPEC_REPO -> $DEST_ORG/$SPEC_DEST"
    # diff exits 1 on differences, which is the expected result here.
    { diff <(printf '%s\n' "$src_tips") <(printf '%s\n' "$dest_tips") || [ $? -eq 1 ]; } |
        sed -n 's/^/        /;1,40p'
    FAILED=$((FAILED + 1))
}

FAILED=0
for spec in "${REPO_ARGS[@]}"; do
    verify_one_spec "$spec"
done

echo
if [ "$FAILED" -ne 0 ]; then
    log "$FAILED repository/repositories differ"
    exit 1
fi
log "all repositories verified identical"
