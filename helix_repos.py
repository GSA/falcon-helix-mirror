#!/usr/bin/env python3
"""Discover Helix repositories, sync existing GSA mirrors, and configure mirror teams/guards.

Commands
    discover       list Helix organizations and repositories your account can see, ask
                   which org(s) and repo(s) to sync (when interactive), and write the
                   repos file with stable destination names
    plan           check each selected destination on github.com is private; in default
                   sync mode, missing/hidden mirrors are reported as needing team access
                   instead of being created. Pass --create when planning new mirrors.
    check-admin    verify the github.com user is an active member of the admins team
                   (default falcon-admins) or an owner of the destination org
    attach-teams   (admins) attach the admins team (admin) and devs team (push) to the
                   --repo mirrors you name, or --all mirrors in your repos file that
                   you administer
    request-access record destinations you cannot see and print/file instructions to
                   request team access (or mirror creation for brand-new Helix repos)
    protect        (admins) guard every branch of --repo or --all administered mirrors
                   against PR merges on github.com with a repository ruleset

Repos file format (one per line, written by `discover`):
    source-org/repo=falcon-repo     synced
    # source-org/repo=falcon-repo   excluded: never synced unless uncommented

Destination names are "<prefix><repo>". When the same repository name exists
under more than one selected Helix owner, every new one gets "<prefix><owner>-<repo>".
Names already in the file never change.

Every mirror records the Helix repository it was made from in the ref
refs/helix-mirror/source/<host>/<owner>/<repo>. `plan` refuses (SOURCE MISMATCH)
to treat a destination as the mirror of a different Helix repository.
"""

import argparse
from dataclasses import dataclass
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

NAME = r"[A-Za-z0-9._-]+"
SOURCE_REF_PREFIX = "refs/helix-mirror/source/"
DEFAULT_SOURCE_HOST = "github.helix.gsa.gov"
DEFAULT_DEST_HOST = "github.com"
DEFAULT_DEST_ORG = "GSA"
DEFAULT_PREFIX = "falcon-"
DEFAULT_DEVS_TEAM = "falcon-devs"
DEFAULT_ADMINS_TEAM = "falcon-admins"
DEFAULT_ACCESS_REPO = "GSA/falcon-helix-mirror"
MERGE_GUARD_RULESET = "helix-mirror-merge-guard"
LEGACY_RULESET_NAMES = ("helix-mirror-read-only",)
# GitHub's built-in repository role ids for ruleset bypass actors: maintain, write, admin.
PUSH_ROLE_IDS = (2, 4, 5)

SPEC_RE = re.compile(rf"^\s*(#\s*)?({NAME})/({NAME})=({NAME})\s*$")
FILE_HEADER = """\
# Helix -> github.com/{dest_org} private mirrors, maintained by helix-mirror.
# Comment out a line (put "# " in front) to skip syncing that repository.
# Uncomment a line to include it. Do not rename destinations once mirrored.
"""


class SpecEntry(NamedTuple):
    org: str
    repo: str
    dest: str
    excluded: bool

    @property
    def spec(self):
        return f"{self.org}/{self.repo}={self.dest}"


@dataclass(frozen=True)
class MirrorTarget:
    host: str
    org: str
    prefix: str = ""
    source_host: str = ""
    devs_team: str = DEFAULT_DEVS_TEAM
    admins_team: str = DEFAULT_ADMINS_TEAM

    @classmethod
    def from_args(cls, args):
        return cls(
            host=args.dest_host,
            org=args.dest_org,
            prefix=args.prefix,
            source_host=args.source_host,
            devs_team=args.devs_team,
            admins_team=args.admins_team,
        )


def log(message):
    print(message, file=sys.stderr, flush=True)


def last_error_line(err, default="request failed"):
    return err.splitlines()[-1] if err else default


