# PPNO engine: commands, files, events and exit codes

PPNO is split into an engine with a command-line interface (`ppno`) and a
desktop interface (`ppno_gui`) that runs the engine as a separate process.
The GUI never imports the engine; they communicate only through arguments,
JSON files and JSON Lines events. All contracts below are version `1.0`;
consumers must reject documents whose major version differs.

## Module map

```text
ppno_gui/
└── gui.py           Tk editor, light .pno/.pnc reader and writer, engine process client

ppno/
├── cli.py           Commands, logging setup, fingerprints, JSON/JSONL, exit codes, cancellation
├── project.py       Reading and structural validation of .pno and .pnc files
├── hydraulic.py [H] Decision variables, costs and EPANET evaluation (the only EPANET user)
├── optimizer.py [H] Unit Headloss, FLS-H, stage sequence, retries, final verification
└── solvers.py   [H] SciPy (DE, DA) and PyGMO (NSGA2, MOEAD, MACO, PSO) adapters
```

`[H]` marks hydroinformatics modules. Dependency direction:
`cli → project, hydraulic, optimizer, solvers`; `optimizer → hydraulic, solvers`;
`solvers → hydraulic.Evaluation`; `hydraulic → project`. No engine module imports
Tkinter or configures logging at import time; `cli.py` configures logging.

## Input files

| File   | Content |
|--------|---------|
| `.pno` | optional `[TITLE]` (free text; the first line names the problem), `[INP]`, optional `[OPTIONS]` (algorithm list, e.g. `NSGA2 DE`), `[PIPE_CATALOG]`, `[PIPES]` (`PIPE_ID GROUP`), `[PRESSURES]` (`NODE_ID MIN_PRESSURE`). No end marker; obsolete `[PROJECT]`, `[END]` and the `Algorithm` keyword give warnings. |
| `.pnc` | One alternative per line: `GROUP DIAMETER ROUGHNESS PRICE` (exactly four columns) |
| `.inp` | EPANET model |

Text files may be UTF-8 (with or without BOM), UTF-16 (with BOM) or CP1252.
`;` starts a comment. Relative references are resolved from the project
folder first, then from the working directory (compatibility), then by file
name inside the project folder. Unknown sections produce a warning and are
kept untouched by the GUI when it saves.

## Commands

```text
ppno validate PROJECT.pno [--output validation.json] [--seed N] [--max-time S] [--retries N]
ppno solve    PROJECT.pno [--validation validation.json] [--output results.json]
                          [--progress jsonl] [--stdin-control] [--export-scn DIR]
                          [--summary] [--seed N] [--max-time S] [--retries N]
python -m ppno.cli …      (same commands)
ppno PROJECT.pno          (compatibility form of: ppno solve PROJECT.pno --summary)
ppno-gui [PROJECT.pno]    (desktop interface)
```

Global options: `--log-level debug|info|warning|error`, `--version`.

* `--seed` makes NumPy, SciPy and PyGMO runs reproducible; results of
  time-limited metaheuristics still depend on machine speed.
* `--max-time` is the time limit per metaheuristic attempt (default 120 s),
  `--retries` the attempts per metaheuristic (default 3).
* `solve` always re-reads and re-validates every input. `--validation` adds a
  check that the previous validation matches the current inputs; a mismatch
  ends with exit code 3 and a `validation_mismatch` diagnostic.
* `--export-scn DIR` writes `<inp>_result_<ALG>.scn` (`[DIAMETERS]` and
  `[ROUGHNESS]`) with the best design of each metaheuristic.

Logs go to stderr (and to the persistent `ppno` log when available). With
`--progress jsonl`, stdout carries only events.

## Exit codes

| Code | Status       | Meaning |
|------|--------------|---------|
| 0    | `success`    | Feasible design found and verified |
| 1    | `error`      | Engine error, or the output could not be written |
| 2    | –            | Invalid command-line arguments |
| 3    | `invalid`    | Validation failed, or `--validation` does not match |
| 4    | `infeasible` | No hydraulically feasible design was found |
| 5    | `cancelled`  | Cancelled through stdin or Ctrl+C |

## Validation document (`ppno.validation`)

```json
{
  "contract": "ppno.validation", "contract_version": "1.0", "engine_version": "0.4.1",
  "created_at": "2026-12-07T13:07:28+00:00", "status": "valid",
  "project": {"path": "…/example_2.pno", "name": "first [TITLE] line or file stem", "title": "…"},
  "inputs": {"project": {"path": "…", "sha256": "…"}, "catalog": {…}, "inp": {…}},
  "configuration_sha256": "…",
  "configuration": {"algorithms": ["NSGA2"], "settings": {…}},
  "summary": {"pipes": 21, "nodes": 19, "groups": 1, "catalog_entries": 16,
              "algorithms": [], "search_space_log10": 25.3, "min_cost": 0.0, "max_cost": 1.2e8},
  "issues": [{"severity": "error", "code": "pipe_not_found", "message": "…",
              "file": "…", "section": "PIPES", "line": 14, "entity": "999"}]
}
```

