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

## 4. Update: compare both sides and copy changes

`./install.sh` creates `helix-sync` as a shortcut file in `~/.local/bin`. Add
`~/.local/bin` to your `PATH` if needed, or run `./update.sh` from the kit
folder.

1. Run `helix-sync` (or `./update.sh`) to check all active repositories in
   `~/.config/helix-mirror/repos.txt`:

   ```bash
   helix-sync
   ```

   Pass repository names to check only those repositories:

   ```bash
   helix-sync my-service
   ./update.sh --repo my-service --repo my-other-service
   ```

   `helix-sync` accepts `<repo>`, `<helix-org>/<repo>`, `falcon-<repo>`, or
   `GSA/falcon-<repo>`.

2. Read the report of branches, commits, and pull requests (PRs — requests to
   review and merge a branch) for each repository.
3. Type the menu number for the direction you want to copy:

   ```text
   What do you want to copy?
     1) Copy Helix (github.helix.gsa.gov) -> commercial GitHub (github.com/GSA): 1 branch(es), 2 commit(s) listed above
     2) Copy commercial GitHub (github.com/GSA) -> Helix (github.helix.gsa.gov): send 1 PR(s) to Helix for review and merge 1 PR(s) approved on Helix, as listed above
     3) Both of the above
     4) Nothing. Change nothing on Helix or commercial GitHub.
   Type a number (1-4):
   ```

4. If `helix-sync` shows the `[y/N]` prompt with that same Helix action text,
   type `y` to confirm. Menu option 2 and the `[y/N]` prompt can also include
   `update commercial GitHub for N PR(s) already merged on Helix`.

### What `helix-sync` checks and prints

`helix-sync` verifies that each target mirror is private. It never scans Helix
for new organizations or repositories. It never creates GSA repositories. It
fetches all branches and tags from both remotes. Teammate branches appear as
`origin/<branch>` in `~/falcon`.

Mirror PRs do not need an approval on commercial GitHub. For each repository,
`helix-sync` prints a compact report with no URLs:

```text
my-service   (Helix ORG/my-service <-> GitHub GSA/falcon-my-service)
  From Helix:
    master  1 commit  Pat  Dec 18 3:26 PM  Fix totals
  To Helix:
    merge  #3  date-parser     Fix the date parser  pat  Helix #5 approved by sam
    send   #4  nightly-report  Add nightly report   lee  1 commit
    wait   #1  ui-tweaks       Tweak the UI         pat  Helix #4 not approved yet
    skip   #2  spike           Try a new parser     lee  draft
  GitHub branches with no PR (not sent):
    ...
  Changed on both sides (not copied):
    ...
```

`helix-sync` drops branch prefixes such as `feature/` and cuts branch names to
28 characters. Pass `-v` (`--verbose`) to list each commit under each line and
show step-by-step output. Without `-v`, step output appears only when a step
fails.

- **From Helix**: new or ahead branches and new tags on Helix.
- **To Helix**: open mirror PRs, each with its action:
  - `merge`: approved on Helix at the current head commit (no changes
    requested).
  - `send`: no Helix PR yet, or new commits for an existing Helix PR (older
    Helix approvals no longer count).
  - `finish`: already merged on Helix; only commercial GitHub needs the update.
  - `wait`: on Helix, not approved yet (`helix-sync` does nothing).
  - `skip`: draft (mark "Ready for review" to send), from a fork, 2+ open Helix
    PRs, or the Helix PR targets a different base branch.
- **GitHub branches with no PR (not sent)**: mirror branches ahead of Helix with
  no open PR.
- **Changed on both sides (not copied)**: diverged branches that a person must
  fix manually.

### What each copy direction does

- **Helix -> commercial GitHub**: fast-forwards (moves branch pointers forward
  without a merge commit) GSA branches, tags, and local branches in `~/falcon`
  that track `origin/<branch>` or `helix/<branch>`. It never force-pushes
  (overwrites remote history), merges, or deletes branches. It skips any
  checked-out branch that has uncommitted changes. It never moves a local branch
  that has its own commits.
- **Commercial GitHub -> Helix**: runs the `merge`, `send`, and `finish` actions
  from `To Helix`:
  - `send`: pushes the branch to Helix and opens or updates the Helix PR.
  - `merge`: checks the Helix PR again right before merge, then merges on Helix
    with the chosen strategy. It updates commercial GitHub, and the mirror PR
    shows merged.
  - `finish`: updates commercial GitHub from Helix and marks the mirror PR
    merged (opens no new Helix PR and needs no new approval).
- **Both**: copies Helix -> commercial GitHub, then runs Commercial GitHub ->
  Helix.
- **Nothing**: changes nothing on Helix or commercial GitHub.

At the end, `helix-sync` prints one timestamp and groups the summary by
repository:

```text
Summary   Fri Dec 18 2026, 3:26 PM EST
  my-service
    copied   master  1 commit             by Pat
    merged   #3      Fix the date parser  Helix #5 (merge), approved by sam
    sent     #4      Add nightly report   Helix #6
    waiting  #1      Tweak the UI         Helix #4 not approved yet
    skipped  #2      Try a new parser     draft
    FAILED   #7      ...                  <reason>
```

### Options and unattended runs (`cron`)

- `--copy helix-to-github|github-to-helix|both|none`: choose the copy direction
  without the menu.