def run(command, env_host=None):
    env = dict(os.environ)
    # Never block on a credential prompt (e.g. git ls-remote of a repo you cannot see).
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env_host:
        env["GH_HOST"] = env_host
    completed = subprocess.run(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    return completed.returncode, completed.stdout, completed.stderr.strip()


def read_specs(path):
    """Return [SpecEntry(src_org, src_repo, dest, excluded)] for every spec line."""
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = SPEC_RE.match(line)
        if not match:
            continue
        spec = line.strip().lstrip("#").strip()
        dest = spec.split("=", 1)[1]
        entries.append(SpecEntry(match.group(2), match.group(3), dest, bool(match.group(1))))
    return entries


def source_id(host, org, repo):
    """Identity of a Helix repository, as recorded on its mirror (case-insensitive)."""
    return f"{host}/{org}/{repo}".lower()


def source_ref(host, org, repo):
    return SOURCE_REF_PREFIX + source_id(host, org, repo)


def qualified_name(prefix, org, repo):
    return f"{prefix}{org}-{repo}"


def parse_recorded_sources(ls_remote_output):
    """Source ids recorded on a mirror, from `git ls-remote` output."""
    found = set()
    for line in ls_remote_output.splitlines():
        _, _, ref = line.partition("\t")
        if ref.startswith(SOURCE_REF_PREFIX):
            found.add(ref[len(SOURCE_REF_PREFIX):])
    return found


def mismatch_message(dest_org, dest, recorded, source, prefix):
    _, org, repo = source
    return (
        f"SOURCE MISMATCH: {dest_org}/{dest} is the mirror of {', '.join(sorted(recorded))}, "
        f"not of {source_id(*source)}; nothing will be synced into it. Change this repository's "
        f"destination in the repos file to an unused name such as {qualified_name(prefix, org, repo)}"
    )


def _choose_unused_dest(base, used):
    dest, suffix = base, 2
    while dest.lower() in used:
        dest, suffix = f"{base}-{suffix}", suffix + 1
    used.add(dest.lower())
    return dest


def assign_names(existing, discovered, prefix):
    """Return [(org, repo, dest)] for discovered repos not yet in the file.

    existing:   [(org, repo, dest, excluded)] from the repos file
    discovered: [(org, repo)] from Helix
    """
    known = {(o.lower(), r.lower()) for o, r, _, _ in existing}
    used = {d.lower() for _, _, d, _ in existing}
    owners_by_name = {}
    for org, repo in [(o, r) for o, r, _, _ in existing] + list(discovered):
        owners_by_name.setdefault(repo.lower(), set()).add(org.lower())

    planned = []
    for org, repo in sorted(discovered, key=lambda e: (e[0].lower(), e[1].lower())):
        key = (org.lower(), repo.lower())
        if key in known:
            continue
        known.add(key)
        multi_owner = len(owners_by_name[repo.lower()]) > 1
        base = qualified_name(prefix, org, repo) if multi_owner else f"{prefix}{repo}"
        planned.append((org, repo, _choose_unused_dest(base, used)))
    return planned


def has_branches(host, org, repo):
    code, out, _ = run(["git", "ls-remote", "--heads", f"https://{host}/{org}/{repo}.git"])
    return code == 0 and "refs/heads/" in out


def discover_helix(source_host):
    """Return ([(org, repo)], skipped_empty) for every repo the user can see."""
    code, out, err = run(
        [
            "gh", "api", "--paginate",
            "user/repos?per_page=100&affiliation=owner,collaborator,organization_member",
            "--jq", '.[] | [.owner.login, .name, (.size | tostring)] | @tsv',
        ],
        env_host=source_host,
    )
    if code != 0:
        raise SystemExit(
            f"ERROR: could not list repositories on {source_host}: {err}\n"
            f"Run: gh auth login --hostname {source_host} --git-protocol https"
        )
    repos, empty = [], []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        org, repo, size = parts
        # GitHub updates size late, and very small repositories can report 0.
        if size == "0" and not has_branches(source_host, org, repo):
            empty.append(f"{org}/{repo}")
        else:
            repos.append((org, repo))
    return repos, empty


def append_specs(path, planned, dest_org):
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    with path.open("a", encoding="utf-8") as handle:
        if new_file:
            handle.write(FILE_HEADER.format(dest_org=dest_org))
        for item in planned:
            org, repo, dest = item[:3]
            excluded = bool(item[3]) if len(item) > 3 else False
            prefix = "# " if excluded else ""
            handle.write(f"{prefix}{org}/{repo}={dest}\n")


def write_specs(path, entries, dest_org):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write(FILE_HEADER.format(dest_org=dest_org))
        for entry in entries:
            prefix = "# " if entry.excluded else ""
            handle.write(f"{prefix}{entry.org}/{entry.repo}={entry.dest}\n")


def entry_aliases(entry, dest_org):
    return {
        entry.dest.lower(),
        entry.repo.lower(),
        f"{entry.org}/{entry.repo}".lower(),
        f"{dest_org}/{entry.dest}".lower(),
    }


def filter_entries_by_repo(entries, dest_org, wanted_repos, path):
    """Return active entries matching wanted_repos, or exit with a clear reason."""
    if not wanted_repos:
        return [e for e in entries if not e.excluded]
    matched_active = []
    for wanted in wanted_repos:
        needle = wanted.strip().lower()
        hits = [e for e in entries if needle in entry_aliases(e, dest_org)]
        if not hits:
            raise SystemExit(
                f"ERROR: repository {wanted!r} is not in {path}; run ./install.sh to add it"
            )
        active_hits = [e for e in hits if not e.excluded]
        if not active_hits:
            raise SystemExit(
                f"ERROR: repository {wanted!r} is commented out in {path}; "
                "remove the leading '# ' to sync it"
            )
        for hit in active_hits:
            if hit not in matched_active:
                matched_active.append(hit)
    return matched_active


def parse_selection(answer, candidates):
    """Parse an interactive selection against [(label, keys_set, value), ...].

    Supports 'all', 'none', 1-based numbers, ranges like '2-5', and names.
    """
    raw = answer.strip()
    if not raw:
        raise ValueError("enter a selection (or 'all' / 'none')")
    lowered = raw.lower()
    if lowered in ("all", "*"):
        return [value for _, _, value in candidates]
    if lowered == "none":
        return []
    tokens = [t.strip() for t in (raw.split(",") if "," in raw else raw.split()) if t.strip()]
    if not tokens:
        raise ValueError("enter a selection")
    chosen, seen = [], set()

    def add_index(idx):
        if idx < 1 or idx > len(candidates):
            raise ValueError(f"number {idx} is out of range (1..{len(candidates)})")
        if idx not in seen:
            seen.add(idx)
            chosen.append(candidates[idx - 1][2])

    for token in tokens:
        if re.fullmatch(r"\d+", token):
            add_index(int(token))
        elif re.fullmatch(r"\d+-\d+", token):
            start_s, end_s = token.split("-", 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"invalid range {token!r}")
            for idx in range(start, end + 1):
                add_index(idx)
        else:
            needle = token.lower()
            matches = [i + 1 for i, (_, keys, _) in enumerate(candidates) if needle in keys]
            if not matches:
                raise ValueError(f"unknown selection {token!r}")
            for idx in matches:
                add_index(idx)
    return chosen


def _prompt_choice(prompt, candidates, default_text=None):
    while True:
        try:
            answer = input(prompt)
        except EOFError as error:
            raise SystemExit("ERROR: selection cancelled") from error
        if not answer.strip() and default_text is not None:
            answer = default_text
        try:
            return parse_selection(answer, candidates)
        except ValueError as error:
            log(f"  {error}")


def _verify_repo_metadata(dest_host, dest_org, dest):
    """Return ("exists"|"new", None) or (None, problem)."""
    code, out, err = run(
        [
            "gh", "api", f"repos/{dest_org}/{dest}",
            "--jq", "[.full_name, .visibility, (.has_pages|tostring)] | @tsv",
        ],
        env_host=dest_host,
    )
    if code != 0:
        if "Not Found" in err or "404" in err:
            return "new", None
        return None, f"cannot read {dest_org}/{dest}: {err}"
    full_name, visibility, pages = (out.rstrip("\n").split("\t") + [""] * 3)[:3]
    if full_name.lower() != f"{dest_org}/{dest}".lower():
        return None, f"{dest_org}/{dest} redirects to {full_name}"
    if visibility != "private":
        return None, f"{dest_org}/{dest} is {visibility}, NOT private; fix it now"
    if pages != "false":
        return None, f"{dest_org}/{dest} has GitHub Pages enabled"
    return "exists", None


def _inspect_destination_refs(dest_host, dest_org, dest, source, prefix):
    """Return ("mirrored"|"empty", None) or (None, problem)."""
    code, refs, err = run(
        ["git", "ls-remote", f"https://{dest_host}/{dest_org}/{dest}.git",
         "refs/heads/*", "refs/tags/*", SOURCE_REF_PREFIX + "*"]
    )
    if code != 0:
        return None, f"cannot list refs of {dest_org}/{dest}: {err}"
    recorded = parse_recorded_sources(refs)
    if source and recorded and source_id(*source) not in recorded:
        return None, mismatch_message(dest_org, dest, recorded, source, prefix)
    has_content = any(
        line.partition("\t")[2].startswith(("refs/heads/", "refs/tags/"))
        for line in refs.splitlines()
    )
    return ("mirrored" if has_content else "empty"), None


def check_destination(dest_host, dest_org, dest, source=None, prefix=""):
    """Return ("new"|"empty"|"mirrored", None) or (None, problem).

    source is (host, org, repo) of the Helix repository this destination is meant
    to mirror. A destination that records a different source is refused.
    """
    status, problem = _verify_repo_metadata(dest_host, dest_org, dest)
    if problem or status == "new":
        return status, problem
    return _inspect_destination_refs(dest_host, dest_org, dest, source, prefix)


def recorded_sources(dest_host, dest_org, dest):
    """Return the source ids recorded on a destination, or None when it cannot be read."""
    code, out, _ = run(
        ["git", "ls-remote", f"https://{dest_host}/{dest_org}/{dest}.git", SOURCE_REF_PREFIX + "*"]
    )
    return parse_recorded_sources(out) if code == 0 else None


def no_access_path(args):
    if args.no_access_file:
        return Path(args.no_access_file).expanduser()
    return Path(args.repos_file).expanduser().parent / "no-access.txt"


def read_no_access(path):
    """Return {dest.lower(): "org/repo=dest"} from the no-access file."""
    return {entry.dest.lower(): entry.spec for entry in read_specs(path)}


def write_no_access(path, specs):
    if not specs:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Destinations that exist on github.com but your account cannot see.\n"
        "# helix-mirror skips them until access is granted, then drops them from here.\n"
        + "".join(f"{spec}\n" for spec in sorted(specs, key=str.lower)),
        encoding="utf-8",
    )


