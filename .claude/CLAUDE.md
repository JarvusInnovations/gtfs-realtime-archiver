# GTFS-RT Archiver - AI Assistant Guide

## Project Overview

See [README.md](../README.md) for complete project documentation including:

- Architecture and design philosophy
- Developer quickstart and setup
- Configuration reference
- Deployment instructions

See [specs/](../specs/README.md) for the normative technical specification
(architecture, behaviors, principles). [DESIGN.md](../DESIGN.md) holds
background and rationale only — it is not normative.

## Documentation Maintenance

**CRITICAL**: Keep these files synchronized with code changes:

- **README.md**: User-facing documentation
  - Update when features are added/changed/removed
  - Keep configuration examples current
  - Update deployment instructions if infrastructure changes

- **CLAUDE.md** (this file): AI assistant guidelines
  - Update when repository structure changes
  - Keep commit practices current
  - Reflect any new conventions or patterns

- **specs/**: Normative technical specification (spec-first — see below)
  - Behavior changes update the relevant spec *before* (or with) the code
  - Contract surfaces (`specs/behaviors/published-artifacts.md`) evolve
    additively only; check known consumers before any breaking change

- **specs/decisions/**: Decision records, when one is warranted (none yet;
  the directory is created with the first record)
  - Written while the options are being weighed, frozen once accepted
  - A changed mind is a new record that supersedes the old one

- **DESIGN.md**: Background and history only (NOT normative)
  - The reasoning behind a choice between options goes in a decision record
    in specs/decisions/, not here
  - Never add normative "what must be true" content here — that goes in specs/

**Rule**: If a commit changes functionality, structure, or configuration, update relevant documentation in the same commit.

## Spec-driven development (specops)

This project uses spec-driven development. `specs/` is the source of truth for what
*should be true*; `plans/` is the work-in-flight DAG that bridges specs to merged code;
`specs/decisions/` is where a decision record goes when one is warranted (none yet).
The **specops** skill (vendored at `.agents/skills/specops/`) carries the full
methodology — invoke it (the skill triggers on "spec", "plan", starting a feature,
etc.) before writing specs, planning, or building.

- **Specs lead.** Before changing behavior, change the spec; bring code into conformance
  after. Spec↔code drift is a bug, not debt. Specs merge implemented-or-planned; a spec
  still being designed rides a draft planning PR, not the main branch.
- **Never a spec-only PR.** Open the branch and PR for the *feature*, start it with the
  `docs(specs):` commits and the plan (draft PR is fine), add the implementation on the same
  branch, and merge only when the plan is complete.
- **Write down the options you weigh.** When planning weighs real alternatives, draft a
  decision record in `specs/decisions/` during that conversation, before the spec change,
  and have the human review it. It holds the reasoning and the rejected options; the spec
  holds the rule. Read a rule's linked record before proposing to change the rule. No
  real alternative, no record.
- **`plans/` is the planning system — not your built-in plan mode.** Every chunk of work
  lands as a file in `plans/` that freezes to `done` as the durable record of what got
  built. One feature branch carries decision record → spec → plan → code → closeout and merges with the plan
  complete; the issue tracker, not `plans/`, is the backlog. Don't let an ephemeral plan
  substitute for a plan file, and don't skip it for "small" changes. (Classic trap: an
  ad-hoc plan of "write spec X, then build it" that ends with neither a reviewed spec nor a
  plan file — split those into the two real artifacts.)
- **When to author a plan depends on intent:** mapping out a batch of specs → finish the
  batch first, then propose a *set* of plans; speccing one bounded feature in a mature
  project → draft the spec change and its plan in tandem; intent unclear → ask. The skill
  details each mode.
- **A spec change ripples to its plans.** After editing a spec, review the plans that
  implement it (`grep -l '<spec-path>' plans/*.md`) and offer to update them.

Query the DAG: `.agents/skills/specops/scripts/specops next` (what to work on next) and
`.agents/skills/specops/scripts/specops dag` (graph); list and check decision records
with `.agents/skills/specops/scripts/specops decisions`. Run `/audit-spec-drift` to
compare specs against the implementation.

## Repository Layout

```
gtfs-realtime-archiver/
├── .github/workflows/      # CI/CD (lint, test, build, push, pages, agency config deploy)
├── .agents/skills/         # Vendored agent skills (specops; managed via `npx skills`)
├── .claude/                # AI assistant guidelines (this directory)
│   ├── agents/             # spec-drift-auditor agent
│   ├── commands/           # /audit-spec-drift, /add-agency, /deploy-agencies
│   └── skills/             # dagster-api (live pipeline access), release, specops
├── .dagster_home/          # Dagster configuration
├── specs/                  # Normative specs (SpecOps): architecture, behaviors, principles
│   └── decisions/          # Decision records when warranted (NNNN-slug.md; none yet)
├── plans/                  # SpecOps plan protocol: work-in-flight tracking (see plans/README.md)
├── dashboards/             # Temporary local analysis dashboards (not deployed, outside CI lint/type paths)
│   └── proto-parquet-reconciliation/  # Evidence dashboard: raw .pb counts vs parquet rows
│       ├── extract.py      # PEP 723 uv script: GCS → data/reconciliation.duckdb
│       ├── unpack.py       # PEP 723 uv script: manual proto-vs-parquet inspection to .scratch/
│       ├── sources/        # Evidence duckdb source queries
│       └── pages/          # The dashboard page
├── site/                   # Static site for gtfsrt.io (GitHub Pages)
│   ├── index.html          # Single-page site
│   ├── style.css           # Styles
│   ├── app.js              # Inventory fetch and render
│   ├── CNAME               # Custom domain: gtfsrt.io
│   └── favicon.svg         # Site icon
├── src/
│   ├── gtfs_rt_archiver/   # Archiver service
│   │   ├── __main__.py     # Application entry point and orchestration
│   │   ├── config.py       # Settings and YAML configuration loading
│   │   ├── models.py       # Pydantic data models
│   │   ├── fetcher.py      # HTTP client with retry logic
│   │   ├── storage.py      # GCS writer with Hive partitioning
│   │   ├── scheduler.py    # APScheduler job scheduling
│   │   ├── metrics.py      # Prometheus metrics definitions
│   │   ├── logging.py      # Structlog configuration
│   │   └── health.py       # Health/metrics HTTP server
│   └── dagster_pipeline/   # Data processing pipeline
│       ├── definitions.py  # Dagster definitions entry point
│       ├── geoparquet_status.py # Read-only GeoParquet stamp coverage CLI
│       ├── schedule_digest.py # Digests one schedule zip in a child process
│       └── defs/           # Pipeline definitions
├── tests/                  # pytest test suite
│   ├── conftest.py         # Shared fixtures
│   ├── test_*.py           # Module-specific tests
│   └── __init__.py
├── tf/                     # OpenTofu/Terraform for Cloud Run
│   ├── main.tf             # Cloud Run service (archiver)
│   ├── storage.tf          # GCS buckets with lifecycle, parquet bucket usage logs
│   ├── monitoring.tf       # Download volume alert on the public parquet bucket
│   ├── iam.tf              # Archiver service account and permissions
│   ├── dagster.tf          # Dagster module instantiation (project wiring via extra_env/grants);
│   │                       # the module itself is consumed from the Terraform Registry:
│   │                       # JarvusInnovations/dagster-cloud-run/google
│   ├── dagster_iam.tf      # Project-specific IAM grants for Dagster service accounts
│   ├── artifact_registry.tf # Remote repository proxying GHCR images for Cloud Run
│   ├── bigquery.tf         # BigQuery datasets and external tables over parquet
│   ├── dns.tf              # DNS records for gtfsrt.io services
│   ├── tags.tf             # Secret tag key/value for feed API key access
│   ├── wif.tf              # Workload Identity Federation for GitHub Actions
│   ├── variables.tf        # Input variables
│   ├── outputs.tf          # Output values
│   └── versions.tf         # Provider versions
├── deploy/                 # Dagster deployment configs
│   ├── dagster.yaml        # Dagster config with env var placeholders
│   └── workspace.yaml      # Workspace config with env var placeholders
├── pyproject.toml          # Project config, dependencies, tool settings
├── uv.lock                 # Dependency lockfile
├── skills-lock.json        # Agent skills lockfile (`npx skills` sources + hashes)
├── Dockerfile              # Multi-stage container build (archiver)
├── Containerfile.dagster   # Multi-target build (webserver, daemon, code-server)
├── agencies.example.yaml   # Example agency configuration
├── .env.example            # Environment variables template
└── .tool-versions          # asdf version pins
```

**Dependency Groups** (in pyproject.toml):

- `archiver` / `dev-archiver` - deps for gtfs_rt_archiver
- `dagster` / `dev-dagster` - deps for dagster_pipeline (local dev)
- `dagster-deploy` - deps for Dagster Cloud Run deployment
- `dev` - aggregate group (archiver + dagster dev groups + mypy, ruff)

**Managing Dependencies**:

**CRITICAL**: ALWAYS use `uv add --group <group> <package>`. NEVER edit pyproject.toml directly.

Why: `uv add` resolves the latest compatible version and updates uv.lock atomically. Manual edits may install outdated versions or create lock inconsistencies.

**Examples**:

- `uv add --group archiver httpx`
- `uv add --group dev-archiver pytest-asyncio`
- `uv add --group dagster dagster-gcp`

**Key Patterns**:

- All code uses async/await (httpx, gcloud-aio-storage, aiohttp)
- Type hints enforced via mypy strict mode
- Pydantic for all configuration and data validation
- Structured logging via structlog (JSON in prod, text in dev)

## Commit Practice

This project uses **Conventional Commits** with components:

**Commit Types** (only use these 5):

- `feat` - New features
- `fix` - Bug fixes
- `chore` - Maintenance (dependencies, config, tooling)
- `test` - Test additions or modifications
- `docs` - Documentation updates

**Components** (optional scope):

- `archiver` - Archiver service code
- `dagster` - Dagster pipeline code
- `tf` - Infrastructure/Terraform
- `ci` - GitHub Actions workflows
- `docker` - Dockerfile and container
- `site` - Static site (gtfsrt.io)
- `dashboards` - Temporary analysis dashboards
- `claude` - AI assistant documentation
- `specs` - Specs and decision records (`docs(specs):`)
- `plans` - Plan files (`docs(plans):`, `chore(plans):`)

**Format**: `type(component): description`

**Examples**:

- `feat(archiver): add HTTP fetcher with retry logic`
- `fix(archiver): add async lock to prevent race condition`
- `chore(deps): add core dependencies`
- `test(archiver): add tests for configuration loading`
- `docs(claude): add AI assistant guide`
- `feat(tf): add OpenTofu configuration for Cloud Run`
- `chore(docker): add multi-stage Dockerfile`

### Commit Guidelines

**Planning**:

- Group related changes into logical, incremental commits
- Each commit should be a coherent unit of work
- Prefer multiple small commits over one large commit

**Workflow**:

1. When commands modify the worktree (e.g., `uv add`, `npm install`), commit those changes immediately:

   ```
   chore: add tenacity dependency

   Add tenacity for retry logic with exponential backoff.

   Ran: uv add tenacity
   ```

2. Make manual code changes for the next logical unit
3. Run tests before committing: `uv run pytest tests/`
4. Commit with descriptive message

**Quality Checks** (must pass before commit):

- `uv run ruff check src/ tests/` - Linting
- `uv run mypy src/` - Type checking
- `uv run pytest tests/` - All tests

**Commit Message Format**:

```
type(component): brief description (50 chars or less)

More detailed explanation if needed. Wrap at 72 characters.
Include "Ran: {command}" for generated changes.

🤖 Generated with [Claude Code](https://claude.com/claude-code)

Co-Authored-By: Claude Sonnet 4.5 (1M context) <noreply@anthropic.com>
```

**Notes**:

- Component is optional but recommended for clarity
- Omit component for cross-cutting changes (e.g., `chore: update dependencies`)
- Use present tense ("add" not "added")
- First line should be imperative ("add X" not "adds X")

### Reference

View commit history: `git log --oneline`

## OpenTofu (Infrastructure)

**Directory**: `tf/`

**Project**: `gtfs-archiver` (GCP)

**Commands** (always use `-concise`):

```bash
cd tf/
tofu init                    # First time / after provider changes
tofu plan -concise           # Preview changes
tofu apply -concise          # Apply changes (will prompt)
tofu apply -concise -auto-approve  # Apply without prompt
```

**Targeting specific resources**:

```bash
tofu apply -concise -target=google_storage_bucket.archive
```

**State**: Stored in `gs://gtfs-archiver-tf-state`

## Dagster (Pipeline)

**Directory**: `src/dagster_pipeline/`

**Commands**:

```bash
# Start Dagster UI (dev server)
uv run dg dev

# List all definitions (assets, schedules, resources)
uv run dg list defs

# Validate definitions load correctly
uv run dg check defs

# Launch a run for specific assets with partition
uv run dg launch --assets vehicle_positions_parquet --partition "2026-01-01|gtfs.example.com/feed"

# Launch all assets for a partition
uv run dg launch --partition "2026-01-01|gtfs.example.com/feed"
```

**GeoParquet**: every `vehicle_positions`, `stops` and `shapes` file and every schedule `stops.parquet`/`shapes.parquet` is GeoParquet, written by compaction and schedule ingest (schedule ingest rewrites the digester's file from itself with `rewrite_as_geoparquet` in `defs/assets/geoparquet.py`). The one-off backfill that converted older files is finished and removed. Each such object carries the `geoparquet` stamp: check it with `uv run python -m dagster_pipeline.geoparquet_status --bucket parquet.gtfsrt.io --anonymous`, or the `geoparquet_complete` check on `bucket_inventory`, which goes red only if a writer regresses (specs/behaviors/geoparquet.md).

Partition keys are `date|feed`, where `feed` is the scheme-stripped feed URL (`~` prefix for `http`); the feed dimension is dynamic, so the key must already be registered. To find and backfill partitions compaction missed, see "Backfilling a missing partition" in the `dagster-api` skill.

**Inspecting the live instance**: the deployed pipeline's real state — sensor
status and tick errors, registered dynamic partitions, run history — is only
visible through its IAP-gated GraphQL API. Use the **`dagster-api`** skill
(`.claude/skills/dagster-api/`) rather than inferring pipeline state from code,
logs, or GCS. Reach for it whenever a feed archives raw protobufs but produces
no parquet, an agency is missing from `inventory.json`/gtfsrt.io, or a sensor
or schedule may not be firing. Note that a sensor failing every tick reports
`RUNNING` exactly like a healthy one, so status alone is never the answer.

**Environment Setup**:

- Set `DAGSTER_HOME` to an absolute path (required)
- Required env vars: `GCS_BUCKET_RT_PROTOBUF`, `GCS_BUCKET_RT_PARQUET`, `GCP_PROJECT_ID`

**Local Development**:

- UI available at `http://localhost:3000` when running `dg dev`
- Logs stored in `.dagster_home/storage/*/compute_logs/`
- Run history in `.dagster_home/history/`

**Service Account for Local Dev**:

Use the run worker SA for dev/prod parity:

```bash
# Get run worker SA for gtfsrt code location
export DAGSTER_SA=$(cd tf && tofu output -json dagster_run_worker_service_account_emails | jq -r '.gtfsrt')

