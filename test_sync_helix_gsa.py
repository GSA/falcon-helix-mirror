#!/usr/bin/env python3
"""Tests for sync-helix-gsa.py against real local git repositories.

No network and no gh: Helix and GSA are local bare repos, so every assertion
exercises real git behavior rather than a mock of it.
"""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parent / "sync-helix-gsa.py"
spec = importlib.util.spec_from_file_location("sync_helix_gsa", MODULE_PATH)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def run(args, cwd=None):
    completed = subprocess.run(
        args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    if completed.returncode != 0:
        raise AssertionError(f"{' '.join(args)} failed:\n{completed.stdout}")
    return completed.stdout


class UnitTests(unittest.TestCase):
    def test_parse_spec_and_repos_file(self):
        self.assertEqual(sync.parse_spec("repo", "ORG", ""), ("ORG", "repo", "repo"))
        self.assertEqual(sync.parse_spec("A/b=c", "ORG", "p-"), ("A", "b", "p-c"))
        self.assertEqual(sync.parse_spec("A/b.git", "", ""), ("A", "b", "b"))
        with self.assertRaises(ValueError):
            sync.parse_spec("repo", "", "")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repos.txt"
            path.write_text("# note\n\nA/one\nA/two=dos  # trailing\n", encoding="utf-8")
            self.assertEqual(sync.read_repos_file(path), ["A/one", "A/two=dos"])

    def test_classify_states(self):
        self.assertEqual(sync.classify(0, 0, True, True), sync.IN_SYNC)
        self.assertEqual(sync.classify(0, 0, True, False), sync.NEW_ON_HELIX)
        self.assertEqual(sync.classify(0, 3, True, True), sync.GSA_BEHIND)
        self.assertEqual(sync.classify(2, 3, True, True), sync.DIVERGED)
        self.assertNotIn(sync.DIVERGED, sync.FORWARDABLE)
        self.assertNotIn(sync.GSA_AHEAD, sync.FORWARDABLE)


class SyncIntegrationTests(unittest.TestCase):
    """End-to-end runs against local bare repos standing in for both hosts."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sync-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.helix = self.root / "helix.git"
        self.gsa = self.root / "gsa.git"
        self.into = self.root / "clones"

        run(["git", "init", "-q", "--bare", str(self.helix)])
        self.seed = self.root / "seed"
        run(["git", "init", "-q", str(self.seed)])
        self.git_seed(["config", "user.email", "t@example.invalid"])
        self.git_seed(["config", "user.name", "Test"])
        (self.seed / "f").write_text("base\n", encoding="utf-8")
        self.git_seed(["add", "."])
        self.git_seed(["commit", "-qm", "base"])
        self.git_seed(["branch", "-M", "master"])
        self.git_seed(["push", "-q", str(self.helix), "master"])
        # GSA starts as a mirror of Helix, matching the real starting state.
        run(["git", "clone", "-q", "--mirror", str(self.helix), str(self.gsa)])

    def git_seed(self, args):
        return run(["git", *args], cwd=self.seed)

    def git_helix(self, args):
        return run(["git", f"--git-dir={self.helix}", *args])

    def git_gsa(self, args):
        return run(["git", f"--git-dir={self.gsa}", *args])

    def commit_on_helix(self, message, branch="master", new_file=None):
        self.git_seed(["checkout", "-q", branch])
        target = self.seed / (new_file or "f")
        target.write_text(target.read_text() + message + "\n" if target.exists() else message, encoding="utf-8")
        self.git_seed(["add", "."])
        self.git_seed(["commit", "-qm", message])
        self.git_seed(["push", "-q", str(self.helix), branch])

    def make_repo(self, path=None):
        """A Repo whose two remotes are the local bare repos."""

        class StubConfig:
            source_host = "helix.invalid"
            source_org = "ORG"
            dest_host = "github.invalid"
            dest_org = "GSA"
            dest_prefix = ""
            protocol = "https"
            into = self.into

        repo = sync.Repo(path or (self.into / "app"), "ORG", "app", "app", StubConfig())
        repo.helix_url = str(self.helix)
        repo.gsa_url = str(self.gsa)
        return repo

    def test_pull_fast_forwards_branches_and_tags_while_preserving_local_work(self):
        repo = self.make_repo()
        self.assertEqual(repo.ensure(), [])
        path = self.into / "app"
        run(["git", "config", "user.email", "t@example.invalid"], cwd=path)
        run(["git", "config", "user.name", "Test"], cwd=path)

        # Teammate feature branch on GSA + dirty local worktree survive pull untouched.
        run(["git", "checkout", "-q", "-b", "feat/local"], cwd=path)
        (path / "x").write_text("x\n", encoding="utf-8")
        run(["git", "add", "."], cwd=path)
        run(["git", "commit", "-qm", "feature"], cwd=path)
        run(["git", "push", "-q", "origin", "feat/local"], cwd=path)
        (path / "uncommitted.txt").write_text("scratch\n", encoding="utf-8")

        # Helix advances master, creates release/1.0, and adds tag v1.0.
        self.commit_on_helix("helix change")
        self.git_seed(["checkout", "-q", "-b", "release/1.0"])
        (self.seed / "r").write_text("r\n", encoding="utf-8")
        self.git_seed(["add", "."])
        self.git_seed(["commit", "-qm", "release"])
        self.git_seed(["push", "-q", str(self.helix), "release/1.0"])
        self.git_seed(["tag", "v1.0"])
        self.git_seed(["push", "-q", str(self.helix), "v1.0"])

        self.assertIsNone(repo.fetch("helix"))
        self.assertIsNone(repo.fetch("origin"))
        pushed, err = repo.forward_to_gsa(repo.compare())
        self.assertIsNone(err)
        self.assertEqual(sorted(pushed), ["master", "release/1.0"])
        tag_pushed, tag_err = repo.forward_tags_to_gsa(repo.compare_tags())
        self.assertIsNone(tag_err)
        self.assertEqual(tag_pushed, ["v1.0"])

        self.assertEqual(self.git_helix(["rev-parse", "master"]).strip(),
                         self.git_gsa(["rev-parse", "master"]).strip())
        gsa_heads = self.git_gsa(["for-each-ref", "--format=%(refname)", "refs/heads"])
        self.assertIn("refs/heads/feat/local", gsa_heads)
        self.assertIn("refs/heads/release/1.0", gsa_heads)
        self.assertTrue((path / "uncommitted.txt").exists())


class _CommandLineBase(unittest.TestCase):
    """Drive main() end to end. insteadOf rules rewrite the public URLs to
    local bare repositories, so the real code paths run with no network."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sync-cli-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.into = self.root / "clones"
        self.helix = self.root / "helix.git"
        self.gsa = self.root / "gsa.git"

        run(["git", "init", "-q", "--bare", str(self.helix)])
        self.seed = self.root / "seed"
        run(["git", "init", "-q", str(self.seed)])
        run(["git", "config", "user.email", "t@example.invalid"], cwd=self.seed)
        run(["git", "config", "user.name", "Test"], cwd=self.seed)
        (self.seed / "f").write_text("base\n", encoding="utf-8")
        run(["git", "add", "."], cwd=self.seed)
        run(["git", "commit", "-qm", "base"], cwd=self.seed)
        run(["git", "branch", "-M", "master"], cwd=self.seed)
        run(["git", "push", "-q", str(self.helix), "master"], cwd=self.seed)
        run(["git", "clone", "-q", "--mirror", str(self.helix), str(self.gsa)])

        (self.home / ".gitconfig").write_text(
            f'[url "{self.helix}"]\n'
            "\tinsteadOf = https://helix.invalid/ORG/app.git\n"
            f'[url "{self.gsa}"]\n'
            "\tinsteadOf = https://github.invalid/GSA/app.git\n",
            encoding="utf-8",
        )
        self.previous_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.addCleanup(self.restore_home)

    def restore_home(self):
        if self.previous_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.previous_home

    def git_in(self, path, args):
        return run(["git", *args], cwd=path)

    def invoke_streams(self, *extra):
        args = [
            extra[0],
            "--into",
            str(self.into),
            "--source-host",
            "helix.invalid",
            "--source-org",
            "ORG",
            "--dest-host",
            "github.invalid",
            "--dest-org",
            "GSA",
            "app",
            *extra[1:],
        ]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = sync.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def invoke(self, *extra):
        code, stdout, stderr = self.invoke_streams(*extra)
        return code, stdout + stderr

    def helix_tip(self, branch="master"):
        return run(["git", f"--git-dir={self.helix}", "rev-parse", branch]).strip()

    def gsa_tip(self, branch="master"):
        return run(["git", f"--git-dir={self.gsa}", "rev-parse", branch]).strip()

    def commit_upstream(self, message):
        existing = (self.seed / "f").read_text(encoding="utf-8")
        (self.seed / "f").write_text(existing + message + "\n", encoding="utf-8")
        run(["git", "commit", "-qam", message], cwd=self.seed)
        run(["git", "push", "-q", str(self.helix), "master"], cwd=self.seed)

    def record_gsa_source(self, source_id):
        tip = self.gsa_tip()
        run(["git", f"--git-dir={self.gsa}", "update-ref",
             f"refs/helix-mirror/source/{source_id}", tip])


class CommandLineTests(_CommandLineBase):
    def test_status_pull_and_json_output(self):
        code, stdout, stderr = self.invoke_streams("status", "--json")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)[0]["repo"], "app")

        self.commit_upstream("upstream change")
        code, output = self.invoke("pull")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.helix_tip(), self.gsa_tip())

    def test_accidental_divergence_and_source_mismatch_are_not_overwritten(self):
        self.invoke("status")
        path = self.into / "app"
        self.git_in(path, ["config", "user.email", "t@example.invalid"])
        self.git_in(path, ["config", "user.name", "Test"])
        self.commit_upstream("helix side")
        (path / "gsa-only").write_text("g\n", encoding="utf-8")
        self.git_in(path, ["add", "."])
        self.git_in(path, ["commit", "-qm", "gsa side"])
        self.git_in(path, ["push", "-q", "origin", "master"])

        before = self.gsa_tip()
        code, output = self.invoke("pull")
        self.assertEqual(code, 1, output)
        self.assertEqual(before, self.gsa_tip())

    def test_source_mismatch_is_not_overwritten(self):
        self.invoke("status")
        self.commit_upstream("helix side")
        self.record_gsa_source("helix.invalid/other-org/app")
        before = self.gsa_tip()
        code, output = self.invoke("pull")
        self.assertEqual(code, 1, output)
        self.assertEqual(before, self.gsa_tip())
        self.assertNotEqual(before, self.helix_tip())

    def prepare_clone(self):
        self.invoke("status")
        path = self.into / "app"
        self.git_in(path, ["config", "user.email", "t@example.invalid"])
        self.git_in(path, ["config", "user.name", "Test"])
        return path

    def test_push_sends_local_branch_to_helix_and_gsa(self):
        path = self.prepare_clone()
        self.git_in(path, ["checkout", "-q", "-b", "feat/x"])
        (path / "new").write_text("n\n", encoding="utf-8")
        self.git_in(path, ["add", "."])
        self.git_in(path, ["commit", "-qm", "feature"])
        local = self.git_in(path, ["rev-parse", "HEAD"]).strip()

        code, output = self.invoke("push", "--branch", "feat/x")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.helix_tip("feat/x"), local)
        self.assertEqual(self.gsa_tip("feat/x"), local)

    def test_push_branch_that_exists_only_on_gsa(self):
        """A teammate pushed from another machine; the Workspace clone has no local branch."""
        path = self.prepare_clone()
        other = self.root / "desktop"
        run(["git", "clone", "-q", str(self.gsa), str(other)])
        run(["git", "config", "user.email", "t@example.invalid"], cwd=other)
        run(["git", "config", "user.name", "Test"], cwd=other)
        run(["git", "checkout", "-q", "-b", "feat/desktop"], cwd=other)
        (other / "d").write_text("d\n", encoding="utf-8")
        run(["git", "add", "."], cwd=other)
        run(["git", "commit", "-qm", "from desktop"], cwd=other)
        run(["git", "push", "-q", "origin", "feat/desktop"], cwd=other)
        commit = self.gsa_tip("feat/desktop")

        code, output = self.invoke("push", "--branch", "feat/desktop")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.helix_tip("feat/desktop"), commit)
        self.assertEqual(self.git_in(path, ["rev-parse", "feat/desktop"]).strip(), commit)
        self.assertEqual(
            self.git_in(path, ["rev-parse", "--abbrev-ref", "feat/desktop@{upstream}"]).strip(),
            "origin/feat/desktop",
        )

    def test_push_refuses_diverged_branch_without_writing(self):
        path = self.prepare_clone()
        self.git_in(path, ["checkout", "-q", "-b", "feat/y"])
        (path / "a").write_text("a\n", encoding="utf-8")
        self.git_in(path, ["add", "."])
        self.git_in(path, ["commit", "-qm", "gsa side"])
        self.git_in(path, ["push", "-q", "origin", "feat/y"])
        self.git_in(path, ["reset", "-q", "--hard", "HEAD~1"])
        (path / "b").write_text("b\n", encoding="utf-8")
        self.git_in(path, ["add", "."])
        self.git_in(path, ["commit", "-qm", "local side"])
        gsa_before = self.gsa_tip("feat/y")

        code, output = self.invoke("push", "--branch", "feat/y")
        self.assertEqual(code, 1, output)
        self.assertIn("DIVERGED", output)
        self.assertEqual(self.gsa_tip("feat/y"), gsa_before)
        self.assertNotIn("feat/y", run(["git", f"--git-dir={self.helix}", "branch"]))

    def test_pull_repairs_single_branch_clone_and_fast_forwards_local_branches(self):
        path = self.prepare_clone()
        self.git_in(path, ["checkout", "-q", "-b", "feat/mine"])
        (path / "mine").write_text("m\n", encoding="utf-8")
        self.git_in(path, ["add", "."])
        self.git_in(path, ["commit", "-qm", "unpushed work"])
        mine = self.git_in(path, ["rev-parse", "HEAD"]).strip()
        self.git_in(path, ["branch", "-q", "--set-upstream-to=origin/master", "feat/mine"])
        self.git_in(path, ["checkout", "-q", "master"])
        self.git_in(path, ["config", "--unset-all", "remote.origin.fetch"])
        self.git_in(path, ["config", "remote.origin.fetch",
                           "+refs/heads/master:refs/remotes/origin/master"])

        other = self.root / "desktop"
        run(["git", "clone", "-q", str(self.gsa), str(other)])
        run(["git", "config", "user.email", "t@example.invalid"], cwd=other)
        run(["git", "config", "user.name", "Test"], cwd=other)
        run(["git", "checkout", "-q", "-b", "feat/teammate"], cwd=other)
        (other / "t").write_text("t\n", encoding="utf-8")
        run(["git", "add", "."], cwd=other)
        run(["git", "commit", "-qm", "teammate"], cwd=other)
        run(["git", "push", "-q", "origin", "feat/teammate"], cwd=other)

        self.commit_upstream("upstream change")
        (path / "f").write_text("uncommitted\n", encoding="utf-8")
        code, output = self.invoke("pull")
        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.git_in(path, ["rev-parse", "origin/feat/teammate"]).strip(),
            self.gsa_tip("feat/teammate"),
        )
        self.assertNotEqual(self.git_in(path, ["rev-parse", "master"]).strip(), self.gsa_tip())
        self.assertEqual((path / "f").read_text(encoding="utf-8"), "uncommitted\n")
        self.assertEqual(self.git_in(path, ["rev-parse", "feat/mine"]).strip(), mine)

        self.git_in(path, ["checkout", "-q", "--", "f"])
        code, output = self.invoke("pull")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.git_in(path, ["rev-parse", "master"]).strip(), self.gsa_tip())


