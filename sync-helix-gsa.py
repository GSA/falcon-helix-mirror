#!/usr/bin/env python3
"""Keep working clones that carry both the Helix and the GSA GitHub remote.

One checkout per repository under --into, with two remotes:

    origin  https://github.com/<DEST_ORG>/<repo>.git     (GSA mirror)
    helix   https://<SOURCE_HOST>/<SOURCE_ORG>/<repo>.git (upstream)

That single clone is enough to pull continuously, to patch, to fork a branch
and to open a pull request on either side.

Commands
    status   fetch both remotes and report per-branch divergence (read-only)
    pull     fast-forward GSA branches from Helix; never force, never merge
    push     bring a branch (local or GSA-only) to the same commit on Helix,
             GSA and the local clone; optionally open a Helix PR
    promote  send an open GSA mirror PR straight to Helix (no local branch)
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
from dataclasses import dataclass
import fcntl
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
    branch = args.branch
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
            branch=args.branch, base=args.base, title=args.title, body=args.body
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
        return session.finish(0)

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
    return session.finish(0)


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
                    f"    origin/{gsa_base} contains GSA PR #{gsa_num}; "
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
                    f"    origin/{gsa_base} contains aligned GSA PR #{gsa_num}; "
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
        "--branch", required=True, help="branch to send upstream (local or GSA-only)"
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
    strategy = land.add_mutually_exclusive_group()
    for name, desc in (
        ("merge", "merge with a merge commit on Helix (default)"),
        ("squash", "squash and merge on Helix"),
        ("rebase", "rebase and merge on Helix"),
    ):
        strategy.add_argument(
            f"--{name}", dest="strategy", action="store_const", const=name, help=desc
        )
    land.set_defaults(strategy="merge")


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
}


def main(argv=None):
    global JSON_MODE
    args = build_parser().parse_args(argv)
    JSON_MODE = args.json
    config = Config.from_args(args)
    try:
        repos = build_repos(args, config)
    except ValueError as error:
        die(str(error))

    handle = lock(config.into)
    try:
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