- `--yes`: do the Helix work without the confirmation prompt.
- `--squash` or `--rebase`: combine PR commits into one commit (`--squash`) or
  replay them onto the base branch (`--rebase`) on Helix. The default is a merge
  commit (`--merge`).
- `--dry-run`: preview planned actions without changing either side.

Without a terminal (such as `cron`, a scheduled background job), `./update.sh`
copies **Helix -> commercial GitHub** only:

```cron
0 * * * * /path/to/helix-mirror/update.sh >> ~/helix-mirror.log 2>&1
```

Unattended runs never change Helix unless you pass
`--copy github-to-helix --yes`.

## Working on a repository

Helix is the source of truth for every mirrored branch. **Never merge a PR
directly on `github.com`.**

Follow these steps to review and merge a change through the GSA mirror:

1. Push your feature branch to `origin` (the `GSA/falcon-<repo>` mirror).
2. Open a mirror PR on `github.com` (keep it as a draft while you work on it).
3. Mark the mirror PR "Ready for review" when your changes are complete.
4. Run `helix-sync ship`, then type `y` at the `[y/N]` prompt. `helix-sync`
   pushes the branch and opens or updates the Helix PR for review.
5. Ask a reviewer to approve the current head commit on the Helix PR.
6. Run `helix-sync ship` again, then type `y` at the `[y/N]` prompt.
   `helix-sync` merges the PR on Helix and updates commercial GitHub.

### `helix-sync` commands

```bash
# Compare both sides and ask what to copy (same as ./update.sh):
helix-sync

# Send ready mirror PRs to Helix for review and merge Helix-approved PRs (lists them and asks once):
helix-sync ship
helix-sync ship my-service --squash

# Show differences between Helix and GSA without changing anything:
helix-sync status -v

# Run inside ~/falcon/<repo> (outside it, add --repo my-service):
helix-sync promote 12      # send open mirror PR #12 and its comments to Helix without merging
helix-sync land 12         # merge PR #12 on Helix and update the GSA mirror
helix-sync push --pr       # fast-forward the checked-out branch and open a Helix PR
```

Inside `~/falcon/<repo>`, `promote`, `land`, and `push` detect the repository
from your current directory. Outside `~/falcon/<repo>`, pass `--repo <name>`.

`ship` and `promote` also copy the mirror PR's comments, reviews, and line
comments to the Helix PR. Each copy names the author and links to the original.
Your Helix account posts them, and a review copied this way is not a Helix
approval. To copy comments added after the PR was sent, run
`helix-sync promote <number>` again; it skips comments already copied. Later
edits to a copied comment are not copied.

`push` defaults `--branch` to the checked-out branch. Pass `--branch <name>` for
a branch that you pushed to the GSA mirror from another computer. `push` fetches
both remotes. It finds the newest commit across the local clone, Helix, and GSA.
It fast-forwards Helix, GSA, and the local branch to that commit. It skips any
checked-out branch that has uncommitted changes. It never force-pushes. If the
sides have different commits, `push` prints `DIVERGED` and pushes nothing. Merge
or rebase the branch in `~/falcon/<repo>`, then run `helix-sync push` again.

### Advanced reference: `sync-helix-gsa.py`

`sync-helix-gsa.py` reads `~/.config/helix-mirror/repos.txt` automatically.
`--repo` accepts the Helix name or the `falcon-` mirror name:

```bash
# Compare both sides and choose what to copy:
/path/to/helix-mirror/sync-helix-gsa.py update --repo my-service

# Promote an open GSA mirror PR to Helix (no local branch needed):
/path/to/helix-mirror/sync-helix-gsa.py promote --repo my-service --gsa-pr 12

# Merge on Helix (--merge default, --squash, or --rebase) and update GSA:
/path/to/helix-mirror/sync-helix-gsa.py land --repo my-service --gsa-pr 12

# Fast-forward one repository from Helix only:
/path/to/helix-mirror/sync-helix-gsa.py pull --repo my-service

# Fast-forward a named branch across Helix, GSA, and ~/falcon/<repo>:
/path/to/helix-mirror/sync-helix-gsa.py push --repo my-service --branch my-change --pr

# Show branch and tag differences without changing anything:
/path/to/helix-mirror/sync-helix-gsa.py status -v
```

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
| `HELIX_MIRROR_CLI` | `helix-sync` (command link name created by `install.sh`) |
| `HELIX_MIRROR_BIN` | `~/.local/bin` (directory for the command link) |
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
| `helix-sync` | Short command for `update`, `ship`, `status`, `promote`, `land`, and `push` |
| `update.sh` | Check both sides and copy changes in the chosen direction (`./update.sh [repo]`) |
| `request-access.sh` | Prints (and, if configured on a private repo, files) a team-access request |
| `protect-mirrors.sh` | For admins: applies the `helix-mirror-merge-guard` ruleset to mirrors |
| `common.sh` | Shared configuration and sync/admin helpers |
| `helix_repos.py` | Helix org/repo discovery, privacy checks, team attachment, and branch protection |
| `mirror-helix-to-github.sh` | Creates and populates new private GSA mirrors from Helix |
| `sync-helix-gsa.py` | Syncs clones/mirrors, promotes GSA mirror PRs to Helix, and lands Helix PRs back to GSA |
| `verify-mirror.sh` | Read-only check that a mirror's branch and tag tips match Helix |

Tests (offline, no network): `python3 -m unittest discover -p 'test_*.py'`.
