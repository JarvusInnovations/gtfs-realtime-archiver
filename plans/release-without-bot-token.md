---
status: done
depends: []
specs:
  - specs/architecture.md
issues: []
pr: 142
---

# Plan: Release without a bot token

## Scope

The release workflows used `BOT_GITHUB_TOKEN`, a personal access token that
expires January 3, 2027. Move them to GitHub's built-in token, and keep each
release deploying.

**In scope:** the three release workflows, `deploy.yaml`, and the release skill.

**Out of scope:** the repository setting and the unused secret, which an admin
changes; publishing a release to test this.

## Implements

- [specs/architecture.md](../specs/architecture.md): releases deploy images. The
  behavior does not change, so neither does the spec.

## Approach

1. `release-prepare.yml` and `release-publish.yml`: pass `github.token`, with the
   permissions each job needs.
2. GitHub starts no `on: release` workflow for a release the built-in token made.
   `release-publish.yml` names `deploy.yaml` in the action's
   `dispatch-workflows`, which starts it with `workflow_dispatch` at the new tag.
3. `deploy.yaml`: accept that dispatch, take the version from its `release-tag`
   input, refuse to run anywhere but at that tag, and recognize a prerelease by
   its tag, because a dispatched run has no release event.

## Validation

- [x] `actionlint` passes
- [x] Each trigger path read through, with the result in the pull request
- [ ] Post-merge: setting *Allow GitHub Actions to create and approve pull requests* is on
- [ ] Post-deploy, next release: one Deploy run, event `workflow_dispatch`, at the new tag,
      and it deploys that version
- [ ] Post-deploy: next push to `develop` after that release opens a new Release PR

## Risks / unknowns

- **Only a real release tests this.** If no deploy starts, run it by hand:
  `gh workflow run deploy.yaml --ref vX.Y.Z -f release-tag=vX.Y.Z`.
- **The built-in token cannot release a commit whose workflow files differ from
  the default branch.** Do not merge a workflow change to `develop` between
  merging a Release PR and its release appearing.

## Notes

- A reusable workflow (`workflow_call`) was the other way to start the deploy. It
  would run at `main`, not at the tag, so the checkout and every image tag would
  need the tag passed in. A dispatch at the tag leaves them as they were.

## Follow-ups

- None.
