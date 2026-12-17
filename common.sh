# Shared by install.sh and update.sh. Not meant to be run directly.
# Settings (environment overrides):
#   HELIX_HOST           default github.helix.gsa.gov
#   GITHUB_DEST_ORG      default GSA
#   HELIX_MIRROR_PREFIX  default falcon-
#   HELIX_MIRROR_INTO    where working clones live (default ~/falcon)
#   HELIX_MIRROR_REPOS   repos file (default ~/.config/helix-mirror/repos.txt)
#   HELIX_MIRROR_ACCESS_REPO  private github.com repo for access-request issues

set -o errexit
set -o nounset
set -o pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export HELIX_HOST="${HELIX_HOST:-github.helix.gsa.gov}"
export GITHUB_DEST_HOST="${GITHUB_DEST_HOST:-github.com}"
export GITHUB_DEST_ORG="${GITHUB_DEST_ORG:-GSA}"
export HELIX_MIRROR_PREFIX="${HELIX_MIRROR_PREFIX:-falcon-}"
INTO="${HELIX_MIRROR_INTO:-$HOME/falcon}"
REPOS_FILE="${HELIX_MIRROR_REPOS:-$HOME/.config/helix-mirror/repos.txt}"
export HELIX_MIRROR_REPOS="$REPOS_FILE"

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }
ts_log() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }
show_help() { sed -n '2,/^[^#]/ { /^#/ s/^# \{0,1\}//p; }' "$1"; }

# read_repos_file FILE   (appends non-comment, trimmed specs to REPO_ARGS)
read_repos_file() {
    local file="$1" line
    [ -r "$file" ] || die "cannot read repos file: $file"
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%%#*}"
        line="$(printf '%s' "$line" | tr -d '\r' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
        if [ -n "$line" ]; then
            REPO_ARGS+=("$line")
        fi
    done < "$file"
    return 0
}

# format_source_url PROTOCOL HOST ORG REPO
format_source_url() {
    if [ "$1" = "ssh" ]; then
        printf 'git@%s:%s/%s.git' "$2" "$3" "$4"
    else
        printf 'https://%s/%s/%s.git' "$2" "$3" "$4"
    fi
}

# parse_repo_spec SPEC DEFAULT_ORG DEST_PREFIX
# Sets SPEC_ORG, SPEC_REPO, SPEC_DEST. Returns 1 on >2 path segments, 2 on missing org.
parse_repo_spec() {
    local spec="$1" default_org="$2" prefix="$3" source_path dest_name
    source_path="${spec%%=*}"
    dest_name="${spec#*=}"
    if [ "$dest_name" = "$spec" ]; then
        dest_name=""
    fi
    case "$source_path" in
        */*/*) return 1 ;;
        */*) SPEC_ORG="${source_path%%/*}"; SPEC_REPO="${source_path##*/}" ;;
        *)
            [ -n "$default_org" ] || return 2
            SPEC_ORG="$default_org"
            SPEC_REPO="$source_path"
            ;;
    esac
    SPEC_REPO="${SPEC_REPO%.git}"
    [ -n "$dest_name" ] || dest_name="$SPEC_REPO"
    SPEC_DEST="${prefix}${dest_name}"
    return 0
}

# check_prerequisites [HOST ...]   (default: Helix and github.com)
check_prerequisites() {
    local tool
    for tool in git gh python3; do
        command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed"
    done
    local host
    [ "$#" -gt 0 ] || set -- "$HELIX_HOST" "$GITHUB_DEST_HOST"
    for host in "$@"; do
        if ! gh auth status --hostname "$host" >/dev/null 2>&1; then
            die "not logged in to $host. Run:
    gh auth login --hostname $host --git-protocol https --web
    gh auth setup-git --hostname $host
then re-run this script."
        fi
    done
}

# confirm_repo_creation PENDING_FILE
confirm_repo_creation() {
    local pending_file="$1" answer=""
    printf '\nAbout to create %s PRIVATE repo(s) in github.com/%s (list above, "to do").\n' \
        "$(wc -l <"$pending_file" | tr -d ' ')" "$GITHUB_DEST_ORG"
    printf 'To skip any, comment its line out in %s and re-run.\n' "$REPOS_FILE"
    read -r -p 'Proceed? [y/N] ' answer || answer=""
    case "$answer" in
        y|Y|yes|YES) return 0 ;;
        *) echo "Stopped. Nothing was created."; return 1 ;;
    esac
}

# mirror_pending_repos TMP_DIR   (sets status=1 in caller on partial failure)
mirror_pending_repos() {
    local tmp="$1" rc=0
    say "Mirroring new repositories (private, Actions disabled)"
    "$KIT_DIR/mirror-helix-to-github.sh" --dest-org "$GITHUB_DEST_ORG" \
        --repos-file "$tmp/pending.txt" --conflicts-out "$tmp/conflicts.txt" || rc=1
    if [ -s "$tmp/conflicts.txt" ]; then
        say "Requesting access to repositories that already exist in github.com/$GITHUB_DEST_ORG"
        python3 "$KIT_DIR/helix_repos.py" request-access --repos-file "$REPOS_FILE" \
            --conflicts "$tmp/conflicts.txt" || rc=1
    fi
    return "$rc"
}

# run_mirror CONFIRM(0|1)
run_mirror() {
    local confirm="$1" status=0 tmp
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/helix-mirror-plan.XXXXXX")"
    trap 'rm -rf "$tmp"' RETURN

    say "Finding every repository you can see on $HELIX_HOST"
    python3 "$KIT_DIR/helix_repos.py" discover --repos-file "$REPOS_FILE"

    say "Checking destinations in github.com/$GITHUB_DEST_ORG"
    python3 "$KIT_DIR/helix_repos.py" plan --repos-file "$REPOS_FILE" \
        --pending-out "$tmp/pending.txt" || status=1

    if [ -s "$tmp/pending.txt" ]; then
        if [ "$confirm" -eq 1 ] && ! confirm_repo_creation "$tmp/pending.txt"; then
            return 1
        fi
        mirror_pending_repos "$tmp" || status=1
    fi

    say "Re-checking privacy of every mirror"
    python3 "$KIT_DIR/helix_repos.py" plan --repos-file "$REPOS_FILE" \
        --mirrored-out "$tmp/mirrored.txt" >/dev/null 2>"$tmp/plan.log" || {
            status=1; grep UNSAFE "$tmp/plan.log" >&2 || true; }

    if [ -s "$tmp/mirrored.txt" ]; then
        say "Guarding mirrors you administer against PR merges on GitHub"
        python3 "$KIT_DIR/helix_repos.py" protect --repos-file "$REPOS_FILE" --all --yes || status=1

        say "Updating working clones in $INTO and fast-forwarding mirrors from Helix"
        python3 "$KIT_DIR/sync-helix-gsa.py" pull --repos-file "$tmp/mirrored.txt" \
            --dest-org "$GITHUB_DEST_ORG" --into "$INTO" || status=1
    fi

    echo
    if [ "$status" -eq 0 ]; then
        echo "Done. Repos file: $REPOS_FILE   Clones: $INTO"
    else
        echo "Finished with problems (see messages above). Fix them and re-run; finished work is skipped."
    fi
    return "$status"
}
