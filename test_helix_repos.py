#!/usr/bin/env python3
"""Tests for helix_repos.py and an offline end-to-end run of install/update.

The end-to-end test points both hosts at local bare repositories with git
insteadOf rewrites and puts a small fake `gh` on PATH, so real git and the
real scripts run without any network.
"""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("helix_repos", KIT / "helix_repos.py")
hr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hr)


class HelixReposTests(unittest.TestCase):
    HELIX_TSV = "\n".join([
        "FSS19-Cloud\tapp\t10",
        "FSS19-Cloud\tinfra\t10",
        "FSS19-Cloud\tui\t10",
        "OldProject\tinfra\t10",
    ]) + "\n"

    def test_read_specs_and_assign_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repos.txt"
            path.write_text("# comment\nA/app=falcon-app\n# B/old=falcon-old\n", encoding="utf-8")
            existing = hr.read_specs(path)
            self.assertEqual(existing, [("A", "app", "falcon-app", False), ("B", "old", "falcon-old", True)])
            planned = hr.assign_names(existing, [("A", "app"), ("A", "infra"), ("B", "infra")], "falcon-")
            self.assertEqual(planned, [("A", "infra", "falcon-A-infra"), ("B", "infra", "falcon-B-infra")])

    def test_discover_repo_flag_activates_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            repos_file = Path(tmp) / "repos.txt"
            repos_file.write_text("FSS19-Cloud/app=falcon-app\n# FSS19-Cloud/infra=falcon-infra\n", encoding="utf-8")
            with patch.object(hr, "run", return_value=(0, self.HELIX_TSV, "")):
                self.assertEqual(
                    hr.main(["discover", "--repos-file", str(repos_file), "--org", "FSS19-Cloud", "--repo", "infra", "--yes"]),
                    0,
                )
            self.assertEqual(
                hr.read_specs(repos_file),
                [
                    hr.SpecEntry("FSS19-Cloud", "app", "falcon-app", False),
                    hr.SpecEntry("FSS19-Cloud", "infra", "falcon-infra", False),
                    hr.SpecEntry("FSS19-Cloud", "ui", "falcon-ui", True),
                ],
            )

    def test_discover_adds_size_zero_repo_only_when_it_has_branches(self):
        def answer(command, env_host=None):
            if command[0] == "gh":
                return 0, "FSS19-Cloud\tsmall\t0\nFSS19-Cloud\tempty\t0\n", ""
            return 0, "abc\trefs/heads/master\n" if "/small.git" in command[-1] else "", ""

        with tempfile.TemporaryDirectory() as tmp:
            repos_file = Path(tmp) / "repos.txt"
            with patch.object(hr, "run", side_effect=answer):
                hr.main(["discover", "--repos-file", str(repos_file), "--repo", "FSS19-Cloud/small", "--yes"])
            self.assertEqual(
                hr.read_specs(repos_file),
                [hr.SpecEntry("FSS19-Cloud", "small", "falcon-small", False)],
            )

    def test_plan_sync_vs_create_and_single_repo_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            repos_file = Path(tmp) / "repos.txt"
            pending = Path(tmp) / "pending.txt"
            mirrored = Path(tmp) / "mirrored.txt"
            no_access = Path(tmp) / "no-access.txt"
            repos_file.write_text("FSS19-Cloud/app=falcon-app\nFSS19-Cloud/newsvc=falcon-newsvc\n", encoding="utf-8")
            checked = []

            def fake_check(dest_host, dest_org, name, source=None, prefix="falcon-"):
                checked.append(name)
                return ("mirrored", None) if name == "falcon-app" else ("new", None)

            with (
                patch.object(hr, "check_destination", side_effect=fake_check),
                patch.object(hr, "gh_login", return_value="alice"),
                patch.object(hr, "recorded_sources", return_value=None),
            ):
                self.assertEqual(
                    hr.main(["plan", "--repos-file", str(repos_file), "--pending-out", str(pending),
                             "--mirrored-out", str(mirrored), "--access-repo", ""]),
                    0,
                )
            self.assertEqual(pending.read_text(encoding="utf-8"), "")
            self.assertEqual(mirrored.read_text(encoding="utf-8"), "FSS19-Cloud/app=falcon-app\n")
            self.assertIn("FSS19-Cloud/newsvc=falcon-newsvc", no_access.read_text(encoding="utf-8"))

            # Single-repo check inspects only falcon-app.
            checked.clear()
            with patch.object(hr, "check_destination", side_effect=fake_check):
                self.assertEqual(hr.main(["plan", "--repos-file", str(repos_file), "--repo", "app", "--access-repo", ""]), 0)
            self.assertEqual(checked, ["falcon-app"])

            # Admin --create mode queues falcon-newsvc for creation.
            with patch.object(hr, "check_destination", side_effect=fake_check):
                self.assertEqual(
                    hr.main(["plan", "--create", "--repos-file", str(repos_file), "--pending-out", str(pending), "--access-repo", ""]),
                    0,
                )
            self.assertEqual(pending.read_text(encoding="utf-8"), "FSS19-Cloud/newsvc=falcon-newsvc\n")

    def test_admin_team_attachment_and_merge_guard(self):
        calls, bodies = [], []

        def answer(command, env_host=None):
            calls.append(command)
            text = " ".join(command)
            if "api user --jq" in text:
                return (0, "lead1\n", "")
            if "teams/falcon-admins/memberships/lead1" in text:
                return (0, "active\n", "")
            if "user/repos" in text:
                return (0, "GSA\tfalcon-app\tprivate\ttrue\n", "")
            if "rulesets?includes_parents=false" in text:
                return (0, "", "")
            if "--input" in command:
                bodies.append(json.loads(Path(command[command.index("--input") + 1]).read_text()))
                return (0, "{}", "")
            if "-X PUT" in text:
                return (0, "", "")
            raise AssertionError(f"unexpected command: {text}")

        with tempfile.TemporaryDirectory() as tmp:
            repos_file = Path(tmp) / "repos.txt"
            repos_file.write_text("FSS19-Cloud/app=falcon-app\n", encoding="utf-8")
            with patch.object(hr, "run", side_effect=answer):
                self.assertEqual(hr.main(["attach-teams", "--yes", "--repos-file", str(repos_file), "--repo", "app"]), 0)
                self.assertEqual(hr.main(["protect", "--yes", "--repos-file", str(repos_file), "--repo", "app"]), 0)

        # Role semantics: admins get admin, devs only push.
        puts = {(c[c.index("PUT") + 1], c[-1]) for c in calls if "PUT" in c}
        self.assertEqual(
            puts,
            {
                ("orgs/GSA/teams/falcon-admins/repos/GSA/falcon-app", "permission=admin"),
                ("orgs/GSA/teams/falcon-devs/repos/GSA/falcon-app", "permission=push"),
            },
        )
        # Merge guard covers every branch and blocks rewrites; pushers bypass so sync still works.
        guard = bodies[0]
        self.assertEqual(guard["enforcement"], "active")
        self.assertEqual(guard["conditions"]["ref_name"]["include"], ["~ALL"])
        self.assertTrue({"update", "deletion", "non_fast_forward"} <= {r["type"] for r in guard["rules"]})
        self.assertTrue(guard["bypass_actors"])

    def test_source_identity_catches_accidental_name_collision(self):
        responses = [
            (0, "GSA/falcon-foo\tprivate\tfalse\n", ""),
            (0, "a\trefs/heads/main\nb\trefs/helix-mirror/source/h/orga/foo\n", ""),
        ]
        with patch.object(hr, "run", side_effect=lambda *a, **k: responses.pop(0)):
            state, problem = hr.check_destination("github.com", "GSA", "falcon-foo", source=("h", "orgB", "foo"), prefix="falcon-")
        self.assertIsNone(state)
        self.assertTrue(problem)


