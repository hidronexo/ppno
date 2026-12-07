# PPNO - Pressurized Pipe Network Optimizer

PPNO optimizes pressurized water distribution networks. It uses EPANET as the
hydraulic simulator and searches for the cheapest pipe diameter assignment that
satisfies minimum pressure constraints.

PPNO has two parts:

- **Engine** (`ppno`): a command-line program that validates and solves a
  project and writes JSON documents.
- **Desktop interface** (`ppno_gui`): a Tk application to edit projects. It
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
- Validation with file, section and line for every problem, and SHA-256
  fingerprints so a stale validation is never used to solve.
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

PPNO is an engine with a command-line interface plus a separate desktop
interface. See [docs/cli.md](docs/cli.md) for the complete contract (commands,
JSON documents, progress events and exit codes).

```bash
ppno validate path/to/problem.pno --output runs/001/validation.json
ppno solve path/to/problem.pno --validation runs/001/validation.json \n    --output runs/001/results.json --progress jsonl
```

`python -m ppno.cli` is equivalent to `ppno`. The short form
`ppno path/to/problem.pno` validates, optimizes and prints the solution table
on stderr. Use `--seed N` for reproducible runs and `--max-time` / `--retries`
to bound the optional metaheuristics.

Exit codes: `0` success, `1` error, `2` invalid arguments, `3` invalid input
or stale validation, `4` no feasible design, `5` cancelled.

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

PPNO uses a plain-text `.pno` file with bracketed sections. Semicolon comments
are supported.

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

Required. Path to the external pipe catalog file. Relative paths are resolved
from the current working directory, the `.pno` file directory, or the `.pno`
file directory using only the catalog file name.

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
Example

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

`ppno_gui` prepares, validates and runs problems without editing the `.pno`
file by hand. It saves the project and runs `python -m ppno.cli` with the
interpreter of the installation, then reads the JSON documents and progress
events the engine produces.

```bash
pixi run gui
```

Inside an installed environment use `ppno-gui [project.pno]` or
`python -m ppno_gui.gui`.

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

## License and Citation

Apache License 2.0

If you use PPNO in research:

```text
García Martínez, A. (2019-2026).
PPNO: Pressurized Pipe Network Optimizer
https://github.com/andresgciamtez/ppno
```
