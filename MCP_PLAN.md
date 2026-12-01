# PLAN — a timsim MCP server

Status: v0.1 in development in [`mcp-server/`](mcp-server/) (plan written 2026-10-09; added to this repo 2026-12-01).
The decisions this plan defers to a design doc are recorded in [`mcp-server/README.md`](mcp-server/README.md#decisions-mcp_planmd-decide-in-the-design-doc).
Reviewed once by Codex; its findings are already folded into the principles below.

## Why

Running the full simulator means knowing about 100 flags across `flow/timsim_flow.py` and the timsim-cli
binaries. You also have to know which blank or template fits which acquisition, and which combinations are
valid. A [Model Context Protocol](https://modelcontextprotocol.io) server should let an agent or a scientist
ask for a **dataset by intent**, for example "HeLa, dia-PASEF, 10k peptides, 60 min, timsTOF Pro2, 2
replicates". It should work on any supported platform and acquisition, at a chosen complexity and size,
without touching that flag surface.

What makes this safe is **validated presets**. Each preset is a configuration that has been run and has
measured, predeclared acceptance numbers. The server hands out presets; it does not invent parameter
combinations.

## Boundary

timsim-mcp **generates** data; it never signs. Attestation stays with the separate, separately permissioned
`mzprov-mcp` (sign/verify), which a client calls on a finished job's artifacts. So MCP jobs run the flow with
signing off (the flow signs by default, see `--no-sign` in `timsim_flow.py`). Each job's run manifest
carries everything a signer needs. The only thing borrowed from mzprov-mcp is its pattern of opt-in side
effects (`build_server(allow_sign=False)`).

## Principles

1. **Make `job()` a reliable contract first.** *Done:* `fix/job-contract` (now in `main`) gives typed
   values, the HYE joint pipeline and a seed, and refuses null or unsupported option kinds. It is covered by
   `tests/test_job_contract.py` (job ≡ CLI). *Still to do:* an end-to-end test of the exact TOML the server
   will generate.
2. **Presets, then bounded knobs, never raw flags.** A preset is a frozen job TOML plus its evidence.
   Evidence has three explicit levels, and every resolved request reports which ones apply:
   - *executable*: it runs.
   - *resource-tested*: peak disk, RAM and time were measured at that size.
   - *scientifically validated*: it passed its predeclared acceptance target.

   One validated 10k/60-min run does not validate other FASTAs, gradients or realism levels. So v0.1
   offers **discrete tested configurations**, and ranges grow only through explicit experiments. A writer
   that passes format checks has not shown platform realism. Per-sample differences that a single
   invocation cannot express (for example the HYE per-sample noise caps) are part of the preset's evidence.
3. **Thin layer over the existing DAG.** Presets compile to the flow's job TOML and run through necroflow.
   There is no second DAG engine.
4. **Durable job lifecycle.** A small transactional job store plus one supervised worker around necroflow.
   A detached process with a completion marker is not enough.
   - States: queued, running, succeeded, failed, cancelled, interrupted. Each job records worker identity,
     heartbeat, exit reason and artifact manifest.
   - On restart, the server reconciles surviving workers without launching duplicates. A PID alone is not
     enough to identify a worker.
   - Submission is idempotent (plan token plus idempotency key). Each job gets its own directory.
   - The queue is bounded: one heavy render at a time per box.
   - Cancellation kills the whole process tree, escalating if needed.
   - Outputs go to staging and are published only after integrity checks. Partial outputs are kept and
     marked incomplete, and only verified stages are resumed.
   - Fault tests: worker crash, server crash, restart during submit, cancel, disk exhaustion.
5. **Admission control, not just preflight.**
   - Reserve disk, RAM, threads and GPU transactionally across concurrent submits, and re-check at
     dispatch.
   - Monitor free disk during the run and stop before the reserve is used.
   - Budget temp files, caches, logs and search output too.
   - Scale footprints conservatively and reject unmeasured extremes.
   - The server owns retention and cleanup, and never touches shared inputs or active cache entries.
6. **Assets are a security boundary.** v0.1 accepts **registered asset IDs only**: no arbitrary paths,
   URLs, TOML fragments, executables or output directories.
   - Paths are canonicalised, symlink escapes are blocked, and nested references are validated.
   - User FASTA ingestion comes later, with size limits and limits on digestion/modification expansion.
   - Audit command interpolation before any user-derived string reaches a rule.
   - Planning has no side effects: no downloads, predictor calls, signing or persistent DAG writes.
   - `capabilities` lists what this machine can actually do (for example, a vendor writer whose SDK or
     template is absent is not offered).
7. **Plans and caches bind complete inputs.** `submit` takes an immutable plan token and rejects changed
   assets.
   - The manifest records content hashes for FASTAs, models, templates, binaries, resolved defaults and
     seeds.
   - Audit the reference-`.d` invalidator, which hashes only `analysis.tdf`, for the reference-noise path,
     which reads binary peaks.
   - Cache invalidation is not scientific revalidation. A provenance signature shows attribution and
     integrity, not correctness or guaranteed bitwise reproduction.
8. **MCP surface.**
   - Tools: `capabilities`, `list_presets`, `describe_preset` (returns the evidence), `plan`, `submit`,
     `status`, `list_jobs` (for recovery after a client loses its ids), `results`, `cancel`.
   - Strict input and output schemas with units, enums and cross-field checks. Errors say what to do. The
     server never silently substitutes a platform.
   - `status` returns stage, heartbeat, bounded logs and `retry_after`. `results` returns artifact metadata
     and resource links, not payloads.
   - MCP progress is request-scoped, so a durable `status` is still needed after `submit` returns.
   - Pin the MCP protocol and SDK version.
   - `submit` and `cancel` are available only when the server is started with run permission. Search
     engines (DIA-NN, MaxQuant, Sage) need a further opt-in, because their licences are per machine.

## Open issue found while testing the job contract: cache identity between CLI and job runs

necroflow fingerprints include each output's module-qualified type name. The CLI's types live in `__main__`,
while `job()`'s (and necroflow's job runner's) live in `timsim_flow`. So the same experiment run from the CLI
and from MCP never shares cache entries. The fix is for the CLI to import itself as `timsim_flow`. That
re-fingerprints every cached CLI stage once. Still open on `main`.

## Sequencing

Server development (job contract, supervisor, schemas, fault tests) can start now and does not wait on the
science. Only *presets* are gated on validation:

- **v0.1**: one validated HeLa dia-PASEF configuration.
- **Next**: HYE, once joint-job correctness is shown.
- **After that**: other vendors and acquisitions, each after its own validation.

## Decide in the design doc

- Lifecycle and job store.
- Evidence labels.
- Permission model (run / search / no signing).
- Admission control.
- Artifact retention.
- The CLI/job cache-identity fix above.

## Later

- Packaging: inside timsim-necro or a separate `timsim-mcp`.
- Native MCP task integration.
- Automatic revalidation scheduling.
- Broader platform coverage.
