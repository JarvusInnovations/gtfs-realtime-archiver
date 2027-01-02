---
name: release
description: Cut a release for the gtfs-realtime-archiver. Use this when the user says "release", "deploy", "cut a release", "ship it", "push to production", or wants to get changes from develop into production. Also use when asked to update release PR notes or check release PR status.
---

# Release Process

The gtfs-realtime-archiver uses an automated develop → main release PR workflow. Never push directly to main.

## Flow

1. All work goes to `develop` branch
2. An automated GitHub Action creates/updates a release PR (develop → main) with an auto-incremented version
3. The PR has a comment with a changelog of all commits since last release
4. Before merging, update the PR description with release notes and optionally bump the version in the PR title
5. Merge the PR
6. The `Release: Publish PR` workflow creates the tag and release, then starts the deploy workflow at that tag

The workflows use GitHub's built-in token, so there is no token secret to keep or renew. Two things follow from that:

- The repository setting **Allow GitHub Actions to create and approve pull requests** (Settings → Actions → General) must be on, or the prepare workflow cannot open the release PR.
- GitHub starts nothing from a release the built-in token made. `release-publish.yml` therefore names `deploy.yaml` under `dispatch-workflows`. A new workflow that must run after a release has to be added there, with a `workflow_dispatch` trigger that takes a `release-tag` input.

## Step-by-step

### 1. Wait for in-flight actions to finish

Recent pushes to develop may have triggered CI or release PR update workflows. Wait for them to complete before proceeding — the release PR's changelog comment won't be current until the prepare action finishes.

```bash
gh run list --repo JarvusInnovations/gtfs-realtime-archiver --limit 5 --json status,name,databaseId,conclusion
```

If any runs are `in_progress` or `queued`, watch them:

```bash
gh run watch {RUN_ID} --repo JarvusInnovations/gtfs-realtime-archiver
```

### 2. Check the release PR

```bash
gh pr list --repo JarvusInnovations/gtfs-realtime-archiver --state open
```

There should be one open PR titled "Release: v{X.Y.Z}" from develop → main.

### 3. Review the changelog

The PR has a comment with all commits pending for this release:

```bash
gh api repos/JarvusInnovations/gtfs-realtime-archiver/issues/{PR_NUMBER}/comments --jq '.[].body'
```

### 4. Write release notes

Split the changelog entries into two sections:

- **Improvements** — user-facing changes. Users are downstream data consumers and Dagster admins. Things like new data endpoints, new schedule URLs, new BigQuery tables, inventory changes.
- **Technical** — internal/backoffice changes. CI fixes, dependency bumps, refactors, code quality, infrastructure changes.

Look at previous releases for the format:

```bash
gh release view v0.8.0 --repo JarvusInnovations/gtfs-realtime-archiver --json body -q '.body'
```

### 5. Update the PR

```bash
gh pr edit {PR_NUMBER} --repo JarvusInnovations/gtfs-realtime-archiver \
  --title "Release: v{X.Y.Z}" \
  --body "$(cat <<'EOF'
## Improvements

- feat: description @author

## Technical

- fix: description @author
EOF
)"
```

Version bumping guidelines:

- **Patch** (0.8.0 → 0.8.1): bug fixes, dependency bumps, CI fixes
- **Minor** (0.8.0 → 0.9.0): new features, new data endpoints, new assets
- **Major**: breaking changes to the public data format or API

### 6. Verify CI passes

The CI workflow runs on every push to develop, and its results show on the PR. Wait for the checks on the latest commit to pass — one of the in-flight actions from step 1 will be the CI run for the most recent push.

```bash
gh pr checks {PR_NUMBER} --repo JarvusInnovations/gtfs-realtime-archiver
```

`Release: Validate PR` checks the title. When the PR is first opened, GitHub holds that run for approval because a workflow opened the PR. Editing the title or body in step 5 starts a fresh run without approval; selecting **Approve workflows to run** on the PR releases the held one.

All checks must pass before merging. If there are failures, fix on develop and push — the PR updates automatically.

### 7. Merge (user does this)

Do NOT merge the PR yourself. Tell the user it's ready and let them merge.

### 8. After merge — watch the automated release + deploy

After the PR merges to main, `Release: Publish PR` creates the tag and release and starts `Deploy` at the tag. Watch both:

```bash
# Watch the release creation action
gh run list --repo JarvusInnovations/gtfs-realtime-archiver --workflow release-publish.yml --limit 1

# Then watch the deploy it starts: event workflow_dispatch, branch v{X.Y.Z}
gh run list --repo JarvusInnovations/gtfs-realtime-archiver --workflow deploy.yaml --limit 1
gh run watch {DEPLOY_RUN_ID} --repo JarvusInnovations/gtfs-realtime-archiver
```

The deploy workflow builds container images, pushes to GHCR + Artifact Registry, runs `tofu apply`, and verifies the health endpoint.

If the release exists but no deploy run started, start it by hand. Do not re-run the publish job: it fails because the release exists.

```bash
gh workflow run deploy.yaml --repo JarvusInnovations/gtfs-realtime-archiver \
  --ref v{X.Y.Z} -f release-tag=v{X.Y.Z}
```

If the publish job failed before creating the release (for example with a 403), publish the release by hand from `main`. A release made by a person starts the deploy by itself.

### 9. Verify and sync

```bash
# Verify the deployment
curl -s https://archiver.gtfsrt.io/health | jq .version

# Fetch the new tag locally
git fetch --tags
```

## Important

- **Never push to main.** Only push to develop. Main is protected and updated via the release PR.
- **Never merge without user approval.** Present the PR as ready and let the user decide.
- Prerelease tags (e.g., `v0.8.0-rc.1`) build and push containers but skip the deploy job.
- If tofu changes are needed before the release (e.g., BigQuery tables, IAM), apply them manually with `cd tf && tofu apply -concise` targeted at specific resources.