# Impersonate for local development
gcloud auth application-default login --impersonate-service-account=$DAGSTER_SA
```

Why run worker SA?

- Local dev executes pipeline code (assets/ops)
- Run worker SA is what executes this code in production
- Ensures same permissions locally and in production

## Dagster Cloud Run Deployment

**Architecture**: Dagster deployed to Google Cloud Run with:

- **Webserver** (Cloud Run Service) - Dagster UI on port 3000
- **Daemon** (Cloud Run Worker Pool BETA) - Scheduler/sensors, exactly 1 instance
- **Code Server** (Cloud Run Service) - gRPC API server on port 3030
- **Run Workers** (Cloud Run Jobs) - Execute runs via CloudRunRunLauncher

**Database**: Cloud SQL PostgreSQL via Unix socket mount (`/cloudsql/{connection}`)

**Configuration**: Baked into container images (from `deploy/` directory)

- Config files use environment variable placeholders
- Values resolved at runtime from Terraform-provided env vars

**Terraform Module**: `JarvusInnovations/dagster-cloud-run/google` (registry; instantiated in `tf/dagster.tf`)

- Single code location (gtfsrt) by default
- Extensible to multi-code-location via `code_locations` variable
- Per-location service accounts for fine-grained IAM

**Container Images** (via Containerfile.dagster):

- `dagster-webserver` - Runs `dagster-webserver --host 0.0.0.0 --port 3000`
- `dagster-daemon` - Runs `dagster-daemon run`
- `dagster-code-server` - Runs `dagster api grpc --module-name dagster_pipeline.definitions`

**Multi-Code-Location Support**:

To add a new code location:

1. Update `tf/dagster.tf` module instantiation:

```hcl
code_locations = {
  gtfsrt = { ... }
  new_location = {
    image             = "..."
    module_name       = "new_pipeline.definitions"
    port              = 3031
    run_worker_cpu    = "2"
    run_worker_memory = "4Gi"
  }
}
```

1. Update `deploy/workspace.yaml` to add new code location
2. Build and push new code location image

Each location gets:

- Dedicated code server (gRPC)
- Dedicated run worker job
- Dedicated service account with specific IAM permissions

**Deployment Topologies** (`deployment_mode` variable):

The module supports two topologies, selected via `dagster_deployment_mode`
(root) / `deployment_mode` (module). Default is `split`.

- **`split`** (default): webserver, daemon, and code server each run as their
  own Cloud Run resource (Service / Worker Pool / Service). The webserver scales
  0→N and the code server is isolated so code reloads don't affect the host
  processes. Use when you need horizontal UI scaling or multiple code locations.

- **`consolidated`**: webserver (ingress) + daemon + code server run as three
  containers in **one always-on Cloud Run Service instance** (`consolidated.tf`),
  for a single code location. Lowest cost floor — collapses what is otherwise two
  always-on footprints (daemon + daemon-kept-warm code server) into one. Run
  workers are unchanged (still per-run Cloud Run Jobs).

  Constraints baked into the consolidated service:
  - `max_instance_count = 1` — the daemon must be a singleton (a second instance
    would double-fire schedules/sensors). Caveat: unlike the split Worker Pool's
    MANUAL scaling, a Service revision rollout can briefly run old + new instances
    concurrently, so the daemon may transiently double-fire during deploys —
    acceptable for idempotent schedules, worth knowing about.
  - `cpu_idle = false` (instance-based billing) — in a request-billed Service,
    sidecars only get CPU while the ingress handles a request, which starves the
    always-on daemon. Always-allocated CPU is required.
  - The code server is reached over `localhost` (`CODE_SERVER_HOST_<LOC>=localhost`,
    port from `deploy/workspace.yaml`); no internal code-server Service is created.

  Flip topologies with `dagster_deployment_mode = "consolidated"` in tfvars and
  `tofu apply`. Switching destroys the resources of the other topology and creates
  the active one; the database, buckets, secrets, run-worker job, and service
  accounts are shared across both.

  **Cost break-even**: at the default sizing (containers summing to 1 vCPU / 2Gi)
  the consolidated instance runs ~$55/mo — vs ~$100/mo idle for the split topology
  (always-on daemon + daemon-kept-warm code server). Sized up to 2 vCPU / 2.5Gi it
  is ~$105–110/mo, a wash against split. Consolidation saves money only at roughly
  ≤1.5 vCPU total; see the note on `consolidated_resources` in the module repo
  (JarvusInnovations/terraform-google-dagster-cloud-run).

**Terraform image variables move with releases — never apply with stale ones**:

The release workflow (`.github/workflows/deploy.yaml`, started at the release tag
by `release-publish.yml`) deploys by running
`tofu apply` with `-var` image values derived from the release tag. Terraform
*is* the image mover, so the image fields deliberately have **no**
`lifecycle ignore_changes` (that would silently break CI deploys). The corollary:
a local `tofu plan`/`apply` that doesn't pass the currently-deployed image
versions will show (and would roll back!) image "downgrades" to whatever stale
values are in tfvars/defaults. Before any local apply, derive the image vars from
the latest release tag (as deploy.yaml does), pass `-target` for the resources
you're changing, or confirm the plan shows no image changes.

## Testing Container Builds

**When to test locally**:

- Changes to `Containerfile.dagster` or `Dockerfile`
- Adding/removing dependencies in `pyproject.toml`
- Adding imports between `dagster_pipeline` and `gtfs_rt_archiver`
- Modifying package structure in `src/`

**Build and test the Dagster code-server** (most common):

```bash
# Build the code-server target
docker build -f Containerfile.dagster --target code-server -t dagster-code-server:test .

# Run with required env vars to verify startup
docker run --rm \
  -e GCS_BUCKET_RT_PROTOBUF=test \
  -e GCS_BUCKET_RT_PARQUET=test \
  -e GCP_PROJECT_ID=test \
  dagster-code-server:test

# Expected output (success):
# Starting Dagster code server for module dagster_pipeline.definitions on port 3030
# Started Dagster code server for module dagster_pipeline.definitions on port 3030
```

**Other targets**:

```bash
# Webserver
docker build -f Containerfile.dagster --target webserver -t dagster-webserver:test .

# Daemon
docker build -f Containerfile.dagster --target daemon -t dagster-daemon:test .

# Archiver service
docker build -f Dockerfile -t gtfs-rt-archiver:test .
```

**Common issues**:

- `ModuleNotFoundError` - Check that source is copied to `src/` directory and `uv sync` installs the project (not just deps)
- Missing dependencies - Ensure the dependency group includes all required packages (e.g., `dagster-deploy` includes `archiver` group)