def gh_login(dest_host):
    code, out, err = run(["gh", "api", "user", "--jq", ".login"], env_host=dest_host)
    if code != 0 or not out.strip():
        raise SystemExit(f"ERROR: cannot read your {dest_host} login: {err}")
    return out.strip()


def access_message(login, dest_org, specs, known=None, devs_team=DEFAULT_DEVS_TEAM):
    known = known or {}
    lines = [
        f"ACCESS NEEDED: your github.com account ({login}) cannot see these {dest_org} mirrors:",
    ]
    for spec in specs:
        source, dest = spec.split("=", 1)
        line = f"  {dest_org}/{dest}   (Helix {source})"
        if dest.lower() in known:
            line += f"   mirror source: {', '.join(sorted(known[dest.lower()]))}"
        lines.append(line)
    lines += [
        f"Repository access is shared through the {dest_org} team '{devs_team}' (mirrors are not",
        f"created by default, to avoid creating stray repositories in github.com/{dest_org}):",
        f"  1. Make sure {login} is a member of the github.com/{dest_org} organization.",
        f"  2. Ask a Falcon admin or tech lead to add {login} to '{devs_team}' in GitHub:",
        f"       https://github.com/orgs/{dest_org}/teams/{devs_team}",
        "  3. If a repository above is brand-new on Helix and has no mirror yet, ask an admin to run:",
        "       ./install.sh --create-mirrors --repo <repo>",
        "When access is granted, run ./update.sh to clone and sync automatically.",
    ]
    return "\n".join(lines)


