# helix-mirror

Syncs Helix repositories with **private** mirrors in `github.com/GSA/falcon-<repo>`
and keeps local working clones under `~/falcon`. Each clone has two remotes:
`origin` (the GSA mirror) and `helix` (the upstream source of truth).

Run these scripts on your **AWS WorkSpace**. That machine can reach both Helix
(`github.helix.gsa.gov`) and commercial GitHub (`github.com`).

**Regular setup never creates GSA repositories.** Existing mirrors are shared
through the GSA teams `falcon-devs` (write access) and `falcon-admins` (admin
access). Only admins and tech leads create new mirrors with `--create-mirrors`.

## What you need

- `git`, `gh` (GitHub CLI), and `python3`
- Access to the AWS WorkSpace (or VPN route to `github.helix.gsa.gov`)
- A Helix account (`github.helix.gsa.gov`)
- A commercial `github.com` account that belongs to the **GSA** organization and
  has been added to the **`falcon-devs`** (or **`falcon-admins`**) team

## 1. Request GSA team access first

All Falcon mirrors are shared through GSA GitHub teams instead of per-repository
invites:

1. Confirm your commercial `github.com` account is a member of the `GSA`
   organization (`https://github.com/GSA`). If not, ask a GSA org owner to
   invite your account first.
2. Ask a Falcon admin or tech lead (someone in `falcon-admins`) to add your
   `github.com` username to the **`falcon-devs`** team in GitHub:
   `https://github.com/orgs/GSA/teams/falcon-devs`
3. If GitHub sends a team or organization invitation, accept it at
   `https://github.com/notifications` before running `./install.sh`.

## 2. Sign in to both GitHub hosts

You must sign in to **both** Helix and commercial GitHub on your AWS WorkSpace,
and connect `git` to `gh` for both hosts so HTTPS fetches and pushes never hang
on password prompts.

1. Sign in to **Helix** (`github.helix.gsa.gov`):

   ```bash
   gh auth login --hostname github.helix.gsa.gov --git-protocol https --web
   gh auth setup-git --hostname github.helix.gsa.gov
   ```

   When the browser opens, sign in with your GSA Helix credentials and authorize
   the CLI.

2. Sign in to **commercial GitHub** (`github.com`) with your GSA-associated
   GitHub account:

   ```bash
   gh auth login --hostname github.com --git-protocol https --web
   gh auth setup-git --hostname github.com
   ```

3. Verify that both logins succeeded:

   ```bash
   gh auth status --hostname github.helix.gsa.gov
   gh auth status --hostname github.com
   ```

   **Login support tips:**
   - Always run `gh auth setup-git --hostname <host>` after `gh auth login`.
     Without it, `gh` commands work while `git clone` / `git fetch` fail with
     authentication errors.
   - Your `github.com` token needs the `repo` and `read:org` scopes (`--web`
     requests both automatically). If you logged in with a personal access token
     that cannot read org membership, run:
     `gh auth refresh --hostname github.com -s repo,read:org`.
   - If `github.helix.gsa.gov` does not resolve, you are not on the AWS
     WorkSpace or the VPN is disconnected.

## 3. Clone the kit and choose repositories to sync

1. Clone this repository. This kit repository is **public** and holds only
   scripts — never put internal repository names, logs, or access requests in
   its issues or pull requests.

   ```bash
   GH_HOST=github.com gh repo clone GSA/falcon-helix-mirror helix-mirror
   cd helix-mirror
   ```

   Later, run `git -C helix-mirror pull` to pick up script updates.

2. Run first-time setup:

   ```bash
   ./install.sh
   ```

   After checking both `gh` logins, `./install.sh`:
   - Checks which organizations you belong to on Helix and **asks which
     organization(s) you want to use** (for example `FSS19-Cloud`, so hundreds
     of repositories from older or unrelated Helix orgs are left out).
   - **Asks which repositories in that organization you want to keep synced**
     (`all`, `none`, or numbers, ranges, and names such as `1,3-5,my-service`).
   - Saves your active choices in `~/.config/helix-mirror/repos.txt` and saves
     any unselected repositories from that organization as commented-out lines
     (`# org/repo=falcon-repo`).
   - Clones and syncs visible `GSA/falcon-*` mirrors into `~/falcon` **without
     creating any GSA repositories**.

