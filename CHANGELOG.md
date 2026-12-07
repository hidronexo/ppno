## v0.5.2 (2026-12-07)

### BREAKING CHANGE

- the `ppno_gui` package and the `ppno-gui` command are
now `ppno_ui` and `ppno-ui`.

### Fix

- **gui**: keep a validation that is edited mid-run from being used
- report true cost bounds and one clock for run timing
- **gui**: make open, save as and engine start transactional
- **solvers**: search only free variables within one time budget
- read every input once and validate contract documents
- **gui**: show only the results produced by the current run

### Refactor

- rename the desktop interface package to ppno_ui

## v0.5.1 (2026-12-07)

### Feat

- **gui**: add a window icon
- simplify the .pno project format

## v0.5.0 (2026-12-07)

### Feat

- adopt independent runtime services

### Refactor

- run the GUI against an independent engine CLI

## v0.4.1 (2026-11-12)

### Feat

- adopt hnx project files

## v0.4.0 (2026-11-05)

### Feat

- **gui**: add structured PPNO desktop workflow

## v0.3.3 (2026-05-21)

### Feat

- expand configuration options, reorganize [OPTIONS] and remove RPT generation
- implement incremental .scn result saving and update to v0.3.3
- implement project structure including core solvers, section parser, and local refiner with unit tests
- implement SciPy and PyGMO solver modules for pipe network optimization
- implement SciPy-based global optimization solvers and add automated example execution scripts
- implement optimization solvers using SciPy and PyGMO libraries
- add PyGMO-based multi-objective optimization solver and update version to 0.3.2
- implement core pipe network optimization engine with multi-algorithm support
- implement MOEAD, MACO, and PSO (NSPSO) algorithms from PyGMO
- implement SHGO and DIRECT optimization algorithms from SciPy
- implement
- add project metadata, dependency requirements, and example files to support package distribution and documentation
- implement Python wrapper for EPANET toolkit with cross-platform binary support

### Fix

- correct pygmo_solver loop limits and resolve parser edge cases
- improve GA seeding logic and add explicit acceptance/discard logging
- improve GA seeding logic and add explicit acceptance/discard logging

### Refactor

- externalize pipe catalog and remove DIRECT
- rename pipe size groups and clarify outputs
- make pygmo required and refresh documentation
- overhaul docstrings, harden validation and format README
- remove installer build infrastructure and update installation documentation
- update installer build process to use pip wheel and add core optimization logic

## v0.1.8 (2019-11-21)

## v0.1.3 (2019-11-19)

## v0.1.2 (2019-11-07)

## v0.1.1 (2019-10-31)

## v0.1.0 (2019-09-20)

## v0.0.0 (2019-09-20)