def file_access_request(dest_host, access_repo, login, body):
    """Open or update an access-request issue. Return (url, None) or (None, reason)."""
    code, out, err = run(["gh", "api", f"repos/{access_repo}", "--jq", ".visibility"], env_host=dest_host)
    if code != 0:
        return None, f"cannot read {access_repo}: {err}"
    if out.strip() != "private":
        # Repository names are internal; never post them somewhere public.
        return None, f"{access_repo} is not private, so repository names will not be posted there"
    title = f"helix-mirror access request: {login}"
    code, out, err = run(
        [
            "gh", "api", f"repos/{access_repo}/issues?state=open&creator={login}&per_page=100",
            "--jq", f'.[] | select(.title == "{title}") | .number',
        ],
        env_host=dest_host,
    )
    if code != 0:
        return None, f"cannot list issues in {access_repo}: {err}"
    existing = out.split()
    if existing:
        command = ["gh", "api", f"repos/{access_repo}/issues/{existing[0]}/comments", "-f", f"body={body}"]
    else:
        command = ["gh", "api", f"repos/{access_repo}/issues", "-f", f"title={title}", "-f", f"body={body}"]
    code, out, err = run(command + ["--jq", ".html_url"], env_host=dest_host)
    if code != 0:
        return None, f"cannot file the request in {access_repo}: {err}"
    return out.strip(), None


def split_known_sources(args, specs, recorded, no_access_file):
    """Look up the recorded source of destinations that are readable after all.

    Returns ({dest.lower(): sources}, specs still worth requesting). A destination
    that is the mirror of a different Helix repository is not requested: the
    caller is told to use an owner-qualified name instead, and it is dropped
    from the no-access file.
    """
    known, keep, dropped = {}, [], []
    for spec in specs:
        source, dest = spec.split("=", 1)
        org, repo = source.split("/", 1)
        sources = recorded_sources(args.dest_host, args.dest_org, dest)
        if sources:
            known[dest.lower()] = sources
            wanted = (args.source_host, org, repo)
            if source_id(*wanted) not in sources:
                log(mismatch_message(args.dest_org, dest, sources, wanted, args.prefix))
                dropped.append(dest.lower())
                continue
        keep.append(spec)
    if dropped:
        write_no_access(no_access_file, [s for d, s in recorded.items() if d not in dropped])
    if not keep:
        log("Nothing to request: no access is needed once the names above are changed.")
    return known, keep


def _emit_access_guidance(args, specs, recorded, path):
    known, specs = split_known_sources(args, specs, recorded, path)
    if not specs:
        return
    login = gh_login(args.dest_host)
    message = access_message(login, args.dest_org, specs, known, devs_team=args.devs_team)
    log(message)
    if args.access_repo:
        url, reason = file_access_request(args.dest_host, args.access_repo, login, message)
        if url:
            log(f"Access request filed: {url}")
        else:
            log(f"Could not file the request automatically ({reason}); send the text above to a teammate.")


def cmd_request_access(args):
    path = no_access_path(args)
    recorded = read_no_access(path)
    if args.conflicts:
        new = {entry.dest.lower(): entry.spec for entry in read_specs(Path(args.conflicts))}
        recorded.update(new)
        write_no_access(path, recorded.values())
        specs = sorted(new.values(), key=str.lower)
    else:
        specs = sorted(recorded.values(), key=str.lower)
    if not specs:
        log("Nothing to request: no repositories are waiting for access.")
        return 0
    _emit_access_guidance(args, specs, recorded, path)
    return 0


def is_mirror_admin(target, login):
    """Return (True, reason) when login is in admins_team or an org owner of dest_org."""
    if target.admins_team:
        code, out, _ = run(
            ["gh", "api", f"orgs/{target.org}/teams/{target.admins_team}/memberships/{login}",
             "--jq", ".state"],
            env_host=target.host,
        )
        if code == 0 and out.strip() == "active":
            return True, f"team {target.org}/{target.admins_team}"
    code, out, _ = run(
        ["gh", "api", f"orgs/{target.org}/memberships/{login}", "--jq", "[.role, .state] | @tsv"],
        env_host=target.host,
    )
    if code == 0:
        role, state = (out.rstrip("\n").split("\t") + ["", ""])[:2]
        if role == "admin" and state == "active":
            return True, f"{target.org} org owner"
    return False, None


def require_mirror_admin(target, login=None):
    """Verify caller has mirror-admin status; return (login, via) or exit."""
    login = login or gh_login(target.host)
    ok, via = is_mirror_admin(target, login)
    if ok:
        return login, via
    raise SystemExit(
        f"ERROR: {login} is not an active member of {target.org}/{target.admins_team} "
        f"or an owner of {target.org}.\n"
        f"Mirror creation and team configuration are restricted to Falcon admins and tech leads.\n"
        f"Ask an admin to add {login} in GitHub:\n"
        f"    https://github.com/orgs/{target.org}/teams/{target.admins_team}"
    )


def cmd_check_admin(args):
    target = MirrorTarget.from_args(args)
    login, via = require_mirror_admin(target)
    log(f"Admin verified: {login} ({via})")
    return 0


