# PPNO - Pressurized Pipe Network Optimizer

PPNO optimizes pressurized water distribution networks. It uses EPANET as the
hydraulic simulator and searches for a low-cost pipe diameter assignment that
satisfies minimum pressure constraints.

The heuristics do not prove global optimality. A run that finds no feasible
design does not prove that the mathematical problem is infeasible.

PPNO has two parts:

- **Engine** (`ppno`): a command-line program that validates and solves a
  project and writes JSON documents.
- **Desktop interface** (`ppno_ui`): a Tk application to edit projects. It
  runs the engine as a separate process and never imports it.

The optimizer is built around a two-stage workflow:

1. Stage 1 always runs a Unit Headloss heuristic followed by FLS-H local
   refinement. This produces a feasible baseline solution when the available
   pipe sizes and hydraulic model allow one.
2. Stage 2 runs only when requested in the `[OPTIONS]` section. It seeds global
   metaheuristics with the Stage 1 solution, then applies a final FLS-H polish.

## Features

- EPANET-based pressure feasibility checks over all hydraulic time steps, with
  a final re-verification of the selected design.
- Mandatory Unit Headloss heuristic for fast feasible design.
- FLS-H local refinement with an evaluation cache.
- Optional Stage 2 global search with SciPy and PyGMO algorithms.
- Validation with file, section and line when available, and SHA-256
  fingerprints to detect changes since a previous validation.
- JSON Lines progress events and cooperative cancellation.
- `.scn` scenario files for Stage 2 algorithms.
- Multi-encoding `.pno` files: UTF-8, UTF-16 (with BOM), CP1252, then Latin-1.

## Installation