FAKE_GH = r'''#!/usr/bin/env python3
import glob, os, subprocess, sys
root = os.environ["FAKE_ROOT"]
host = os.environ.get("GH_HOST", "github.com")
a = sys.argv[1:]
def bare(name): return os.path.join(root, "gsa", "GSA", name + ".git")
if a[:2] == ["auth", "status"]: sys.exit(0)
if a[:2] == ["repo", "view"]: sys.exit(0 if os.path.isdir(bare(a[2].split("/")[1])) else 1)
def visibility_file(name): return os.path.join(root, "visibility", name)
def visibility(name):
    try: return open(visibility_file(name)).read().strip()
    except FileNotFoundError: return "private"
if a[:2] == ["repo", "create"]:
    # Like gh: the repository is only as private as the flags requested.
    os.makedirs(os.path.join(root, "visibility"), exist_ok=True)
    with open(visibility_file(a[2].split("/")[1]), "w") as fh:
        fh.write("private" if "--private" in a else "public")
    subprocess.run(["git", "init", "-q", "--bare", bare(a[2].split("/")[1])], check=True)
    sys.exit(0)
if a[:2] == ["repo", "edit"]: sys.exit(0)
if a[:2] == ["pr", "list"]: print("[]"); sys.exit(0)
if a[0] != "api": sys.exit("fake gh: unsupported " + " ".join(a))
a = [x for x in a[1:] if x != "--paginate"]
if a[:1] == ["-X"]:
    with open(os.path.join(root, "api-writes.log"), "a", encoding="utf-8") as fh:
        fh.write(" ".join(a) + "\n")
    sys.exit(0)
path = a[0]
if path.startswith("user/repos"):
    if host == "localhost":
        print(open(os.path.join(root, "helix-listing.tsv")).read(), end="")
    else:
        for repo_dir in sorted(glob.glob(os.path.join(root, "gsa", "GSA", "*.git"))):
            name = os.path.basename(repo_dir)[:-4]
            print(f"GSA\t{name}\t{visibility(name)}\ttrue")
    sys.exit(0)
if path == "user": print("tester"); sys.exit(0)
if path.startswith("orgs/GSA/teams/falcon-admins/memberships/"): print("active"); sys.exit(0)
if path.startswith("orgs/"): print("GSA"); sys.exit(0)
if path.startswith("repos/") and "/rulesets" in path: print("", end=""); sys.exit(0)
if path.startswith("repos/"):
    name = path.split("/")[2]
    if not os.path.isdir(bare(name)): sys.exit("gh: Not Found (HTTP 404)")
    jq = a[a.index("--jq") + 1]
    vis = visibility(name)
    if "join" in jq: print(f"GSA/{name} {vis} {str(vis == 'private').lower()} false")
    else: print(f"GSA/{name}\t{vis}\tfalse")
    sys.exit(0)
sys.exit("fake gh: unsupported api " + path)
'''


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "bin").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        (self.root / "gitconfig").write_text(
            textwrap.dedent(f"""\
                [user]
                    name = Test
                    email = test@example.com
                [init]
                    defaultBranch = main
                [protocol "file"]
                    allow = always
                [url "file://{self.root}/helix/"]
                    insteadOf = https://localhost/
                [url "file://{self.root}/gsa/"]
                    insteadOf = https://github.com/
                """),
            encoding="utf-8",
        )
        base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env = dict(
            base,
            PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
            HOME=str(self.root / "home"),
            FAKE_ROOT=str(self.root),
            GIT_CONFIG_GLOBAL=str(self.root / "gitconfig"),
            GIT_CONFIG_NOSYSTEM="1",
            HELIX_HOST="localhost",
            HELIX_MIRROR_ACCESS_REPO="",
        )
        self.listing = []

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        ).stdout.strip()

    def helix_repo(self, org, name, commits=1):
        bare = self.root / "helix" / org / f"{name}.git"
        work = self.root / "work" / org / name
        if not bare.exists():
            self.git("init", "-q", "--bare", str(bare))
            self.git("clone", "-q", str(bare), str(work))
            self.listing.append(f"{org}\t{name}\t10")
        for i in range(commits):
            (work / "f.txt").write_text(f"{name} {i} {os.urandom(4).hex()}\n")
            self.git("add", ".", cwd=work)
            self.git("commit", "-qm", f"c{i}", cwd=work)
        self.git("push", "-q", "origin", "HEAD:main", cwd=work)
        (self.root / "helix-listing.tsv").write_text("\n".join(self.listing) + "\n")
        return work

    def run_kit(self, script, *args):
        return subprocess.run(
            [str(KIT / script), *args], env=self.env, cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def gsa_head(self, name):
        return self.git("--git-dir", str(self.root / "gsa" / "GSA" / f"{name}.git"), "rev-parse", "main")

    def test_user_install_syncs_existing_without_creating_mirrors(self):
        app = self.helix_repo("FSS19-Cloud", "app")
        self.assertEqual(self.run_kit("install.sh", "--create-mirrors", "--yes").returncode, 0)
        subprocess.run(["rm", "-rf", str(self.root / "home")], check=True)
        unmirrored = self.root / "helix" / "FSS19-Cloud" / "newsvc.git"
        self.helix_repo("FSS19-Cloud", "newsvc")

        # Default install clones existing falcon-app, skips creating falcon-newsvc, and points to falcon-devs.
        result = self.run_kit("install.sh", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.root / "home" / "falcon" / "falcon-app").is_dir())
        self.assertEqual(self.gsa_head("falcon-app"), self.git("rev-parse", "HEAD", cwd=app))
        self.assertFalse((self.root / "gsa" / "GSA" / "falcon-newsvc.git").exists())

        # Once mirrored/visible, update.sh clones it cleanly.
        self.git("clone", "-q", "--bare", str(unmirrored), str(self.root / "gsa" / "GSA" / "falcon-newsvc.git"))
        self.assertEqual(self.run_kit("update.sh").returncode, 0)
        self.assertTrue((self.root / "home" / "falcon" / "falcon-newsvc").is_dir())

    def test_admin_create_mirrors_org_scope_and_single_repo_update(self):
        app = self.helix_repo("FSS19-Cloud", "app")
        infra = self.helix_repo("FSS19-Cloud", "infra")
        self.helix_repo("OldOrg", "infra")

        result = self.run_kit("install.sh", "--create-mirrors", "--org", "FSS19-Cloud", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout)
        repos_file = self.root / "home" / ".config" / "helix-mirror" / "repos.txt"
        self.assertEqual(
            [line for line in repos_file.read_text().splitlines() if not line.startswith("#")],
            ["FSS19-Cloud/app=falcon-app", "FSS19-Cloud/infra=falcon-infra"],
        )
        writes = (self.root / "api-writes.log").read_text(encoding="utf-8")
        self.assertIn("repos/GSA/falcon-app/rulesets", writes)

        # Single-repo update fast-forwards only app without scanning Helix or touching infra.
        old_infra_head = self.gsa_head("falcon-infra")
        self.helix_repo("FSS19-Cloud", "app", commits=1)
        self.helix_repo("FSS19-Cloud", "infra", commits=1)
        self.assertEqual(self.run_kit("update.sh", "app").returncode, 0)
        self.assertEqual(self.gsa_head("falcon-app"), self.git("rev-parse", "HEAD", cwd=app))
        self.assertEqual(self.gsa_head("falcon-infra"), old_infra_head)

        # Full update fast-forwards remaining active repos, and verify-mirror confirms exact match.
        self.assertEqual(self.run_kit("update.sh").returncode, 0)
        self.assertEqual(self.gsa_head("falcon-infra"), self.git("rev-parse", "HEAD", cwd=infra))
        verify = self.run_kit("verify-mirror.sh", "--source-host", "localhost",
                              "--dest-org", "GSA", "--repos-file", str(repos_file))
        self.assertEqual(verify.returncode, 0, verify.stdout)

    def test_created_mirror_is_private_and_reused_mirror_must_be_private(self):
        app = self.helix_repo("FSS19-Cloud", "app")
        infra = self.helix_repo("FSS19-Cloud", "infra")
        dest = self.root / "gsa" / "GSA"

        def mirror(spec):
            return self.run_kit("mirror-helix-to-github.sh", "--source-host", "localhost",
                                "--dest-org", "GSA", "--skip-preflight", spec)

        # Creation: the new repository comes out private and receives the mirror.
        created = mirror("FSS19-Cloud/app=falcon-app")
        self.assertEqual(created.returncode, 0, created.stdout)
        self.assertEqual((self.root / "visibility" / "falcon-app").read_text(), "private")
        self.assertEqual(self.gsa_head("falcon-app"), self.git("rev-parse", "HEAD", cwd=app))

        # Reuse of an existing (empty) private destination fills it in.
        self.git("init", "-q", "--bare", str(dest / "falcon-infra.git"))
        self.assertEqual(mirror("FSS19-Cloud/infra=falcon-infra").returncode, 0)
        self.assertEqual(self.gsa_head("falcon-infra"), self.git("rev-parse", "HEAD", cwd=infra))

        # Reuse of a destination that is no longer private is refused and left untouched.
        (self.root / "visibility" / "falcon-app").write_text("public")
        before = self.gsa_head("falcon-app")
        self.helix_repo("FSS19-Cloud", "app")
        refused = self.run_kit("mirror-helix-to-github.sh", "--source-host", "localhost", "--dest-org", "GSA",
                               "--skip-preflight", "--allow-nonempty", "FSS19-Cloud/app=falcon-app")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertEqual(self.gsa_head("falcon-app"), before)

        # A pre-existing public destination is refused before anything is pushed.
        self.helix_repo("FSS19-Cloud", "web")
        self.git("init", "-q", "--bare", str(dest / "falcon-web.git"))
        (self.root / "visibility" / "falcon-web").write_text("public")
        refused = mirror("FSS19-Cloud/web=falcon-web")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertEqual(self.git("--git-dir", str(dest / "falcon-web.git"), "for-each-ref"), "")


if __name__ == "__main__":
    unittest.main()