class PromoteAndLandTests(_CommandLineBase):
    """End-to-end promote and land flows against real bare git repos and a
    stateful gh stand-in that mirrors GitHub's branch-push auto-merge rules."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, sync, "PR_SYNC_POLL_DELAYS", sync.PR_SYNC_POLL_DELAYS)
        sync.PR_SYNC_POLL_DELAYS = (0.0, 0.0)
        self.prs = {}
        self.next_pr = 1
        self.comment_error = ""
        self.gh_patcher = patch.object(sync, "gh", side_effect=self.fake_gh)
        self.gh_patcher.start()
        self.addCleanup(self.gh_patcher.stop)

    def bare_for_host(self, host):
        return self.helix if host == "helix.invalid" else self.gsa

    def bare_rev(self, bare, ref):
        completed = subprocess.run(
            ["git", f"--git-dir={bare}", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return completed.stdout.strip() if completed.returncode == 0 else None

    def bare_is_ancestor(self, bare, anc, desc):
        completed = subprocess.run(
            ["git", f"--git-dir={bare}", "merge-base", "--is-ancestor", anc, desc],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return completed.returncode == 0

    def refresh_repo_prs(self, host, slug):
        bare = self.bare_for_host(host)
        for pr in self.prs.get((host, slug), []):
            if pr["state"] != "OPEN" or pr.get("isCrossRepository"):
                continue
            head_tip = self.bare_rev(bare, f"refs/heads/{pr['headRefName']}")
            if head_tip:
                pr["headRefOid"] = head_tip
            base_tip = self.bare_rev(bare, f"refs/heads/{pr['baseRefName']}")
            if (
                base_tip
                and base_tip != pr["_base_at_open"]
                and self.bare_is_ancestor(bare, pr["headRefOid"], base_tip)
            ):
                pr["state"] = "MERGED"
                pr["mergedAt"] = "2026-12-11T12:00:00Z"
                pr["mergeCommit"] = {"oid": base_tip}

    def open_fake_pr(
        self,
        host,
        slug,
        branch,
        base="master",
        title="Change",
        body="Details",
        is_cross_repo=False,
        head_oid=None,
    ):
        bare = self.bare_for_host(host)
        resolved_head = head_oid or self.bare_rev(bare, f"refs/heads/{branch}")
        assert resolved_head, f"missing branch {branch} on {bare}"
        base_tip = self.bare_rev(bare, f"refs/heads/{base}")
        number = self.next_pr
        self.next_pr += 1
        pr = {
            "number": number,
            "state": "OPEN",
            "title": title,
            "body": body,
            "headRefName": branch,
            "headRefOid": resolved_head,
            "baseRefName": base,
            "isCrossRepository": is_cross_repo,
            "mergeCommit": None,
            "mergedAt": None,
            "url": f"https://{host}/{slug}/pull/{number}",
            "comments": [],
            "_base_at_open": base_tip,
        }
        self.prs.setdefault((host, slug), []).append(pr)
        return pr

    def perform_helix_merge(self, pr, strategy):
        work = self.root / f"merge-{pr['number']}"
        run(["git", "clone", "-q", "-b", pr["baseRefName"], str(self.helix), str(work)])
        run(["git", "config", "user.email", "t@example.invalid"], cwd=work)
        run(["git", "config", "user.name", "Test"], cwd=work)
        run(["git", "fetch", "-q", "origin", pr["headRefName"]], cwd=work)
        if strategy == "squash":
            run(["git", "merge", "-q", "--squash", "FETCH_HEAD"], cwd=work)
            run(["git", "commit", "-qm", f"{pr['title']} (#{pr['number']})"], cwd=work)
        elif strategy == "rebase":
            run(["git", "checkout", "-q", "-B", "rebased", "FETCH_HEAD"], cwd=work)
            run(["git", "rebase", "-q", f"origin/{pr['baseRefName']}"], cwd=work)
            run(["git", "checkout", "-q", pr["baseRefName"]], cwd=work)
            run(["git", "merge", "-q", "--ff-only", "rebased"], cwd=work)
        else:
            run(
                [
                    "git",
                    "merge",
                    "-q",
                    "--no-ff",
                    "-m",
                    f"Merge pull request #{pr['number']}",
                    "FETCH_HEAD",
                ],
                cwd=work,
            )
        run(["git", "push", "-q", "origin", pr["baseRefName"]], cwd=work)
        merged_tip = self.bare_rev(self.helix, f"refs/heads/{pr['baseRefName']}")
        pr["state"] = "MERGED"
        pr["mergedAt"] = "2026-12-11T12:00:00Z"
        pr["mergeCommit"] = {"oid": merged_tip}

    def fake_gh(self, args, host, cwd=None, timeout=None):
        def flag(name):
            return args[args.index(name) + 1] if name in args else None

        if args[0] == "api":
            path = next(a for a in args if a.startswith("repos/"))
            _, org, name, area, number, kind = path.split("?")[0].split("/")
            pr = next(p for p in self.prs[(host, f"{org}/{name}")] if p["number"] == int(number))
            items = {
                ("issues", "comments"): pr["comments"],
                ("pulls", "reviews"): pr.get("api_reviews", []),
                ("pulls", "comments"): pr.get("line_comments", []),
            }[(area, kind)]
            return 0, "\n".join(json.dumps(item) for item in items)

        slug = flag("--repo")
        self.refresh_repo_prs(host, slug)
        bucket = self.prs.setdefault((host, slug), [])

        if args[:2] == ["pr", "view"]:
            number = int(args[2])
            for pr in bucket:
                if pr["number"] == number:
                    return 0, json.dumps(pr)
            return 1, f"pull request #{number} not found"

        if args[:2] == ["pr", "list"]:
            state_filter = (flag("--state") or "open").upper()
            head_filter = flag("--head")
            matched = []
            for pr in bucket:
                if head_filter and pr["headRefName"] != head_filter:
                    continue
                if state_filter != "ALL" and pr["state"] != state_filter:
                    continue
                matched.append(pr)
            return 0, json.dumps(matched)

        if args[:2] == ["pr", "create"]:
            pr = self.open_fake_pr(
                host,
                slug,
                branch=flag("--head"),
                base=flag("--base"),
                title=flag("--title"),
                body=flag("--body") or "",
            )
            pr["isDraft"] = "--draft" in args
            return 0, pr["url"]

        if args[:2] == ["pr", "merge"]:
            number = int(args[2])
            expected = flag("--match-head-commit")
            strategy = (
                "squash"
                if "--squash" in args
                else "rebase"
                if "--rebase" in args
                else "merge"
            )
            for pr in bucket:
                if pr["number"] == number:
                    if expected and pr["headRefOid"] != expected:
                        return 1, "head commit changed"
                    self.perform_helix_merge(pr, strategy)
                    return 0, f"Merged #{number}"
            return 1, f"pull request #{number} not found"

        if args[:2] == ["pr", "comment"]:
            if self.comment_error:
                return 1, self.comment_error
            pr = next(p for p in bucket if p["number"] == int(args[2]))
            pr["comments"].append({"body": flag("--body")})
            return 0, pr["url"]

        if args[:2] == ["pr", "close"]:
            number = int(args[2])
            comment = flag("--comment")
            for pr in bucket:
                if pr["number"] == number:
                    pr["state"] = "CLOSED"
                    if comment:
                        pr["comments"].append(comment)
                    return 0, f"Closed #{number}"
            return 1, f"pull request #{number} not found"

        raise AssertionError(f"unexpected gh call: {args}")

    def push_feature_to_gsa(self, branch="feat/change", filename="feature.txt", content="v1\n"):
        work = self.root / f"dev-{branch.replace('/', '-')}-{len(content)}"
        run(["git", "clone", "-q", str(self.gsa), str(work)])
        run(["git", "config", "user.email", "t@example.invalid"], cwd=work)
        run(["git", "config", "user.name", "Test"], cwd=work)
        checkout = ["-b", branch] if not self.bare_rev(self.gsa, f"refs/heads/{branch}") else [branch]
        run(["git", "checkout", "-q", *checkout], cwd=work)
        (work / filename).write_text(content, encoding="utf-8")
        run(["git", "add", "."], cwd=work)
        run(["git", "commit", "-qm", f"update {filename}"], cwd=work)
        run(["git", "push", "-q", "origin", branch], cwd=work)
        return self.bare_rev(self.gsa, f"refs/heads/{branch}")

    def test_default_repos_file_and_short_repo_filter(self):
        cfg_dir = self.home / ".config" / "helix-mirror"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "repos.txt").write_text("ORG/app=app\n", encoding="utf-8")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = sync.main(
                [
                    "status",
                    "--into",
                    str(self.into),
                    "--source-host",
                    "helix.invalid",
                    "--dest-host",
                    "github.invalid",
                    "--dest-org",
                    "GSA",
                    "--repo",
                    "app",
                ]
            )
        self.assertEqual(code, 0, stdout.getvalue() + stderr.getvalue())
        self.assertTrue((self.into / "app").is_dir())

    def test_promote_and_land_workflows(self):
        self.invoke("status")
        head1 = self.push_feature_to_gsa("feat/nac", "nac.txt", "line1\n")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/nac", title="Map line field", body="PR body")

        code, stdout, stderr = self.invoke_streams("promote", "--gsa-pr", str(gsa_pr["number"]), "--json")
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)[0]
        self.assertEqual(payload["pull_request"], "created")
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/feat/nac"), head1)

        # Pushing another commit without re-promoting is caught before landing.
        head2 = self.push_feature_to_gsa("feat/nac", "nac.txt", "line1\nline2\n")
        self.refresh_repo_prs("github.invalid", "GSA/app")
        code, output = self.invoke("land", "--gsa-pr", str(gsa_pr["number"]))
        self.assertEqual(code, 1, output)
        self.assertEqual(gsa_pr["state"], "OPEN")
        self.assertNotEqual(self.bare_rev(self.helix, "refs/heads/feat/nac"), head2)

        # Re-promote updates existing Helix PR, and squash-land merges both PRs cleanly.
        self.assertEqual(self.invoke("promote", "--gsa-pr", str(gsa_pr["number"]))[0], 0)
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/feat/nac"), head2)
        code, stdout, stderr = self.invoke_streams("land", "--gsa-pr", str(gsa_pr["number"]), "--squash", "--json")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)[0]["gsa_pr_resolution"], "merged")
        self.assertEqual(gsa_pr["state"], "MERGED")
        self.assertEqual(self.helix_tip(), self.gsa_tip())

    def test_promote_copies_the_discussion_once(self):
        def item(number, at, body, **extra):
            return {"id": number, "url": f"https://x/{number}", "user": "dev", "at": at, "body": body, **extra}

        self.invoke("status")
        self.push_feature_to_gsa("feat/talk", "talk.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/talk")
        number = str(gsa_pr["number"])
        gsa_pr["comments"] = [item(1, "2026-12-01", "demo output")]
        gsa_pr["api_reviews"] = [
            item(1, "2026-12-03", "looks good", state="APPROVED"),
            item(2, "2026-12-03", "", state="COMMENTED"),
        ]
        gsa_pr["line_comments"] = [item(1, "2026-12-02", "rename this", path="a.py", line=4)]

        # A failed copy still sends the PR, says so, and is completed by the next run.
        self.comment_error = "HTTP 502"
        code, output = self.invoke("promote", "--gsa-pr", number)
        self.assertEqual(code, 0, output)
        self.assertIn("warning:", output)
        helix_pr = self.helix_pr_for("feat/talk")
        self.assertEqual(helix_pr["comments"], [])

        self.comment_error = ""
        gsa_pr["comments"].append(item(9, "2026-12-04", "later note"))
        for _ in range(2):
            self.assertEqual(self.invoke("promote", "--gsa-pr", number)[0], 0)
        bodies = [c["body"] for c in helix_pr["comments"]]
        self.assertEqual(
            [body.rsplit("\n", 1)[1] for body in bodies],
            ["demo output", "rename this", "looks good", "later note"],
        )
        self.assertIn("a.py:4", bodies[1])

    def approve(self, pr, oid=None):
        pr["reviews"] = [{
            "author": {"login": "reviewer"},
            "state": "APPROVED",
            "submittedAt": "2026-12-18T15:00:00Z",
            "commit": {"oid": oid or pr["headRefOid"]},
        }]

    def test_unattended_update_copies_helix_to_github_but_never_sends_to_helix(self):
        self.invoke("status")
        self.commit_upstream("upstream change")
        self.push_feature_to_gsa("feat/ready", "ready.txt")
        self.open_fake_pr("github.invalid", "GSA/app", "feat/ready")

        code, output = self.invoke("update")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.helix_tip(), self.gsa_tip())
        self.assertIsNone(self.bare_rev(self.helix, "refs/heads/feat/ready"))

        # Asking for Helix without --yes and without a terminal still sends nothing.
        code, output = self.invoke("update", "--copy", "github-to-helix")
        self.assertEqual(code, 0, output)
        self.assertIsNone(self.bare_rev(self.helix, "refs/heads/feat/ready"))

    def helix_pr_for(self, branch):
        matches = [
            pr for pr in self.prs.get(("helix.invalid", "ORG/app"), [])
            if pr["headRefName"] == branch and pr["state"] == "OPEN"
        ]
        return matches[0] if matches else None

    def test_ship_sends_ready_prs_and_merges_only_after_helix_approval(self):
        self.invoke("status")
        first_head = self.push_feature_to_gsa("feat/ready", "ready.txt", "v1\n")
        ready = self.open_fake_pr("github.invalid", "GSA/app", "feat/ready", title="Ready")
        self.push_feature_to_gsa("feat/draft", "draft.txt")
        draft = self.open_fake_pr("github.invalid", "GSA/app", "feat/draft", title="Draft")
        draft["isDraft"] = True

        # No GitHub approval is needed to send; drafts stay on GitHub.
        ship = ("update", "--copy", "github-to-helix", "--yes")
        code, output = self.invoke(*ship)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/feat/ready"), first_head)
        helix_pr = self.helix_pr_for("feat/ready")
        self.assertIsNotNone(helix_pr)
        self.assertIsNone(self.bare_rev(self.helix, "refs/heads/feat/draft"))

        # Without a Helix approval, nothing merges.
        self.assertEqual(self.invoke(*ship)[0], 0)
        self.assertEqual((helix_pr["state"], ready["state"]), ("OPEN", "OPEN"))

        # A Helix approval of an older head does not merge the newer commits.
        self.approve(helix_pr)
        new_head = self.push_feature_to_gsa("feat/ready", "ready.txt", "v1\nv2\n")
        self.assertEqual(self.invoke(*ship)[0], 0)
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/feat/ready"), new_head)
        self.assertEqual(helix_pr["state"], "OPEN")
        self.assertEqual(self.invoke(*ship)[0], 0)
        self.assertEqual(helix_pr["state"], "OPEN")

        self.approve(helix_pr)
        code, output = self.invoke(*ship)
        self.assertEqual(code, 0, output)
        self.assertEqual((helix_pr["state"], ready["state"]), ("MERGED", "MERGED"))
        self.assertTrue(self.bare_is_ancestor(self.helix, new_head, "refs/heads/master"))
        self.assertEqual(self.helix_tip(), self.gsa_tip())
        self.assertEqual(draft["state"], "OPEN")

    def test_ship_does_not_merge_commits_pushed_after_the_helix_approval_check(self):
        self.invoke("status")
        self.push_feature_to_gsa("feat/race", "race.txt", "v1\n")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/race")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        helix_pr = self.helix_pr_for("feat/race")
        self.approve(helix_pr)

        real_land = sync.run_land

        def land_after_new_push(args, config, repos):
            # Someone pushes to both sides after the plan was shown.
            new_head = self.push_feature_to_gsa("feat/race", "race.txt", "v1\nsneaky\n")
            run(["git", f"--git-dir={self.gsa}", "push", "-q", str(self.helix),
                 f"{new_head}:refs/heads/feat/race"])
            return real_land(args, config, repos)

        with patch.object(sync, "run_land", side_effect=land_after_new_push):
            code, output = self.invoke(*ship)
        self.assertEqual(code, 1, output)
        self.assertEqual((helix_pr["state"], gsa_pr["state"]), ("OPEN", "OPEN"))
        self.assertIn("changed since the list was shown", output.split("Summary")[-1])

    def test_ship_does_not_merge_when_a_branch_has_two_open_helix_prs(self):
        self.invoke("status")
        self.push_feature_to_gsa("feat/two", "two.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/two")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        first = self.helix_pr_for("feat/two")
        second = self.open_fake_pr("helix.invalid", "ORG/app", "feat/two", title="Other base")
        self.approve(first)
        self.approve(second)

        self.assertEqual(self.invoke(*ship)[0], 0)
        self.assertEqual(
            (first["state"], second["state"], gsa_pr["state"]), ("OPEN", "OPEN", "OPEN")
        )

    def test_ship_does_not_merge_into_a_base_the_mirror_pr_no_longer_targets(self):
        self.invoke("status")
        run(["git", f"--git-dir={self.helix}", "branch", "release", "master"])
        self.invoke("update")
        self.push_feature_to_gsa("feat/moved", "moved.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/moved")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        helix_pr = self.helix_pr_for("feat/moved")
        self.approve(helix_pr)
        gsa_pr["baseRefName"] = "release"
        master_before = self.bare_rev(self.helix, "refs/heads/master")

        self.assertEqual(self.invoke(*ship)[0], 0)
        self.assertEqual((helix_pr["state"], gsa_pr["state"]), ("OPEN", "OPEN"))
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/master"), master_before)

    def test_ship_does_not_merge_while_a_helix_reviewer_requests_changes(self):
        self.invoke("status")
        self.push_feature_to_gsa("feat/blocked", "blocked.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/blocked")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        helix_pr = self.helix_pr_for("feat/blocked")
        self.approve(helix_pr)
        helix_pr["reviews"].append({
            "author": {"login": "second-reviewer"},
            "state": "CHANGES_REQUESTED",
            "submittedAt": "2026-12-18T16:00:00Z",
            "commit": {"oid": helix_pr["headRefOid"]},
        })
        master_before = self.bare_rev(self.helix, "refs/heads/master")

        self.assertEqual(self.invoke(*ship)[0], 0)
        self.assertEqual((helix_pr["state"], gsa_pr["state"]), ("OPEN", "OPEN"))
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/master"), master_before)

    def test_ship_updates_github_for_a_pr_merged_directly_on_helix(self):
        self.invoke("status")
        self.push_feature_to_gsa("feat/done", "done.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/done")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        helix_pr = self.helix_pr_for("feat/done")
        self.perform_helix_merge(helix_pr, "merge")

        code, output = self.invoke(*ship)
        self.assertEqual(code, 0, output)
        self.assertEqual(gsa_pr["state"], "MERGED")
        self.assertEqual(self.helix_tip(), self.gsa_tip())
        self.assertEqual(len(self.prs[("helix.invalid", "ORG/app")]), 1)

    def test_ship_does_not_finish_a_pr_merged_on_helix_into_another_base(self):
        self.invoke("status")
        run(["git", f"--git-dir={self.helix}", "branch", "release", "master"])
        self.invoke("update")
        self.push_feature_to_gsa("feat/elsewhere", "elsewhere.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/elsewhere")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        self.perform_helix_merge(self.helix_pr_for("feat/elsewhere"), "merge")
        gsa_pr["baseRefName"] = "release"

        self.invoke(*ship)
        self.assertEqual(gsa_pr["state"], "OPEN")
        self.assertFalse(gsa_pr["comments"])
        release_prs = [
            pr for pr in self.prs[("helix.invalid", "ORG/app")]
            if pr["baseRefName"] == "release" and pr["state"] == "OPEN"
        ]
        self.assertEqual(len(release_prs), 1)

    def test_ship_does_not_merge_when_the_mirror_pr_is_retargeted_during_the_run(self):
        self.invoke("status")
        run(["git", f"--git-dir={self.helix}", "branch", "release", "master"])
        self.invoke("update")
        self.push_feature_to_gsa("feat/late", "late.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/late")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        helix_pr = self.helix_pr_for("feat/late")
        self.approve(helix_pr)
        master_before = self.bare_rev(self.helix, "refs/heads/master")
        real_land = sync.run_land

        def retarget_then_land(args, config, repos):
            gsa_pr["baseRefName"] = "release"
            return real_land(args, config, repos)

        with patch.object(sync, "run_land", side_effect=retarget_then_land):
            code, output = self.invoke(*ship)
        self.assertEqual(code, 1, output)
        self.assertEqual((helix_pr["state"], gsa_pr["state"]), ("OPEN", "OPEN"))
        self.assertEqual(self.bare_rev(self.helix, "refs/heads/master"), master_before)

    def test_update_reports_a_local_checkout_it_could_not_move(self):
        self.invoke("status")
        clone = self.into / "app"
        (clone / "f").write_text("uncommitted\n", encoding="utf-8")
        self.commit_upstream("upstream change")

        code, output = self.invoke("update")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.helix_tip(), self.gsa_tip())
        self.assertIn("local master has uncommitted changes", output.split("Summary")[-1])

    def test_ship_summary_keeps_warnings_from_a_successful_merge(self):
        self.invoke("status")
        self.push_feature_to_gsa("feat/warn", "warn.txt")
        self.open_fake_pr("github.invalid", "GSA/app", "feat/warn")
        ship = ("update", "--copy", "github-to-helix", "--yes")
        self.assertEqual(self.invoke(*ship)[0], 0)
        self.approve(self.helix_pr_for("feat/warn"))
        real_land = sync.run_land

        def land_with_warning(args, config, repos):
            code = real_land(args, config, repos)
            sync.log("    warning: could not restore origin/feat/warn: rejected")
            return code

        with patch.object(sync, "run_land", side_effect=land_with_warning):
            code, output = self.invoke(*ship)
        self.assertEqual(code, 0, output)
        self.assertIn("could not restore origin/feat/warn", output.split("Summary")[-1])

    def test_promote_uses_the_clone_the_shell_is_in(self):
        self.invoke("status")
        self.push_feature_to_gsa("feat/here", "here.txt")
        gsa_pr = self.open_fake_pr("github.invalid", "GSA/app", "feat/here")
        cfg_dir = self.home / ".config" / "helix-mirror"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "repos.txt").write_text("ORG/app=app\nORG/other=other\n", encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.into / "app")
        self.addCleanup(os.chdir, previous)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = sync.main([
                "promote", "--gsa-pr", str(gsa_pr["number"]), "--into", str(self.into),
                "--source-host", "helix.invalid", "--dest-host", "github.invalid",
            ])
        self.assertEqual(code, 0, stdout.getvalue() + stderr.getvalue())
        self.assertIsNotNone(self.bare_rev(self.helix, "refs/heads/feat/here"))


class LockAndPreflightTests(unittest.TestCase):
    def test_lock_and_unreachable_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            into = Path(directory) / "clones"
            first = sync.lock(into)
            self.addCleanup(first.close)
            with self.assertRaises(SystemExit) as caught:
                sync.lock(into)
            self.assertEqual(caught.exception.code, 2)

            bare = Path(directory) / "r.git"
            run(["git", "init", "-q", "--bare", str(bare)])

            class StubConfig:
                source_host = "helix.invalid"
                source_org = "ORG"
                dest_host = "github.invalid"
                dest_org = "GSA"
                dest_prefix = ""
                protocol = "https"
                into = Path("/tmp")

            repo = sync.Repo(Path("/tmp/unused"), "ORG", "app", "app", StubConfig())
            repo.helix_url = str(bare)
            self.assertIsNone(sync.preflight_helix(repo, timeout=5))
            repo.helix_url = str(Path(directory) / "missing.git")
            self.assertTrue(sync.preflight_helix(repo, timeout=5))


if __name__ == "__main__":
    unittest.main()
