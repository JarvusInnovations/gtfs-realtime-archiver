---
status: in-progress
depends: []
specs:
  - specs/architecture.md
issues: []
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

- [ ] Digests are the same on 0.2.1 and 0.5.1 for at least three real feeds, the
      current Chicago (CTA) feed among them
- [ ] A real run of the job on the three largest feeds stays under the run
      worker's 4 GiB
- [ ] With less memory than the CTA feed needs, the check loses only that feed
- [ ] `ruff check`, `ruff format --check`, `mypy` and `pytest` pass
- [ ] Post-deploy: the check succeeds, ingest runs follow, and new
      `metadata.json` objects appear under `schedules/`

## Risks / unknowns

- **A failed feed no longer fails the run.** A feed that is too large now shows
  only as an error line and in `failed_partition_keys`, as a failed download
  already did. An alert should read that key.
- **`polars` is a new dependency.** `gtfs-digester` imports it, which adds to
  the code server's import time (§ Components, the 30-second limit).
