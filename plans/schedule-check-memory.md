---
status: done
depends: []
specs:
  - specs/architecture.md
issues: []
pr: 137
---

# Plan: Keep the schedule check inside its memory, and one feed from stopping the rest

## Scope

`gtfs_schedule_check` has been killed for memory every day since December 17,
2026, so no feed's new schedule has been ingested since December 16. Cut the
memory the digest needs, and stop one feed from losing every other feed's
update.

**In scope:** the `gtfs-digester` upgrade; digesting each feed in its own
process; naming failed feeds in the check's metadata.

**Out of scope:** the run worker's memory limit (an option, see Notes); alerting
on failed runs; `gtfs_schedule_ingest`, which already runs once per feed.

## Implements

- [specs/architecture.md](../specs/architecture.md): § Orchestration model, the
  two rules under GTFS Schedule.

## Approach

1. Upgrade `gtfs-digester` from 0.2.1 to 0.5.1. Version 0.5.0 streams the
   fingerprint instead of building Python lists, and 0.5.1 parses without a
   second copy of each file. Its releases state that no digest changes.
2. Download each zip to a temporary directory and digest it in a new process
   (`schedule_digest.py`). The zip and the parsed tables are released before the
   next feed. If the kernel kills the process, the check records that feed as
   failed and goes on.
3. Add `failed_partition_keys` to the check's metadata.

## Validation

- [x] Digests are the same on 0.2.1 and 0.5.1 for at least three real feeds, the
      current Chicago (CTA) feed among them
- [x] A real run of the job on the three largest feeds stays under the run
      worker's 4 GiB
- [x] With less memory than the CTA feed needs, the check loses only that feed
- [x] `ruff check`, `ruff format --check`, `mypy` and `pytest` pass
- [ ] Post-deploy: the check succeeds, ingest runs follow, and new
      `metadata.json` objects appear under `schedules/`

## Risks / unknowns

- **A failed feed no longer fails the run.** A feed that is too large now shows
  only as an error line and in `failed_partition_keys`, as a failed download
  already did. An alert should read that key.
- **`polars` is a new dependency.** `gtfs-digester` imports it, which adds to
  the code server's import time (§ Components, the 30-second limit).

## Notes

- Cause: CTA republished its feed on December 16 with 5,933,500 `stop_times`
  rows, up from 3,161,340. Its digest alone peaked at 4,469 MiB on 0.2.1, over
  the run worker's 4 GiB. On 0.5.1 it peaks at 2,530 MiB.
- Digests matched on both versions for four archives: NYCT Brooklyn bus, SEPTA
  bus, and the December 7 and current CTA feeds.
- The job on three real feeds, under a hard limit on all its processes together:
  at 4,096 MiB it peaked at 2,797 MiB and succeeded; at 2,400 MiB only the CTA
  digest was killed, and the feeds before and after it were digested.
- Raising the run worker's memory to 8Gi in `tf/dagster.tf` stays an option if a
  feed outgrows this. It would apply to every run.
- `polars` adds about 0.26 seconds locally to importing the definitions. Not
  measured on Cloud Run.

## Follow-ups

- Issue [#136](https://github.com/JarvusInnovations/gtfs-realtime-archiver/issues/136):
  alert on failed runs, and on feeds that stay in `failed_partition_keys`.
