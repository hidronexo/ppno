# GUI/engine separation: verification report

Date: 2026-12-07. Platform: Windows 10, Pixi `dev` environment (Python 3.13,
conda-forge PyGMO, entoolkit `d2404e6`).

## Removed or replaced elements

| Removed | Replacement | Reason |
|---------|-------------|--------|
| `ppno/ppno.py` (`Optimization`, `main`) | `project.py`, `hydraulic.py`, `optimizer.py`, `cli.py` | Mixed parsing, EPANET state, pipeline and CLI in one class |
| `ppno/section_parser.py` | `project.py` (`read_text`, `parse_sections`, `tokenize`) | Second reader with different encoding and catalog rules than the GUI |
| `ppno/local_refiner.py` | `optimizer.LocalRefiner` | Same FLS-H logic and random-call order; uses the vectorized cost |
| `ppno/scipy_solver.py`, `ppno/pygmo_solver.py` | `solvers.py` | One adapter module with lazy imports |
| `ppno/constants.py` | `OptimizerSettings`, `SolverSettings` | Same default values, recorded in the JSON documents |
| Integer algorithm IDs (`ALGORITHM_DE`…) | Algorithm names (`"DE"`…) | Only internal and test consumers |
| `SectionParser.read_section`, `tuple_to_line` | – | No references outside tests |
| `Optimization.pretty_print`, `_print_summary` | `cli.print_solution`, `optimizer.log_summary` | Output now built from the results document |
| PyGMO simulation-count estimate | Shared evaluator counter | The UDP copy now shares the evaluator, so counts are exact |
| `ppno/gui.py` with in-process engine | `ppno_gui/gui.py` + subprocess | Required separation |
| Automatic `.scn` next to the INP | `solve --export-scn DIR` (the GUI exports to its run folder) | Avoid writing into model folders implicitly |
| `python -m ppno.ppno` | `python -m ppno.cli`; `ppno PROJECT.pno` still works | See Manager changes |

## Priority fixes

1. **False feasibility.** Any toolkit exception, non-converged step
   (`relative error > ACCURACY`) or non-finite pressure now yields
   `ok = False`, `feasible = False`, `max_deficit = ∞`. Before, `check('PD')`
   could return partial or initial deficits after an exception, and EPANET
   warnings (for example, unbalanced system) were ignored.
2. **History-dependent evaluations.** `ENinitH(0)` reused the previous flows; on
   the New York example the same design was feasible or not depending on the
   previous one, so the old engine returned an infeasible "solution"
   (59 242 100, max deficit +0.004 m). Flows are now re-initialized for every
   evaluation (`ENinitH(10)`).
3. **Partial update.** A failed `ENsetlinkvalue` aborts the evaluation.
4. **Resource release.** The model closes `ENcloseH`/`ENclose` even after a
   partial opening; one model per process is enforced.
5. **Input checks.** Duplicates, exact catalog columns, finite and positive
   values, link type, positive length, empty sections, orphan lines, unknown
   options and algorithms, with file/section/line/entity.
6. **Final result.** The selected design is re-simulated; the next cheapest
   candidate is used if verification fails.
7. **Cancellation.** Cooperative, through stdin; checked before every
   evaluation, including inside SciPy and PyGMO.
8. **Encoding.** CP1252 files without BOM were silently decoded as UTF-16 by
   both old readers; UTF-16 now requires a BOM or NUL bytes.
9. **Example 3.** Commit `b27193e` replaced its `[PIPES]`/`[PRESSURES]` with the
   Hanoi lists, so it failed validation. Restored from `master` (`.ext`).

## Reference comparison (seed 12345)

Stage 1 only (UH + FLS-H):

| Example | Old cost | Old feasible | New cost | New verified | Old time | New time |
|---------|---------:|:---:|---------:|:---:|---:|---:|
| 1 Hanoi | 7 889 153.79 | yes | 7 889 153.80 | yes | 0.39 s | 0.17 s |
| 2 New York | 59 242 100 | **no** | 58 857 200 | yes | 0.18 s | 0.12 s |
| 3 Balerma | 2 420 022.41 | yes | 2 420 022.43 | yes | 12.7 s | 3.6 s |

With NSGA2 (1 attempt, 30 s): Hanoi 7 843 219 (old, DA+NSGA2) vs 7 765 065 –
7 805 204 (new, NSGA2 only); Balerma 2 212 603 (old, DA+NSGA2) vs 2 261 349
(new, NSGA2 only). Time-limited metaheuristics are not reproducible across
machines or code speed (a faster evaluation explores more generations in the
same time), so the comparison criterion is verified feasibility and cost of
the same order, not equality. Cost differences of 0.01 come from float32
(old structured arrays) versus float64 arithmetic.

## Performance

Mean time per evaluation, 300 random designs:

| Example | Old | New |
|---------|----:|----:|
| Hanoi (34 pipes) | 0.48 ms | 0.28 ms |
| Balerma (454 pipes) | 6.40 ms | 2.62 ms (random designs); FLS-H neighbors are much cheaper because only changed pipes are rewritten |

On Balerma, writing all 454 pipes took 1.3 ms of the evaluation, solving
0.26 ms and reading 443 pressures 0.75 ms. Incremental updates were
therefore justified; they are covered by a test comparing them with fresh
models. No hydraulic result cache was added beyond the existing FLS-H cache
(valid because evaluations are now history-independent).

## Verification

| Area | Evidence |
|------|----------|
| Separation | `test_gui_does_not_import_engine_dependencies`, `test_engine_runs_without_tkinter` |
| Files | BOM/UTF-16/CP1252, paths with spaces, project-relative references, located errors (`test_project.py`) |
| Contracts | Strict JSON parsing (no NaN), versions, numeric types, run id coherence (`test_cli.py`) |
| Validation | Editing PNO, PNC or INP, or the configuration, invalidates a previous validation |
| Hydraulics | Toolkit failure, non-convergence and partial update are never feasible (`test_hydraulic.py`) |
| Algorithms | All six adapters run; stage 1 reproducible with a seed; results verified |
| Processes | Events on stdout, logs on stderr read concurrently by the GUI; no blocking |
| Cancellation | CLI and GUI cancel; exit code 5; EPANET closed; best verified design kept |
| GUI | Save → validate → solve → results → reopen, external change, invalid project (real Tk) |
| Installation | `ppno.exe`, `ppno-gui.exe` and `python -m ppno.cli` work from another directory |

Checks: `pixi run -e dev test` (76 passed), `lint`, `typecheck`.

## Pending limitations

* entoolkit writes `entoolkit.log` in the current working directory on import
  (entoolkit behavior); a read-only working directory would make it fail.
* The legacy entoolkit API allows one hydraulic model per process; the
  handle-based `EPANETProject` lacks step-by-step hydraulics.
* Cancellation latency inside SciPy's Dual Annealing local search or a PyGMO
  `evolve` call is one evaluation; a blocked EPANET call cannot be interrupted.
* `hidronexo_runtime` is not yet listed in `hidronexo_meta/repos.toml`.
* The Manager catalog still launches `python -m ppno.ppno` for the CLI.
