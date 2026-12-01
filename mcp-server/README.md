# timsim-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an agent or a scientist ask for a simulated
dataset **by intent**, such as "HeLa, dia-PASEF, 10k peptides, 60 min, 2 replicates". It hands out
**presets**: frozen flow configurations, each with recorded evidence. It never exposes the flow's ~70
flags. Design: [`../MCP_PLAN.md`](../MCP_PLAN.md). This is v0.1 (development).

## Tools

| Tool | Registered | What it does |
|---|---|---|
| `capabilities` | always | Permissions, presets runnable on this machine (and why not), free disk/RAM, necroflow/flow/binaries in use |
| `list_presets`, `describe_preset` | always | Presets with platform, size, tested replicate range and the three evidence levels; the full evidence records |
| `list_assets` | always | Registered inputs (blanks, FASTAs, specs) and whether each is present |
| `plan` | always | Resolve a preset + replicate count into the exact job TOMLs, check them against the flow's job contract (`necroflow outputs --json`, nothing runs) and return a `plan_token` |
| `status`, `list_jobs`, `results` | always | State, stage, heartbeat, bounded log tail, `retry_after`; job recovery; artifact metadata (relative path, size, sha256) |
| `submit`, `cancel` | `--allow-run` | Queue a plan (idempotent per `idempotency_key`); cancel with SIGTERM → SIGKILL on the whole process tree |

There is no signing tool. Jobs always run with `sign = false`; attest finished artifacts with mzprov.
A preset's search stage needs `--allow-search` as well, because search-engine licences are per machine.

## Run

```bash
cd mcp-server
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/timsim-mcp --config server.toml                # read-only: discover and plan
.venv/bin/timsim-mcp --config server.toml --allow-run    # may also run simulations
```

Register it with Claude Code: `claude mcp add timsim -- /path/to/.venv/bin/timsim-mcp --config /path/to/server.toml --allow-run`.
`--transport streamable-http` binds `127.0.0.1:8000` and has no authentication of its own.

`server.toml` is operator-owned. Every preset input is public (see [`../DATASETS.md`](../DATASETS.md)). Fetch them with
`python3 templates/fetch.py --dest DIR` and set `templates_dir = "DIR"`: each asset in `templates/manifest.toml`
is then registered under its ID, and no per-machine asset table is needed (`examples/server.example.toml`).
`necroflow` must point at the **flow's** environment, the one with timsim-predict and timsim-eval
installed; this server only calls necroflow's CLI.

## Decisions (MCP_PLAN.md "Decide in the design doc")

- **Lifecycle and job store.** SQLite in WAL mode. Every state change is a guarded `UPDATE ... WHERE
  state IN (...)`, so a cancel and a dispatch can't both move a job.
  - States: `queued → running → succeeded | failed | cancelled | interrupted`.
  - One worker at a time: `python -m timsim_mcp.runner <job_dir>`, in its own process group. It
    outlives the server, and the server identifies it by PID plus `/proc` start time.
  - The worker heartbeats, runs `necroflow run` into `staging/`, and on exit 0 checks every requested
    output. Only then does it rename `staging/` to `results/`. It writes `exit.json` atomically, as its
    last act.
  - **On restart**, the server re-prepares half-submitted jobs and adopts live workers. A worker that is
    gone without an `exit.json` is marked `interrupted`, and its partial outputs stay in `staging/`.
    Resubmitting resumes from necroflow's content-addressed cache.
- **Evidence labels.** `executable`, `resource_tested` and `validated`, each a status plus a record.
  `plan` returns warnings for every level not met.
- **Permissions.** Read-only by default. `--allow-run` registers submit/cancel; `--allow-search` allows
  search stages. Signing is never available.
- **Admission control.**
  - At submit, in one transaction: a bounded queue (`max_queued`), and `free disk − disk reserved by
    active jobs − this job ≥ disk_reserve_gb`.
  - At dispatch: disk and `MemAvailable ≥ preset RAM` are re-checked; a job that doesn't fit waits.
  - While a job runs: if free disk falls below the reserve, the job is cancelled.
  - Budgets come from the preset's `[footprint]`; any value not measured is labelled as a bound.
- **Assets.** Clients name registered asset IDs only.
  - Paths are canonicalised and must resolve inside `asset_roots`, so a symlink can't escape them.
  - Every file a TOML spec references must itself be a registered asset.
  - Fingerprints are sha256 of the content. A Bruker `.d` hashes `analysis.tdf` and records the size and
    mtime of `analysis.tdf_bin`; `deep_bruker` hashes the peaks too.
- **Plan binding.** The token hashes the preset file, the resolved job TOMLs, every asset fingerprint
  (nested ones included), the flow file and the server version. `submit` recomputes it and refuses if
  anything moved. The same `idempotency_key` always returns the same job.
- **Artifact retention.** Job directories are kept. There is no automatic cleanup in v0.1, and the
  server never deletes from the shared node store. Retention policy is still open.
- **CLI/job cache identity.** Still open in the flow (see MCP_PLAN.md). The server always goes through
  `job()`, so MCP runs share cache with each other and with other job-TOML runs, but not with CLI runs.

## Presets

`src/timsim_mcp/presets/<id>.toml`.

| Preset | Evidence |
|---|---|
| `hela-diapasef-10k-60min` | The DIA-H01 pilot's final recipe. **Executable**: yes. **Resource-tested**: no — disk was measured per render (≤ 543 MB), but RAM and wall time were not. **Validated**: no — H1, H4 and H5 pass; H2 fails on replicate 1 (+10.6%). |

A preset can only be added after it has been run. Its evidence records say what was measured, and they
are not edited after the fact.

## Tests

`pytest` (from `mcp-server/`). A fake `necroflow` (`tests/fake_necroflow.py`) implements the two
subcommands the server uses. That lets the tests cover these paths without rendering anything:

- success, failure and integrity failure;
- idempotent submit, and submit refused after inputs change;
- queue bound and disk admission;
- cancel while queued, and cancel while running (the process tree dies);
- server restart with the worker adopted, worker crash (interrupted), and a crash during submit;
- disk falling below the reserve mid-run;
- one job at a time;
- the MCP surface through the SDK client.
