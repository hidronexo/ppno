"""SciPy and PyGMO adapters for the optional global-exploration stage.

The adapters only need a :class:`SearchProblem`: bounds plus an ``evaluate``
method that returns a :class:`ppno.hydraulic.Evaluation`. Optional libraries
are imported when an algorithm is used, so a missing library is reported
before its stage starts instead of when PPNO is imported.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

import numpy as np

from .hydraulic import Evaluation

logger = logging.getLogger(__name__)

SCIPY_ALGORITHMS = ("DE", "DA")
PYGMO_ALGORITHMS = ("NSGA2", "MOEAD", "MACO", "PSO")
ALGORITHMS = SCIPY_ALGORITHMS + PYGMO_ALGORITHMS
ALGORITHM_LABELS = {
    "DE": "Differential Evolution (SciPy)",
    "DA": "Dual Annealing (SciPy)",
    "NSGA2": "NSGA-II (PyGMO)",
    "MOEAD": "MOEA/D (PyGMO)",
    "MACO": "MACO (PyGMO)",
    "PSO": "NSPSO (PyGMO)",
}

# Penalty used by single-objective solvers for infeasible candidates and by
# PyGMO as deficit when a simulation fails. Kept finite on purpose.
PENALTY_VALUE = 1e9
DEFICIT_WEIGHT = 1e6


class Cancelled(Exception):
    """Raised by an evaluator when the run has been cancelled."""


class SolverUnavailable(RuntimeError):
    """The library required by an algorithm is not installed."""


class SearchProblem(Protocol):
    dimension: int
    lbound: np.ndarray
    ubound: np.ndarray

    @property
    def cancel_requested(self) -> bool: ...

    def evaluate(self, x: Any) -> Evaluation: ...


@dataclass
class SolverSettings:
    max_time: float = 120.0          # seconds per algorithm attempt
    population_size: int = 100       # PyGMO population
    generations: int = 100           # PyGMO generations per evolution trial
    patience: int = 10               # trials without improvement before stopping
    max_trials: int = 250            # PyGMO evolution trials per attempt
    seed: Optional[int] = None


class _Timeout(Exception):
    pass


def library_for(name: str) -> str:
    if name in SCIPY_ALGORITHMS:
        return "scipy"
    if name in PYGMO_ALGORITHMS:
        return "pygmo"
    raise ValueError(f"Unknown algorithm '{name}'")


def availability(name: str) -> Optional[str]:
    """Return ``None`` if ``name`` can run, otherwise the reason it cannot."""
    library = library_for(name)
    try:
        importlib.import_module(library)
    except ImportError as exc:
        return f"{name} requires {library}, which is not available: {exc}"
    return None


def run(name: str, problem: SearchProblem, initial_x: np.ndarray,
        settings: SolverSettings) -> Optional[np.ndarray]:
    """Run algorithm ``name`` seeded with ``initial_x``.

    Returns the best feasible solution found, or ``None``.
    """
    reason = availability(name)
    if reason:
        raise SolverUnavailable(reason)
    if name in SCIPY_ALGORITHMS:
        return _run_scipy(name, problem, initial_x, settings)
    return _run_pygmo(name, problem, initial_x, settings)


# ------------------------------------------------------------------------ SciPy


def _run_scipy(name: str, problem: SearchProblem, initial_x: np.ndarray,
               settings: SolverSettings) -> Optional[np.ndarray]:
    """Differential Evolution or Dual Annealing on rounded continuous variables.

    Infeasible candidates get a large penalty plus a term proportional to the
    maximum pressure deficit, which guides the search toward feasibility.
    """
    from scipy.optimize import differential_evolution, dual_annealing

    bounds = list(zip(problem.lbound.astype(float), problem.ubound.astype(float), strict=True))
    start = perf_counter()
    best: Dict[str, Any] = {"cost": np.inf, "x": None}

    def objective(params: np.ndarray) -> float:
        if perf_counter() - start > settings.max_time:
            raise _Timeout()
        x = np.clip(np.rint(params), problem.lbound, problem.ubound).astype(np.int32)
        evaluation = problem.evaluate(x)
        if evaluation.feasible:
            if evaluation.cost < best["cost"]:
                best["cost"], best["x"] = evaluation.cost, x.copy()
            return evaluation.cost
        if not evaluation.ok:
            return 2 * PENALTY_VALUE
        return PENALTY_VALUE + evaluation.max_deficit * DEFICIT_WEIGHT

    try:
        if name == "DE":
            logger.info("*** DIFFERENTIAL EVOLUTION ***")
            popsize = 15
            size = popsize * problem.dimension
            population = np.random.uniform(problem.lbound, problem.ubound, (size, problem.dimension))
            population[0] = initial_x.astype(np.float64)
            result = differential_evolution(objective, bounds, init=population, popsize=popsize)
        else:
            logger.info("*** DUAL ANNEALING ***")
            result = dual_annealing(objective, bounds, x0=initial_x.astype(np.float64))
        final = np.clip(np.rint(result.x), problem.lbound, problem.ubound).astype(np.int32)
        evaluation = problem.evaluate(final)
        if evaluation.feasible and evaluation.cost <= best["cost"]:
            return final
    except _Timeout:
        logger.warning("%s stopped: time limit of %gs reached", name, settings.max_time)
    return best["x"]


# ------------------------------------------------------------------------ PyGMO


class _PyGMOProblem:
    """PyGMO user-defined problem: minimize [cost, maximum pressure deficit].

    PyGMO deep-copies problems; the copy shares the evaluator on purpose so
    that simulation counts and cancellation remain visible to PPNO.
    """

    def __init__(self, problem: SearchProblem):
        self.problem = problem

    def __deepcopy__(self, memo: Dict[int, Any]) -> "_PyGMOProblem":
        return _PyGMOProblem(self.problem)

    def fitness(self, x: np.ndarray) -> List[float]:
        indexes = np.clip(np.rint(x), self.problem.lbound, self.problem.ubound).astype(np.int32)
        evaluation = self.problem.evaluate(indexes)
        deficit = evaluation.max_deficit if evaluation.ok else PENALTY_VALUE
        return [evaluation.cost, float(deficit)]

    def get_bounds(self) -> Tuple[np.ndarray, np.ndarray]:
        return self.problem.lbound.astype(float), self.problem.ubound.astype(float)

    def get_nobj(self) -> int:
        return 2

    def get_nix(self) -> int:
        return self.problem.dimension

    def get_name(self) -> str:
        return "PPNO pipe sizing (cost, pressure deficit)"


def _pygmo_algorithm(pg: Any, name: str, generations: int) -> Any:
    factories: Dict[str, Callable[[], Any]] = {
        "NSGA2": lambda: pg.nsga2(gen=generations),
        "MOEAD": lambda: pg.moead(gen=generations),
        "MACO": lambda: pg.maco(gen=generations),
        "PSO": lambda: pg.nspso(gen=generations),
    }
    return pg.algorithm(factories[name]())


def _run_pygmo(name: str, problem: SearchProblem, initial_x: np.ndarray,
               settings: SolverSettings) -> Optional[np.ndarray]:
    """Evolve a population and keep the cheapest individual with deficit <= 0.

    The population is seeded with ``initial_x`` and a few light mutations of it.
    """
    import pygmo as pg

    logger.info("*** %s OPTIMIZATION ***", ALGORITHM_LABELS[name])
    if settings.seed is not None:
        pg.set_global_rng_seed(settings.seed)
    start = perf_counter()
    algorithm = _pygmo_algorithm(pg, name, settings.generations)
    population = pg.population(pg.problem(_PyGMOProblem(problem)), size=settings.population_size)

    best_cost = np.inf
    best_x: Optional[np.ndarray] = None
    population.set_x(0, initial_x.astype(float))
    seed_fitness = population.get_f()[0]
    if seed_fitness[1] <= 0:
        best_cost, best_x = float(seed_fitness[0]), initial_x.copy()
    n_change = max(1, int(problem.dimension * 0.05))
    for i in range(1, min(10, settings.population_size)):
        variant = initial_x.copy()
        for idx in np.random.choice(problem.dimension, n_change, replace=False):
            variant[idx] = np.clip(variant[idx] + np.random.randint(-1, 2),
                                   problem.lbound[idx], problem.ubound[idx])
        population.set_x(i, variant.astype(float))

    trials = 0
    stale = 0
    while True:
        trials += 1
        try:
            population = algorithm.evolve(population)
        except Exception as exc:
            if problem.cancel_requested:
                raise Cancelled() from exc
            logger.error("%s evolution failed: %s", name, exc)
            if trials >= settings.max_trials:
                break
            continue
        fitness = population.get_f()
        vectors = population.get_x()
        feasible = [(f[0], x) for f, x in zip(fitness, vectors, strict=True) if f[1] <= 0]
        if feasible:
            cost, x = min(feasible, key=lambda item: item[0])
            if cost < best_cost:
                best_cost = float(cost)
                best_x = np.rint(x).astype(np.int32)
                stale = 0
            else:
                stale += 1
        else:
            stale += 1
        if perf_counter() - start >= settings.max_time:
            logger.warning("%s stopped: time limit of %gs reached", name, settings.max_time)
            break
        if trials >= settings.max_trials:
            logger.warning("%s stopped: maximum trials reached", name)
            break
        if stale >= settings.patience:
            logger.info("%s converged after %d trials without improvement", name, stale)
            break
    return best_x
