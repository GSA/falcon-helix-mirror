#!/usr/bin/env python3
"""Discover Helix repositories and plan their private GSA mirrors.

Commands
    discover  list every repository your Helix account can see and append the
              new ones to the repos file with a stable destination name
    plan      check each destination on github.com is private; split specs into "needs a first mirror"
              and "mirrored"; exits 1 if any destination is unsafe. Destinations listed in the
              no-access file are reported as waiting for access instead of being mirrored again,
              and are dropped from that file once they become visible.
    request-access
              record destinations whose name is taken by a repository you cannot see (from
              --conflicts, written by mirror-helix-to-github.sh) and ask for access: open or
              update an issue in $HELIX_MIRROR_ACCESS_REPO when that repository is private,
              and always print what to send a teammate
    grant     (repository admins) give one github.com user read access (or --permission)
              to the --repo mirrors you name, or to --all the mirrors in your repos file
              that you administer. The user must be a member of the destination org
              unless --allow-outside-collaborator is given; existing access is never
              lowered.
    protect   (repository admins) guard every branch of the --repo mirrors you name,
              or --all the mirrors in your repos file that you administer, against
              PR merges on github.com with a repository ruleset. Anyone who can push
              (write, maintain, admin) bypasses it, so every teammate's Helix sync and
              branch pushes still work; a PR merge needs a deliberate bypass
              (`gh pr merge --admin` or the web "bypass rules" box). Idempotent.

Repos file format (one per line, written by `discover`):
    source-org/repo=falcon-repo     mirrored
    # source-org/repo=falcon-repo   excluded: never mirrored or synced

Destination names are "<prefix><repo>". When the same repository name exists
under more than one Helix owner, every new one gets "<prefix><owner>-<repo>".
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
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
PERMISSIONS = ("pull", "triage", "push", "maintain", "admin")
# GitHub reports a collaborator's exact level as role_name (read < triage < write < maintain < admin).
ROLE_RANK = {"none": -1, "read": 0, "triage": 1, "write": 2, "maintain": 3, "admin": 4}
PERMISSION_RANK = {"pull": 0, "triage": 1, "push": 2, "maintain": 3, "admin": 4}
SOURCE_REF_PREFIX = "refs/helix-mirror/source/"
DEFAULT_ACCESS_REPO = "GSA/falcon-helix-mirror"
MERGE_GUARD_RULESET = "helix-mirror-merge-guard"
LEGACY_RULESET_NAMES = ("helix-mirror-read-only",)
# GitHub's built-in repository role ids for ruleset bypass actors: maintain, write, admin.
PUSH_ROLE_IDS = (2, 4, 5)

SPEC_RE = re.compile(rf"^\s*(#\s*)?({NAME})/({NAME})={NAME}\s*$")
FILE_HEADER = """\
# Helix -> github.com/{dest_org} private mirrors, maintained by helix-mirror.
# Comment out a line (put "# " in front) to exclude that repository.
# Do not rename destinations here once mirrored.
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

    @classmethod
    def from_args(cls, args):
        return cls(
            host=args.dest_host,
            org=args.dest_org,
            prefix=args.prefix,
            source_host=args.source_host,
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
        if size == "0":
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
        for org, repo, dest in planned:
            handle.write(f"{org}/{repo}={dest}\n")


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


def access_message(login, dest_org, specs, known=None):
    known = known or {}
    lines = [
        f"ACCESS NEEDED: these {dest_org} repositories already exist, but your github.com",
        f"account ({login}) has no access to them, so you cannot mirror or clone them:",
    ]
    for spec in specs:
        source, dest = spec.split("=", 1)
        line = f"  {dest_org}/{dest}   (Helix {source})"
        if dest.lower() in known:
            line += f"   mirror source: {', '.join(sorted(known[dest.lower()]))}"
        lines.append(line)
    repo_args = " ".join(f"--repo {spec.split('=', 1)[1]}" for spec in specs)
    lines += [
        "Ask a teammate with admin rights on them (usually whoever mirrored them first)",
        "to run this from their helix-mirror folder:",
        f"    ./grant-access.sh --user {login} {repo_args}",
        "When access is granted (accept the invitation if GitHub sends one), run ./update.sh;",
        "the repositories are then cloned automatically.",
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
    known, specs = split_known_sources(args, specs, recorded, path)
    if not specs:
        return 0
    login = gh_login(args.dest_host)
    message = access_message(login, args.dest_org, specs, known)
    log(message)
    if args.access_repo:
        url, reason = file_access_request(args.dest_host, args.access_repo, login, message)
        if url:
            log(f"Access request filed: {url}")
        else:
            log(f"Could not file the request automatically ({reason}); send the text above to a teammate.")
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


def lookup_user(dest_host, login):
    """Return (login, display) for a github.com user account, or raise SystemExit."""
    if not LOGIN_RE.match(login):
        raise SystemExit(f"ERROR: {login!r} is not a valid github.com username")
    code, out, err = run(
        ["gh", "api", f"users/{login}", "--jq", '[.login, .type, (.name // "")] | @tsv'],
        env_host=dest_host,
    )
    if code != 0:
        if "Not Found" in err or "404" in err:
            raise SystemExit(f"ERROR: there is no {dest_host} user named {login}")
        raise SystemExit(f"ERROR: cannot look up {login}: {err}")
    found, kind, name = (out.rstrip("\n").split("\t") + [""] * 3)[:3]
    if kind != "User":
        raise SystemExit(f"ERROR: {found} is a {kind} account, not a person")
    return found, f"{found} ({name})" if name else found


def existing_access(dest_host, dest_org, repo, login):
    """Return (role_name, None) for login on the repo, or (None, problem)."""
    code, out, err = run(
        ["gh", "api", f"repos/{dest_org}/{repo}/collaborators/{login}/permission",
         "--jq", "[.permission, (.role_name // .permission)] | @tsv"],
        env_host=dest_host,
    )
    if code != 0:
        return None, f"cannot read existing access ({last_error_line(err)}); nothing changed"
    _, _, role = out.rstrip("\n").partition("\t")
    return role.lower(), None


def add_collaborator(dest_host, dest_org, repo, login, permission):
    """Return ("granted"|"invited"|"already", None) or (None, problem).

    Never lowers access: the PUT below would also change an existing
    collaborator's permission, so the current level is read first and anyone
    who already has the requested level or more (or a custom role) is left alone.
    """
    role, problem = existing_access(dest_host, dest_org, repo, login)
    if problem:
        return None, problem
    if role not in ROLE_RANK or ROLE_RANK[role] >= PERMISSION_RANK[permission]:
        return "already", None
    code, out, err = run(
        ["gh", "api", "-i", "-X", "PUT", f"repos/{dest_org}/{repo}/collaborators/{login}",
         "-f", f"permission={permission}"],
        env_host=dest_host,
    )
    if code != 0:
        problem = last_error_line(err)
        if "403" in err:
            problem += " (GSA policy may not allow adding this account; ask a GSA org owner)"
        return None, problem
    status = out.split(None, 2)[1] if len(out.split(None, 2)) > 1 else ""
    return ("invited" if status == "201" else "granted"), None


def require_org_member(dest_host, dest_org, login):
    """Exit unless login is a member of dest_org."""
    code, _, err = run(["gh", "api", f"orgs/{dest_org}/members/{login}"], env_host=dest_host)
    if code == 0:
        return
    if "Not Found" in err or "404" in err:
        raise SystemExit(
            f"ERROR: {login} is not a member of {dest_org}, so private {dest_org} code would be shared "
            "with an outside account. Ask an org owner to add them to the org, or, if an outside "
            "collaborator is really intended, add --allow-outside-collaborator."
        )
    raise SystemExit(f"ERROR: cannot verify that {login} is a member of {dest_org}: {err}")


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
        repos = []
        for wanted in args.repo:
            wanted = wanted.split("/")[-1]
            if wanted.lower() in by_lower:
                repos.append(by_lower[wanted.lower()])
            else:
                log(f"  skip    {args.dest_org}/{wanted}: not a private {args.prefix}* repository you administer")
        return repos
    ours = {entry.dest.lower() for entry in read_specs(Path(args.repos_file).expanduser())
            if not entry.excluded}
    return [name for name in admin if name.lower() in ours]


def _resolve_grant_user(args, target):
    login = args.user
    if not login:
        if not sys.stdin.isatty():
            raise SystemExit("ERROR: give the account with --user LOGIN")
        login = input("Commercial github.com username to grant access to: ").strip().lstrip("@")
    login, display = lookup_user(target.host, login)
    if login.lower() == gh_login(target.host).lower():
        raise SystemExit("ERROR: that is your own account")
    if not args.allow_outside_collaborator:
        require_org_member(target.host, target.org, login)
    return login, display


def _apply_grants(target, repos, login, permission):
    failed = invited = already = 0
    for name in repos:
        result, problem = add_collaborator(target.host, target.org, name, login, permission)
        if problem:
            failed += 1
            log(f"  FAIL    {target.org}/{name}: {problem}")
        else:
            invited += result == "invited"
            already += result == "already"
            log(f"  {result:<7} {target.org}/{name}")
    if invited:
        log(f"{login} must accept {invited} invitation(s) at https://github.com/notifications or by email.")
    log(f"{len(repos) - failed - already} granted or invited, {already} already had this access or more, "
        f"{failed} failed")
    return 1 if failed else 0


def cmd_grant(args):
    if not args.user and not sys.stdin.isatty():
        raise SystemExit("ERROR: give the account with --user LOGIN")
    require_repo_scope(args, "grant")
    if args.all and args.yes:
        raise SystemExit("ERROR: --yes needs an explicit --repo list; --all always asks first")
    target = MirrorTarget.from_args(args)
    login, display = _resolve_grant_user(args, target)

    repos = select_admin_mirrors(args)
    if not repos:
        log(f"Nothing to grant: you do not administer any matching private {target.org} mirror.")
        log("Only a repository's admins (usually whoever mirrored it) or a GSA org owner can grant access.")
        return 1

    log_repo_list(target.org, repos)
    prompt = f"Grant at least {args.permission} access on these {len(repos)} private repositories to {display}? [y/N] "
    if not args.yes and not confirm_action(prompt, "grant"):
        return 1
    return _apply_grants(target, repos, login, args.permission)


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


def cmd_discover(args):
    path = Path(args.repos_file).expanduser()
    existing = read_specs(path)
    discovered, empty = discover_helix(args.source_host)
    planned = assign_names(existing, discovered, args.prefix)
    log(f"Helix repositories visible to you: {len(discovered)} (+{len(empty)} empty, skipped)")
    if planned:
        append_specs(path, planned, args.dest_org)
        log(f"New repositories added to {path}: {len(planned)}")
        for org, repo, dest in planned:
            log(f"  {org}/{repo} -> {args.dest_org}/{dest}")
    else:
        log(f"No new repositories; {path} is up to date")
    return 0


def _write_spec_lines(path_str, specs):
    if path_str:
        Path(path_str).write_text("".join(f"{s}\n" for s in specs), encoding="utf-8")


def _plan_one_entry(target, entry, no_access):
    """Classify one active SpecEntry into ('unsafe'|'waiting'|'mirrored'|'pending', value, became_visible)."""
    source = (target.source_host, entry.org, entry.repo)
    state, problem = check_destination(
        target.host, target.org, entry.dest, source=source, prefix=target.prefix
    )
    if problem:
        log(f"  UNSAFE  {entry.org}/{entry.repo} -> {entry.dest}: {problem}")
        return "unsafe", problem, False
    became_visible = False
    if entry.dest.lower() in no_access:
        if state == "new":
            log(f"  no access {entry.org}/{entry.repo} -> {target.org}/{entry.dest} (exists; waiting for access)")
            return "waiting", entry.dest, False
        became_visible = True
    if state == "mirrored":
        log(f"  ok      {entry.org}/{entry.repo} -> {target.org}/{entry.dest} (private, mirrored)")
        return "mirrored", entry.spec, became_visible
    log(f"  to do   {entry.org}/{entry.repo} -> {target.org}/{entry.dest} ({state})")
    return "pending", entry.spec, became_visible


def cmd_plan(args):
    path = Path(args.repos_file).expanduser()
    entries = [e for e in read_specs(path) if not e.excluded]
    if not entries:
        log(f"ERROR: no active repositories in {path}")
        return 2
    target = MirrorTarget.from_args(args)
    no_access_file = no_access_path(args)
    no_access = read_no_access(no_access_file)
    buckets = {"unsafe": [], "waiting": [], "mirrored": [], "pending": []}
    visible_now = []
    for entry in entries:
        kind, value, became_visible = _plan_one_entry(target, entry, no_access)
        buckets[kind].append(value)
        if became_visible:
            visible_now.append(entry.dest.lower())
    _write_spec_lines(args.pending_out, buckets["pending"])
    _write_spec_lines(args.mirrored_out, buckets["mirrored"])
    if visible_now:
        write_no_access(no_access_file, [s for d, s in no_access.items() if d not in visible_now])
        log(f"Access granted since the last run: {len(visible_now)}")
    summary = f"{len(entries)} active, {len(buckets['pending'])} need a first mirror, {len(buckets['unsafe'])} unsafe"
    if buckets["waiting"]:
        summary += f", {len(buckets['waiting'])} waiting for access"
    log(summary)
    if buckets["waiting"]:
        log("  Ask a teammate who administers them to run ./grant-access.sh for you;")
        log("  ./request-access.sh prints (and, where possible, files) the request again.")
    return 1 if buckets["unsafe"] else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("discover", "plan", "request-access", "grant", "protect"))
    parser.add_argument("--repos-file", default=os.environ.get(
        "HELIX_MIRROR_REPOS", str(Path.home() / ".config" / "helix-mirror" / "repos.txt")))
    parser.add_argument("--no-access-file", help="default: no-access.txt next to the repos file")
    parser.add_argument("--source-host", default=os.environ.get("HELIX_HOST", "github.helix.gsa.gov"))
    parser.add_argument("--dest-host", default=os.environ.get("GITHUB_DEST_HOST", "github.com"))
    parser.add_argument("--dest-org", default=os.environ.get("GITHUB_DEST_ORG", "GSA"))
    parser.add_argument("--prefix", default=os.environ.get("HELIX_MIRROR_PREFIX", "falcon-"))
    parser.add_argument("--pending-out", help="write specs needing a first mirror here")
    parser.add_argument("--mirrored-out", help="write specs already mirrored and private here")
    parser.add_argument("--conflicts", help="request-access: specs whose destination name is taken")
    parser.add_argument("--access-repo", default=os.environ.get("HELIX_MIRROR_ACCESS_REPO", DEFAULT_ACCESS_REPO),
                        help="private github.com repo for access-request issues (empty: never file)")
    parser.add_argument("--user", help="grant: github.com username to add")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repo", action="append", help="grant/protect: this repository (repeatable)")
    scope.add_argument("--all", action="store_true",
                       help="grant/protect: every mirror in your repos file that you administer")
    parser.add_argument("--permission", choices=PERMISSIONS, default="pull", help="grant: default pull (read)")
    parser.add_argument("--allow-outside-collaborator", action="store_true",
                        help="grant: allow an account that is not a member of the destination org")
    parser.add_argument("--yes", action="store_true",
                        help="grant (needs --repo) / protect: do not ask for confirmation")
    return parser


COMMANDS = {
    "discover": cmd_discover,
    "plan": cmd_plan,
    "request-access": cmd_request_access,
    "grant": cmd_grant,
    "protect": cmd_protect,
}


def main(argv=None):
    args = build_parser().parse_args(argv)
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
