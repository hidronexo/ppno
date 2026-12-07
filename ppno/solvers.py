"""SciPy and PyGMO adapters for the optional global-exploration stage.

The adapters only need a :class:`SearchProblem`: bounds plus an ``evaluate``
method that returns a :class:`ppno.hydraulic.Evaluation`. Optional libraries
are imported when an algorithm is used, so a missing library is reported
before its stage starts instead of when PPNO is imported.

Each attempt works on the free variables only (pipes with more than one
catalog alternative) and has a single time budget that also covers the
solver's initialization. The budget is checked before every evaluation and
before every PyGMO evolution; a native call already running (an EPANET
simulation or a PyGMO ``evolve``) is not interrupted, so a stop can arrive
late by the length of that call.
"""

from __future__ import annotations

import importlib
import logging
import math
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


class SolverFailed(RuntimeError):
    """A solver stopped on an error that a retry would repeat.

    ``best`` is the best feasible design it evaluated before failing, if any.
    """

    def __init__(self, message: str, best: Optional[np.ndarray]):
        super().__init__(message)
        self.best = best


class SearchProblem(Protocol):
    dimension: int
    lbound: np.ndarray
    ubound: np.ndarray

    @property
    def cancel_requested(self) -> bool: ...

    def evaluate(self, x: Any) -> Evaluation: ...


@dataclass
class SolverSettings:
    max_time: float = 120.0          # seconds per algorithm attempt, initialization included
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


def free_variables(problem: SearchProblem) -> np.ndarray:
    """Positions of the variables with more than one alternative."""
    return np.flatnonzero(np.asarray(problem.ubound) > np.asarray(problem.lbound))


class _Attempt:
    """The free variables of a problem, under one deadline per attempt.

    Solvers see only the free variables; every candidate is expanded to the
    full vector (fixed variables take their single value) before it is
    evaluated. The best feasible full design evaluated is kept, so it
    survives a timeout or an error.
    """

    def __init__(self, problem: SearchProblem, initial_x: np.ndarray, max_time: float):
        self.problem = problem
        self.max_time = max_time
        self.deadline = perf_counter() + max_time
        self.full = np.clip(np.asarray(initial_x), problem.lbound, problem.ubound).astype(np.int32)
        self.free = free_variables(problem)
        self.dimension = len(self.free)
        self.lbound = np.asarray(problem.lbound)[self.free].astype(np.int32)
        self.ubound = np.asarray(problem.ubound)[self.free].astype(np.int32)
        self.initial = self.full[self.free].copy()
        self.best_cost = math.inf
        self.best_x: Optional[np.ndarray] = None

    @property
    def expired(self) -> bool:
        return perf_counter() >= self.deadline

    @property
    def cancel_requested(self) -> bool:
        return bool(self.problem.cancel_requested)

    def expand(self, values: Any) -> np.ndarray:
        x = self.full.copy()
        if self.dimension:
            x[self.free] = np.clip(np.rint(np.asarray(values, dtype=np.float64)),
                                   self.lbound, self.ubound).astype(np.int32)
        return x

    def evaluate(self, values: Any) -> Evaluation:
        if self.problem.cancel_requested:
            raise Cancelled()
        if self.expired:
            raise _Timeout()
        x = self.expand(values)
        evaluation = self.problem.evaluate(x)
        if evaluation.feasible and evaluation.cost < self.best_cost:
            self.best_cost, self.best_x = evaluation.cost, x
        return evaluation