def list_admin_mirrors(dest_host, dest_org, prefix):
    """Return sorted names of private <dest_org>/<prefix>* repos the caller administers."""
    code, out, err = run(
        [
            "gh", "api", "--paginate",
            "user/repos?per_page=100&affiliation=owner,collaborator,organization_member",
            "--jq", '.[] | [.owner.login, .name, .visibility, (.permissions.admin|tostring)] | @tsv',
        ],
        env_host=dest_host,
    )
    if code != 0:
        raise SystemExit(f"ERROR: could not list your repositories on {dest_host}: {err}")
    names = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        owner, name, visibility, admin = parts
        if (owner.lower() == dest_org.lower() and name.lower().startswith(prefix.lower())
                and visibility == "private" and admin == "true"):
            names.add(name)
    return sorted(names, key=str.lower)


def require_repo_scope(args, verb):
    if not args.repo and not args.all:
        raise SystemExit(
            f"ERROR: say what to {verb}: --repo NAME (repeatable), or --all for every "
            "mirror in your repos file that you administer"
        )


def log_repo_list(dest_org, repos):
    log(f"Repositories ({len(repos)}):")
    for name in repos:
        log(f"  {dest_org}/{name}")


def confirm_action(prompt, verb):
    if not sys.stdin.isatty():
        raise SystemExit(f"ERROR: add --yes to {verb} without a prompt")
    if input(prompt).strip().lower() not in ("y", "yes"):
        log("Stopped. Nothing was changed.")
        return False
    return True


def select_admin_mirrors(args):
    """Repos named by --repo, or (--all) every repos-file mirror, that the caller administers."""
    admin = list_admin_mirrors(args.dest_host, args.dest_org, args.prefix)
    if args.repo:
        by_lower = {name.lower(): name for name in admin}
        entries = read_specs(Path(args.repos_file).expanduser())
        repos = []
        for wanted in args.repo:
            short = wanted.split("/")[-1]
            candidates = [short]
            for entry in entries:
                if wanted.lower() in entry_aliases(entry, args.dest_org):
                    candidates.insert(0, entry.dest)
            matched = next((by_lower[c.lower()] for c in candidates if c.lower() in by_lower), None)
            if matched:
                if matched not in repos:
                    repos.append(matched)
            else:
                log(f"  skip    {args.dest_org}/{short}: not a private {args.prefix}* repository you administer")
        return repos
    ours = {entry.dest.lower() for entry in read_specs(Path(args.repos_file).expanduser())
            if not entry.excluded}
    return [name for name in admin if name.lower() in ours]


def attach_repo_teams(target, repo):
    """Grant admins_team admin and devs_team push on <org>/<repo>."""
    pairs = []
    if target.admins_team:
        pairs.append((target.admins_team, "admin"))
    if target.devs_team:
        pairs.append((target.devs_team, "push"))
    for team_slug, permission in pairs:
        code, _, err = run(
            ["gh", "api", "-X", "PUT",
             f"orgs/{target.org}/teams/{team_slug}/repos/{target.org}/{repo}",
             "-f", f"permission={permission}"],
            env_host=target.host,
        )
        if code != 0:
            return f"team {team_slug} ({permission}): {last_error_line(err)}"
    return None


def cmd_attach_teams(args):
    require_repo_scope(args, "attach-teams")
    target = MirrorTarget.from_args(args)
    require_mirror_admin(target)
    repos = select_admin_mirrors(args)
    if not repos:
        log(f"Nothing to attach: you do not administer any matching private {target.org} mirror.")
        return 0 if args.all else 1
    if not args.yes:
        log_repo_list(target.org, repos)
        prompt = (
            f"Attach {target.admins_team} (admin) and {target.devs_team} (push) "
            f"to these {len(repos)} repositories? [y/N] "
        )
        if not confirm_action(prompt, "attach-teams"):
            return 1
    failed = 0
    for name in repos:
        problem = attach_repo_teams(target, name)
        if problem:
            failed += 1
            log(f"  FAIL    {target.org}/{name}: {problem}")
        else:
            log(f"  linked  {target.org}/{name} -> {target.admins_team} (admin), {target.devs_team} (push)")
    log(f"{len(repos) - failed} linked, {failed} failed")
    return 1 if failed else 0


