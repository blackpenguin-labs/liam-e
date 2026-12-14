# Before publication

As of 2026-12-03. The repository is public. This page records the decision on how it was
published, what the last check before the switch found, and the settings checklist. The ongoing
rules are in [AGENTS.md](../AGENTS.md), section “Publication and private data”.

## Decision of 2026-11-22

The owner chose option (a): this repository becomes public as it is, with its full history.

- **No second repository and no history rewrite.** A rewrite with `git filter-repo` would not
  remove the old commits from GitHub: the read-only `refs/pull/*` refs and force-pushed states
  keep them reachable, and only GitHub support can delete them. All commit hashes would change,
  so references in issues, pull requests and docs would point nowhere.
- **The Mistral IDs leave the current state, not the history.** Organization, workspace and
  app IDs are identifiers, not credentials: the Studio gateway still needs a browser session or
  a workspace key. They were in `mistral.json` until 2026-11-22 and remain in older commits,
  which the owner accepts. Without the `deployment` block a deploy from another checkout
  creates its own app. liam-e's app is deployed with `tools/deploy.sh`, which takes the IDs
  from an ignored local file ([below](#deploying-without-ids-in-the-repository)).
- **License: Apache-2.0**, copyright holder `plagor44-ux`. See [LICENSE](../LICENSE) and
  [NOTICE](../NOTICE). The scaffold and two of the agent skills already come from Mistral AI
  under Apache-2.0.
- **`Claude-Session` lines stay** in commits and pull requests. Only the session ID becomes
  public; the session itself stays private.

## Findings of 2026-11-22

All tracked files, the Git history of all branches, the texts and edit histories of all issues
and pull requests on GitHub, the workflows and the GitHub settings were checked.

- **Secrets:** none found. The CI job `secrets` runs gitleaks over the history of all branches.
  Thirteen commits that are reachable on GitHub only because of force-pushes were checked
  separately; they are clean as well.
- **Files on `main`:** `tests/test_public_repo_hygiene.py` passes. The pull request that updated
  this page also added the license files, removed the scheduled OpenWiki workflow (it failed on
  every run and held write permissions), replaced a local path and agent tool names in two
  docs with neutral wording, made the remaining test identifiers visibly synthetic and took the
  Mistral IDs out of `mistral.json`. The hygiene test now also flags paths under `~/` and
  `~<user>/`, and the Mistral IDs in any tracked file.
- **History:** older commits still contain the Mistral IDs (`mistral.json` up to 2026-11-22,
  implementation plan of 13.11.), two links to private Claude artifacts and the name of another
  of the owner's projects. The links, the project name and the IDs in the plan were removed from
  `main` on 2026-11-17, the IDs in `mistral.json` on 2026-11-22. Commits carry the author's first name, GitHub noreply
  addresses and `Claude-Session` links. Decision (a) accepts this.
- **Issues and pull requests:** no uploaded images or attachments. Some pull request
  descriptions and their edit histories name the review profiles of the tools used, the models
  behind them and internal run IDs. This is not private information.
- **Actions:** `.github/workflows/ci.yml` is safe for a public repository: no
  `pull_request_target`, read-only token, no secrets, actions pinned to full commit SHAs. Logs
  of past runs become public with the repository.

## Deploying without IDs in the repository

`bash tools/deploy.sh <commit>` deploys a commit from `origin/main` to the existing app. The
steps and the format of the ignored `mistral.deployment.json` are in
[Providers and operations](providers-and-operations.md#deployment-in-mistral-studio).

- **Why `--from-disk`:** a plain `mistral deploy` builds the pushed commit and reads the
  `deployment` block from it. With the block written only locally, CLI 0.18.1 stops with exit
  code 7 because the tree is dirty. `mistral deploy --from-disk` uploads the working directory
  instead. A test with CLI 0.18.1 against a separate test app on 2026-11-22 showed that without
  `--yes` it updates the existing app and creates no new one, changes no files, commits or
  remote refs, and does not upload a git-ignored file.
- **Experimental:** the CLI marks `--from-disk` as experimental. The first deploy through the
  script also shows whether it works from a fresh clone and whether `mistral apps list --json`
  lists the app ID where the script finds it.
- **Way back:** if `--from-disk` changes or goes away, revert the commit “fix: take the Mistral
  deployment IDs out of mistral.json”. That restores the block and the hygiene test's exception
  for `mistral.json`. Then deploy with `mistral login` and `mistral deploy` from a clean
  checkout of `main`; the Mistral GitHub App needs access to the repository. The IDs are then
  in the current state again, which needs a new decision of the owner.

## Smaller open decisions

- **Author name:** keep the first name in commit metadata (recommended), or use the GitHub
  login as `user.name` from now on. The history keeps the first name either way.
- **Tool names in pull request texts:** accept (recommended), or edit the texts before the
  switch and delete the old revisions under “Edited”.
- **Old test UUID:** a test UUID that was replaced by a synthetic value is still in the
  history. Confirm once that it is not the owner's Mistral user ID.
- **Conduct reports:** [CODE_OF_CONDUCT.md](../CODE_OF_CONDUCT.md) points to GitHub's “Report
  content” form. According to GitHub's documentation, reports to repository admins can be
  enabled only for repositories owned by an organization, so for this repository the form
  reaches GitHub Support. Accept this, or name a private channel to the maintainer.

## Checklist

The repository settings ticked below were verified read-only through the GitHub API on
3 December 2026. Unticked items were not verified for this update.

**Before the switch, in the repository:**

- [x] `LICENSE` and `NOTICE` (Apache-2.0); README section “License”.
- [x] Scheduled OpenWiki workflow removed; the generated `openwiki/` pages stay.
- [x] Local path and agent tool names removed from the docs; the hygiene test flags `~/` paths.
- [x] Visibly synthetic test IDs and reserved example domains; origin of the audio sample in
  `NOTICE`.
- [x] Mistral IDs out of `mistral.json`; deploys through `tools/deploy.sh`; the hygiene test
  flags the IDs in any tracked file.
- [x] README for public readers, CONTRIBUTING.md for external contributors,
  CODE_OF_CONDUCT.md (Contributor Covenant 2.1), SECURITY.md with the reporting form, and
  `.github/dependabot.yml` for monthly `github-actions`, `bun` and `uv` updates.
- [ ] CI green on `main`, including the job `secrets`.
- [ ] First deploy through `tools/deploy.sh` after the merge.

**Before the switch, in the GitHub settings:**

- [x] *Actions → General:*
  - Require approval for fork pull request workflows from all external contributors.
  - Keep “Workflow permissions” at *Read* (already set).
  - Keep “Allow GitHub Actions to create and approve pull requests” off (already off).
  - Allow only selected actions, or require actions to be pinned to a full-length commit SHA.
    The workflow is already pinned.
- [ ] *General → Features:* turn off Wiki and Projects (both are empty).
- [ ] *General → Pull Requests:* turn on “Automatically delete head branches”. Optionally delete
  the old branches on `origin`; they were checked and are clean.
- [ ] *General → Social preview:* upload `docs/assets/social-preview.png`. Set a description and
  topics (both empty).
- [ ] Optional: delete old Actions runs, including the failed OpenWiki runs.

**The switch:**

- [x] *General → Danger Zone → Change visibility → Public.* This only looks reversible: clones,
  forks and third-party caches cannot be recalled.

**Right after the switch:**

- [x] *Security → Private vulnerability reporting:* turn on. SECURITY.md and the issue form
  already point to it.
- [x] *Security → Secret scanning* and *Push protection:* turn on, then review the first alerts.
  Secret scanning also scans the history. On 3 December 2026 there were no alerts.
- [x] *Security → Dependabot alerts* and *Dependabot security updates:* turn on.
  `.github/dependabot.yml` asks for monthly updates of the pinned actions and of the `bun` and
  `uv` workspaces.
- [ ] Optional: *Code scanning → CodeQL default setup*.
- [x] *Rules → Rulesets* for `main` (ruleset “Protect main”):
  - changes only through pull requests, with 0 required approvals (single owner);
  - required checks as GitHub lists them after a CI run: “bun run check”, “Web tests”,
    “pytest”, “Postgres contract suite” and “Secret scan (gitleaks)” (the job IDs `check`,
    `web-test`, `pytest`, `pg-contract` and `secrets` do not appear there);
  - block force pushes and deletion;
  - nobody may bypass the ruleset (no bypass actors, the owner's choice).
- [ ] *Insights → Community standards:* check README, LICENSE, CODE_OF_CONDUCT.md,
  CONTRIBUTING.md, SECURITY.md and the templates.

## What will never be public

Workspace secrets in Studio, the local `.env`, the deployment database and traces in Studio.