`status` is `valid` or `invalid`. Validation checks structure, data, finite
values, duplicates, catalog order, algorithm availability and coherence with
EPANET (pipes exist and are pipes with positive length, nodes exist). It does
not prove that a feasible design exists. Issues omit fields that do not apply.

## Results document (`ppno.results`)

```json
{
  "contract": "ppno.results", "contract_version": "1.0", "engine_version": "0.4.1",
  "run_id": "9e76…", "status": "success", "exit_code": 0,
  "started_at": "…", "finished_at": "…", "elapsed_s": 31.0, "simulations": 110902,
  "project": {…}, "inputs": {…}, "configuration_sha256": "…", "configuration": {…},
  "message": "",
  "solution": {"cost": 7765065.2, "best_algorithm": "NSGA2", "indexes": [5, 5, …],
               "pipes": [{"pipe": "1", "group": "PVC-SDR41", "index": 5, "diameter": 966.4,
                          "roughness": 130.0, "length": 100.0, "unit_price": 278.28, "cost": 27828.0}]},
  "verification": {"feasible": true, "max_deficit": -0.06,
                   "nodes": [{"node": "2", "min_pressure": 30.0,
                              "min_computed_pressure": 97.1, "deficit": -67.1}]},
  "attempts": [{"algorithm": "UH", "attempt": 1, "success": true, "time_s": 0.2,
                "simulations": 520, "cost": 7889153.8}],
  "algorithms": {"UH": {"attempts": 1, "successes": 1, "time_s": 0.2, "simulations": 520,
                        "best_cost": 7889153.8}},
  "diagnostics": [ … issues … ],
  "exports": [{"type": "scn", "algorithm": "NSGA2", "path": "…"}]
}
```

`status` is `success`, `infeasible`, `cancelled`, `invalid` or `error`.
`solution` and `verification` are `null` when there is no verified design; a
cancelled run includes the best verified design found before cancellation.
Numbers are JSON numbers; non-finite values are written as `null`. Deficits
are `required − computed` pressure (≤ 0 means satisfied), taken as the worst
value over all hydraulic time steps.

Both documents are written atomically (temporary file, fsync, rename). If the
results cannot be written the engine logs the error on stderr, emits
`finished` with `status: "error"` and exits with code 1.

## Progress events (`ppno.events`, JSON Lines on stdout)

Every event has `contract`, `contract_version`, `run_id`, `type`, `time` (UTC)
and `elapsed_s` (since the engine started).

| `type`           | Extra fields |
|------------------|--------------|
| `started`        | `project`, `output`, `engine_version` |
| `stage_started`  | `stage` (`heuristic`, `global`, `refinement`), `algorithm`, `attempt` |
| `progress`       | `stage`, `algorithm`, `evaluations` (total), `stage_evaluations`, `elapsed_s`, `best_cost` (or `null`) |
| `improvement`    | `stage`, `algorithm`, `cost`, `evaluations` |
| `stage_finished` | `stage`, `algorithm`, `attempt`, `success`, `time_s`, `simulations`, `cost` |
| `finished`       | `status`, `exit_code`, `output`, `cost` (or `message` on write failure) |

No percentage is reported because the total number of evaluations is not
known in advance. `progress` is emitted at most every 0.5 s. `finished` is
emitted after the results file has been written. Consumers should read the
results file and not rely only on the last event.

## Cancellation

`solve --stdin-control` reads stdin in a background thread: the line `cancel`
(or end of input, i.e. the controlling process went away) requests a
cooperative stop. The engine checks the request before every hydraulic
evaluation, so the latency is one simulation plus, for PyGMO, the time to
unwind the current `evolve` call (measured below 0.1 s on the examples).
Ctrl+C in a terminal is handled the same way. EPANET is always closed.
The GUI asks for cancellation and kills the process if it has not ended
after 15 seconds.

## Hydraulic evaluation rules

* Every evaluation re-initializes flows (`ENinitH(10)`), so the result does not
  depend on previously simulated designs.
* Only pipes that differ from the design already loaded in EPANET are
  rewritten; after any failure the whole design is rewritten.
* A design is feasible only if all pipe updates succeed, every time step
  converges (`relative error ≤ ACCURACY`), all pressures are finite and every
  constrained node meets its minimum pressure at every time step. Any EPANET
  error makes the evaluation unusable and infeasible (`max_deficit = ∞`).
* The selected design is simulated again before it is reported; if it fails,
  the next cheapest candidate is tried.
* The engine uses the legacy (global state) entoolkit API: one hydraulic model
  per process. Opening a second one raises an error.

## Known limitations

* entoolkit writes `entoolkit.log` in the current working directory when it is
  imported, so the engine needs a writable working directory. The GUI runs it
  from the project folder.
* Time-limited metaheuristics are not reproducible across machines even with
  `--seed`, because the number of evaluations depends on speed. Stage 1 is
  deterministic.