def run(name: str, problem: SearchProblem, initial_x: np.ndarray,
        settings: SolverSettings) -> Optional[np.ndarray]:
    """Run algorithm ``name`` seeded with ``initial_x``.

    Returns the best feasible full design found, or ``None``. Raises
    :class:`Cancelled`, :class:`SolverUnavailable` or :class:`SolverFailed`.
    """
    reason = availability(name)
    if reason:
        raise SolverUnavailable(reason)
    attempt = _Attempt(problem, initial_x, settings.max_time)
    if attempt.dimension == 0:
        logger.info("%s skipped: every pipe has a single alternative", name)
        evaluation = problem.evaluate(attempt.full)
        return attempt.full if evaluation.feasible else None
    try:
        attempt.evaluate(attempt.initial)  # the seed is kept even if time runs out at once
        if name in SCIPY_ALGORITHMS:
            _run_scipy(name, attempt)
        else:
            _run_pygmo(name, attempt, settings)
    except _Timeout:
        logger.warning("%s stopped: time limit of %gs reached", name, settings.max_time)
    except Cancelled:
        raise
    except Exception as exc:
        # PyGMO wraps exceptions raised inside fitness(); look at the state instead.
        if problem.cancel_requested:
            raise Cancelled() from exc
        if attempt.expired:
            logger.warning("%s stopped: time limit of %gs reached", name, settings.max_time)
        else:
            raise SolverFailed(f"{name} failed: {exc}", attempt.best_x) from exc
    return attempt.best_x


# ------------------------------------------------------------------------ SciPy


def _run_scipy(name: str, attempt: _Attempt) -> None:
    """Differential Evolution or Dual Annealing on rounded continuous variables.

    Infeasible candidates get a large penalty plus a term proportional to the
    maximum pressure deficit, which guides the search toward feasibility.
    """
    from scipy.optimize import differential_evolution, dual_annealing

    bounds = list(zip(attempt.lbound.astype(float), attempt.ubound.astype(float), strict=True))

    def objective(params: np.ndarray) -> float:
        evaluation = attempt.evaluate(params)
        if evaluation.feasible:
            return evaluation.cost
        if not evaluation.ok:
            return 2 * PENALTY_VALUE
        return PENALTY_VALUE + evaluation.max_deficit * DEFICIT_WEIGHT

    if name == "DE":
        logger.info("*** DIFFERENTIAL EVOLUTION ***")
        popsize = 15
        size = popsize * attempt.dimension
        population = np.random.uniform(attempt.lbound, attempt.ubound, (size, attempt.dimension))
        population[0] = attempt.initial.astype(np.float64)
        result = differential_evolution(objective, bounds, init=population, popsize=popsize)
    else:
        logger.info("*** DUAL ANNEALING ***")
        result = dual_annealing(objective, bounds, x0=attempt.initial.astype(np.float64))
    objective(result.x)


# ------------------------------------------------------------------------ PyGMO


class _PyGMOProblem:
    """PyGMO user-defined problem: minimize [cost, maximum pressure deficit].

    PyGMO deep-copies problems; the copy shares the attempt on purpose so
    that simulation counts, the deadline and cancellation remain visible.
    """

    def __init__(self, problem: Any):
        self.problem = problem

    def __deepcopy__(self, memo: Dict[int, Any]) -> "_PyGMOProblem":
        return _PyGMOProblem(self.problem)

    def fitness(self, x: np.ndarray) -> List[float]:
        evaluation = self.problem.evaluate(x)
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


def _run_pygmo(name: str, attempt: _Attempt, settings: SolverSettings) -> None:
    """Evolve a population seeded with the initial design and light mutations of it."""
    import pygmo as pg

    logger.info("*** %s OPTIMIZATION ***", ALGORITHM_LABELS[name])
    if settings.seed is not None:
        pg.set_global_rng_seed(settings.seed)
    algorithm = _pygmo_algorithm(pg, name, settings.generations)
    population = pg.population(pg.problem(_PyGMOProblem(attempt)), size=settings.population_size)
    population.set_x(0, attempt.initial.astype(float))
    n_change = max(1, int(attempt.dimension * 0.05))
    for i in range(1, min(10, settings.population_size)):
        variant = attempt.initial.copy()
        for idx in np.random.choice(attempt.dimension, n_change, replace=False):
            variant[idx] = np.clip(variant[idx] + np.random.randint(-1, 2),
                                   attempt.lbound[idx], attempt.ubound[idx])
        population.set_x(i, variant.astype(float))

    stale = 0
    for _ in range(settings.max_trials):
        if attempt.expired:
            raise _Timeout()
        before = attempt.best_cost
        population = algorithm.evolve(population)
        stale = 0 if attempt.best_cost < before else stale + 1
        if stale >= settings.patience:
            logger.info("%s converged after %d trials without improvement", name, stale)
            return
    logger.warning("%s stopped: maximum trials reached", name)
