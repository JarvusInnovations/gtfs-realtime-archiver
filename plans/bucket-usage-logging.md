---
status: in-progress
depends: []
specs:
  - specs/behaviors/published-artifacts.md
  - specs/architecture.md
issues: []
---

# Plan: Usage logs and a download alert for the public bucket

## Scope

The parquet bucket has no access logs, so there is no way to see who downloads
how much, and a bulk copy is invisible until the bill. Record every request and
alert when the volume sent is unusually high.

**In scope:**

- Cloud Storage usage logs on the parquet bucket, delivered to a private bucket
  with bounded retention.
- A Cloud Monitoring alert policy on bytes sent, with the threshold, window and
  notification channels as variables.
- The roles the release deployer needs to manage the alert policy and the
  optional email channel.
- A documented way to total downloads per requester from the logs.

**Out of scope:** anything that limits downloads (a CDN, rate limiting,
requester-pays access, an automatic cutoff); logs for the private protobuf
bucket; the pipeline alerts of #92 and #114, which define no notification
channel to reuse yet; applying the change.

## Implements

- [specs/behaviors/published-artifacts.md](../specs/behaviors/published-artifacts.md)
  — § Retention and access, § Usage logging and download alert.
- [specs/architecture.md](../specs/architecture.md) — § Components.

## Approach

1. `tf/storage.tf`: a `logging` block on the parquet bucket, the log bucket, and
   `objectCreator` on it for the Google group that delivers usage logs.
2. `tf/monitoring.tf`: a threshold condition on
   `storage.googleapis.com/network/sent_bytes_count`, aligned with
   `ALIGN_DELTA` over the window and summed across methods and response codes.
3. `tf/wif.tf`: `monitoring.alertPolicyEditor` for the deployer, and
   `monitoring.notificationChannelEditor` only when an email channel is created.
4. README section, `.claude/CLAUDE.md` tree.

## Validation

- [ ] `tofu fmt -check` and `tofu validate` pass (no backend, no live state)
- [ ] With a mocked provider: the defaults create no channel, an empty address
      counts as unset, an address plus an existing channel gives the policy two
      channels, and a window over 25 hours is refused
- [ ] The README query totals synthetic logs in the documented format, dropping
      a duplicate row, reading a file with an appended column, and leaving out
      rows older than the window
- [ ] After the apply: log objects arrive in the log bucket and include
      anonymous requests made through `parquet.gtfsrt.io`
- [ ] After the apply: the alert condition shows data for the bucket

## Risks / unknowns

- **The deployer gains a role in the apply that first needs it.** IAM changes
  can take minutes to propagate, so the first release may fail on the alert
  policy. Running the deploy again finishes it.
- **The normal daily volume is unknown**, so the default threshold comes from
  the archive's size and may need tuning.

## Notes

## Follow-ups