def desired_ruleset():
    """Block accidental PR merges on github.com; Helix is the only source of truth for every branch.

    Teammates are trusted, so every role that can push bypasses the rule: their
    sync can still fast-forward from Helix, but merging a PR on github.com needs
    an explicit bypass instead of a plain click.
    """
    return {
        "name": MERGE_GUARD_RULESET,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
        "rules": [{"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}],
        "bypass_actors": [{"actor_id": role, "actor_type": "RepositoryRole", "bypass_mode": "always"}
                          for role in PUSH_ROLE_IDS],
    }


def ruleset_matches(current, wanted):
    def bypass(rs):
        return sorted((b.get("actor_type"), b.get("actor_id"), b.get("bypass_mode"))
                      for b in rs.get("bypass_actors") or [])
    want_ref = wanted["conditions"]["ref_name"]
    have_ref = (current.get("conditions") or {}).get("ref_name") or {}
    return (current.get("name") == wanted["name"]
            and current.get("target") == wanted["target"]
            and current.get("enforcement") == wanted["enforcement"]
            and sorted(have_ref.get("include") or []) == sorted(want_ref["include"])
            and sorted(have_ref.get("exclude") or []) == sorted(want_ref["exclude"])
            and sorted(r.get("type") for r in current.get("rules") or [])
            == sorted(r["type"] for r in wanted["rules"])
            and bypass(current) == bypass(wanted))


def _find_existing_ruleset_id(dest_host, dest_org, repo):
    names = ", ".join(json.dumps(n) for n in (MERGE_GUARD_RULESET, *LEGACY_RULESET_NAMES))
    code, out, err = run(
        ["gh", "api", f"repos/{dest_org}/{repo}/rulesets?includes_parents=false",
         "--jq", f'.[] | select(.name | IN({names})) | .id'],
        env_host=dest_host,
    )
    if code != 0:
        return None, f"cannot list rulesets ({last_error_line(err)}); nothing changed"
    ids = out.split()
    return (ids[0] if ids else None), None


def _ruleset_already_matches(dest_host, dest_org, repo, ruleset_id, wanted):
    code, out, err = run(["gh", "api", f"repos/{dest_org}/{repo}/rulesets/{ruleset_id}"], env_host=dest_host)
    if code != 0:
        return None, f"cannot read ruleset {ruleset_id} ({last_error_line(err)}); nothing changed"
    try:
        return ruleset_matches(json.loads(out), wanted), None
    except ValueError:
        return False, None


def _write_ruleset(dest_host, method, api_path, payload):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as body:
        json.dump(payload, body)
    try:
        code, _, err = run(["gh", "api", "-X", method, api_path, "--input", body.name], env_host=dest_host)
    finally:
        os.unlink(body.name)
    return (None if code == 0 else last_error_line(err))


def apply_read_only_ruleset(dest_host, dest_org, repo):
    """Return ("created"|"updated"|"already", None) or (None, problem)."""
    ruleset_id, problem = _find_existing_ruleset_id(dest_host, dest_org, repo)
    if problem:
        return None, problem
    wanted = desired_ruleset()
    if ruleset_id:
        matches, problem = _ruleset_already_matches(dest_host, dest_org, repo, ruleset_id, wanted)
        if problem:
            return None, problem
        if matches:
            return "already", None
        method, path, result = "PUT", f"repos/{dest_org}/{repo}/rulesets/{ruleset_id}", "updated"
    else:
        method, path, result = "POST", f"repos/{dest_org}/{repo}/rulesets", "created"
    problem = _write_ruleset(dest_host, method, path, wanted)
    return (None, problem) if problem else (result, None)


def cmd_protect(args):
    require_repo_scope(args, "protect")
    repos = select_admin_mirrors(args)
    if not repos:
        log(f"Nothing to protect: you do not administer any matching private {args.dest_org} mirror.")
        return 0 if args.all else 1
    if not args.yes:
        log_repo_list(args.dest_org, repos)
        prompt = f"Block PR merges on all branches (pushers bypass) on these {len(repos)} repositories? [y/N] "
        if not confirm_action(prompt, "protect"):
            return 1
    counts = {"created": 0, "updated": 0, "already": 0}
    failed = 0
    for name in repos:
        result, problem = apply_read_only_ruleset(args.dest_host, args.dest_org, name)
        if problem:
            failed += 1
            log(f"  FAIL    {args.dest_org}/{name}: {problem}")
        else:
            counts[result] += 1
            if result != "already":
                log(f"  {result:<7} {args.dest_org}/{name}")
    log(f"{counts['created']} created, {counts['updated']} updated, {counts['already']} already guarded, "
        f"{failed} failed")
    return 1 if failed else 0


def _requested_orgs(args):
    orgs = []
    raw_items = list(args.org or [])
    if not raw_items and os.environ.get("HELIX_ORG"):
        raw_items.append(os.environ["HELIX_ORG"])
    for item in raw_items:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                orgs.append(cleaned)
    for wanted_repo in args.repo or ():
        if "/" in wanted_repo:
            org_part = wanted_repo.split("/", 1)[0].strip()
            if org_part and org_part.lower() != args.dest_org.lower():
                orgs.append(org_part)
    return orgs


def _select_helix_orgs(args, existing, discovered):
    """Return set of lowercased Helix org names to include."""
    by_lower = {}
    counts = {}
    for org, _ in discovered:
        key = org.lower()
        by_lower.setdefault(key, org)
        counts[key] = counts.get(key, 0) + 1
    ordered_keys = sorted(by_lower, key=str.lower)

    explicit = _requested_orgs(args)
    if explicit:
        chosen = {o.lower() for o in explicit}
        for org_name in explicit:
            if org_name.lower() not in counts:
                log(f"  note: no non-empty repositories visible under Helix owner '{org_name}'")
        return chosen

    if not ordered_keys:
        return set()

    interactive = sys.stdin.isatty() and not args.yes
    existing_orgs = [k for k in ordered_keys if k in {e.org.lower() for e in existing}]
    if not interactive:
        return set(existing_orgs) if existing else set(ordered_keys)

    log(f"Helix organizations/owners visible to you on {args.source_host}:")
    candidates = []
    for idx, key in enumerate(ordered_keys, 1):
        display = by_lower[key]
        count = counts[key]
        noun = "repository" if count == 1 else "repositories"
        log(f"  [{idx}] {display} ({count} {noun})")
        candidates.append((display, {key}, key))

    default_orgs = existing_orgs or ([ordered_keys[0]] if len(ordered_keys) == 1 else None)
    default_text = ",".join(by_lower[k] for k in default_orgs) if default_orgs else None
    suffix = f" [{default_text}]" if default_text else ""
    prompt = f"Which Helix organization(s) do you want to sync? (number, name, comma list, or 'all'){suffix}: "
    return set(_prompt_choice(prompt, candidates, default_text=default_text))


def _activate_requested_repos(existing, planned, args):
    """Apply explicit --repo selection to existing and newly planned specs."""
    wanted_needles = {r.strip().lower() for r in args.repo if r.strip()}
    updated_existing = []
    changed_existing = False
    for entry in existing:
        if entry.excluded and (wanted_needles & entry_aliases(entry, args.dest_org)):
            updated_existing.append(SpecEntry(entry.org, entry.repo, entry.dest, False))
            changed_existing = True
        else:
            updated_existing.append(entry)
    new_entries = []
    for org, repo, dest in planned:
        probe = SpecEntry(org, repo, dest, False)
        matched = bool(wanted_needles & entry_aliases(probe, args.dest_org))
        new_entries.append(SpecEntry(org, repo, dest, excluded=not matched))
    return updated_existing, changed_existing, new_entries


def _prompt_repo_entries(entries_list, dest_org, default_text="all"):
    log(f"Repositories available to sync ({len(entries_list)}):")
    candidates = []
    for idx, (org, repo, dest) in enumerate(entries_list, 1):
        log(f"  [{idx}] {org}/{repo} -> {dest_org}/{dest}")
        keys = {
            repo.lower(),
            dest.lower(),
            f"{org}/{repo}".lower(),
            f"{dest_org}/{dest}".lower(),
        }
        candidates.append((f"{org}/{repo}", keys, (org, repo, dest)))
    prompt = (
        "Which repositories do you want to keep synced? "
        f"('all', 'none', or numbers/ranges/names, e.g. 1,3-5,name) [{default_text}]: "
    )
    chosen = set(_prompt_choice(prompt, candidates, default_text=default_text))
    return [SpecEntry(o, r, d, excluded=(o, r, d) not in chosen) for o, r, d in entries_list]


def cmd_discover(args):
    path = Path(args.repos_file).expanduser()
    existing = read_specs(path)
    discovered, empty = discover_helix(args.source_host)
    log(f"Helix repositories visible to you: {len(discovered)} (+{len(empty)} empty, skipped)")

    selected_orgs = _select_helix_orgs(args, existing, discovered)
    filtered = [(org, repo) for org, repo in discovered if org.lower() in selected_orgs]
    planned = assign_names(existing, filtered, args.prefix)
    interactive = sys.stdin.isatty() and not args.yes

    if args.repo:
        updated_existing, changed_existing, new_entries = _activate_requested_repos(existing, planned, args)
        if changed_existing:
            write_specs(path, updated_existing + new_entries, args.dest_org)
        elif new_entries:
            append_specs(path, new_entries, args.dest_org)
        active_new = [e for e in new_entries if not e.excluded]
        if active_new or changed_existing:
            log(f"Updated {path} for requested --repo selection.")
        return 0

    if args.select and interactive:
        in_orgs = [(e.org, e.repo, e.dest) for e in existing if e.org.lower() in selected_orgs] + planned
        other_orgs = [e for e in existing if e.org.lower() not in selected_orgs]
        if in_orgs:
            chosen_entries = _prompt_repo_entries(in_orgs, args.dest_org, default_text="all")
            write_specs(path, other_orgs + chosen_entries, args.dest_org)
            active_count = sum(1 for e in chosen_entries if not e.excluded)
            log(f"Saved {active_count} active and {len(chosen_entries) - active_count} commented-out "
                f"repositories in {path}")
        return 0

    if not planned:
        log(f"No new repositories in selected Helix organization(s); {path} is up to date")
        return 0

    if interactive:
        new_entries = _prompt_repo_entries(planned, args.dest_org, default_text="all")
    else:
        new_entries = [SpecEntry(org, repo, dest, excluded=False) for org, repo, dest in planned]

    append_specs(path, new_entries, args.dest_org)
    active_added = [e for e in new_entries if not e.excluded]
    excluded_added = len(new_entries) - len(active_added)
    log(f"Added to {path}: {len(active_added)} active, {excluded_added} commented out")
    for entry in active_added:
        log(f"  {entry.org}/{entry.repo} -> {args.dest_org}/{entry.dest}")
    return 0


def _write_spec_lines(path_str, specs):
    if path_str:
        Path(path_str).write_text("".join(f"{s}\n" for s in specs), encoding="utf-8")


def _plan_one_entry(target, entry, no_access, allow_create):
    """Classify one active SpecEntry into ('unsafe'|'waiting'|'mirrored'|'pending', value, became_visible, newly_missing)."""
    source = (target.source_host, entry.org, entry.repo)
    state, problem = check_destination(
        target.host, target.org, entry.dest, source=source, prefix=target.prefix
    )
    if problem:
        log(f"  UNSAFE  {entry.org}/{entry.repo} -> {entry.dest}: {problem}")
        return "unsafe", problem, False, False
    became_visible = False
    in_no_access = entry.dest.lower() in no_access
    if in_no_access and not (allow_create and state == "new"):
        if state == "new":
            log(f"  no access {entry.org}/{entry.repo} -> {target.org}/{entry.dest} (waiting for access)")
            return "waiting", entry.dest, False, False
        became_visible = True
    if state == "mirrored":
        log(f"  ok      {entry.org}/{entry.repo} -> {target.org}/{entry.dest} (private, mirrored)")
        return "mirrored", entry.spec, became_visible, False
    if not allow_create:
        log(f"  no access {entry.org}/{entry.repo} -> {target.org}/{entry.dest} "
            f"(not visible; request '{target.devs_team}' team access or admin mirror)")
        return "waiting", entry.dest, False, not in_no_access
    log(f"  to do   {entry.org}/{entry.repo} -> {target.org}/{entry.dest} ({state})")
    return "pending", entry.spec, became_visible, False


def cmd_plan(args):
    path = Path(args.repos_file).expanduser()
    all_entries = read_specs(path)
    entries = filter_entries_by_repo(all_entries, args.dest_org, args.repo, path)
    if not entries:
        log(f"ERROR: no active repositories in {path} (uncomment lines or run ./install.sh --select)")
        return 2
    target = MirrorTarget.from_args(args)
    no_access_file = no_access_path(args)
    no_access = read_no_access(no_access_file)
    buckets = {"unsafe": [], "waiting": [], "mirrored": [], "pending": []}
    visible_now, newly_missing = [], []
    for entry in entries:
        kind, value, became_visible, is_newly_missing = _plan_one_entry(
            target, entry, no_access, allow_create=args.create
        )
        buckets[kind].append(value)
        if became_visible:
            visible_now.append(entry.dest.lower())
        if is_newly_missing:
            newly_missing.append(entry)
    _write_spec_lines(args.pending_out, buckets["pending"])
    _write_spec_lines(args.mirrored_out, buckets["mirrored"])

    updated_no_access = {d: s for d, s in no_access.items() if d not in visible_now}
    for entry in newly_missing:
        updated_no_access[entry.dest.lower()] = entry.spec
    if visible_now or newly_missing:
        write_no_access(no_access_file, updated_no_access.values())
    if visible_now:
        log(f"Access granted since the last run: {len(visible_now)}")

    if args.create:
        summary = f"{len(entries)} checked, {len(buckets['pending'])} need a first mirror, {len(buckets['unsafe'])} unsafe"
    else:
        summary = f"{len(entries)} checked, {len(buckets['mirrored'])} ready to sync, {len(buckets['unsafe'])} unsafe"
    if buckets["waiting"]:
        summary += f", {len(buckets['waiting'])} waiting for access"
    log(summary)

    if newly_missing:
        _emit_access_guidance(
            args, sorted((e.spec for e in newly_missing), key=str.lower), updated_no_access, no_access_file
        )
    elif buckets["waiting"]:
        log(f"  Ask a Falcon admin to add your account to '{target.devs_team}' "
            f"(https://github.com/orgs/{target.org}/teams/{target.devs_team});")
        log("  ./request-access.sh prints (and, where configured, files) the request again.")
    return 1 if buckets["unsafe"] else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "command",
        choices=("discover", "plan", "check-admin", "attach-teams", "request-access", "protect"),
    )
    parser.add_argument("--repos-file", default=os.environ.get(
        "HELIX_MIRROR_REPOS", str(Path.home() / ".config" / "helix-mirror" / "repos.txt")))
    parser.add_argument("--no-access-file", help="default: no-access.txt next to the repos file")
    parser.add_argument("--source-host", default=os.environ.get("HELIX_HOST", DEFAULT_SOURCE_HOST))
    parser.add_argument("--dest-host", default=os.environ.get("GITHUB_DEST_HOST", DEFAULT_DEST_HOST))
    parser.add_argument("--dest-org", default=os.environ.get("GITHUB_DEST_ORG", DEFAULT_DEST_ORG))
    parser.add_argument("--prefix", default=os.environ.get("HELIX_MIRROR_PREFIX", DEFAULT_PREFIX))
    parser.add_argument("--devs-team", default=os.environ.get("HELIX_MIRROR_DEVS_TEAM", DEFAULT_DEVS_TEAM),
                        help=f"team given push access on mirrors (default: {DEFAULT_DEVS_TEAM})")
    parser.add_argument("--admins-team", default=os.environ.get("HELIX_MIRROR_ADMINS_TEAM", DEFAULT_ADMINS_TEAM),
                        help=f"team given admin access on mirrors (default: {DEFAULT_ADMINS_TEAM})")
    parser.add_argument("--org", action="append",
                        help="discover: Helix organization/owner to include (repeatable)")
    parser.add_argument("--select", action="store_true",
                        help="discover: interactively choose which repositories stay active")
    parser.add_argument("--create", action="store_true",
                        help="plan: classify missing destinations as pending creation (admin workflow)")
    parser.add_argument("--pending-out", help="write specs needing a first mirror here")
    parser.add_argument("--mirrored-out", help="write specs already mirrored and private here")
    parser.add_argument("--conflicts", help="request-access: specs whose destination name is taken")
    parser.add_argument("--access-repo", default=os.environ.get("HELIX_MIRROR_ACCESS_REPO", DEFAULT_ACCESS_REPO),
                        help="private github.com repo for access-request issues (empty: never file)")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repo", action="append",
                       help="discover/plan/attach-teams/protect: limit to this repository (repeatable)")
    scope.add_argument("--all", action="store_true",
                       help="attach-teams/protect: every mirror in your repos file that you administer")
    parser.add_argument("--yes", action="store_true",
                        help="do not ask for interactive prompts/confirmations")
    return parser


COMMANDS = {
    "discover": cmd_discover,
    "plan": cmd_plan,
    "check-admin": cmd_check_admin,
    "attach-teams": cmd_attach_teams,
    "request-access": cmd_request_access,
    "protect": cmd_protect,
}


def main(argv=None):
    args = build_parser().parse_args(argv)
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