### Changing which repositories you sync later

- Edit `~/.config/helix-mirror/repos.txt`: remove `# ` to start syncing a
  repository, or add `# ` in front of a line to stop syncing it.
- Or run `./install.sh --select` to pick interactively again.
- You can also pass `--org <org>` or `--repo <name>` directly:
  `./install.sh --org FSS19-Cloud --repo supply-chain-user-interface`.

### When a mirror is not visible to you

If `./install.sh` or `./update.sh` reports `no access` / `ACCESS NEEDED`:

- It records the missing mirrors in `~/.config/helix-mirror/no-access.txt` and
  does **not** try to create them on `github.com/GSA`.
- Send your `github.com` username to a Falcon admin so they can add you to
  `falcon-devs` in GitHub (`https://github.com/orgs/GSA/teams/falcon-devs`). If
  the repository is brand-new on Helix and has not been mirrored yet, ask an
  admin to create its mirror (see the Admin guide below).
- Run `./request-access.sh` anytime to reprint the request (and file an issue if
  `HELIX_MIRROR_ACCESS_REPO` is pointed at a private repository).
- Once access is granted, run `./update.sh`. The repositories are cloned and
  dropped from `no-access.txt` automatically.

## 4. Update: pull in new Helix changes

Update every active repository in `~/.config/helix-mirror/repos.txt`:

```bash
./update.sh
```

Update **only a single repository** without scanning or checking the rest:

```bash
./update.sh supply-chain-user-interface
# or name multiple repositories:
./update.sh --repo supply-chain-user-interface --repo infrastructure
```

`--repo` (or positional arguments) accepts the Helix repository name,
`<helix-org>/<repo>`, `falcon-<repo>`, or `GSA/falcon-<repo>`.

`./update.sh` is safe to run anytime or from cron
(`0 * * * * /path/to/helix-mirror/update.sh >> ~/helix-mirror.log 2>&1`):

- It does **not** scan Helix for new organizations or repositories.
- It does **not** create new GSA repositories.
- It verifies that every target mirror is still **private** before syncing.
- It fast-forwards GSA branches and tags to match Helix without force-pushing,
  merging, or deleting branches.
- It makes sure each clone in `~/falcon` fetches **all** GSA branches, so a
  teammate's branch shows up as `origin/<branch>`.
- It fast-forwards your local branches in `~/falcon` whose upstream
  (`origin/<branch>` or `helix/<branch>`) moved ahead. It skips a checked-out
  branch that has uncommitted changes and prints a note. It never moves a
  local branch that has commits of its own.

## Working on a repository

Helix is the only source of truth for every mirrored branch. Teammates push
feature branches and open review pull requests on the `GSA/falcon-*` mirror,
then an owner/lead promotes the PR to Helix and lands it back to GSA. **Never
merge a PR directly on `github.com`.**

`sync-helix-gsa.py` reads `~/.config/helix-mirror/repos.txt` automatically, and
`--repo` accepts either the Helix name or the `falcon-` mirror name:

```bash
# 1. Promote an open GSA mirror PR straight to Helix (no local branch needed):
/path/to/helix-mirror/sync-helix-gsa.py promote \
    --repo supply-chain-user-interface --gsa-pr 1

# 2. Merge on Helix (--merge default, or --squash / --rebase), fast-forward
#    GSA for that repository, and mark the GSA mirror PR merged:
/path/to/helix-mirror/sync-helix-gsa.py land \
    --repo supply-chain-user-interface --gsa-pr 1

# Fast-forward one repository from Helix:
/path/to/helix-mirror/sync-helix-gsa.py pull \
    --repo supply-chain-user-interface

# Push a branch directly to Helix and keep GSA and ~/falcon/<repo> in step:
/path/to/helix-mirror/sync-helix-gsa.py push \
    --repo supply-chain-user-interface --branch my-change --pr

# Check how GSA and Helix differ, without changing anything:
/path/to/helix-mirror/sync-helix-gsa.py status -v
```

