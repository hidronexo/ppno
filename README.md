# PPNO - Pressurized Pipe Network Optimizer

PPNO is a command-line optimizer for pressurized water distribution networks. It
uses EPANET as the hydraulic simulator and searches for cost-effective pipe
diameter assignments that satisfy minimum pressure constraints.

The optimizer is built around a two-stage workflow:

1. Stage 1 always runs a Unit Headloss heuristic followed by FLS-H local
   refinement. This produces a feasible baseline solution when the available
   pipe sizes and hydraulic model allow one.
2. Stage 2 runs only when requested in the `[OPTIONS]` section. It seeds global
   metaheuristics with the Stage 1 solution, then applies a final FLS-H polish.

## Features

- EPANET-based pressure feasibility checks over all hydraulic time steps.
- Mandatory Unit Headloss heuristic for fast feasible design.
- FLS-H local refinement with an evaluation cache.
- Optional Stage 2 global search with SciPy and PyGMO algorithms.
- Feasible-solution seeding for metaheuristics.
- `.scn` result files for successful Stage 2 algorithms.
- Semantic validation for missing entities, invalid pipe catalog entries, and option names.
- Multi-encoding support for `.pno` files: UTF-8, UTF-16, CP1252, then Latin-1 fallback.

## Installation

Install from source:

```bash
pip install .
```

For development:

```bash
pip install -e ".[dev]"
```

PyGMO is required by the code. On Linux, the normal install command installs
the full solver stack from PyPI: NumPy, SciPy, PyGMO, and entoolkit.

On Windows, PyGMO is not currently distributed as a PyPI wheel. Install PyGMO
in the Python environment first, typically with conda, then install PPNO:

```bash
conda install -c conda-forge pygmo
pip install .
```

## Usage

PPNO is an engine with a command-line interface plus a separate desktop
interface. See [docs/cli.md](docs/cli.md) for the complete contract (commands,
JSON documents, progress events and exit codes).

```bash
ppno validate path/to/problem.pno --output runs/001/validation.json
ppno solve path/to/problem.pno --validation runs/001/validation.json      --output runs/001/results.json --progress jsonl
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

### `[PROJECT]`

Required. Identifies the Hidronexo application and the project name.

```ini
[PROJECT]
application = ppno
name = Optimization of the Hanoi Network
```

`version`, `author`, `company` and `date` are optional.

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

Optional. This section only accepts `Algorithm` or its alias `Algorithms`. If it
is omitted, empty, or does not list any Stage 2 algorithm, PPNO runs only Stage
1: Unit Headloss plus FLS-H refinement.

You may list one or more algorithms on the same line. Values can be separated by
spaces, commas, or tabs.

```ini
[OPTIONS]
Algorithm NSGA2 DE
```

Recognized option names:

- `Algorithm` or `Algorithms`

Solver tuning values are not read from `[OPTIONS]`; see Solver Settings.

### Supported Algorithms

Stage 1:

- `UH` - Unit Headloss heuristic. This is always run internally and is ignored
  if listed under `Algorithm`.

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
[PROJECT]
application = ppno
name = Example

[INP]
./examples/HAN.inp

[OPTIONS]
Algorithm DE NSGA2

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

## License and Citation

Apache License 2.0

If you use PPNO in research:

```text
García Martínez, A. (2019-2026).
PPNO: Pressurized Pipe Network Optimizer
https://github.com/andresgciamtez/ppno
```

## Interfaz gráfica

PPNO incluye una interfaz nativa (`ppno_gui`) para preparar, validar y ejecutar
problemas sin editar manualmente el fichero `.pno`. La interfaz no importa el
motor: guarda el proyecto y ejecuta `python -m ppno.cli` como proceso
independiente con el intérprete de la instalación, y lee los documentos JSON y
los eventos de progreso que este produce.

Con Pixi:

```powershell
pixi run gui
```

O, dentro del entorno instalado: `ppno-gui [proyecto.pno]` o
`python -m ppno_gui.gui`.

1. Cree un proyecto nuevo o abra un problema `.pno` existente.
2. Seleccione el modelo EPANET `.inp` y el catálogo de tuberías `.pnc`.
3. En **Tuberías**, active los conductos que se optimizarán y asigne su grupo de
   catálogo. En **Presiones**, active los nudos de control y defina la presión
   mínima. Se pueden seleccionar varias filas para aplicar valores en bloque.
4. Marque, si procede, los algoritmos opcionales de la etapa 2. La etapa 1
   (Unit Headloss y FLS-H) se ejecuta siempre.
5. Pulse **Validar**: la interfaz guarda el proyecto y el motor lo valida. Los
   errores se muestran con su archivo, línea y sección. Cualquier edición, o un
   cambio externo del `.pno`, el INP o el catálogo, exige validar de nuevo.
6. Pulse **Optimizar**. La barra muestra la etapa, el algoritmo, las
   simulaciones y el mejor coste; **Cancelar** detiene el cálculo de forma
   ordenada. La pestaña **Solución** muestra el resumen de algoritmos, los
   diámetros seleccionados y la verificación de presiones.

Cada ejecución se guarda en `<proyecto>_runs/<fecha-hora>/` junto al proyecto:
`validation.json`, `results.json` y los `.scn` de las metaheurísticas.