The recommended setup uses [Pixi](https://pixi.sh), which installs Python,
NumPy, SciPy, PyGMO (from conda-forge) and entoolkit:

```bash
pixi install
pixi run ppno --help
```

Development tasks run in the `dev` environment:

```bash
pixi run -e dev test
pixi run -e dev lint
pixi run -e dev typecheck
```

Without Pixi, install from source with `pip install .` (Python 3.11 or later).
On Windows, PyGMO has no PyPI wheel: install it first with
`conda install -c conda-forge pygmo`.

## Usage

PPNO has an engine with a command-line interface (`ppno`) and a desktop
interface (`ppno_ui`) that runs the engine as a separate process. The GUI
never imports the engine; they communicate only through arguments, JSON files
and JSON Lines events (see [Engine Contract](#engine-contract)).

```bash
ppno validate path/to/problem.pno --output runs/001/validation.json
ppno solve path/to/problem.pno --validation runs/001/validation.json \
    --output runs/001/results.json --progress jsonl
```

### Commands

```text
ppno validate PROJECT.pno [--output validation.json] [--seed N] [--max-time S] [--retries N]
ppno solve    PROJECT.pno [--validation validation.json] [--output results.json]
                          [--progress jsonl] [--stdin-control] [--export-scn DIR]
                          [--summary] [--seed N] [--max-time S] [--retries N]
python -m ppno.cli …      (same commands)
ppno PROJECT.pno          (compatibility form of: ppno solve PROJECT.pno --summary)
ppno-ui [PROJECT.pno]    (desktop interface)
```

Global options: `--log-level debug|info|warning|error`, `--version`.

* `--seed` makes NumPy, SciPy and PyGMO runs reproducible; results of
  time-limited metaheuristics still depend on machine speed.
* `--max-time` is the time budget per metaheuristic attempt (default 120 s),
  covering initialization and search. It is checked before every hydraulic
  evaluation and before every PyGMO evolution batch, so an attempt can overrun
  it by the hydraulic simulation or native call in progress; it is not a hard
  wall-clock limit. On expiry the attempt keeps the best design it found.
* `--retries` is the number of attempts per metaheuristic (default 3) while it
  keeps improving. A solver configuration or internal error ends that
  algorithm at once, without retries; its best design so far is still kept
  and the error is recorded in the attempt.
* Pipes whose group has a single alternative are fixed: metaheuristics search
  only the free pipes. If every pipe is fixed the design is evaluated once.
* `solve` re-validates every input. Each file is read once into memory: the
  SHA-256 fingerprints, the validation and the optimization all use those
  same bytes, and EPANET opens a private working copy of the INP. A file that
  changes while it is being read is reported as `input_changed`.
  `--validation` adds a check that a previous validation matches the current
  inputs; a malformed or mismatching document ends with exit code 3 and a
  `validation_mismatch` (or `validation_unreadable`) diagnostic.
* `--output` removes any existing results file at that path when the run
  starts, so a file left there always belongs to the run that wrote it.
* `--export-scn DIR` writes `<inp>_result_<ALG>.scn` (`[DIAMETERS]` and
  `[ROUGHNESS]`) with the best design of each metaheuristic.

Logs go to stderr (and to the persistent `ppno` log when available). With
`--progress jsonl`, stdout carries only events.

### Exit codes

| Code | Status       | Meaning |
|------|--------------|---------|
| 0    | `success`    | Feasible design found and verified |
| 1    | `error`      | Engine error, or the output could not be written |
| 2    | –            | Invalid command-line arguments |
| 3    | `invalid`    | Validation failed, or `--validation` does not match |
| 4    | `infeasible` | No hydraulically feasible design was found |
| 5    | `cancelled`  | Cancelled through stdin or Ctrl+C |

## Output Files

`solve --output` writes a JSON results document with the selected design, its
final hydraulic verification, per-algorithm statistics and diagnostics.

`solve --export-scn DIR` also writes one scenario file per Stage 2 algorithm:

```text
<inp_name>_result_<algorithm>.scn
```

Each `.scn` file stores a result scenario with `[DIAMETERS]` and `[ROUGHNESS]`
sections:

```ini
[DIAMETERS]
; Result for algorithm: DE
;Pipe            	Diameter
 1               	386.6000
 2               	289.9000


[ROUGHNESS]
;Pipe            	Roughness
 1               	130.000000
 2               	130.000000
```

The `.inp` file remains unchanged.

## Problem File Format

PPNO uses a plain-text `.pno` file with bracketed sections.

Text files may be UTF-8 (with or without BOM), UTF-16 (with BOM) or CP1252.
`;` starts a comment. Relative references are resolved from the project
folder first, then from the working directory (compatibility), then by file
name inside the project folder. Unknown sections produce a warning and are
kept untouched by the GUI when it saves.

A file starts with `[TITLE]` and has no end marker. Older files with
`[PROJECT]`, `Algorithm` in `[OPTIONS]` or a final `[END]` still load, with a
warning; the desktop interface rewrites them in the current format when it
saves.

### `[TITLE]`

Optional, first section. Free text describing the problem. The first line names
the problem in results; further lines can hold any design data. Title lines are
kept verbatim, so they may contain `;`.

```ini
[TITLE]
Optimization of the Hanoi Network (Fujiwara & Khang, 1990)
Minimum pressure 30 m at every demand node
```

### `[INP]`

Required. Path to the EPANET `.inp` model. Relative paths are resolved from the
`.pno` file directory first, then from the current working directory, and
finally from the `.pno` file directory using only the file name. The same rule
applies to `[PIPE_CATALOG]`.

```ini
[INP]
./examples/HAN.inp
```

### `[OPTIONS]`

Optional. The list of Stage 2 algorithms, separated by spaces, commas or tabs,
on one or more lines. If the section is omitted or empty, PPNO runs only Stage
1: Unit Headloss plus FLS-H refinement.

```ini
[OPTIONS]
NSGA2 DE
```

Solver tuning values are not read from `[OPTIONS]`; see Solver Settings.

### Supported Algorithms

Stage 1:

- `UH` - Unit Headloss heuristic, followed by FLS-H. It always runs and is not
  listed in `[OPTIONS]`.

Stage 2 with SciPy:

- `DE` - Differential Evolution
- `DA` - Dual Annealing

Stage 2 with PyGMO:

- `NSGA2` - Non-dominated Sorting Genetic Algorithm II
- `MOEAD` - Multi-objective Evolutionary Algorithm based on Decomposition
- `MACO` - Multi-objective Ant Colony Optimizer
- `PSO` - Non-dominated Sorting Particle Swarm Optimizer

### Solver Settings

Defaults live in `ppno/optimizer.py` (`OptimizerSettings`: retries per
metaheuristic and FLS-H iterations, neighbors and accepted worsening) and in
`ppno/solvers.py` (`SolverSettings`: time limit per attempt, PyGMO population,
generations, patience and trials, and the random seed). The command line
exposes `--seed`, `--max-time` and `--retries`; the effective configuration is
recorded in the validation and results documents.

### `[PIPES]`

Required. Maps EPANET pipe/link IDs to PPNO pipe-size group names.

```ini
[PIPES]
1    PVC-SDR41
2    PVC-SDR41
```

The first column must match a link ID in the EPANET model. The second column
must match a group defined in the external pipe catalog.

### `[PRESSURES]`

Required. Minimum pressure constraints.

```ini
[PRESSURES]
2    30.0
3    30.0
```

The first column must match an EPANET node ID. The second column is the minimum
required pressure in the same units used by the EPANET model.

### `[PIPE_CATALOG]`

Required. Path to the external pipe catalog file, resolved like `[INP]`.

```ini
[PIPE_CATALOG]
example.pnc
```

### Pipe Catalog (`.pnc`)

Required. Plain text table with one pipe option per row. The file does not use
section headers.

```text
; group    diameter    roughness    unit price
PVC-SDR41     289.9    130.0     45.73
PVC-SDR41     386.6    130.0     70.40
```

Columns are:

1. group name
2. diameter
3. roughness
4. unit price

Diameters in each group must be strictly increasing. Prices are allowed to be
non-monotonic, but PPNO logs a warning when a larger diameter is not more
expensive.

## Example

```ini
[TITLE]
Example network
Minimum pressure 30 m at the demand nodes

[INP]
./examples/HAN.inp

[OPTIONS]
DE NSGA2

[PIPE_CATALOG]
example.pnc

[PIPES]
1    PVC-SDR41
2    PVC-SDR41

[PRESSURES]
2    30.0
3    30.0
```

`example.pnc`:

```text
PVC-SDR41     289.9    130.0     45.73
PVC-SDR41     386.6    130.0     70.40
PVC-SDR41     483.2    130.0     98.39
```

More complete examples are available under `ppno/examples/`.

## Pipeline Details

### Stage 1: Unit Headloss and FLS-H

PPNO starts from the smallest available diameter for each pipe. It repeatedly runs
the hydraulic simulation, identifies pipes with the highest unit headloss, and
increases diameters until all pressure constraints are satisfied or all
available diameters are exhausted.

The resulting solution is refined with FLS-H, a feasible local search procedure
that tries to reduce cost while preserving hydraulic feasibility.

### Stage 2: Global Search

When algorithms are listed in `[OPTIONS]`, PPNO runs them after Stage 1. The
Stage 1 solution is used as a seed for compatible solvers. Each successful
candidate is compared against the current best solution, and the final best
solution is polished again with FLS-H. Before reporting success, PPNO simulates
the selected design again and checks every pressure constraint; a design whose
simulation fails or does not converge is never considered feasible.

## Desktop Interface

`ppno_ui` prepares, validates and runs problems without editing the `.pno`
file by hand. It saves the project and runs `python -m ppno.cli` with the
interpreter of the installation, then reads the JSON documents and progress
events the engine produces.

```bash
pixi run gui
```

Inside an installed environment use `ppno-ui [project.pno]` or
`python -m ppno_ui`.

1. Create a project or open an existing `.pno` file.
2. Select the EPANET `.inp` model and the `.pnc` pipe catalog.
3. In the pipes tab, enable the pipes to optimize and assign their catalog
   group. In the pressures tab, enable the control nodes and set the minimum
   pressure. Several rows can be selected to apply values at once.
4. Optionally choose Stage 2 algorithms. Stage 1 always runs.
5. Validate: the interface saves the project and the engine validates it.
   Errors show their file, line and section. Any edit, or an outside change to
   the `.pno`, the INP or the catalog, requires a new validation.
6. Optimize. The progress bar shows the stage, algorithm, simulations and best
   cost; Cancel stops the engine cleanly. The solution tab shows the algorithm
   summary, the selected diameters and the pressure verification.

Every run is stored next to the project in `<project>_runs/<date-time>/`:
`validation.json`, `results.json` and the `.scn` files.

Each validation and each calculation creates its own new folder, so repeating
Optimize never overwrites an earlier run. The GUI only shows results whose
`run_id`, contract version, status and exit code match the process it
started; if a run fails, is cancelled without a design or writes no valid
document, the editor says so and earlier results are not shown as current.
Open and Save As change the active project only after the files have been
read or written successfully.

## Engine Contract

All contracts are version `1.1`; consumers must reject documents whose major
version differs. Version 1.1 adds `optimization_s` and the attempt `error` to the results,
`stage_elapsed_s` to progress events, makes `elapsed_s` the total run time
everywhere and computes `min_cost`/`max_cost` from catalog prices.

### Validation document (`ppno.validation`)

```json
{
  "contract": "ppno.validation", "contract_version": "1.1", "engine_version": "0.5.1",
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

`min_cost` and `max_cost` are economic bounds: every pipe at the lowest, or
highest, unit price among its alternatives. They hold for non-monotonic
catalogs but say nothing about hydraulic feasibility.

Diagnostic codes besides the data checks: `file_unreadable` (an input cannot
be read), `input_changed` (an input changed while it was read), `work_copy`
(the INP working copy cannot be created), `epanet_open`,
`algorithm_unavailable`, `validation_unreadable` and `validation_mismatch`
(the `--validation` document is unreadable, malformed or does not match),
`engine_error` (unexpected failure) and `export_failed` (warning: a `.scn`
file could not be written; the result is kept).

### Results document (`ppno.results`)

```json
{
  "contract": "ppno.results", "contract_version": "1.1", "engine_version": "0.5.1",
  "run_id": "9e76…", "status": "success", "exit_code": 0,
  "started_at": "…", "finished_at": "…", "elapsed_s": 31.4, "optimization_s": 31.0,
  "simulations": 110902,
  "project": {…}, "inputs": {…}, "configuration_sha256": "…", "configuration": {…},
  "message": "",
  "solution": {"cost": 7765065.2, "best_algorithm": "NSGA2", "indexes": [5, 5, …],
               "pipes": [{"pipe": "1", "group": "PVC-SDR41", "index": 5, "diameter": 966.4,
                          "roughness": 130.0, "length": 100.0, "unit_price": 278.28, "cost": 27828.0}]},
  "verification": {"feasible": true, "max_deficit": -0.06,
                   "nodes": [{"node": "2", "min_pressure": 30.0,
                              "min_computed_pressure": 97.1, "deficit": -67.1}]},
  "attempts": [{"algorithm": "UH", "attempt": 1, "success": true, "time_s": 0.2,
                "simulations": 520, "cost": 7889153.8, "error": null}],
  "algorithms": {"UH": {"attempts": 1, "successes": 1, "time_s": 0.2, "simulations": 520,
                        "best_cost": 7889153.8}},
  "diagnostics": [ … issues … ],
  "exports": [{"type": "scn", "algorithm": "NSGA2", "path": "…"}]
}
```

`status` is `success`, `infeasible`, `cancelled`, `invalid` or `error`.
An attempt's `error` names the solver failure that ended its algorithm
(`null` otherwise). `elapsed_s` is the total run time (validation, optimization and exports, on
the same clock as the events); `optimization_s` is the optimizer alone, or
`null` if it did not run.
`solution` and `verification` are `null` when there is no verified design; a
cancelled run includes the best verified design found before cancellation.
Numbers are JSON numbers; non-finite values are written as `null`. Deficits
are `required − computed` pressure (≤ 0 means satisfied), taken as the worst
value over all hydraulic time steps.

Both documents are written atomically (temporary file, fsync, rename). If the
results cannot be written the engine logs the error on stderr, emits
`finished` with `status: "error"` and exits with code 1.

### Progress events (`ppno.events`, JSON Lines on stdout)

Every event has `contract`, `contract_version`, `run_id`, `type`, `time` (UTC)
and `elapsed_s`, the seconds since the run started. It is one clock for all
events and never decreases; event data cannot override these fields.

| `type`           | Extra fields |
|------------------|--------------|
| `started`        | `project`, `output`, `engine_version` |
| `stage_started`  | `stage` (`heuristic`, `global`, `refinement`), `algorithm`, `attempt` |
| `progress`       | `stage`, `algorithm`, `evaluations` (total), `stage_evaluations`, `stage_elapsed_s`, `best_cost` (or `null`) |
| `improvement`    | `stage`, `algorithm`, `cost`, `evaluations` |
| `stage_finished` | `stage`, `algorithm`, `attempt`, `success`, `time_s`, `simulations`, `cost` |
| `finished`       | `status`, `exit_code`, `output`, `cost` (or `message` on write failure) |

No percentage is reported because the total number of evaluations is not
known in advance. `progress` is emitted at most every 0.5 s. `finished` is
emitted after the results file has been written. Consumers should read the
results file and not rely only on the last event.

### Cancellation

`solve --stdin-control` reads stdin in a background thread: the line `cancel`
(or end of input, i.e. the controlling process went away) requests a
cooperative stop. The engine checks the request before every hydraulic
evaluation, so the latency is one simulation plus, for PyGMO, the time to
unwind the current `evolve` call (measured below 0.1 s on the examples).
Ctrl+C returns cancellation status, but may discard a provisional design;
stdin cancellation is the path that preserves and re-verifies the best design.
Normal and cooperative exits close EPANET.
The GUI asks for cancellation and kills the process if it has not ended
after 15 seconds. Forced termination cannot guarantee a final JSON document.

### Hydraulic evaluation rules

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

## Architecture

```text
ppno_ui/
├── __main__.py      Entry point of python -m ppno_ui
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

## Known Limitations

* entoolkit writes `entoolkit.log` in the current working directory when it is
  imported, so the engine needs a writable working directory. The GUI runs it
  from the project folder.
* Time-limited metaheuristics are not reproducible across machines even with
  `--seed`, because the number of evaluations depends on speed. Stage 1 includes
  stochastic FLS-H refinement; use a fixed seed and the same environment for
  reproducible comparisons.

## License

Apache License 2.0

Maintained by HIDRONEXO: https://github.com/hidronexo/ppno.
