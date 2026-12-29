#!/usr/bin/env python3
"""Keep working clones that carry both the Helix and the GSA GitHub remote.

One checkout per repository under --into, with two remotes:

    origin  https://github.com/<DEST_ORG>/<repo>.git     (GSA mirror)
    helix   https://<SOURCE_HOST>/<SOURCE_ORG>/<repo>.git (upstream)

That single clone is enough to pull continuously, to patch, to fork a branch
and to open a pull request on either side.

Commands
    update   show what differs in each direction (who, what, when), then ask
             which way to copy; unattended runs copy Helix -> GSA only
    status   fetch both remotes and report per-branch divergence (read-only)
    pull     fast-forward GSA branches from Helix; never force, never merge
    push     bring a branch (local or GSA-only) to the same commit on Helix,
             GSA and the local clone; optionally open a Helix PR
    promote  send an open GSA mirror PR and its discussion straight to Helix
             (no local branch); run it again to copy newer comments
    land     merge a Helix PR, fast-forward GSA, and reconcile the GSA PR

Safety rules this tool will not break:
  * The working tree is never touched, except for a fast-forward. `pull` and
    `push` fast-forward local branches whose upstream moved ahead; a
    checked-out branch moves only when it has no uncommitted changes. A local
    branch with commits of its own is never moved or rewritten.
  * Every clone fetches all GSA branches into refs/remotes/origin/*, so a
    teammate's branch is always visible after a sync.
  * `push` only fast-forwards. If the branch differs on the local clone,
    Helix and GSA in ways a fast-forward cannot fix, nothing is pushed.
  * Syncing (`pull`) never force-pushes or merges; a branch that moved on
    both sides is reported and skipped, and the run exits non-zero. Helix is
    never force-pushed. `land` merges only the requested Helix PR (pinned to
    its head SHA) and aligns a squash/rebase GSA PR branch only with a lease
    after verifying GSA holds no unpromoted commits.
  * No branch is ever deleted on either remote.

Usage
    scripts/sync-helix-gsa.py status
    scripts/sync-helix-gsa.py pull --repo supply-chain-user-interface
    scripts/sync-helix-gsa.py promote --repo supply-chain-user-interface --gsa-pr 1
    scripts/sync-helix-gsa.py land --repo supply-chain-user-interface --gsa-pr 1
    scripts/sync-helix-gsa.py push --repo supply-chain-user-interface \\
        --branch feat/my-change --pr

Exit status: 0 clean, 1 something needs a human, 2 usage or environment error.
"""

import argparse
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from helix_repos import (  # noqa: E402
    SOURCE_REF_PREFIX,
    parse_recorded_sources,
    source_id as format_source_id,
)


# Branch comparison outcomes.
IN_SYNC = "in-sync"
NEW_ON_HELIX = "new-on-helix"
GSA_BEHIND = "gsa-behind"
GSA_AHEAD = "gsa-ahead"
DIVERGED = "diverged"
ONLY_ON_GSA = "only-on-gsa"

# Outcomes that `pull` can resolve by itself with a plain fast-forward push.
FORWARDABLE = (NEW_ON_HELIX, GSA_BEHIND)
# Outcomes that always need a person to decide.
NEEDS_HUMAN = (DIVERGED,)

PUSH_BATCH = 50
JSON_MODE = False

# A blocked VPN route makes git hang rather than fail, which would wedge an
# unattended run forever. The reachability probe is always bounded.
PREFLIGHT_TIMEOUT = 30

# Helix tags are fetched outside refs/tags so that adding the helix remote
# cannot rewrite or shadow tags an existing working clone already has.
HELIX_TAG_NS = "refs/helix-tags"
ORIGIN_BRANCH_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"

DEFAULT_REPOS_FILE = "~/.config/helix-mirror/repos.txt"
PR_SYNC_POLL_DELAYS = (0.0, 0.5, 1.0, 2.0, 3.0)

GSA_PR_FIELDS = (
    "number,state,title,body,headRefName,headRefOid,baseRefName,isCrossRepository,url"
)
HELIX_PR_FIELDS = (
    "number,state,title,headRefName,headRefOid,baseRefName,"
    "isCrossRepository,mergeCommit,mergedAt,url"
)


def log(message):
    print(message, file=sys.stderr if JSON_MODE else sys.stdout, flush=True)


def die(message, code=2):
    print(f"ERROR: {message}", file=sys.stderr, flush=True)
    raise SystemExit(code)


def _last_line(output, default=""):
    return output.splitlines()[-1] if output else default


def _tail_lines(output, count=6):
    return "\n".join(output.splitlines()[-count:])


def git(args, cwd=None, check=True, quiet_env=True, timeout=None):
    """Run git and return (returncode, combined output)."""
    env = dict(os.environ)
    if quiet_env:
        # Fail instead of blocking a cron run on a credential prompt.
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        message = f"git {' '.join(args)} timed out after {timeout}s"
        if check:
            raise GitError(message)
        return 124, message
    output = completed.stdout.strip()
    if check and completed.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {output}")
    return completed.returncode, output


class GitError(RuntimeError):
    pass


def gh(args, host, cwd=None, timeout=PREFLIGHT_TIMEOUT):
    """Run gh pinned to one host and return (returncode, combined output)."""
    env = dict(os.environ, GH_HOST=host)
    env.setdefault("GH_PROMPT_DISABLED", "1")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        completed = subprocess.run(
            ["gh", *args],
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return 127, "gh is not installed"
    except subprocess.TimeoutExpired:
        return 124, f"gh {' '.join(args)} timed out after {timeout}s"
    return completed.returncode, completed.stdout.strip()


def gh_json(args, host, cwd=None):
    code, out = gh(args, host=host, cwd=cwd)
    if code != 0:
        return None, f"gh {' '.join(args[:3])} on {host} failed: {out}"
    try:
        return json.loads(out), None
    except json.JSONDecodeError as error:
        return None, f"unexpected JSON from gh on {host}: {error}"


def parse_pr_number(url):
    match = re.search(r"/pull/(\d+)(?:$|[/?#])", url or "")
    return int(match.group(1)) if match else None


def parse_spec(spec, source_org, dest_prefix):
    """Turn one repos-file line into (source_org, source_repo, dest_name).

    Accepted forms match the existing mirror scripts: "name",
    "source-org/name" and "source-org/name=dest".
    """
    source_path, _, explicit_dest = spec.partition("=")
    source_path = source_path.strip()
    explicit_dest = explicit_dest.strip()
    if not source_path:
        raise ValueError(f"empty repository spec: {spec!r}")
    parts = source_path.split("/")
    if len(parts) > 2:
        raise ValueError(f"too many path segments: {spec!r}")
    if len(parts) == 2:
        src_org, src_repo = parts
    else:
        if not source_org:
            raise ValueError(f"bare name {source_path!r} needs --source-org")
        src_org, src_repo = source_org, parts[0]
    if src_repo.endswith(".git"):
        src_repo = src_repo[: -len(".git")]
    dest = explicit_dest or src_repo
    return src_org, src_repo, f"{dest_prefix}{dest}"


def read_repos_file(path):
    specs = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"cannot read repos file {path}: {error}") from error
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            specs.append(line)
    return specs


def classify(ahead, behind, on_helix, on_gsa):
    """Classify one branch. ahead/behind are GSA-relative commit counts."""
    if on_helix and not on_gsa:
        return NEW_ON_HELIX
    if on_gsa and not on_helix:
        return ONLY_ON_GSA
    if ahead == 0 and behind == 0:
        return IN_SYNC
    if ahead == 0:
        return GSA_BEHIND
    if behind == 0:
        return GSA_AHEAD
    return DIVERGED


