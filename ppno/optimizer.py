"""Optimization pipeline: Unit Headloss heuristic, FLS-H refinement and global search.

Stage 1 (always): the Unit Headloss (UH) heuristic builds a feasible design
and FLS-H refines it. Stage 2 (optional): each requested metaheuristic is
seeded with the best design, retried up to ``max_retries`` times, and the best
result is refined again. The selected design is re-simulated before it is
reported as a success.

Progress is reported through a plain callback; this module knows nothing
about JSON, files or user interfaces.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from . import solvers
from .hydraulic import Evaluation, HydraulicModel
from .solvers import Cancelled, SolverSettings

logger = logging.getLogger(__name__)

Notify = Callable[..., None]


@dataclass
class OptimizerSettings:
    max_retries: int = 3             # attempts per metaheuristic if it does not improve
    refiner_iterations: int = 50     # FLS-H iterations
    refiner_neighbors: int = 20      # FLS-H candidates per iteration
    refiner_worsening: float = 0.01  # FLS-H accepted relative cost increase
    progress_interval: float = 0.5   # minimum seconds between progress notifications
    solver: SolverSettings = field(default_factory=SolverSettings)

    def to_dict(self) -> Dict[str, Any]:
        data = {key: value for key, value in self.__dict__.items() if key != "solver"}
        data["solver"] = dict(self.solver.__dict__)
        return data


@dataclass
class Attempt:
    algorithm: str
    attempt: int
    success: bool
    time_s: float
    simulations: int
    cost: Optional[float]
    error: Optional[str] = None


@dataclass
class OptimizationResult:
    status: str                       # "success", "infeasible" or "cancelled"
    x: Optional[np.ndarray] = None
    cost: Optional[float] = None
    best_algorithm: Optional[str] = None
    verification: Optional[Evaluation] = None
    attempts: List[Attempt] = field(default_factory=list)
    algorithm_solutions: Dict[str, np.ndarray] = field(default_factory=dict)
    simulations: int = 0
    elapsed_s: float = 0.0
    message: str = ""


class Evaluator:
    """Counts simulations, honours cancellation and keeps the best feasible design."""

    def __init__(self, model: HydraulicModel, notify: Notify,
                 should_cancel: Callable[[], bool], interval: float):
        self.model = model
        self.dimension = model.dimension
        self.lbound = model.lbound
        self.ubound = model.ubound
        self._notify = notify
        self._should_cancel = should_cancel
        self._interval = interval
        self._last_progress = 0.0
        self.algorithm = "UH"
        self.stage = "heuristic"
        self.stage_start = perf_counter()
        self.stage_simulations = 0
        self.source = "UH"
        self.best_cost = np.inf
        self.best_x: Optional[np.ndarray] = None
        self.best_source = "UH"

    @property
    def cancel_requested(self) -> bool:
        return bool(self._should_cancel())

    @property
    def simulations(self) -> int:
        return self.model.simulations

    def begin(self, stage: str, algorithm: str, attempt: int = 1, source: Optional[str] = None) -> None:
        """Start a stage; ``source`` names the algorithm credited for its designs."""
        self.stage, self.algorithm, self.source = stage, algorithm, source or algorithm
        self.stage_start = perf_counter()
        self.stage_simulations = 0
        self._notify("stage_started", stage=stage, algorithm=algorithm, attempt=attempt)

    def evaluate(self, x: Any, deficits: bool = False, gradients: bool = False) -> Evaluation:
        if self.cancel_requested:
            raise Cancelled()
        evaluation = self.model.evaluate(x, deficits=deficits, gradients=gradients)
        self.stage_simulations += 1
        if evaluation.feasible and evaluation.cost < self.best_cost:
            self.best_cost = evaluation.cost
            self.best_x = self.model.as_indexes(x)
            self.best_source = self.source
            self._notify("improvement", stage=self.stage, algorithm=self.algorithm,
                         cost=evaluation.cost, evaluations=self.simulations)
        now = perf_counter()
        if now - self._last_progress >= self._interval:
            self._last_progress = now
            self._notify("progress", stage=self.stage, algorithm=self.algorithm,
                         evaluations=self.simulations, stage_evaluations=self.stage_simulations,
                         stage_elapsed_s=round(now - self.stage_start, 3),
                         best_cost=None if self.best_x is None else self.best_cost)
        return evaluation


# ------------------------------------------------------------------ heuristics


def unit_headloss(evaluator: Evaluator) -> Optional[np.ndarray]:
    """Unit Headloss heuristic.

    Starting from the smallest sizes, repeatedly enlarge the pipe with the
    largest unit headloss that can still grow, until every pressure is met.
    Returns ``None`` when all candidates are exhausted.
    """
    logger.info("*** UNIT HEADLOSS HEURISTIC ***")
    x = evaluator.lbound.copy()
    order: Optional[np.ndarray] = None
    while True:
        evaluation = evaluator.evaluate(x, gradients=True)
        if evaluation.feasible:
            return x
        if evaluation.gradients is not None:
            order = np.argsort(evaluation.gradients)[::-1]
        if order is None:
            # The very first simulation failed: enlarge every pipe one step.
            growable = x < evaluator.ubound
            if not growable.any():
                return None
            x = x + growable.astype(np.int32)
            continue
        for index in order:
            if x[index] < evaluator.ubound[index]:
                x = x.copy()
                x[index] += 1
                break
        else:
            return None


class LocalRefiner:
    """Feasible Local Search - Hybrid (FLS-H).

    Perturbs one or two pipes per neighbor, discards candidates whose cost
    exceeds the current cost by more than ``acceptance_threshold``, simulates
    the rest and keeps only feasible designs. A worse feasible neighbor may be
    accepted (30 % chance) within the threshold to escape local minima, and
    the search diversifies when no candidate survives.
    """

    def __init__(self, evaluator: Evaluator, max_iter: int, neighborhood_size: int,
                 acceptance_threshold: float):
        self.evaluator = evaluator
        self.model = evaluator.model
        self.max_iter = max_iter
        self.neighborhood_size = neighborhood_size
        self.acceptance_threshold = acceptance_threshold
        self.cache: Dict[bytes, Tuple[float, bool]] = {}

    def evaluate(self, x: np.ndarray) -> Tuple[float, bool]:
        key = x.astype(np.int32).tobytes()
        if key not in self.cache:
            evaluation = self.evaluator.evaluate(x)
            self.cache[key] = (evaluation.cost, evaluation.feasible)
        return self.cache[key]

    def repair(self, x: np.ndarray) -> np.ndarray:
        return self.model.clip(x)

    def refine(self, x0: np.ndarray) -> np.ndarray:
        logger.info("[FLS-H] Starting local search refinement")
        x = x0.copy()
        best_cost, feasible = self.evaluate(x)
        if not feasible:
            logger.warning("[FLS-H] Started with an infeasible solution; attempting to repair")
            x = self.repair(x)
            best_cost, feasible = self.evaluate(x)
            if not feasible:
                logger.error("[FLS-H] No feasible starting point for refinement")
                return x0
        current_x, current_cost = x.copy(), best_cost

        for _ in range(self.max_iter):
            candidates = [
                candidate
                for candidate in (self.repair(n) for n in self.generate_neighborhood(current_x))
                if self.model.cost(candidate) < current_cost * (1.0 + self.acceptance_threshold)
            ]
            if not candidates:
                current_x = self.diversify(current_x)
                continue
            feasible_candidates = []
            for candidate in candidates:
                cost, ok = self.evaluate(candidate)
                if ok:
                    feasible_candidates.append((candidate, cost))
            if not feasible_candidates:
                current_x = self.diversify(current_x)
                continue
            neighbor, neighbor_cost = min(feasible_candidates, key=lambda item: item[1])
            if neighbor_cost < best_cost:
                best_cost = neighbor_cost
                x = neighbor.copy()
                current_x, current_cost = neighbor.copy(), neighbor_cost
            else:
                current_x, current_cost = self.accept_or_reject(
                    current_x, current_cost, neighbor, neighbor_cost
                )
        logger.info("[FLS-H] Refinement complete. Final cost: %.2f", best_cost)
        return x

    def generate_neighborhood(self, x: np.ndarray) -> List[np.ndarray]:
        neighborhood = []
        n_vars = len(x)
        for _ in range(self.neighborhood_size):
            new_x = x.copy()
            n_mutations = min(n_vars, np.random.randint(1, 3))
            for idx in np.random.choice(n_vars, n_mutations, replace=False):
                step = 1 if np.random.random() > 0.5 else -1
                new_x[idx] = np.clip(new_x[idx] + step, self.model.lbound[idx], self.model.ubound[idx])
            neighborhood.append(new_x)
        return neighborhood

    def accept_or_reject(self, current_x: np.ndarray, current_cost: float,
                         new_x: np.ndarray, new_cost: float) -> Tuple[np.ndarray, float]:
        if new_cost < current_cost:
            return new_x.copy(), new_cost
        if current_cost > 0:
            worsening = (new_cost - current_cost) / current_cost
            if worsening <= self.acceptance_threshold and np.random.random() < 0.3:
                return new_x.copy(), new_cost
        return current_x, current_cost

    def diversify(self, x: np.ndarray) -> np.ndarray:
        new_x = x.copy()
        n_vars = len(x)
        for idx in np.random.choice(n_vars, max(1, int(n_vars * 0.15)), replace=False):
            jump = np.random.randint(1, 4) * (1 if np.random.random() > 0.5 else -1)
            new_x[idx] = np.clip(new_x[idx] + jump, self.model.lbound[idx], self.model.ubound[idx])
        return new_x


# -------------------------------------------------------------------- pipeline


class Optimizer:
    """Run the PPNO pipeline on an open :class:`HydraulicModel`."""

    def __init__(self, model: HydraulicModel, algorithms: List[str],
                 settings: Optional[OptimizerSettings] = None,
                 notify: Optional[Notify] = None,
                 should_cancel: Optional[Callable[[], bool]] = None):
        if not model.valid:
            raise ValueError("The hydraulic model has validation errors")
        self.model = model
        self.algorithms = [name for name in dict.fromkeys(a.upper() for a in algorithms) if name != "UH"]
        self.settings = settings or OptimizerSettings()
        self.notify: Notify = notify or (lambda kind, **data: None)
        self.evaluator = Evaluator(model, self.notify, should_cancel or (lambda: False),
                                   self.settings.progress_interval)

    def _refine(self, x: np.ndarray) -> np.ndarray:
        s = self.settings
        return LocalRefiner(self.evaluator, s.refiner_iterations, s.refiner_neighbors,
                            s.refiner_worsening).refine(x)

    def _finish_stage(self, attempt: Attempt) -> None:
        self.notify("stage_finished", stage=self.evaluator.stage, algorithm=attempt.algorithm,
                    attempt=attempt.attempt, success=attempt.success, time_s=attempt.time_s,
                    simulations=attempt.simulations, cost=attempt.cost)

    def run(self) -> OptimizationResult:
        start = perf_counter()
        result = OptimizationResult(status="infeasible")
        if self.settings.solver.seed is not None:
            np.random.seed(self.settings.solver.seed)
        candidates: List[Tuple[float, str, np.ndarray]] = []
        try:
            self._stage_one(result, candidates)
            if candidates and self.algorithms:
                self._stage_two(result, candidates)
            self._select(result, candidates)
        except Cancelled:
            result.status = "cancelled"
            result.message = "Optimization cancelled"
            self._select(result, candidates, cancelled=True)
        result.simulations = self.model.simulations
        result.elapsed_s = perf_counter() - start
        log_summary(result)
        return result

    def _stage_one(self, result: OptimizationResult,
                   candidates: List[Tuple[float, str, np.ndarray]]) -> None:
        logger.info(">>> STAGE 1: HEURISTIC FOUNDATION (UH + FLS-H) <<<")
        start = perf_counter()
        self.evaluator.begin("heuristic", "UH")
        solution = unit_headloss(self.evaluator)
        if solution is not None:
            solution = self._refine(solution)
            cost, feasible = self.model.cost(solution), True
        else:
            logger.error("Stage 1 failed: the Unit Headloss heuristic found no feasible design")
            feasible, cost = False, None
        attempt = Attempt("UH", 1, feasible, perf_counter() - start,
                          self.evaluator.stage_simulations, cost)
        result.attempts.append(attempt)
        self._finish_stage(attempt)
        if solution is not None and cost is not None:
            candidates.append((cost, "UH", solution))
            logger.info("Stage 1 complete | Cost: %.2f | Time: %.2fs", cost, attempt.time_s)

    def _stage_two(self, result: OptimizationResult,
                   candidates: List[Tuple[float, str, np.ndarray]]) -> None:
        logger.info(">>> STAGE 2: OPTIONAL GLOBAL EXPLORATION <<<")
        for name in self.algorithms:
            reason = solvers.availability(name)
            if reason:
                raise solvers.SolverUnavailable(reason)
        best_cost, best_name, best_x = min(candidates, key=lambda item: item[0])
        for name in self.algorithms:
            entry_cost = best_cost
            algorithm_best: Optional[Tuple[float, np.ndarray]] = None
            for number in range(1, self.settings.max_retries + 1):
                logger.info("ALGORITHM: %s (attempt %d/%d) seeded with cost %.2f",
                            name, number, self.settings.max_retries, best_cost)
                self.evaluator.begin("global", name, number)
                start = perf_counter()
                permanent = False
                error: Optional[str] = None
                try:
                    solution = solvers.run(name, self.evaluator, best_x, self.settings.solver)
                except Cancelled:
                    raise
                except solvers.SolverFailed as exc:
                    if self.evaluator.cancel_requested:
                        raise Cancelled() from None
                    # Retrying would repeat the same error: keep what it found and move on.
                    logger.error("%s; it will not be retried", exc)
                    solution, permanent, error = exc.best, True, str(exc)
                except Exception:
                    if self.evaluator.cancel_requested:
                        raise Cancelled() from None
                    raise
                cost = None
                if solution is not None:
                    check = self.evaluator.evaluate(solution)
                    cost = check.cost if check.feasible else None
                attempt = Attempt(name, number, cost is not None, perf_counter() - start,
                                  self.evaluator.stage_simulations, cost, error)
                result.attempts.append(attempt)
                self._finish_stage(attempt)
                # Without free variables every attempt would evaluate the same design.
                last = permanent or len(solvers.free_variables(self.evaluator)) == 0
                if solution is None or cost is None:
                    if last:
                        break
                    continue
                if algorithm_best is None or cost < algorithm_best[0]:
                    algorithm_best = (cost, solution.copy())
                if cost < best_cost:
                    logger.info("[ACCEPTED] %s improved the cost: %.2f (previous %.2f)", name, cost, best_cost)
                    best_cost, best_name, best_x = cost, name, solution.copy()
                else:
                    logger.info("[DISCARDED] %s cost %.2f does not improve %.2f", name, cost, best_cost)
                if cost < entry_cost or last:
                    break
            if algorithm_best is not None:
                result.algorithm_solutions[name] = algorithm_best[1]
                candidates.append((algorithm_best[0], name, algorithm_best[1]))

        logger.info(">>> REFINING BEST SOLUTION (FLS-H) <<<")
        self.evaluator.begin("refinement", "FLS-H", source=best_name)
        start = perf_counter()
        refined = self._refine(best_x)
        cost = self.model.cost(refined)
        attempt = Attempt("FLS-H", 1, True, perf_counter() - start, self.evaluator.stage_simulations, cost)
        result.attempts.append(attempt)
        self._finish_stage(attempt)
        candidates.append((cost, best_name, refined))
        logger.info("Refinement complete | Cost: %.2f | Time: %.2fs", cost, attempt.time_s)

    def _select(self, result: OptimizationResult, candidates: List[Tuple[float, str, np.ndarray]],
                cancelled: bool = False) -> None:
        """Re-simulate candidates from cheapest and keep the first verified one."""
        pool = list(candidates)
        tracked = self.evaluator.best_x
        if tracked is not None:
            pool.append((self.evaluator.best_cost, self.evaluator.best_source, tracked))
        pool.sort(key=lambda item: item[0])
        seen = set()
        for cost, name, x in pool:
            key = x.tobytes()
            if key in seen:
                continue
            seen.add(key)
            verification = self.model.evaluate(x, deficits=True)
            if verification.feasible:
                result.x, result.cost, result.best_algorithm = x, verification.cost, name
                result.verification = verification
                if not cancelled:
                    result.status = "success"
                return
            logger.warning("Candidate from %s (cost %.2f) failed final verification", name, cost)
        if not cancelled:
            result.status = "infeasible"
            result.message = "No hydraulically feasible design was found"


def log_summary(result: OptimizationResult) -> None:
    """Log a per-algorithm summary table."""
    logger.info("=" * 80)
    logger.info("%-14s %-7s %-8s %10s %10s %15s", "Algorithm", "Tries", "Success", "Time(s)", "Sims", "Best cost")
    aggregated: Dict[str, Dict[str, Any]] = {}
    for attempt in result.attempts:
        row = aggregated.setdefault(attempt.algorithm, {"tries": 0, "success": False, "time": 0.0,
                                                        "sims": 0, "cost": None})
        row["tries"] += 1
        row["success"] = row["success"] or attempt.success
        row["time"] += attempt.time_s
        row["sims"] += attempt.simulations
        if attempt.cost is not None and (row["cost"] is None or attempt.cost < row["cost"]):
            row["cost"] = attempt.cost
    for name, row in aggregated.items():
        cost = "-" if row["cost"] is None else f"{row['cost']:.2f}"
        logger.info("%-14s %-7d %-8s %10.2f %10d %15s", name, row["tries"],
                    "YES" if row["success"] else "NO", row["time"], row["sims"], cost)
    logger.info("=" * 80)
    if result.cost is not None:
        logger.info("Status: %s | Final cost: %.2f | Source: %s", result.status, result.cost, result.best_algorithm)
    else:
        logger.info("Status: %s", result.status)
