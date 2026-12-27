---
status: done
depends: []
specs:
  - specs/architecture.md
issues: []
pr: 133
---

# Plan: Start the code server well inside its probe window

## Scope

The v0.14.2 deploy failed because the new Dagster code server revision did not
finish importing the pipeline within 30 seconds. Earlier revisions finished in
20 to 28 seconds, so any slow start could fail a release. Cut the import work
and give startup more CPU.

**In scope:** the `google-api-core` upgrade, and `code_server_resources` in
`tf/dagster.tf`.

**Out of scope:** the probe settings and the startup CPU boost, which the
registry module hardcodes or leaves out; whether the code server service is
needed at all (see Notes).

## Implements

- [specs/architecture.md](../specs/architecture.md): § Components, the code
  server's 30-second start limit.

## Approach

1. Upgrade `google-api-core` from 2.28.1 to 2.46.2 in `uv.lock`. The old version
   made each generated Google client call
   `importlib.metadata.packages_distributions()` on import, which stats every
   installed file. The failed revision was inside that call when it was stopped.
2. Set `code_server_resources` to 2 CPUs, memory unchanged at 1Gi.

## Validation

- [x] In the built image, importing the definitions makes no
      `packages_distributions()` call (before: 3 calls, 12,030 file stats)
- [x] The built image's code server starts, and starts faster than 0.14.2 under
      the same local limits
- [x] `ruff check`, `mypy` and `pytest` pass
- [x] `tofu fmt -check` and `tofu validate` pass, and a plan against the live
      state with the 0.14.2 images changes only the code server's CPU limit
- [ ] Post-deploy: the next release's code server revision becomes ready, with
      well under 30 seconds from "Starting new instance" to "Started Dagster
      code server"

## Risks / unknowns

- **The gain on Cloud Run is not measured.** The local runs used an ordinary
  container, where startup takes about 8 seconds instead of 20 to 30.
- **Two CPUs may help only a little.** They made no clear difference locally. On
  Cloud Run, the webserver loads the same definitions with the CPU boost on, and
  took 12.5 seconds on average, against 15.7 for the code server.
- **Import time grows with each dependency.** The
  post-deploy timing says how much margin is left.

## Notes

- Startup times on Cloud Run, from instance start to "Started Dagster code
  server", for revisions 38 to 42: 23.8, 20.0, 22.4, 28.3 and 26.0 seconds.
  Revision 43 was stopped at 30.2 seconds.
- The dependency layer of the 0.14.2 image is identical to 0.14.1's, so no
  dependency change caused the failure.
- The probe allows three attempts of 30 seconds, but Cloud Run stopped the
  container when the first one timed out. Its documentation describes
  `failureThreshold` as the number of retries and does not explain this.
- The request log shows no requests to the code server service from December 20
  to 27. The webserver and daemon load the definitions in their own processes
  (see the comment in `deploy/dagster.yaml`), so the failure did not stop
  schedules or sensors.
- `google-api-core` 2.46.2 logs a `FutureWarning` per Google client about
  `grpcio` older than 1.83.0. It is harmless until Google raises the minimum,
  announced for April 2027.

## Follow-ups

- Tracked as: a startup CPU boost and configurable probe for the split-mode code
  server in the registry module
  (`JarvusInnovations/terraform-google-dagster-cloud-run`). Version 0.6.1, the
  latest, has neither.