def chunked(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


class Repo:
    """One working clone carrying both remotes."""

    def __init__(self, path, src_org, src_repo, dest_name, config):
        self.path = Path(path)
        self.src_org = src_org
        self.src_repo = src_repo
        self.dest_name = dest_name
        self.config = config
        # Plain attributes, not properties: tests point them at local bare
        # repositories so the real git behavior can be exercised offline.
        if config.protocol == "ssh":
            self.helix_url = f"git@{config.source_host}:{src_org}/{src_repo}.git"
        else:
            self.helix_url = (
                f"https://{config.source_host}/{src_org}/{src_repo}.git"
            )
        self.gsa_url = f"https://{config.dest_host}/{config.dest_org}/{dest_name}.git"

    @property
    def helix_slug(self):
        return f"{self.src_org}/{self.src_repo}"

    @property
    def gsa_slug(self):
        return f"{self.config.dest_org}/{self.dest_name}"

    def helix_prs(self):
        return RemotePrClient(
            self.config.source_host, self.helix_slug, HELIX_PR_FIELDS, self.path
        )

    def gsa_prs(self):
        return RemotePrClient(
            self.config.dest_host, self.gsa_slug, GSA_PR_FIELDS, self.path
        )

    # -- setup ---------------------------------------------------------

    def is_clone(self):
        return (self.path / ".git").is_dir() or (self.path / "HEAD").is_file()

    def remote_url(self, name):
        code, out = git(["remote", "get-url", name], cwd=self.path, check=False)
        return out if code == 0 else None

    def normalize_url(self, url):
        """Resolve insteadOf rewrites so comparison does not false-mismatch."""
        code, out = git(["ls-remote", "--get-url", url], cwd=self.path, check=False)
        return out if code == 0 and out else url

    def _remote_matches(self, current_url, expected_url):
        return self.normalize_url(current_url) in (
            self.normalize_url(expected_url),
            expected_url,
        )

    def _ensure_clone_exists(self, dry_run):
        if not self.path.exists():
            if dry_run:
                log(f"    would clone {self.gsa_url}")
                return ["clone missing (dry run)"]
            log(f"    cloning {self.gsa_url}")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            code, out = git(
                ["clone", "--origin", "origin", self.gsa_url, str(self.path)], check=False
            )
            if code != 0:
                return [f"clone failed: {_last_line(out, code)}"]
        elif not self.is_clone():
            return [f"{self.path} exists and is not a git repository"]
        return []

    def _verify_origin_remote(self):
        existing_origin = self.remote_url("origin")
        if existing_origin is None:
            return ["no 'origin' remote; refusing to guess"]
        if not self._remote_matches(existing_origin, self.gsa_url):
            return [
                f"origin is {existing_origin}, expected {self.gsa_url}; "
                "refusing to repoint an unrelated clone"
            ]
        return []

    def _ensure_helix_remote(self, dry_run):
        existing_helix = self.remote_url("helix")
        if existing_helix is None:
            if dry_run:
                log(f"    would add remote helix -> {self.helix_url}")
            else:
                git(["remote", "add", "helix", self.helix_url], cwd=self.path)
                log(f"    added remote helix -> {self.helix_url}")
            return []
        if not self._remote_matches(existing_helix, self.helix_url):
            return [
                f"remote 'helix' is {existing_helix}, expected {self.helix_url}; "
                "fix it by hand so no history is sent to the wrong host"
            ]
        return []

    def ensure(self, dry_run=False):
        """Clone if missing, then make sure both remotes point where we expect.

        Returns a list of human-readable problems; empty means ready.
        """
        clone_problems = self._ensure_clone_exists(dry_run)
        if clone_problems:
            return clone_problems
        problems = self._verify_origin_remote() + self._ensure_helix_remote(dry_run)
        if not dry_run and not problems:
            self.configure_helix_refspecs()
            self.configure_origin_refspec()
        return problems

    def source_id(self):
        return format_source_id(self.config.source_host, self.src_org, self.src_repo)

    def _verify_shared_history(self):
        """Fallback for older mirrors without a recorded source ref."""
        helix_roots = self.root_commits("refs/remotes/helix")
        gsa_roots = self.root_commits("refs/remotes/origin")
        if not gsa_roots:
            return []  # nothing on GSA yet; nothing can be mixed
        if not helix_roots:
            return [
                "no Helix refs locally, so the mirror's source cannot be verified; nothing was "
                "synced (drop --no-fetch, or check Helix access)"
            ]
        if not helix_roots & gsa_roots:
            return [
                f"SOURCE MISMATCH: {self.helix_slug} on Helix and "
                f"{self.gsa_slug} share no history, so the mirror "
                "was not made from this repository; nothing was synced. Give this Helix "
                "repository its own destination name in the repos file."
            ]
        return []

    def verify_source(self):
        """Refuse to sync a mirror that was made from a different Helix repository.

        Returns a list of problems (empty when fine). Two checks: the source
        recorded on the GSA repository must match this spec; failing that, for
        an older mirror with no recorded source, the branches of both sides
        (fetched) must share a root commit.
        """
        code, out = git(
            ["ls-remote", "origin", f"{SOURCE_REF_PREFIX}*"],
            cwd=self.path, check=False, timeout=PREFLIGHT_TIMEOUT,
        )
        if code != 0:
            return [f"cannot read the recorded source of {self.gsa_url}: {_last_line(out, code)}"]
        recorded = parse_recorded_sources(out)
        if recorded and self.source_id() not in recorded:
            return [
                f"SOURCE MISMATCH: {self.gsa_slug} is the mirror of "
                f"{', '.join(sorted(recorded))}, not of {self.source_id()}; nothing was synced. "
                "Give this Helix repository its own destination name in the repos file."
            ]
        return [] if recorded else self._verify_shared_history()

    def root_commits(self, prefix):
        _, out = git(
            ["rev-list", "--max-parents=0", f"--glob={prefix}/*"], cwd=self.path, check=False
        )
        return set(out.split())

    def configure_helix_refspecs(self):
        """Keep Helix refs in their own namespaces.

        Branches land in refs/remotes/helix/*, which is conventional. Tags are
        deliberately kept out of refs/tags so that fetching Helix cannot
        silently move a tag the clone already had from GSA.
        """
        # Replace both values every time: a plain `git config` write fails once
        # the key is multi-valued, which breaks every run after the first.
        git(
            ["config", "--unset-all", "remote.helix.fetch"],
            cwd=self.path,
            check=False,
        )
        git(
            ["config", "--add", "remote.helix.fetch", "+refs/heads/*:refs/remotes/helix/*"],
            cwd=self.path,
        )
        git(
            [
                "config",
                "--add",
                "remote.helix.fetch",
                f"+refs/tags/*:{HELIX_TAG_NS}/*",
            ],
            cwd=self.path,
        )
        git(["config", "remote.helix.tagOpt", "--no-tags"], cwd=self.path)

    def configure_origin_refspec(self):
        """Make sure every GSA branch is fetched into refs/remotes/origin/*.

        A single-branch clone fetches only one branch, so a teammate's branch
        never appears as origin/<branch>. Extra refspecs are left in place.
        """
        _, out = git(
            ["config", "--get-all", "remote.origin.fetch"], cwd=self.path, check=False
        )
        if ORIGIN_BRANCH_REFSPEC in out.splitlines():
            return
        git(["config", "--add", "remote.origin.fetch", ORIGIN_BRANCH_REFSPEC], cwd=self.path)
        log(f"    origin now fetches all branches ({ORIGIN_BRANCH_REFSPEC})")

    # -- reading state -------------------------------------------------

    def fetch(self, remote):
        code, out = git(
            ["fetch", "--prune", "--quiet", remote], cwd=self.path, check=False
        )
        if code != 0:
            return f"fetch {remote} failed: {_last_line(out, f'exit {code}')}"
        return None

    def refs(self, prefix):
        """Map short ref name -> object id for everything under prefix."""
        _, out = git(
            ["for-each-ref", "--format=%(refname) %(objectname)", prefix], cwd=self.path
        )
        found = {}
        for line in out.splitlines():
            refname, _, oid = line.partition(" ")
            short = refname[len(prefix) :].lstrip("/")
            if not short or short == "HEAD":
                continue
            found[short] = oid
        return found

    def counts(self, left, right):
        """Commits unique to left, then unique to right."""
        _, out = git(
            ["rev-list", "--left-right", "--count", f"{left}...{right}"], cwd=self.path
        )
        try:
            ahead, behind = out.split()
            return int(ahead), int(behind)
        except ValueError:
            raise GitError(f"unexpected rev-list output for {left}...{right}: {out!r}")

    def default_branch(self, remote):
        code, out = git(
            ["symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"],
            cwd=self.path,
            check=False,
        )
        if code != 0:
            return None
        return out.split("/", 1)[1] if "/" in out else out

    def compare(self):
        """Compare Helix and GSA branches. Returns a list of row dicts."""
        helix = self.refs("refs/remotes/helix")
        gsa = self.refs("refs/remotes/origin")
        rows = []
        for branch in sorted(set(helix) | set(gsa)):
            on_helix, on_gsa = branch in helix, branch in gsa
            ahead = behind = 0
            if on_helix and on_gsa:
                if helix[branch] != gsa[branch]:
                    ahead, behind = self.counts(
                        f"refs/remotes/origin/{branch}", f"refs/remotes/helix/{branch}"
                    )
            rows.append(
                {
                    "branch": branch,
                    "state": classify(ahead, behind, on_helix, on_gsa),
                    "gsa_ahead": ahead,
                    "gsa_behind": behind,
                }
            )
        return rows

    def has_helix_refs(self):
        """Whether any Helix branch ref is present locally.

        Without this, a clone that has never fetched Helix reports every GSA
        branch as "only on GSA", which looks like a real finding instead of a
        missing fetch.
        """
        return bool(self.refs("refs/remotes/helix"))

    def compare_tags(self):
        helix = self.refs(HELIX_TAG_NS)
        gsa = self.refs("refs/tags")
        rows = []
        for tag in sorted(set(helix) | set(gsa)):
            if tag in helix and tag not in gsa:
                state = NEW_ON_HELIX
            elif tag in gsa and tag not in helix:
                state = ONLY_ON_GSA
            elif helix[tag] == gsa[tag]:
                state = IN_SYNC
            else:
                state = DIVERGED
            rows.append({"tag": tag, "state": state})
        return rows

    # -- writing -------------------------------------------------------

    def forward_to_gsa(self, rows, dry_run=False):
        """Push fast-forwardable Helix branch tips to GSA. Never force."""
        branches = [r["branch"] for r in rows if r["state"] in FORWARDABLE]
        if not branches:
            return [], None
        specs = [f"refs/remotes/helix/{b}:refs/heads/{b}" for b in branches]
        if dry_run:
            log(f"    would push {len(specs)} branch(es) to origin")
            return branches, None
        pushed = []
        # Pair names with specs: a branch name can contain '/', so the name
        # cannot be recovered from the refspec by splitting on it.
        for batch in chunked(list(zip(branches, specs)), PUSH_BATCH):
            names = [name for name, _ in batch]
            refspecs = [spec for _, spec in batch]
            code, out = git(["push", "origin", *refspecs], cwd=self.path, check=False)
            if code != 0:
                return pushed, f"push to origin failed after {len(pushed)}: {_tail_lines(out)}"
            pushed.extend(names)
            log(f"    pushed {len(pushed)}/{len(specs)} branch(es)")
        return pushed, None

    def forward_tags_to_gsa(self, tag_rows, dry_run=False):
        new = [r["tag"] for r in tag_rows if r["state"] == NEW_ON_HELIX]
        if not new:
            return [], None
        specs = [f"{HELIX_TAG_NS}/{t}:refs/tags/{t}" for t in new]
        if dry_run:
            log(f"    would push {len(specs)} new tag(s) to origin")
            return new, None
        for batch in chunked(specs, PUSH_BATCH):
            code, out = git(["push", "origin", *batch], cwd=self.path, check=False)
            if code != 0:
                return [], f"tag push failed: {_tail_lines(out)}"
        log(f"    pushed {len(new)} new tag(s)")
        return new, None

    def rev_parse(self, rev):
        code, out = git(
            ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
            cwd=self.path,
            check=False,
        )
        return out if code == 0 else None

    def is_ancestor(self, ancestor, descendant):
        code, _ = git(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            cwd=self.path,
            check=False,
        )
        return code == 0

    def push_commit(
        self, commit_oid, branch, remote, dry_run=False, force_with_lease_oid=None
    ):
        """Push a commit OID to refs/heads/<branch> on remote."""
        if not self.rev_parse(commit_oid):
            return f"commit {commit_oid!r} is not present locally in {self.path}"
        lease = []
        if force_with_lease_oid:
            if remote == "helix":
                return "internal error: refusing to force-push helix"
            lease = [f"--force-with-lease=refs/heads/{branch}:{force_with_lease_oid}"]
        if dry_run:
            log(f"    would push {commit_oid[:12]} -> {remote}:{branch}")
            return None
        code, out = git(
            ["push", *lease, remote, f"{commit_oid}:refs/heads/{branch}"],
            cwd=self.path,
            check=False,
        )
        if code != 0:
            return f"push of {branch} to {remote} failed: {_tail_lines(out)}"
        log(f"    pushed {commit_oid[:12]} -> {remote}:{branch}")
        return None

    def local_branches(self):
        """(branch, oid, upstream ref, worktree path or '') for each local branch."""
        fmt = "%(refname:lstrip=2)%00%(objectname)%00%(upstream)%00%(worktreepath)"
        code, out = git(
            ["for-each-ref", f"--format={fmt}", "refs/heads"], cwd=self.path, check=False
        )
        if code == 0:
            return [tuple(line.split("\0")) for line in out.splitlines() if line]
        # Git older than 2.23 has no %(worktreepath); assume only this worktree.
        _, head = git(["symbolic-ref", "-q", "--short", "HEAD"], cwd=self.path, check=False)
        fmt = "%(refname:lstrip=2)%00%(objectname)%00%(upstream)"
        _, out = git(["for-each-ref", f"--format={fmt}", "refs/heads"], cwd=self.path)
        rows = []
        for line in filter(None, out.splitlines()):
            branch, oid, upstream = line.split("\0")
            rows.append((branch, oid, upstream, str(self.path) if branch == head else ""))
        return rows

    def fast_forward_local(self, branch, current, target, worktree="", dry_run=False):
        """Move a local branch from current to target, which must contain it.

        A checked-out branch is merged --ff-only in its worktree, and only when
        that worktree has no uncommitted changes. Returns a note when the branch
        is left alone, else None.
        """
        if dry_run:
            log(f"    would fast-forward local {branch} to {target[:12]}")
            return None
        if worktree:
            _, dirty = git(
                ["status", "--porcelain", "--untracked-files=no"], cwd=worktree
            )
            if dirty:
                return (
                    f"local {branch} has uncommitted changes in {worktree}; not moved "
                    f"(run 'git merge --ff-only {target[:12]}' when ready)"
                )
            code, out = git(
                ["merge", "--ff-only", "--quiet", target], cwd=worktree, check=False
            )
        else:
            code, out = git(
                ["update-ref", f"refs/heads/{branch}", target, current],
                cwd=self.path,
                check=False,
            )
        if code != 0:
            return f"could not fast-forward local {branch}: {_last_line(out, f'exit {code}')}"
        log(f"    fast-forwarded local {branch} to {target[:12]}")
        return None

    def fast_forward_tracking_branches(self, dry_run=False):
        """Fast-forward local branches that are behind their origin or helix upstream.

        Branches with commits of their own are never moved. Returns (moved, notes).
        """
        moved, notes = [], []
        for branch, oid, upstream, worktree in self.local_branches():
            if not upstream.startswith(("refs/remotes/origin/", "refs/remotes/helix/")):
                continue
            target = self.rev_parse(upstream)
            if not target or target == oid or not self.is_ancestor(oid, target):
                continue
            note = self.fast_forward_local(branch, oid, target, worktree, dry_run)
            if note:
                notes.append(note)
            else:
                moved.append(branch)
        return moved, notes


@dataclass(frozen=True)
class Config:
    source_host: str
    source_org: str
    dest_host: str
    dest_org: str
    dest_prefix: str
    protocol: str
    into: Path

    @classmethod
    def from_args(cls, args):
        return cls(
            source_host=args.source_host,
            source_org=args.source_org,
            dest_host=args.dest_host,
            dest_org=args.dest_org,
            dest_prefix=args.dest_prefix,
            protocol=args.protocol,
            into=Path(args.into).expanduser(),
        )


@dataclass(frozen=True)
class PullRequestDraft:
    branch: str
    base: str = ""
    title: str = ""
    body: str = ""
    draft: bool = False


@dataclass(frozen=True)
class RemotePrClient:
    host: str
    slug: str
    fields: str
    cwd: Path

    def view(self, number):
        return view_pr(self.host, self.slug, number, self.fields, self.cwd)

    def list_same_repo(self, branch, state):
        return list_same_repo_prs(
            self.host, self.slug, branch, state, self.fields, self.cwd
        )

    def poll(self, number, predicate):
        return poll_pr(self.host, self.slug, number, self.fields, self.cwd, predicate)


def default_repos_file():
    return Path(os.environ.get("HELIX_MIRROR_REPOS", DEFAULT_REPOS_FILE)).expanduser()


def build_repos(args, config):
    specs = list(args.repo_specs)
    if args.repos_file:
        specs.extend(read_repos_file(args.repos_file))
    elif not specs:
        candidate = default_repos_file()
        if candidate.is_file():
            specs.extend(read_repos_file(candidate))
    if not specs:
        die("no repositories given: pass specs or --repos-file")
    repos = []
    for spec in specs:
        src_org, src_repo, dest_name = parse_spec(
            spec, config.source_org, config.dest_prefix
        )
        aliases = {
            dest_name,
            src_repo,
            f"{src_org}/{src_repo}",
            f"{config.dest_org}/{dest_name}",
        }
        if args.only and not aliases.intersection(args.only):
            continue
        repos.append(
            Repo(config.into / dest_name, src_org, src_repo, dest_name, config)
        )
    if not repos:
        die("no repositories left after --repo filtering")
    return repos


def lock(into):
    """One writer per --into tree, so overlapping cron runs cannot interleave."""
    into.mkdir(parents=True, exist_ok=True)
    handle = open(into / ".sync-helix-gsa.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        die(f"another sync is already running in {into}")
    return handle


_STATE_FORMATTERS = {
    IN_SYNC: lambda _r: "identical",
    NEW_ON_HELIX: lambda _r: "only on Helix (will be created on GSA)",
    ONLY_ON_GSA: lambda _r: "only on GSA (local/feature branch, left alone)",
    GSA_BEHIND: lambda r: f"GSA behind by {r['gsa_behind']} (fast-forwardable)",
    GSA_AHEAD: lambda r: f"GSA ahead by {r['gsa_ahead']} (not upstreamed to Helix)",
}


def describe(row):
    formatter = _STATE_FORMATTERS.get(row["state"])
    if formatter:
        return formatter(row)
    return (
        f"DIVERGED: GSA +{row['gsa_ahead']} / Helix +{row['gsa_behind']} "
        "(needs a human)"
    )


MAX_LISTED = 25


def report(repo, rows, tag_rows, verbose):
    buckets = {}
    for row in rows:
        buckets.setdefault(row["state"], []).append(row)
    summary = ", ".join(f"{len(buckets[state])} {state}" for state in sorted(buckets))
    log(f"    branches: {summary or 'none'}")
    if not repo.has_helix_refs():
        log(
            "    NOTE: no Helix refs present locally, so the states above are "
            "not a real comparison. Fetch Helix before trusting them."
        )
        return
    # Always name the states a person must act on; list the rest only on -v.
    always = (DIVERGED, GSA_AHEAD)
    on_request = (GSA_BEHIND, NEW_ON_HELIX, ONLY_ON_GSA)
    for state in always + (on_request if verbose else ()):
        entries = buckets.get(state, [])
        for row in entries[:MAX_LISTED]:
            log(f"      {row['branch']}: {describe(row)}")
        if len(entries) > MAX_LISTED:
            log(f"      ... and {len(entries) - MAX_LISTED} more {state}")
    odd_tags = [r for r in tag_rows if r["state"] in (NEW_ON_HELIX, DIVERGED)]
    if odd_tags:
        log(f"    tags needing attention: {len(odd_tags)}")
        for row in odd_tags[:MAX_LISTED]:
            log(f"      {row['tag']}: {row['state']}")


def create_pull_request(repo, pr_draft, dry_run):
    """Open a PR on the Helix host with gh, pinned to that host."""
    base = pr_draft.base
    if not base:
        base, error = remote_default_branch(repo, "helix")
        if error:
            return None, (
                f"cannot determine Helix default branch; pass --base explicitly ({error})"
            )
    args = [
        "pr",
        "create",
        "--repo",
        repo.helix_slug,
        "--base",
        base,
        "--head",
        pr_draft.branch,
        "--title",
        pr_draft.title or pr_draft.branch,
        "--body",
        pr_draft.body or "",
    ]
    if pr_draft.draft:
        args.append("--draft")
    if dry_run:
        log(f"    would open PR on {repo.config.source_host}: {pr_draft.branch} -> {base}")
        return None, None
    code, out = gh(args, host=repo.config.source_host, cwd=repo.path)
    if code != 0:
        return None, f"gh pr create failed: {out}"
    log(f"    {out}")
    return _last_line(out).strip(), None


def open_pull_request(repo, branch, base, title, body, dry_run):
    """Open a PR on the Helix host with gh, pinned to that host."""
    draft = PullRequestDraft(branch=branch, base=base, title=title, body=body)
    _, error = create_pull_request(repo, draft, dry_run)
    return error


def view_pr(host, repo_slug, number, fields, cwd):
    return gh_json(
        ["pr", "view", str(number), "--repo", repo_slug, "--json", fields],
        host=host,
        cwd=cwd,
    )


def list_same_repo_prs(host, repo_slug, branch, state, fields, cwd):
    items, error = gh_json(
        [
            "pr",
            "list",
            "--repo",
            repo_slug,
            "--head",
            branch,
            "--state",
            state,
            "--json",
            fields,
        ],
        host=host,
        cwd=cwd,
    )
    if error:
        return None, error
    return [
        item
        for item in items
        if item.get("headRefName") == branch and not item.get("isCrossRepository")
    ], None


def poll_pr(host, repo_slug, number, fields, cwd, predicate):
    latest = None
    for delay in PR_SYNC_POLL_DELAYS:
        if delay > 0:
            time.sleep(delay)
        pr, error = view_pr(host, repo_slug, number, fields, cwd)
        if error:
            return latest, error
        latest = pr
        if predicate(pr):
            return pr, None
    return latest, None


def remote_default_branch(repo, remote):
    code, out = git(
        ["ls-remote", "--symref", remote, "HEAD"],
        cwd=repo.path,
        check=False,
        timeout=PREFLIGHT_TIMEOUT,
    )
    if code != 0:
        return None, out or f"git ls-remote exited {code}"
    for line in out.splitlines():
        target, separator, ref = line.partition("\t")
        prefix = "ref: refs/heads/"
        if separator and ref == "HEAD" and target.startswith(prefix):
            branch = target[len(prefix):]
            if branch:
                return branch, None
    return None, "remote HEAD does not advertise a branch"


_PREFLIGHT_RULES = (
    (
        ("could not resolve host",),
        lambda repo: (
            f"cannot resolve {repo.config.source_host}: the VPN is probably not "
            "connected on this host"
        ),
    ),
    (
        ("could not read username", "terminal prompts disabled", "403", "authentication failed"),
        lambda repo: (
            f"{repo.config.source_host} needs credentials this host does not have. "
            f"Run: gh auth login --hostname {repo.config.source_host} --git-protocol https"
        ),
    ),
    (
        ("not found", "404"),
        lambda repo: f"{repo.helix_slug} not found on {repo.config.source_host}",
    ),
    (
        ("timed out", "refused", "failed to connect", "unable to access"),
        lambda repo: f"network path to {repo.config.source_host} is blocked; confirm the VPN is up",
    ),
    (
        ("certificate", "ssl", "tls"),
        lambda repo: (
            f"TLS verification failed for {repo.config.source_host}; install the "
            "internal CA bundle rather than disabling verification"
        ),
    ),
)


def preflight_helix(repo, timeout=PREFLIGHT_TIMEOUT):
    """One bounded reachability probe before looping, with actionable advice."""
    code, out = git(
        ["ls-remote", "--heads", repo.helix_url], check=False, timeout=timeout
    )
    if code == 0:
        return None
    if code == 124:
        return (
            f"no response from {repo.config.source_host} within {timeout}s. The VPN "
            "route is blocked or needs a proxy; run this on a host that can reach "
            "both remotes, or pass --skip-preflight once you know it works."
        )
    lowered = out.lower()
    for hints, format_msg in _PREFLIGHT_RULES:
        if any(hint in lowered for hint in hints):
            return format_msg(repo)
    return f"cannot reach {repo.config.source_host}: {_last_line(out, code)}"


def _count_diverged_refs(rows, tag_rows):
    return sum(1 for r in (*rows, *tag_rows) if r["state"] in NEEDS_HUMAN)


def _log_skip(problems):
    for problem in problems:
        log(f"    SKIP: {problem}")


def _require_single_repo(repos, command):
    if len(repos) != 1:
        die(f"{command} works on one repository: use --repo NAME")
    return repos[0]


class SingleRepoSession:
    """Shared lifecycle and JSON reporting for single-repository commands."""

    def __init__(self, repo, args, **extra_fields):
        self.repo = repo
        self.args = args
        self.record = {"repo": repo.dest_name, **extra_fields, "problems": []}

    def finish(self, code):
        if self.args.json:
            print(json.dumps([self.record], indent=2))
        return code

    def fail(self, message):
        log(f"    {message}")
        self.record["problems"].append(message)
        return self.finish(1)

    def skip(self, problems):
        _log_skip(problems)
        self.record["problems"].extend(problems)
        return self.finish(1)

    def prepare(self, remotes=("helix", "origin"), verify=True):
        """Ensure clone/remotes, optionally fetch and verify source; return True if ready."""
        problems = self.repo.ensure(dry_run=self.args.dry_run)
        if problems:
            self.skip(problems)
            return False
        if not self.args.no_fetch:
            for remote in remotes:
                error = self.repo.fetch(remote)
                if error:
                    self.fail(error)
                    return False
        if verify:
            mismatch = self.repo.verify_source()
            if mismatch:
                self.skip(mismatch)
                return False
        return True


def _fetch_sync_remotes(repo):
    errors = []
    for remote in ("helix", "origin"):
        error = repo.fetch(remote)
        if error:
            log(f"    {error}")
            errors.append(error)
    return errors


def _forward_sync_refs(repo, rows, tag_rows, dry_run, record):
    pushed, error = repo.forward_to_gsa(rows, dry_run=dry_run)
    record["pushed"] = pushed
    if error:
        log(f"    {error}")
        record["problems"].append(error)
        return False
    if not pushed:
        log("    nothing to fast-forward")
    tags_pushed, tag_error = repo.forward_tags_to_gsa(tag_rows, dry_run=dry_run)
    record["tags_pushed"] = tags_pushed
    if tag_error:
        log(f"    {tag_error}")
        record["problems"].append(tag_error)
        return False
    return True


def _record_default_branches(repo, record):
    helix_default = repo.default_branch("helix")
    gsa_default = repo.default_branch("origin")
    record["helix_default"] = helix_default
    record["gsa_default"] = gsa_default
    if helix_default and gsa_default and helix_default != gsa_default:
        log(
            f"    note: default branch differs (Helix {helix_default}, "
            f"GSA {gsa_default}); not changed"
        )


def _prepare_sync_repo(repo, args, record):
    problems = repo.ensure(dry_run=args.dry_run)
    if problems:
        _log_skip(problems)
        record["problems"] = problems
        return False
    if not args.no_fetch:
        fetch_errors = _fetch_sync_remotes(repo)
        if fetch_errors:
            record["problems"].extend(fetch_errors)
            return False
    mismatch = repo.verify_source()
    if mismatch:
        _log_skip(mismatch)
        record["problems"] = mismatch
        return False
    return True


def _sync_one_repo(repo, args, do_push):
    """Run status/pull for one repository. Returns (record, failed_bool, diverged_count)."""
    log(f"=== {repo.helix_slug} -> {repo.path}")
    record = {"repo": repo.dest_name, "path": str(repo.path), "problems": []}
    try:
        if not _prepare_sync_repo(repo, args, record):
            return record, True, 0

        rows = repo.compare()
        tag_rows = repo.compare_tags()
        record["branches"] = rows
        record["tags"] = tag_rows
        report(repo, rows, tag_rows, args.verbose)

        if not repo.has_helix_refs():
            # Refuse to call a run clean when the upstream side was never
            # read: that is exactly how a silent no-op looks like success.
            message = (
                "no Helix refs locally; nothing was compared "
                "(drop --no-fetch, or check Helix access)"
            )
            log(f"    {message}")
            record["problems"].append(message)
            return record, True, 0

        _record_default_branches(repo, record)
        if do_push and not _forward_sync_refs(
            repo, rows, tag_rows, args.dry_run, record
        ):
            return record, True, 0
        if do_push:
            moved, notes = repo.fast_forward_tracking_branches(dry_run=args.dry_run)
            record["local_fast_forwarded"] = moved
            for note in notes:
                log(f"    note: {note}")
            if notes:
                record["local_notes"] = notes

        diverged = _count_diverged_refs(rows, tag_rows)
        if diverged:
            record["needs_attention"] = diverged
        return record, False, diverged
    except GitError as error:
        log(f"    FAILED: {error}")
        record["problems"].append(str(error))
        return record, True, 0


def _log_sync_summary(results, do_push):
    log("")
    log("Summary")
    for record in results:
        if record["problems"]:
            log(f"  FAIL  {record['repo']}: {record['problems'][0]}")
        elif record.get("needs_attention"):
            log(f"  DIVER {record['repo']}: {record['needs_attention']} ref(s) need a human")
        elif do_push and record.get("pushed"):
            log(f"  SYNCD {record['repo']}: {len(record['pushed'])} branch(es) advanced")
        else:
            log(f"  OK    {record['repo']}")


def run_sync(args, config, repos, do_push):
    if not args.no_fetch and not args.skip_preflight:
        problem = preflight_helix(repos[0])
        if problem:
            die(problem)
        log(f"preflight   : {config.source_host} reachable")

    results = []
    failures = 0
    attention = 0
    for repo in repos:
        record, failed, diverged = _sync_one_repo(repo, args, do_push)
        results.append(record)
        failures += int(failed)
        attention += diverged

    _log_sync_summary(results, do_push)
    if args.json:
        print(json.dumps(results, indent=2))
    if failures:
        log(f"{failures} repository/repositories failed")
        return 1
    if attention:
        log(f"{attention} ref(s) diverged and were left untouched")
        return 1
    return 0


PUSH_SIDES = ("local", "helix", "origin")


def _branch_tips(repo, branch):
    """Tip of branch in the local clone, on Helix and on GSA (missing sides omitted)."""
    refs = {
        "local": f"refs/heads/{branch}",
        "helix": f"refs/remotes/helix/{branch}",
        "origin": f"refs/remotes/origin/{branch}",
    }
    tips = {side: repo.rev_parse(ref) for side, ref in refs.items()}
    return {side: oid for side, oid in tips.items() if oid}


def _newest_tip(repo, tips):
    """Return the tip that contains every other tip, or None if they diverged."""
    for candidate in tips.values():
        if all(repo.is_ancestor(other, candidate) for other in tips.values()):
            return candidate
    return None


def _update_local_branch(repo, branch, target, local_oid, dry_run):
    """Create or fast-forward the local branch. Return a note when it is left alone."""
    if local_oid == target:
        return None
    if local_oid is None:
        if dry_run:
            log(f"    would create local {branch}")
            return None
        git(["branch", "--no-track", branch, target], cwd=repo.path)
        git(["config", f"branch.{branch}.remote", "origin"], cwd=repo.path)
        git(["config", f"branch.{branch}.merge", f"refs/heads/{branch}"], cwd=repo.path)
        log(f"    created local {branch} at {target[:12]} (tracks origin/{branch})")
        return None
    worktree = next((w for b, _, _, w in repo.local_branches() if b == branch), "")
    return repo.fast_forward_local(branch, local_oid, target, worktree, dry_run)


def run_push(args, config, repos):
    """Bring a branch to the same commit locally, on Helix and on GSA. Never force."""
    repo = _require_single_repo(repos, "push")
    branch = args.branch or _current_branch(repo)
    if not branch:
        die(f"push needs --branch, or run it on a branch inside {repo.path}")
    session = SingleRepoSession(repo, args, branch=branch)
    log(f"=== {repo.path}")
    if not session.prepare(verify=not args.dry_run):
        return 1

    tips = _branch_tips(repo, branch)
    if not tips:
        return session.fail(f"branch {branch!r} not found locally, on GSA, or on Helix")
    target = _newest_tip(repo, tips)
    if target is None:
        found = ", ".join(f"{side} {tips[side][:12]}" for side in PUSH_SIDES if side in tips)
        return session.fail(
            f"DIVERGED: {branch} has different commits on each side ({found}); "
            f"merge or rebase in {repo.path}, then push again. Nothing was pushed."
        )
    session.record["commit"] = target

    updated = []
    for remote in ("helix", "origin"):
        if tips.get(remote) == target:
            continue
        error = repo.push_commit(target, branch, remote, dry_run=args.dry_run)
        if error:
            return session.fail(error)
        updated.append(remote)
    if not updated:
        log(f"    {branch} already at {target[:12]} on Helix and GSA")
    session.record["pushed" if not args.dry_run else "would_push"] = [branch]
    session.record["remotes_updated"] = updated

    note = _update_local_branch(repo, branch, target, tips.get("local"), args.dry_run)
    if note:
        log(f"    note: {note}")
        session.record["local_note"] = note
    if args.pr:
        pr_draft = PullRequestDraft(
            branch=branch, base=args.base, title=args.title, body=args.body
        )
        url, error = create_pull_request(repo, pr_draft, args.dry_run)
        if error:
            return session.fail(error)
        session.record["pull_request"] = "would-create" if args.dry_run else "created"
        if url:
            session.record["helix_pr_url"] = url
    return session.finish(0)


def _validate_promotable_gsa_pr(repo, gsa_pr_number):
    gsa_pr, error = repo.gsa_prs().view(gsa_pr_number)
    if error:
        return None, error
    if gsa_pr.get("state") != "OPEN":
        return None, f"GSA PR #{gsa_pr_number} is {gsa_pr.get('state')}, expected OPEN"
    if gsa_pr.get("isCrossRepository"):
        return None, (
            f"GSA PR #{gsa_pr_number} comes from a fork; "
            f"only branches on {repo.gsa_slug} can be promoted"
        )
    return gsa_pr, None


def _resolve_promote_base(repo, gsa_pr, explicit_base):
    if explicit_base:
        return explicit_base, None
    gsa_base = gsa_pr.get("baseRefName")
    if gsa_base and repo.rev_parse(f"refs/remotes/helix/{gsa_base}"):
        return gsa_base, None
    base, error = remote_default_branch(repo, "helix")
    if error:
        return None, f"cannot determine Helix default branch; pass --base explicitly ({error})"
    return base, None


def _gh_api_items(host, path, jq):
    """Return every item of a paginated GitHub API list, each reduced by jq."""
    code, out = gh(["api", "--paginate", path, "--jq", f".[] | {jq} | tojson"], host=host)
    if code != 0:
        return None, f"cannot read {path} on {host}: {_last_line(out)}"
    try:
        return [json.loads(line) for line in out.splitlines() if line.strip()], None
    except json.JSONDecodeError as error:
        return None, f"unexpected JSON for {path} on {host}: {error}"


def _gsa_discussion(repo, number):
    """Comments, reviews with text, and line comments of a GSA PR, oldest first."""
    fields = "id, url: .html_url, user: (.user.login // \"ghost\"), body: (.body // \"\")"
    sources = (
        ("comment", f"issues/{number}/comments", f"{{{fields}, at: .created_at}}"),
        ("review", f"pulls/{number}/reviews", f"{{{fields}, at: .submitted_at, state}}"),
        ("line", f"pulls/{number}/comments",
         f"{{{fields}, at: .created_at, path, line: (.line // .original_line)}}"),
    )
    found = []
    for kind, path, jq in sources:
        items, error = _gh_api_items(
            repo.config.dest_host, f"repos/{repo.gsa_slug}/{path}?per_page=100", jq
        )
        if error:
            return None, error
        found += [dict(item, kind=kind) for item in items if item["body"].strip()]
    return sorted(found, key=lambda item: item["at"] or ""), None


def _comment_marker(item):
    return f"<!-- helix-mirror:gsa-{item['kind']}={item['id']} -->"


def _format_copied_comment(item):
    what = "commented"
    if item["kind"] == "review":
        what = f"reviewed ({item['state'].lower().replace('_', ' ')})"
    elif item["kind"] == "line":
        line = f":{item['line']}" if item["line"] else ""
        what = f"commented on `{item['path']}{line}`"
    return (
        f"{_comment_marker(item)}\n_Copied from commercial GitHub: **{item['user']}** {what} "
        f"on {(item['at'] or '')[:10]} ([original]({item['url']}))_\n\n{item['body']}"
    )


def copy_discussion(repo, gsa_number, helix_number, dry_run=False):
    """Copy GSA PR comments that the Helix PR does not have yet.

    Returns (copied_count, error). A hidden marker in each copy prevents duplicates.
    """
    items, error = _gsa_discussion(repo, gsa_number)
    if error or not items:
        return 0, error
    present = ""
    if helix_number:
        existing, error = _gh_api_items(
            repo.config.source_host,
            f"repos/{repo.helix_slug}/issues/{helix_number}/comments?per_page=100",
            "{body}",
        )
        if error:
            return 0, error
        present = "\n".join(item["body"] or "" for item in existing)
    missing = [item for item in items if _comment_marker(item) not in present]
    if dry_run:
        return len(missing), None
    for copied, item in enumerate(missing):
        code, out = gh(
            ["pr", "comment", str(helix_number), "--repo", repo.helix_slug,
             "--body", _format_copied_comment(item)],
            host=repo.config.source_host,
        )
        if code != 0:
            return copied, f"cannot copy {item['url']}: {_last_line(out)}"
    return len(missing), None


def _finish_with_discussion(session, gsa_pr):
    """Finish a promote. A failed copy is a warning: the PR itself did reach Helix."""
    args, record = session.args, session.record
    helix_number = record.get("helix_pr")
    if helix_number or args.dry_run:
        copied, error = copy_discussion(session.repo, gsa_pr["number"], helix_number, args.dry_run)
        record["comments_to_copy" if args.dry_run else "comments_copied"] = copied
        if copied:
            log(f"    {'would copy' if args.dry_run else 'copied'} {copied} comment(s) to Helix")
        if error:
            log(f"    warning: PR sent, but its discussion was not fully copied ({error}); "
                f"run 'helix-sync promote {gsa_pr['number']}' to copy the rest")
    return session.finish(0)


def _open_or_reuse_helix_pr(session, gsa_pr, branch, base):
    repo, args = session.repo, session.args
    existing_open, error = repo.helix_prs().list_same_repo(branch, "open")
    if error:
        return session.fail(error)
    if existing_open:
        current = existing_open[0]
        log(f"    Helix PR #{current['number']} already open: {current['url']}")
        session.record["pull_request"] = "existing"
        session.record["helix_pr"] = current["number"]
        session.record["helix_pr_url"] = current["url"]
        return _finish_with_discussion(session, gsa_pr)

    title = args.title if args.title is not None else (gsa_pr.get("title") or branch)
    body = args.body if args.body is not None else (gsa_pr.get("body") or "")
    pr_draft = PullRequestDraft(
        branch=branch, base=base, title=title, body=body, draft=args.draft
    )
    url, error = create_pull_request(repo, pr_draft, args.dry_run)
    if error:
        return session.fail(error)
    session.record["pull_request"] = "would-create" if args.dry_run else "created"
    if url:
        session.record["helix_pr_url"] = url
        pr_number = parse_pr_number(url)
        if pr_number is not None:
            session.record["helix_pr"] = pr_number
    return _finish_with_discussion(session, gsa_pr)


def run_promote(args, config, repos):
    repo = _require_single_repo(repos, "promote")
    if args.gsa_pr <= 0:
        die("--gsa-pr must be a positive integer")
    session = SingleRepoSession(repo, args, gsa_pr=args.gsa_pr)
    log(f"=== {repo.helix_slug} <- {repo.gsa_slug}#{args.gsa_pr}")
    if not session.prepare():
        return 1

    gsa_pr, error = _validate_promotable_gsa_pr(repo, args.gsa_pr)
    if error:
        return session.fail(error)

    branch, head_oid = gsa_pr["headRefName"], gsa_pr["headRefOid"]
    expected_head = getattr(args, "expected_head", "")
    if expected_head and head_oid != expected_head:
        return session.fail(
            f"GSA PR #{args.gsa_pr} moved to {head_oid[:12]} after the list was shown at "
            f"{expected_head[:12]}; nothing was sent. Run again."
        )
    session.record["branch"] = branch
    session.record["head_oid"] = head_oid

    origin_oid = repo.rev_parse(f"refs/remotes/origin/{branch}")
    if origin_oid != head_oid:
        return session.fail(
            f"origin/{branch} ({origin_oid or 'missing'}) does not match "
            f"GSA PR #{args.gsa_pr} head ({head_oid}); drop --no-fetch or re-push the branch"
        )

    base, error = _resolve_promote_base(repo, gsa_pr, args.base)
    if error:
        return session.fail(error)

    error = repo.push_commit(head_oid, branch, "helix", dry_run=args.dry_run)
    if error:
        return session.fail(error)
    session.record["pushed" if not args.dry_run else "would_push"] = [branch]
    return _open_or_reuse_helix_pr(session, gsa_pr, branch, base)


class LandOperation:
    """Method Object encapsulating Helix PR merge, GSA fast-forward, and PR reconciliation."""

    def __init__(self, session):
        self.session = session
        self.repo = session.repo
        self.args = session.args
        self.record = session.record
        self.gsa_prs = self.repo.gsa_prs()
        self.helix_prs = self.repo.helix_prs()

    def execute(self):
        log(f"=== {self.repo.helix_slug} -> {self.repo.gsa_slug}")
        if not self.session.prepare():
            return 1

        gsa_pr, helix_pr, error = self._resolve_pr_pair()
        if error:
            return self.session.fail(error)

        self.record["helix_pr"] = helix_pr["number"]
        if gsa_pr:
            self.record["gsa_pr"] = gsa_pr["number"]
        expected_base = getattr(self.args, "expected_helix_base", None)
        if expected_base:
            error = self._require_same_base(gsa_pr, helix_pr, expected_base)
            if error:
                return self.session.fail(error)
        expected_head = getattr(self.args, "expected_helix_head", None)
        if expected_head:
            error = self._require_helix_approval(
                helix_pr, expected_head, self.args.expected_helix_base
            )
            if error:
                return self.session.fail(error)

        helix_pr, early_code = self._ensure_helix_merged(gsa_pr, helix_pr)
        if early_code is not None:
            return early_code

        helix_base, helix_base_oid, target_oid, error = self._resolve_merge_target(helix_pr)
        if error:
            return self.session.fail(error)

        rows, tag_rows, error = self._reconcile_and_sync(
            gsa_pr, helix_pr, helix_base, helix_base_oid, target_oid
        )
        if error:
            return self.session.fail(error)

        diverged = _count_diverged_refs(rows, tag_rows)
        if diverged:
            self.record["needs_attention"] = diverged
            log(f"    {diverged} ref(s) diverged and were left untouched")
            return self.session.finish(1)
        return self.session.finish(0)

    def _require_same_base(self, gsa_pr, helix_pr, expected_base):
        """Fail if either PR now targets a different base than the list showed."""
        mirror_base, error = _resolve_promote_base(self.repo, gsa_pr or {}, "")
        if error:
            return error
        if mirror_base != expected_base or helix_pr.get("baseRefName") != expected_base:
            return (
                f"the base branch changed since the list was shown (expected {expected_base}, "
                f"mirror PR now goes to {mirror_base}, Helix PR #{helix_pr['number']} targets "
                f"{helix_pr.get('baseRefName')}); nothing was merged. Run again."
            )
        return None

    def _require_helix_approval(self, helix_pr, expected_head, expected_base):
        """Fail unless the open Helix PR is still approved at the head shown to the person."""
        current, error = view_pr(
            self.repo.config.source_host, self.repo.helix_slug, helix_pr["number"],
            HELIX_OPEN_PR_FIELDS, self.repo.path,
        )
        if error:
            return error
        if (
            helix_pr.get("state") != "OPEN"
            or current.get("headRefOid") != expected_head
            or current.get("baseRefName") != expected_base
        ):
            return (
                f"Helix PR #{helix_pr['number']} changed since the list was shown; "
                "nothing was merged. Run again."
            )
        approved, _, reason = helix_approval(current)
        if not approved:
            return f"Helix PR #{helix_pr['number']} is not approved: {reason}; nothing was merged"
        helix_pr["headRefOid"] = expected_head
        return None

    def _discover_helix_pr(self, branch):
        matches, error = self.helix_prs.list_same_repo(branch, "all")
        if error:
            return None, error
        open_prs = [p for p in matches if p.get("state") == "OPEN"]
        if len(open_prs) > 1:
            return None, (
                f"multiple open Helix PRs for branch {branch!r}; pass --helix-pr explicitly"
            )
        if len(open_prs) == 1:
            return open_prs[0], None
        merged_prs = sorted(
            [p for p in matches if p.get("state") == "MERGED"],
            key=lambda p: (p.get("mergedAt") or "", p.get("number") or 0),
            reverse=True,
        )
        if merged_prs:
            return merged_prs[0], None
        return None, (
            f"no open or merged Helix PR found for branch {branch!r}; "
            "run promote first or pass --helix-pr"
        )

    def _discover_open_gsa_pr(self, branch):
        open_gsa, error = self.gsa_prs.list_same_repo(branch, "open")
        if error:
            return None, error
        if len(open_gsa) > 1:
            return None, (
                f"multiple open GSA PRs for branch {branch!r}; pass --gsa-pr explicitly"
            )
        return (open_gsa[0] if open_gsa else None), None

    def _resolve_pr_pair(self):
        gsa_pr = None
        helix_pr = None
        if self.args.gsa_pr > 0:
            gsa_pr, error = self.gsa_prs.view(self.args.gsa_pr)
            if error:
                return None, None, error
        if self.args.helix_pr > 0:
            helix_pr, error = self.helix_prs.view(self.args.helix_pr)
            if error:
                return None, None, error
        if helix_pr is None:
            helix_pr, error = self._discover_helix_pr(gsa_pr["headRefName"])
            if error:
                return None, None, error
        if gsa_pr is None:
            gsa_pr, error = self._discover_open_gsa_pr(helix_pr["headRefName"])
            if error:
                return None, None, error
        if gsa_pr and gsa_pr["headRefName"] != helix_pr["headRefName"]:
            return None, None, (
                f"GSA PR #{gsa_pr['number']} branch ({gsa_pr['headRefName']}) "
                f"does not match Helix PR #{helix_pr['number']} branch ({helix_pr['headRefName']})"
            )
        return gsa_pr, helix_pr, None

    def _log_dry_run_reconcile(self, gsa_pr):
        log("    would fast-forward GSA from Helix")
        if gsa_pr and gsa_pr.get("state") == "OPEN":
            log(f"    would reconcile GSA PR #{gsa_pr['number']}")

    def _merge_open_helix_pr(self, helix_pr):
        code, out = gh(
            [
                "pr",
                "merge",
                str(helix_pr["number"]),
                "--repo",
                self.repo.helix_slug,
                f"--{self.args.strategy}",
                "--match-head-commit",
                helix_pr["headRefOid"],
            ],
            host=self.repo.config.source_host,
            cwd=self.repo.path,
        )
        if code != 0:
            return None, f"gh pr merge on Helix PR #{helix_pr['number']} failed: {out}"
        merged_pr, error = self.helix_prs.poll(
            helix_pr["number"], lambda p: p.get("state") == "MERGED"
        )
        if error:
            return None, error
        if merged_pr.get("state") != "MERGED":
            return None, (
                f"Helix PR #{merged_pr['number']} is {merged_pr.get('state')} after "
                "gh pr merge; wait for required checks or queue and re-run land"
            )
        log(f"    merged Helix PR #{merged_pr['number']} (--{self.args.strategy})")
        self.record["merged_helix_pr"] = merged_pr["number"]
        for remote in ("helix", "origin"):
            error = self.repo.fetch(remote)
            if error:
                return None, error
        return merged_pr, None

    def _ensure_helix_merged(self, gsa_pr, helix_pr):
        helix_state = helix_pr.get("state")
        if helix_state == "CLOSED":
            return helix_pr, self.session.fail(
                f"Helix PR #{helix_pr['number']} is CLOSED without merging"
            )
        if helix_state != "OPEN":
            log(f"    Helix PR #{helix_pr['number']} is already MERGED")
            if self.args.dry_run:
                self._log_dry_run_reconcile(gsa_pr)
                return helix_pr, self.session.finish(0)
            return helix_pr, None

        if (
            gsa_pr
            and gsa_pr.get("state") == "OPEN"
            and gsa_pr["headRefOid"] != helix_pr["headRefOid"]
        ):
            return helix_pr, self.session.fail(
                f"GSA PR #{gsa_pr['number']} head ({gsa_pr['headRefOid'][:12]}) "
                f"differs from Helix PR #{helix_pr['number']} head "
                f"({helix_pr['headRefOid'][:12]}); run promote first"
            )
        if self.args.dry_run:
            log(f"    would merge Helix PR #{helix_pr['number']} (--{self.args.strategy})")
            self._log_dry_run_reconcile(gsa_pr)
            self.record["would_merge_helix_pr"] = helix_pr["number"]
            return helix_pr, self.session.finish(0)

        merged_pr, error = self._merge_open_helix_pr(helix_pr)
        if error:
            return helix_pr, self.session.fail(error)
        return merged_pr, None

    def _resolve_merge_target(self, helix_pr):
        helix_base = helix_pr["baseRefName"]
        helix_base_oid = self.repo.rev_parse(f"refs/remotes/helix/{helix_base}")
        if not helix_base_oid:
            return None, None, None, f"Helix base branch {helix_base!r} not found after fetch"
        merge_oid = ((helix_pr.get("mergeCommit") or {}).get("oid") or "").strip()
        is_valid_merge_commit = (
            bool(merge_oid)
            and bool(self.repo.rev_parse(merge_oid))
            and self.repo.is_ancestor(merge_oid, helix_base_oid)
        )
        target_oid = merge_oid if is_valid_merge_commit else helix_base_oid
        return helix_base, helix_base_oid, target_oid, None

    def _sync_gsa_from_helix(self):
        rows = self.repo.compare()
        tag_rows = self.repo.compare_tags()
        pushed, push_err = self.repo.forward_to_gsa(rows)
        if push_err:
            return rows, tag_rows, push_err
        self.record["pushed"] = pushed
        tags_pushed, tag_err = self.repo.forward_tags_to_gsa(tag_rows)
        if tag_err:
            return rows, tag_rows, tag_err
        self.record["tags_pushed"] = tags_pushed
        fetch_err = self.repo.fetch("origin")
        if fetch_err:
            return rows, tag_rows, fetch_err
        return self.repo.compare(), self.repo.compare_tags(), None

    def _gsa_commits_included(self, gsa_pr, helix_pr, helix_base_oid):
        gsa_head = gsa_pr["headRefOid"]
        helix_head = helix_pr["headRefOid"]
        return (
            self.repo.is_ancestor(gsa_head, helix_base_oid)
            or gsa_head == helix_head
            or (
                bool(self.repo.rev_parse(helix_head))
                and self.repo.is_ancestor(gsa_head, helix_head)
            )
        )

    def _reconcile_direct_ancestor(self, gsa_pr):
        rows, tag_rows, error = self._sync_gsa_from_helix()
        if error:
            return rows, tag_rows, error
        gsa_num = gsa_pr["number"]
        gsa_base = gsa_pr["baseRefName"]
        origin_after = self.repo.rev_parse(f"refs/remotes/origin/{gsa_base}")
        if origin_after and self.repo.is_ancestor(gsa_pr["headRefOid"], origin_after):
            updated_pr, error = self.gsa_prs.poll(
                gsa_num, lambda p: p.get("state") == "MERGED"
            )
            if error:
                return rows, tag_rows, error
            if updated_pr.get("state") == "MERGED":
                log(f"    GSA PR #{gsa_num} marked MERGED")
                self.record["gsa_pr_resolution"] = "merged"
            else:
                log(
                    f"    note: origin/{gsa_base} contains GSA PR #{gsa_num}; "
                    "waiting on GitHub to mark it MERGED"
                )
                self.record["gsa_pr_resolution"] = "merge-pending"
        return rows, tag_rows, None

    def _try_align_pr_branch(self, gsa_pr, helix_base, target_oid, rows_before):
        gsa_base = gsa_pr["baseRefName"]
        origin_base_oid = self.repo.rev_parse(f"refs/remotes/origin/{gsa_base}")
        can_align = (
            not gsa_pr.get("isCrossRepository")
            and gsa_base == helix_base
            and rows_before.get(gsa_base, {}).get("state") == GSA_BEHIND
            and bool(origin_base_oid)
            and origin_base_oid != target_oid
            and self.repo.is_ancestor(origin_base_oid, target_oid)
        )
        if not can_align:
            return False, None
        align_err = self.repo.push_commit(
            target_oid,
            gsa_pr["headRefName"],
            "origin",
            force_with_lease_oid=gsa_pr["headRefOid"],
        )
        if align_err:
            return False, align_err
        aligned_pr, error = self.gsa_prs.poll(
            gsa_pr["number"],
            lambda p: p.get("headRefOid") == target_oid or p.get("state") == "MERGED",
        )
        if error:
            return False, error
        aligned = (
            aligned_pr.get("headRefOid") == target_oid
            or aligned_pr.get("state") == "MERGED"
        )
        return aligned, None

    def _restore_aligned_branch(self, gsa_pr, target_oid, rows):
        gsa_branch = gsa_pr["headRefName"]
        restore_oid = (
            self.repo.rev_parse(f"refs/remotes/helix/{gsa_branch}")
            or gsa_pr["headRefOid"]
        )
        if restore_oid == target_oid:
            return rows
        restore_err = self.repo.push_commit(
            restore_oid, gsa_branch, "origin", force_with_lease_oid=target_oid
        )
        if restore_err:
            log(f"    warning: could not restore origin/{gsa_branch}: {restore_err}")
            return rows
        if not self.repo.fetch("origin"):
            rows = self.repo.compare()
            self.record["branches"] = rows
        return rows

    def _close_or_confirm_gsa_pr(self, gsa_pr, helix_pr, target_oid):
        gsa_num = gsa_pr["number"]
        latest_gsa, error = self.gsa_prs.view(gsa_num)
        if error:
            return error
        if latest_gsa.get("state") == "MERGED":
            log(f"    GSA PR #{gsa_num} marked MERGED")
            self.record["gsa_pr_resolution"] = "merged"
            return None
        if latest_gsa.get("state") == "CLOSED":
            self.record["gsa_pr_resolution"] = "already-closed"
            return None
        comment = (
            f"Merged upstream in Helix PR #{helix_pr['number']} "
            f"({helix_pr.get('url') or self.repo.helix_slug}, commit {target_oid[:12]})."
        )
        code, out = gh(
            ["pr", "close", str(gsa_num), "--repo", self.repo.gsa_slug, "--comment", comment],
            host=self.repo.config.dest_host,
            cwd=self.repo.path,
        )
        if code != 0:
            return f"gh pr close on GSA PR #{gsa_num} failed: {out}"
        log(f"    closed GSA PR #{gsa_num} (upstream commit {target_oid[:12]})")
        self.record["gsa_pr_resolution"] = "closed-with-comment"
        return None

    def _reconcile_rewritten_merge(self, gsa_pr, helix_pr, helix_base, target_oid):
        rows_before = {r["branch"]: r for r in self.repo.compare()}
        aligned, error = self._try_align_pr_branch(gsa_pr, helix_base, target_oid, rows_before)
        if error:
            return [], [], error

        rows, tag_rows, error = self._sync_gsa_from_helix()
        if error:
            return rows, tag_rows, error

        gsa_num = gsa_pr["number"]
        gsa_base = gsa_pr["baseRefName"]
        origin_after = self.repo.rev_parse(f"refs/remotes/origin/{gsa_base}")
        if aligned and origin_after and self.repo.is_ancestor(target_oid, origin_after):
            updated_pr, error = self.gsa_prs.poll(
                gsa_num, lambda p: p.get("state") == "MERGED"
            )
            if error:
                return rows, tag_rows, error
            if updated_pr.get("state") == "MERGED":
                log(f"    GSA PR #{gsa_num} marked MERGED")
                self.record["gsa_pr_resolution"] = "merged"
                rows = self._restore_aligned_branch(gsa_pr, target_oid, rows)
            else:
                log(
                    f"    note: origin/{gsa_base} contains aligned GSA PR #{gsa_num}; "
                    "waiting on GitHub to mark it MERGED"
                )
                self.record["gsa_pr_resolution"] = "merge-pending"
            return rows, tag_rows, None

        if rows_before.get(gsa_base, {}).get("state") != DIVERGED:
            error = self._close_or_confirm_gsa_pr(gsa_pr, helix_pr, target_oid)
            if error:
                return rows, tag_rows, error
        return rows, tag_rows, None

    def _reconcile_and_sync(self, gsa_pr, helix_pr, helix_base, helix_base_oid, target_oid):
        if gsa_pr is None:
            return self._sync_gsa_from_helix()
        if gsa_pr.get("state") in ("MERGED", "CLOSED"):
            self.record["gsa_pr_resolution"] = f"already-{gsa_pr['state'].lower()}"
            return self._sync_gsa_from_helix()
        if not self._gsa_commits_included(gsa_pr, helix_pr, helix_base_oid):
            rows, tag_rows, sync_err = self._sync_gsa_from_helix()
            if sync_err:
                return rows, tag_rows, sync_err
            return rows, tag_rows, (
                f"GSA PR #{gsa_pr['number']} head ({gsa_pr['headRefOid'][:12]}) has commits not in "
                f"Helix PR #{helix_pr['number']} ({helix_pr['headRefOid'][:12]}); left GSA PR open"
            )
        is_direct_ancestor = (
            not gsa_pr.get("isCrossRepository")
            and gsa_pr["baseRefName"] == helix_base
            and self.repo.is_ancestor(gsa_pr["headRefOid"], helix_base_oid)
        )
        if is_direct_ancestor:
            return self._reconcile_direct_ancestor(gsa_pr)
        return self._reconcile_rewritten_merge(gsa_pr, helix_pr, helix_base, target_oid)


def run_land(args, config, repos):
    repo = _require_single_repo(repos, "land")
    if args.gsa_pr <= 0 and args.helix_pr <= 0:
        die("land requires --gsa-pr and/or --helix-pr")
    if args.no_fetch:
        die("land cannot use --no-fetch: it must fetch the merged Helix commit")
    return LandOperation(SingleRepoSession(repo, args)).execute()


# -- update: show both directions, then copy what the person chooses --------

COPY_TO_GSA = "helix-to-github"
COPY_TO_HELIX = "github-to-helix"
COPY_BOTH = "both"
COPY_NONE = "none"
COPY_CHOICES = (COPY_TO_GSA, COPY_TO_HELIX, COPY_BOTH, COPY_NONE)

COMMIT_LOG_FORMAT = "%h%x1f%an%x1f%aI%x1f%s"
MAX_COMMITS_SHOWN = 10
GSA_OPEN_PR_FIELDS = (
    "number,title,author,createdAt,updatedAt,isDraft,"
    "headRefName,headRefOid,baseRefName,isCrossRepository,url"
)
HELIX_OPEN_PR_FIELDS = (
    "number,title,isDraft,headRefName,headRefOid,baseRefName,isCrossRepository,"
    "reviewDecision,reviews,url"
)
# What `update` does with an open GSA mirror PR when copying to Helix.
SEND = "send"    # push it to Helix and open or update the Helix PR
MERGE = "merge"  # its Helix PR is approved on Helix: merge there, update GSA
WAIT = "wait"    # already on Helix; waiting for a Helix approval
FINISH = "finish"  # already merged on Helix: only update commercial GitHub


def format_when(iso):
    """ISO time -> 'Thu Dec 17 2026, 4:16 PM EST' in the local time zone."""
    try:
        moment = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return iso or "unknown time"
    local = moment.astimezone()
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local:%a %b} {local.day} {local.year}, {hour}:{local:%M %p %Z}"


def commit_log(repo, *rev_args):
    """Newest commits selected by rev_args (at most MAX_COMMITS_SHOWN) and the total."""
    code, out = git(["rev-list", "--count", *rev_args], cwd=repo.path, check=False)
    total = int(out) if code == 0 and out.isdigit() else 0
    code, out = git(
        ["log", f"-n{MAX_COMMITS_SHOWN}", f"--format={COMMIT_LOG_FORMAT}", *rev_args],
        cwd=repo.path,
        check=False,
    )
    commits = []
    for line in out.splitlines() if code == 0 else ():
        parts = line.split("\x1f")
        if len(parts) == 4:
            sha, author, when, subject = parts
            commits.append({"sha": sha, "author": author, "date": when, "subject": subject})
    return commits, total


def helix_approval(pr):
    """(approved, approvers, reason) for an open Helix PR.

    Only an approval of the current head commit counts, so new commits need a
    new Helix approval before they are merged. Uses `reviews` because gh's
    `latestReviews` does not report the reviewed commit.
    """
    if pr.get("isDraft"):
        return False, [], "is a draft"
    latest = {}
    for review in sorted(pr.get("reviews") or [], key=lambda r: r.get("submittedAt") or ""):
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[(review.get("author") or {}).get("login") or "unknown"] = review
    if pr.get("reviewDecision") == "CHANGES_REQUESTED" or any(
        r.get("state") == "CHANGES_REQUESTED" for r in latest.values()
    ):
        return False, [], "has changes requested"
    approvers, stale = [], []
    for login, review in sorted(latest.items()):
        if review.get("state") != "APPROVED":
            continue
        if ((review.get("commit") or {}).get("oid") or "") != pr.get("headRefOid"):
            stale.append(login)
            continue
        approvers.append({"login": login, "date": review.get("submittedAt")})
    if approvers:
        return True, approvers, ""
    if stale:
        return False, [], f"approval by {', '.join(stale)} predates the last push"
    return False, [], "not approved yet"


def _incoming_changes(repo, rows):
    incoming = []
    for row in rows:
        branch = row["branch"]
        helix_ref = f"refs/remotes/helix/{branch}"
        if row["state"] == GSA_BEHIND:
            commits, total = commit_log(repo, f"refs/remotes/origin/{branch}..{helix_ref}")
        elif row["state"] == NEW_ON_HELIX:
            commits, total = commit_log(repo, helix_ref, "--not", "--remotes=origin")
        else:
            continue
        incoming.append(
            {
                "branch": branch,
                "new_branch": row["state"] == NEW_ON_HELIX,
                "commits": commits,
                "total": total,
            }
        )
    return incoming


def _pr_entry(repo, pr, helix_default):
    base = pr.get("baseRefName") or ""
    base_ref = f"refs/remotes/helix/{base}"
    if not repo.rev_parse(base_ref):
        base_ref = f"refs/remotes/helix/{helix_default}" if helix_default else ""
    head_ref = f"refs/remotes/origin/{pr.get('headRefName')}"
    commits, total = [], 0
    if base_ref and not pr.get("isCrossRepository") and repo.rev_parse(head_ref):
        commits, total = commit_log(repo, head_ref, "--not", base_ref)
    return {
        "number": pr["number"],
        "title": pr.get("title") or "",
        "author": (pr.get("author") or {}).get("login") or "unknown",
        "opened": pr.get("createdAt"),
        "updated": pr.get("updatedAt"),
        "branch": pr.get("headRefName"),
        "base": base,
        "url": pr.get("url"),
        "head_oid": pr.get("headRefOid"),
        "commits": commits,
        "total": total,
    }


def _open_prs(repo, host, slug, fields):
    return gh_json(
        ["pr", "list", "--repo", slug, "--state", "open", "--limit", "100", "--json", fields],
        host=host,
        cwd=repo.path,
    )


def _helix_step(entry, helix_pr):
    """Decide SEND, MERGE or WAIT for a ready GSA PR and describe the Helix side."""
    if helix_pr is None:
        entry.update(action=SEND, detail=f"{plural(entry['total'], 'commit')}")
        return
    entry.update(
        helix_pr=helix_pr["number"],
        helix_url=helix_pr.get("url"),
        helix_head=helix_pr.get("headRefOid"),
    )
    if helix_pr.get("headRefOid") != entry["head_oid"]:
        entry.update(action=SEND, detail=f"new commits for Helix #{helix_pr['number']}")
        return
    approved, approvers, reason = helix_approval(helix_pr)
    entry["approvers"] = approvers
    if approved:
        names = ", ".join(a["login"] for a in approvers)
        entry.update(action=MERGE, detail=f"Helix #{helix_pr['number']} approved by {names}")
    else:
        entry.update(action=WAIT, detail=f"Helix #{helix_pr['number']} {reason}")


def _outgoing_changes(repo, rows):
    """Open GSA mirror PRs (with their Helix state) and GSA branches with no PR."""
    prs, error = _open_prs(repo, repo.config.dest_host, repo.gsa_slug, GSA_OPEN_PR_FIELDS)
    if error:
        return [], [], [], error
    helix_lookup = RemotePrClient(
        repo.config.source_host, repo.helix_slug, HELIX_OPEN_PR_FIELDS, repo.path
    )
    merged_lookup = repo.helix_prs()
    helix_default = repo.default_branch("helix")
    ready, not_ready = [], []
    for pr in sorted(prs, key=lambda p: p.get("number") or 0):
        entry = _pr_entry(repo, pr, helix_default)
        entry["approvers"] = []
        if pr.get("isDraft"):
            entry["reason"] = "draft"
            not_ready.append(entry)
        elif pr.get("isCrossRepository"):
            entry["reason"] = "from a fork"
            not_ready.append(entry)
        else:
            helix_prs, error = helix_lookup.list_same_repo(entry["branch"], "open")
            if error:
                return [], [], [], error
            if len(helix_prs) > 1:
                numbers = ", ".join(f"#{p['number']}" for p in helix_prs)
                entry["reason"] = f"{len(helix_prs)} open Helix PRs ({numbers})"
                not_ready.append(entry)
                continue
            helix_base, error = _resolve_promote_base(repo, pr, "")
            if error:
                return [], [], [], error
            entry["helix_base"] = helix_base
            if helix_prs and helix_prs[0].get("baseRefName") != helix_base:
                entry["reason"] = (
                    f"Helix #{helix_prs[0]['number']} targets "
                    f"{helix_prs[0].get('baseRefName')}, not {helix_base}"
                )
                not_ready.append(entry)
                continue
            if not helix_prs:
                merged, error = merged_lookup.list_same_repo(entry["branch"], "merged")
                if error:
                    return [], [], [], error
                done = [
                    m for m in merged
                    if m.get("headRefOid") == entry["head_oid"]
                    and m.get("baseRefName") == helix_base
                ]
                if done:
                    entry.update(
                        action=FINISH, helix_pr=done[0]["number"], helix_url=done[0].get("url"),
                        detail=f"Helix #{done[0]['number']} already merged",
                    )
                    ready.append(entry)
                    continue
            _helix_step(entry, helix_prs[0] if helix_prs else None)
            ready.append(entry)
    pr_branches = {pr.get("headRefName") for pr in prs}
    unproposed = []
    for row in rows:
        branch = row["branch"]
        if row["state"] not in (ONLY_ON_GSA, GSA_AHEAD) or branch in pr_branches:
            continue
        commits, total = commit_log(
            repo, f"refs/remotes/origin/{branch}", "--not", "--remotes=helix"
        )
        if total:
            unproposed.append({"branch": branch, "latest": commits[0], "total": total})
    return ready, not_ready, unproposed, None


BRANCH_PREFIXES = ("feature/", "feat/", "bugfix/", "fix/", "hotfix/")
ACTION_ORDER = (MERGE, SEND, FINISH, WAIT)
BRANCH_WIDTH = 28
TITLE_WIDTH = 40
SUBJECT_WIDTH = 50


def plural(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


def clip(text, width):
    text = text or ""
    return text if len(text) <= width else text[: width - 1] + "\u2026"


def short_branch(name):
    for prefix in BRANCH_PREFIXES:
        if name.startswith(prefix) and len(name) > len(prefix):
            name = name[len(prefix):]
            break
    return clip(name, BRANCH_WIDTH)


def short_when(iso):
    """ISO time -> 'Dec 17 4:16 PM' (local time; year only when not this year)."""
    try:
        moment = datetime.fromisoformat((iso or "").replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    hour = moment.strftime("%I").lstrip("0") or "12"
    year = "" if moment.year == datetime.now().year else f" {moment.year}"
    return f"{moment:%b} {moment.day}{year} {hour}:{moment:%M %p}"


def table(rows, indent="    "):
    """Log rows of strings with every column but the last padded to one width."""
    if not rows:
        return
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row, widths)] + [row[-1]]
        log((indent + "  ".join(cells)).rstrip())


def _log_commits(commits, total, indent="        "):
    for commit in commits:
        log(
            f"{indent}{commit['sha']}  {commit['author']}  "
            f"{short_when(commit['date'])}  {clip(commit['subject'], SUBJECT_WIDTH)}"
        )
    if total > len(commits):
        log(f"{indent}... and {total - len(commits)} older")


def _authors(commits):
    names = list(dict.fromkeys(c["author"] for c in commits))
    return ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")


def _commit_row(name, commits, total):
    latest = commits[0] if commits else {}
    return (
        name, plural(total, "commit"), _authors(commits), short_when(latest.get("date")),
        clip(latest.get("subject"), SUBJECT_WIDTH),
    )


def _pr_row(entry, action):
    return (
        action, f"#{entry['number']}", short_branch(entry["branch"] or ""),
        clip(entry["title"], TITLE_WIDTH), entry["author"],
        entry.get("detail") or entry.get("reason") or "",
    )


def _section(title, rows, details, verbose):
    if not rows:
        return
    log(f"  {title}")
    if not verbose:
        table(rows)
        return
    for row, (commits, total) in zip(rows, details):
        table([row])
        _log_commits(commits, total)


def _report_update_plan(repo, plan, verbose=False):
    name = repo.helix_slug.split("/")[-1]
    log(f"{name}   (Helix {repo.helix_slug} <-> GitHub {repo.gsa_slug})")
    incoming = plan["incoming"]
    rows = [
        _commit_row(
            short_branch(i["branch"]) + (" (new)" if i["new_branch"] else ""),
            i["commits"], i["total"],
        )
        for i in incoming
    ]
    details = [(i["commits"], i["total"]) for i in incoming]
    if plan["new_tags"]:
        tags = ", ".join(plan["new_tags"][:MAX_LISTED])
        more = len(plan["new_tags"]) - MAX_LISTED
        rows.append(("tags", f"{len(plan['new_tags'])} new", tags + (f" +{more}" if more > 0 else ""), "", ""))
        details.append(([], 0))
    _section("From Helix:", rows, details, verbose)

    entries = sorted(plan["ready"], key=lambda e: ACTION_ORDER.index(e["action"]))
    rows = [_pr_row(e, e["action"]) for e in entries]
    rows += [_pr_row(e, "skip") for e in plan["not_ready"]]
    details = [(e["commits"], e["total"]) for e in entries + plan["not_ready"]]
    _section("To Helix:", rows, details, verbose)

    shown = plan["unproposed"][:MAX_LISTED]
    rows = [_commit_row(short_branch(i["branch"]), [i["latest"]], i["total"]) for i in shown]
    if len(plan["unproposed"]) > MAX_LISTED:
        rows.append((f"+{len(plan['unproposed']) - MAX_LISTED} more", "", "", "", ""))
    if rows:
        log("  GitHub branches with no PR (not sent):")
        table(rows)
    if plan["diverged"]:
        log("  Changed on both sides (not copied):")
        table([(short_branch(row["branch"]), describe(row)) for row in plan["diverged"]])
    if not any(plan[key] for key in ("incoming", "new_tags", "ready", "not_ready",
                                     "unproposed", "diverged")):
        log("  In sync.")


def _plan_update(repo, args, record):
    """Fetch both sides and describe what each direction would copy, or None."""
    try:
        if not _prepare_sync_repo(repo, args, record):
            return None
        if not repo.has_helix_refs():
            record["problems"].append("no Helix refs locally; nothing was compared")
            log(f"    {record['problems'][-1]}")
            return None
        rows = repo.compare()
        tag_rows = repo.compare_tags()
        ready, not_ready, unproposed, error = _outgoing_changes(repo, rows)
        if error:
            log(f"    could not list PRs on {repo.gsa_slug}: {error}")
            record["problems"].append(error)
        plan = {
            "rows": rows,
            "tag_rows": tag_rows,
            "incoming": _incoming_changes(repo, rows),
            "new_tags": [r["tag"] for r in tag_rows if r["state"] == NEW_ON_HELIX],
            "ready": ready,
            "not_ready": not_ready,
            "unproposed": unproposed,
            "diverged": [r for r in rows if r["state"] == DIVERGED],
        }
    except GitError as error:
        log(f"    FAILED: {error}")
        record["problems"].append(str(error))
        return None
    _report_update_plan(repo, plan, args.verbose)
    record.update({key: value for key, value in plan.items() if key not in ("rows", "tag_rows")})
    return plan


def _interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask(prompt):
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def _helix_work(plans):
    entries = [e for _, p in plans for e in p["ready"]]
    return (
        sum(1 for e in entries if e["action"] == SEND),
        sum(1 for e in entries if e["action"] == MERGE),
        sum(1 for e in entries if e["action"] == FINISH),
    )


def _helix_work_text(send_count, merge_count, finish_count):
    parts = []
    if send_count:
        parts.append(f"send {send_count} PR(s) to Helix for review")
    if merge_count:
        parts.append(f"merge {merge_count} PR(s) approved on Helix")
    if finish_count:
        parts.append(f"update commercial GitHub for {finish_count} PR(s) already merged on Helix")
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return "".join(parts)


def _ask_direction(config, branch_count, commit_count, helix_text):
    gsa = f"commercial GitHub ({config.dest_host}/{config.dest_org})"
    helix = f"Helix ({config.source_host})"
    options = []
    if branch_count:
        options.append((COPY_TO_GSA, (
            f"Copy {helix} -> {gsa}: {branch_count} branch(es), {commit_count} commit(s) "
            "listed above"
        )))
    if helix_text:
        options.append((COPY_TO_HELIX, f"Copy {gsa} -> {helix}: {helix_text}, as listed above"))
    if branch_count and helix_text:
        options.append((COPY_BOTH, "Both of the above"))
    options.append((COPY_NONE, "Nothing. Change nothing on Helix or commercial GitHub."))
    log("")
    log("What do you want to copy?")
    for index, (_, text) in enumerate(options, 1):
        log(f"  {index}) {text}")
    while True:
        answer = _ask(f"Type a number (1-{len(options)}): ")
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        if not answer:
            return COPY_NONE
        log("Type one of the numbers above.")


def _choose_direction(args, config, plans):
    branch_count = sum(
        len(p["incoming"]) + (1 if p["new_tags"] else 0) for _, p in plans
    )
    commit_count = sum(i["total"] for _, p in plans for i in p["incoming"])
    helix_text = _helix_work_text(*_helix_work(plans))
    if args.copy:
        choice = args.copy
    elif not (branch_count or helix_text):
        return COPY_NONE
    elif _interactive() and not args.json:
        return _ask_direction(config, branch_count, commit_count, helix_text)
    else:
        # Unattended runs (cron) keep the old safe default: Helix -> GitHub only.
        choice = COPY_TO_GSA
    if choice in (COPY_TO_HELIX, COPY_BOTH) and helix_text and not args.yes:
        if not (_interactive() and not args.json):
            log("Nothing goes to Helix: pass --yes to do it without asking.")
            return COPY_TO_GSA if choice == COPY_BOTH else COPY_NONE
        answer = _ask(f"{helix_text[0].upper()}{helix_text[1:]}, as listed above? [y/N] ")
        if answer.lower() not in ("y", "yes"):
            log("Nothing will go to Helix.")
            return COPY_TO_GSA if choice == COPY_BOTH else COPY_NONE
    return choice


def _quietly(args, action, *action_args):
    """Run action with its progress output held back; print it only on failure.

    With -v or --json the output is shown as it happens and also returned.
    """
    shown = args.verbose or JSON_MODE
    buffer = _Tee(sys.stdout) if shown else io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            result = action(*action_args)
    except BaseException:
        if not shown:
            sys.stdout.write(buffer.getvalue())
        raise
    return result, buffer.getvalue(), shown


class _Tee(io.StringIO):
    def __init__(self, stream):
        super().__init__()
        self.stream = stream

    def write(self, text):
        self.stream.write(text)
        return super().write(text)


def _warnings(output):
    """Warning and note lines from held-back output, which success must not hide."""
    lines = (line.strip() for line in output.splitlines())
    return [line for line in lines if line.startswith(("warning:", "note:"))]


def _failure(output, fallback, shown=False):
    """Print held-back output; return its last line as the short reason."""
    if output and not shown:
        sys.stdout.write(output)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else fallback


def _copy_helix_to_gsa(repo, plan, args, record):
    ok = _forward_sync_refs(repo, plan["rows"], plan["tag_rows"], args.dry_run, record)
    if ok:
        moved, notes = repo.fast_forward_tracking_branches(dry_run=args.dry_run)
        record["local_fast_forwarded"] = moved
        record["local_notes"] = notes
        for note in notes:
            log(f"    note: {note}")
    return ok


def _shared_args(args, entry):
    return dict(vars(args), json=False, only=[], repo_specs=[], gsa_pr=entry["number"])


def _send_pr(repo, config, args, entry):
    promote_args = argparse.Namespace(
        **_shared_args(args, entry), base="", title=None, body=None, draft=False,
        expected_head=entry["head_oid"],
    )
    code, output, shown = _quietly(args, run_promote, promote_args, config, [repo])
    if code != 0:
        return False, _failure(output, "promote failed", shown), []
    helix_prs, _ = repo.helix_prs().list_same_repo(entry["branch"], "open")
    return True, f"Helix #{helix_prs[0]['number']}" if helix_prs else "", _warnings(output)


def _land_pr(repo, config, args, entry, **expected):
    land_args = argparse.Namespace(
        **_shared_args(args, entry), helix_pr=entry["helix_pr"],
        expected_helix_base=entry["helix_base"], **expected,
    )
    code, output, shown = _quietly(args, run_land, land_args, config, [repo])
    if code != 0:
        return False, _failure(output, "land failed", shown), []
    return True, None, _warnings(output)


def _ship_pr(repo, config, args, entry):
    """Send one GSA PR to Helix, merge it there, or finish it.

    Returns (ok, status, detail, warnings).
    """
    action = entry["action"]
    if args.dry_run:
        return True, f"would {action}", entry.get("detail") or "", []
    if action == SEND:
        ok, detail, warnings = _send_pr(repo, config, args, entry)
        return ok, "sent" if ok else "FAILED", detail, warnings
    expected = {"expected_helix_head": entry["helix_head"]} if action == MERGE else {}
    ok, error, warnings = _land_pr(repo, config, args, entry, **expected)
    if not ok:
        return False, "FAILED", error, []
    if action == MERGE:
        names = ", ".join(a["login"] for a in entry["approvers"])
        detail = f"Helix #{entry['helix_pr']} ({args.strategy}), approved by {names}"
        return True, "merged", detail, warnings
    return True, "updated", f"Helix #{entry['helix_pr']} was already merged", warnings


def _log_summary(args, results, records):
    log("")
    when = format_when(datetime.now(timezone.utc).isoformat())
    log(f"Summary{' (dry run)' if args.dry_run else ''}   {when}")
    by_repo = {}
    for name, *row in results:
        by_repo.setdefault(name, []).append(tuple(row))
    for record in records:
        for problem in record["problems"]:
            by_repo.setdefault(record["name"], []).append(("FAILED", "", "", problem))
    if not by_repo:
        log("  Nothing was copied.")
        return
    rows = [row for rows in by_repo.values() for row in rows]
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    for name, repo_rows in by_repo.items():
        log(f"  {name}")
        for row in repo_rows:
            cells = [cell.ljust(width) for cell, width in zip(row, widths)] + [row[3]]
            log(("    " + "  ".join(cells)).rstrip())


def run_update(args, config, repos):
    """Show what differs in each direction, then copy only what the person picks."""
    if not args.no_fetch and not args.skip_preflight:
        problem = preflight_helix(repos[0])
        if problem:
            die(problem)
    records, plans = [], []
    short_names = [repo.helix_slug.split("/")[-1] for repo in repos]
    for repo, short in zip(repos, short_names):
        record = {
            "repo": repo.dest_name,
            "name": short if short_names.count(short) == 1 else repo.helix_slug,
            "path": str(repo.path), "problems": [],
        }
        records.append(record)
        plan = _plan_update(repo, args, record)
        if plan is not None:
            plans.append((repo, plan, record))

    choice = _choose_direction(args, config, [(r, p) for r, p, _ in plans])
    if args.no_fetch and choice in (COPY_TO_HELIX, COPY_BOTH):
        die("sending PRs to Helix cannot use --no-fetch; nothing was copied")
    to_helix = choice in (COPY_TO_HELIX, COPY_BOTH)
    results = []
    failures = sum(1 for record in records if record["problems"])
    for repo, plan, record in plans:
        name = record["name"]
        if choice in (COPY_TO_GSA, COPY_BOTH):
            problems_before = len(record["problems"])
            ok, output, shown = _quietly(args, _copy_helix_to_gsa, repo, plan, args, record)
            verb = "would copy" if args.dry_run else "copied"
            if not ok:
                failures += 1
                reason = _failure(output, "copy failed", shown)
                if len(record["problems"]) == problems_before:
                    results.append((name, "FAILED", "from Helix", "", reason))
            pushed = set(record.get("pushed") or [])
            for item in plan["incoming"]:
                if item["branch"] in pushed:
                    results.append((
                        name, verb, short_branch(item["branch"]),
                        plural(item["total"], "commit"), f"by {_authors(item['commits'])}",
                    ))
            if record.get("tags_pushed"):
                results.append((name, verb, "tags", f"{len(record['tags_pushed'])} new", ""))
        elif not args.dry_run:
            # Local clones still follow their upstream when nothing is copied.
            _, record["local_notes"] = repo.fast_forward_tracking_branches()
        for note in record.get("local_notes") or []:
            results.append((name, "note", "local", "", note))
        ordered = sorted(plan["ready"], key=lambda e: ACTION_ORDER.index(e["action"]))
        for entry in ordered + plan["not_ready"]:
            subject = clip(entry["title"], TITLE_WIDTH)
            if not to_helix or entry.get("action") in (None, WAIT):
                if to_helix:
                    status = "waiting" if entry.get("action") == WAIT else "skipped"
                    detail = entry.get("detail") or entry.get("reason") or ""
                    results.append((name, status, f"#{entry['number']}", subject, detail))
                continue
            ok, status, detail, warnings = _ship_pr(repo, config, args, entry)
            record.setdefault("sent_to_helix", []).append(
                {"pr": entry["number"], "status": status, "detail": detail, "warnings": warnings}
            )
            results.append((name, status, f"#{entry['number']}", subject, detail))
            results.extend((name, "note", f"#{entry['number']}", "", w) for w in warnings)
            failures += int(not ok)
        for row in plan["diverged"]:
            results.append((name, "conflict", short_branch(row["branch"]), "", describe(row)))

    _log_summary(args, results, records)
    diverged = sum(len(p["diverged"]) for _, p, _ in plans)
    if args.json:
        print(json.dumps(records, indent=2))
    return 1 if failures or diverged else 0


def _repo_from_cwd(config):
    """Clone directory name when the shell is inside <into>/<name>, else None."""
    try:
        relative = Path.cwd().resolve().relative_to(config.into.resolve())
    except (OSError, ValueError):
        return None
    return relative.parts[0] if relative.parts else None


def _current_branch(repo):
    try:
        Path.cwd().resolve().relative_to(repo.path.resolve())
    except (OSError, ValueError):
        return None
    code, out = git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=Path.cwd(), check=False)
    return out if code == 0 and out else None


