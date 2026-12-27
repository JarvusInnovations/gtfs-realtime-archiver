---
status: done
depends: []
specs:
  - specs/behaviors/published-artifacts.md
issues: []
pr: 134
---

# Plan: Let the download alert notify a Slack channel

## Scope

The download alert has no notification channel, and releases have no way to pass
one. Let a release attach an existing Cloud Monitoring channel, and document how
to create one for Slack.

**In scope:** passing `alert_notification_channel_ids` through `deploy.yaml`,
validating its format, and the README steps.

**Out of scope:** creating the Slack channel, which needs a person to authorize
it in Slack; passing `alert_email_address` through releases.

## Implements

- [specs/behaviors/published-artifacts.md](../specs/behaviors/published-artifacts.md):
  § Usage logging and download alert, the notification channels.

## Approach

1. `deploy.yaml`: set `TF_VAR_alert_notification_channel_ids` on the plan step
   from the Actions variable `ALERT_NOTIFICATION_CHANNEL_IDS`, or `[]` when it is
   unset. The apply step uses the saved plan.
2. `tf/variables.tf`: reject a malformed channel name at plan time.
3. `tf/wif.tf`: let the deployer read notification channels when any are given.
   Its alert policy role does not include that permission.
4. README: the steps to create the channel and set the variable.

## Validation

- [x] `tofu fmt -check` and `tofu validate` pass
- [x] Against the live state, `[]` plans no change to the alert policy, a
      channel name is added to it, and a malformed name is refused
- [ ] After the channel exists and a release has run: the alert policy lists the
      channel

## Risks / unknowns

- **The channel must exist before the release that names it.** Otherwise the
  apply fails on the alert policy.
- **The deployer may gain the read role in the apply that first needs it**, and
  IAM changes can take minutes. If that apply fails, run the deploy again.
  Whether Cloud Monitoring checks the permission at all is not confirmed.

## Notes

- Creating the channel in OpenTofu would need a Slack bot token. The repository
  pins OpenTofu 1.8.8, and write-only attributes need 1.11, so the token would be
  stored in the state in plain text.
- A Monitoring webhook cannot post straight to a Slack incoming webhook: it sends
  Google's own JSON format, and Slack expects a `text` field.

## Follow-ups

- None.