`push` works with a branch that you committed in `~/falcon/<repo>` or pushed
to the GSA mirror from another machine (for example GitHub Desktop). It
fetches both remotes, then takes the newest commit of the branch from the local
clone, Helix, and GSA. It fast-forwards Helix and GSA to that commit. It also
creates or fast-forwards the local branch, unless that branch is checked out
with uncommitted changes. It never force-pushes. If the branch has different
commits on different sides, it reports `DIVERGED` and pushes nothing. Merge or
rebase the branch in `~/falcon/<repo>`, then run `push` again.

---

## Admin and Tech Lead Guide (`falcon-admins`)

Repository creation, team associations, and branch merge guards are restricted
to **Falcon admins and tech leads** — members of the `GSA` team `falcon-admins`
(or `GSA` organization owners).

### Check your admin status

```bash
python3 helix_repos.py check-admin
```

This checks whether your `github.com` login is an active member of
`GSA/falcon-admins` or an owner of `GSA`.

### Give teammates access (`falcon-devs` / `falcon-admins`)

All mirror sharing happens through GSA GitHub teams in the GitHub UI:

1. Confirm the teammate's `github.com` account is already a member of the `GSA`
   organization.
2. Open the team page on GitHub and click **Add a member**:
   - Developers (push/write access on mirrors):
     `https://github.com/orgs/GSA/teams/falcon-devs`
   - Admins and tech leads (admin access on mirrors):
     `https://github.com/orgs/GSA/teams/falcon-admins`

### Create new repository mirrors

When a new repository appears on Helix and needs a private `GSA/falcon-*`
mirror, run `./install.sh --create-mirrors`:

```bash
# Create and configure a mirror for one Helix repository:
./install.sh --create-mirrors --repo FSS19-Cloud/<new-repo>

# Or check all active entries in ~/.config/helix-mirror/repos.txt and create any missing mirrors:
./install.sh --create-mirrors
```

`--create-mirrors` performs these steps in order:

1. Verifies your `falcon-admins` (or `GSA` org owner) status.
2. Lists the private `GSA/falcon-*` repositories to create and asks
   `Proceed? [y/N]` (unless `--yes` is given).
3. Clones from Helix, checks that no blob exceeds 100 MB, creates the
   **private** GSA repository with a blank description, disables GitHub Actions,
   records `refs/helix-mirror/source/...`, and pushes all branches and tags.
4. Attaches both GSA teams to the new mirror:
   - `falcon-admins` with `admin` permission
   - `falcon-devs` with `push` (write) permission
5. Applies the `helix-mirror-merge-guard` branch ruleset so PRs cannot be merged
   on `github.com` by accident.
6. Clones/updates the working copy in `~/falcon`.

### Repair team links or merge guards on existing mirrors

If a mirror was created manually or its settings drifted, an admin can re-apply
team permissions and the `helix-mirror-merge-guard` ruleset at any time:

```bash
# Link falcon-admins (admin) and falcon-devs (push) to one mirror or all administered mirrors:
python3 helix_repos.py attach-teams --repo falcon-app
python3 helix_repos.py attach-teams --all

# Re-apply the branch merge-guard ruleset to one mirror or all administered mirrors:
./protect-mirrors.sh --repo falcon-app
./protect-mirrors.sh --all
```

With `helix-mirror-merge-guard`, every role that can push (`write`, `maintain`,
`admin`) bypasses the branch update rule so `update.sh`, feature-branch pushes,
and `land` keep working, while GitHub blocks plain PR merges unless someone
deliberately ticks `--admin` / "bypass rules" (never do either).

---

## Mirror source identity

When a mirror is created, the kit records which Helix repository it came from in
the ref `refs/helix-mirror/source/<host>/<owner>/<repo>` on the GSA repository
(the description stays blank). Before syncing, `plan`, `pull`, `status`, and
`push` refuse with `SOURCE MISMATCH` if the mirror records a different source,
or, for mirrors made before this check existed, if `helix/<default>` and
`origin/<default>` share no history. Nothing is pushed to either side in that
case.

## Safety rules

- Mirrors are never created by default (`./install.sh` and `./update.sh` only
  sync existing mirrors unless an admin passes `--create-mirrors`).