def add_common_arguments(parser):
    parser.add_argument("repo_specs", nargs="*", metavar="REPO")
    parser.add_argument("--repos-file")
    parser.add_argument(
        "--repo",
        dest="only",
        action="append",
        default=[],
        help="limit to this repository (repeatable)",
    )
    parser.add_argument(
        "--into",
        default=os.environ.get("HELIX_MIRROR_INTO")
        or os.environ.get("FALCON_CLONES", "~/falcon"),
    )
    parser.add_argument(
        "--source-host", default=os.environ.get("HELIX_HOST", "github.helix.gsa.gov")
    )
    parser.add_argument("--source-org", default=os.environ.get("HELIX_ORG", ""))
    parser.add_argument(
        "--dest-host", default=os.environ.get("GITHUB_DEST_HOST", "github.com")
    )
    parser.add_argument("--dest-org", default=os.environ.get("GITHUB_DEST_ORG", "GSA"))
    parser.add_argument("--dest-prefix", default="")
    parser.add_argument("--protocol", choices=("https", "ssh"), default="https")
    parser.add_argument("--no-fetch", action="store_true", help="use cached refs only")
    parser.add_argument("--skip-preflight", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true", help="print machine-readable results")
    parser.add_argument("-v", "--verbose", action="store_true")


def _add_subparser(sub, name, help_text):
    command_parser = sub.add_parser(name, help=help_text)
    add_common_arguments(command_parser)
    return command_parser


def _configure_pr_subparsers(sub):
    push = _add_subparser(
        sub, "push", "fast-forward a branch on Helix, GSA and locally, optionally with a PR"
    )
    push.add_argument(
        "--branch", default="",
        help="branch to send upstream (default: the branch checked out in the current clone)",
    )
    push.add_argument("--pr", action="store_true", help="open a pull request on Helix")
    push.add_argument("--base", default="", help="PR base branch (default: Helix HEAD)")
    push.add_argument("--title", default="")
    push.add_argument("--body", default="")

    promote = _add_subparser(
        sub, "promote", "send an open GSA mirror PR to Helix without a local branch"
    )
    promote.add_argument(
        "--gsa-pr", "--pr", dest="gsa_pr", type=int, required=True,
        help="PR number on the GSA mirror",
    )
    promote.add_argument("--base", default="", help="Helix base branch override")
    promote.add_argument("--title", default=None, help="Helix PR title override")
    promote.add_argument("--body", default=None, help="Helix PR body override")
    promote.add_argument("--draft", action="store_true", help="open Helix PR as draft")

    land = _add_subparser(
        sub, "land", "merge a Helix PR, fast-forward GSA, and reconcile the GSA mirror PR"
    )
    land.add_argument("--gsa-pr", type=int, default=0, help="PR number on the GSA mirror")
    land.add_argument(
        "--helix-pr", type=int, default=0,
        help="PR number on Helix (auto-detected from --gsa-pr when omitted)",
    )
    _add_merge_strategy(land)

    update = _add_subparser(
        sub, "update", "show what differs in each direction, then copy what you choose"
    )
    update.add_argument(
        "--copy", choices=COPY_CHOICES, default="",
        help="skip the question and copy this way (unattended default: helix-to-github)",
    )
    update.add_argument(
        "--yes", "-y", action="store_true",
        help="send PRs to Helix and merge Helix-approved PRs without asking to confirm",
    )
    _add_merge_strategy(update)


def _add_merge_strategy(parser):
    strategy = parser.add_mutually_exclusive_group()
    for name, desc in (
        ("merge", "merge with a merge commit on Helix (default)"),
        ("squash", "squash and merge on Helix"),
        ("rebase", "rebase and merge on Helix"),
    ):
        strategy.add_argument(
            f"--{name}", dest="strategy", action="store_const", const=name, help=desc
        )
    parser.set_defaults(strategy="merge")


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_subparser(sub, "status", "report divergence; changes nothing")
    _add_subparser(sub, "pull", "fast-forward GSA branches from Helix")
    _configure_pr_subparsers(sub)
    return parser


COMMAND_RUNNERS = {
    "status": lambda args, config, repos: run_sync(args, config, repos, do_push=False),
    "pull": lambda args, config, repos: run_sync(args, config, repos, do_push=True),
    "push": run_push,
    "promote": run_promote,
    "land": run_land,
    "update": run_update,
}

# Commands that act on one repository default to the clone the shell is in.
SINGLE_REPO_COMMANDS = ("push", "promote", "land")


def main(argv=None):
    global JSON_MODE
    args = build_parser().parse_args(argv)
    JSON_MODE = args.json
    config = Config.from_args(args)
    if args.command in SINGLE_REPO_COMMANDS and not (args.only or args.repo_specs):
        here = _repo_from_cwd(config)
        if here:
            args.only = [here]
    try:
        repos = build_repos(args, config)
    except ValueError as error:
        die(str(error))

    handle = lock(config.into)
    try:
        if args.command != "update" or args.verbose:
            log(f"source      : {config.source_host}")
            log(f"destination : {config.dest_host}/{config.dest_org}")
            log(f"clones      : {config.into}")
        if args.dry_run:
            log("mode        : DRY RUN")
        return COMMAND_RUNNERS[args.command](args, config, repos)
    finally:
        handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