- Mirrors are created with a blank description.
- A mirror is only pushed to after it is confirmed **private**, with no GitHub
  Pages site and with GitHub Actions turned off (on creation).
- If a mirror ever stops being private, the scripts stop syncing it and report
  `UNSAFE ... NOT private`. Make it private straight away.
- Syncing (`./install.sh`, `./update.sh`, `sync-helix-gsa.py pull`) never
  force-pushes, merges, or deletes anything. If a branch has changed on both
  Helix and GSA, it is reported as `DIVERGED` and skipped for a human to
  reconcile.
- Any repository with a file over 100 MB is refused because `github.com`
  rejects blobs over 100 MB.

## Naming

| Selected Helix repository | GSA mirror |
| --- | --- |
| `FSS19-Cloud/supply-chain-user-interface` | `GSA/falcon-supply-chain-user-interface` |
| `FSS19-Cloud/infrastructure` and `other-team/infrastructure` (when both orgs are selected) | `GSA/falcon-FSS19-Cloud-infrastructure`, `GSA/falcon-other-team-infrastructure` |

A destination name is saved in `~/.config/helix-mirror/repos.txt` the first time
it is chosen and never changes after that. Empty Helix repositories are skipped
until someone pushes commits to them.

## Settings

Override these with environment variables if needed:

| Variable | Default |
| --- | --- |
| `HELIX_MIRROR_INTO` | `~/falcon` (where local working clones live) |
| `HELIX_MIRROR_REPOS` | `~/.config/helix-mirror/repos.txt` |
| `HELIX_MIRROR_PREFIX` | `falcon-` |
| `GITHUB_DEST_ORG` | `GSA` |
| `HELIX_MIRROR_DEVS_TEAM` | `falcon-devs` (`push` access on mirrors) |
| `HELIX_MIRROR_ADMINS_TEAM` | `falcon-admins` (`admin` access on mirrors) |
| `HELIX_MIRROR_ACCESS_REPO` | `GSA/falcon-helix-mirror` (issues are filed only if this repo is private; leave empty to disable) |
| `HELIX_HOST` | `github.helix.gsa.gov` |
| `HELIX_ORG` | *(unset)* — optional default Helix org filter for `discover` |

## Troubleshooting

| Message | Fix |
| --- | --- |
| `not logged in to <host>` | Run both `gh auth login` and `gh auth setup-git` for that host (Step 2). |
| `cannot resolve github.helix.gsa.gov` / `network path ... blocked` | Run on the AWS WorkSpace and confirm the VPN is connected. |
| `ACCESS NEEDED` / `no access` | Your `github.com` account cannot see the GSA mirror. Confirm GSA org membership and ask an admin to add you to `falcon-devs` on GitHub. |
| `not an active member of GSA/falcon-admins` | Only `falcon-admins` members or GSA org owners can run `--create-mirrors` or `attach-teams`. |
| `blob over 100MB` | Clean up large files on Helix before mirroring, or keep the repository commented out in `repos.txt`. |
| `DIVERGED` | The branch changed on both Helix and GSA. Reconcile it by hand in `~/falcon/<repo>`. |

## Files

| File | Purpose |
| --- | --- |
| `install.sh` | Interactive org/repo setup and initial clone/sync (`--create-mirrors` for admins) |
| `update.sh` | Fast-forward all selected mirrors, or a single repository (`./update.sh <repo>`) |
| `request-access.sh` | Prints (and, if configured on a private repo, files) a team-access request |
| `protect-mirrors.sh` | For admins: applies the `helix-mirror-merge-guard` ruleset to mirrors |
| `common.sh` | Shared configuration and sync/admin helpers |
| `helix_repos.py` | Helix org/repo discovery, privacy checks, team attachment, and branch protection |
| `mirror-helix-to-github.sh` | Creates and populates new private GSA mirrors from Helix |
| `sync-helix-gsa.py` | Syncs clones/mirrors, promotes GSA mirror PRs to Helix, and lands Helix PRs back to GSA |
| `verify-mirror.sh` | Read-only check that a mirror's branch and tag tips match Helix |

Tests (offline, no network): `python3 -m unittest discover -p 'test_*.py'`.
