import copy
import math
import time

import numpy as np
import pytest

from ppno import solvers
from ppno.hydraulic import Evaluation
from ppno.solvers import Cancelled, SolverSettings


class Toy:
    """Cheapest design with sum(x) >= 6; failures for x[0] == 4."""

    def __init__(self, cancel_after=None):
        self.dimension = 4
        self.lbound = np.zeros(4, dtype=np.int32)
        self.ubound = np.full(4, 4, dtype=np.int32)
        self.prices = np.array([1.0, 2.0, 3.0, 4.0])
        self.calls = 0
        self.cancel_after = cancel_after

    @property
    def cancel_requested(self):
        return self.cancel_after is not None and self.calls >= self.cancel_after

    def evaluate(self, x):
        if self.cancel_requested:
            raise Cancelled()
        self.calls += 1
        x = np.asarray(x)
        cost = float(np.dot(self.prices, x))
        if x[0] == 4:
            return Evaluation(False, False, cost, math.inf)
        deficit = 6.0 - float(x.sum())
        return Evaluation(True, deficit <= 0, cost, deficit)


SEED = np.array([3, 3, 0, 0], dtype=np.int32)


@pytest.mark.parametrize("name", ["DE", "DA"])
def test_scipy_returns_feasible_improvement(name):
    np.random.seed(1)
    problem = Toy()
    x = solvers.run(name, problem, SEED, SolverSettings(max_time=10))
    assert x is not None and x.sum() >= 6 and x[0] != 4
    assert problem.evaluate(x).cost <= problem.evaluate(SEED).cost


def test_scipy_timeout_keeps_best_feasible():
    np.random.seed(1)
    x = solvers.run("DE", Toy(), SEED, SolverSettings(max_time=0.0))
    assert x is None or Toy().evaluate(x).feasible


def test_scipy_propagates_cancellation():
    with pytest.raises(Cancelled):
        solvers.run("DE", Toy(cancel_after=5), SEED, SolverSettings())


def test_pygmo_problem_shares_evaluator_and_penalizes_failures():
    problem = Toy()
    udp = solvers._PyGMOProblem(problem)
    assert copy.deepcopy(udp).problem is problem
    assert udp.fitness(np.array([4.0, 0, 0, 0])) == [4.0, solvers.PENALTY_VALUE]
    assert udp.fitness(np.array([1.0, 1, 2, 2])) == [17.0, 0.0]
    assert udp.get_nobj() == 2 and udp.get_nix() == 4


@pytest.mark.parametrize("name", solvers.PYGMO_ALGORITHMS)
def test_pygmo_algorithms(name):
    pytest.importorskip("pygmo")
    np.random.seed(2)
    problem = Toy()
    settings = SolverSettings(max_time=10, population_size=64, generations=3, max_trials=4, seed=3)
    x = solvers.run(name, problem, SEED, settings)
    assert x is not None and problem.evaluate(x).feasible


def test_pygmo_cancellation():
    pytest.importorskip("pygmo")
    with pytest.raises(Cancelled):
        solvers.run("NSGA2", Toy(cancel_after=30), SEED,
                    SolverSettings(population_size=12, generations=3, max_trials=50))


def test_unavailable_library(monkeypatch):
    monkeypatch.setattr(solvers, "availability", lambda name: "missing")
    with pytest.raises(solvers.SolverUnavailable):
        solvers.run("DE", Toy(), SEED, SolverSettings())
    with pytest.raises(ValueError):
        solvers.library_for("XX")


# ------------------------------------------------------- fixed variables and budget


class Recorded(Toy):
    """Toy problem that records evaluated vectors, with optional delay or failure."""

    def __init__(self, ubound=(4, 4, 4, 4), delay=0.0, fail_after=None):
        super().__init__()
        self.ubound = np.array(ubound, dtype=np.int32)
        self.dimension = len(self.ubound)
        self.seen = []
        self.delay = delay
        self.fail_after = fail_after

    def evaluate(self, x):
        if self.fail_after is not None and self.calls >= self.fail_after:
            self.calls += 1
            raise RuntimeError("permanent configuration error")
        if self.delay:
            time.sleep(self.delay)
        self.seen.append(np.array(x))
        return super().evaluate(x)


@pytest.mark.parametrize("name", ["DE", "DA", "NSGA2"])
def test_some_fixed_variables_stay_fixed(name):
    if name == "NSGA2":
        pytest.importorskip("pygmo")
    np.random.seed(4)
    problem = Recorded(ubound=(3, 0, 4, 0))  # x[1] and x[3] have a single alternative
    seed = np.array([3, 0, 3, 0], dtype=np.int32)
    settings = SolverSettings(max_time=10, population_size=64, generations=2, max_trials=2, seed=1)
    x = solvers.run(name, problem, seed, settings)
    assert x is not None and len(x) == 4 and problem.evaluate(x).feasible
    assert all(len(v) == 4 and v[1] == 0 and v[3] == 0 for v in problem.seen)
    attempt = solvers._Attempt(problem, seed, 1.0)
    assert attempt.dimension == 2 and list(attempt.free) == [0, 2]


@pytest.mark.parametrize("name", ["DE", "NSGA2"])
def test_all_fixed_variables_skip_the_solver(name, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("the solver must not run")

    monkeypatch.setattr(solvers, "_run_scipy", never)
    monkeypatch.setattr(solvers, "_run_pygmo", never)
    monkeypatch.setattr(solvers, "availability", lambda name: None)
    feasible = Recorded(ubound=(0, 0, 0, 0))
    feasible.lbound = np.array([2, 2, 1, 1], dtype=np.int32)
    feasible.ubound = feasible.lbound.copy()
    x = solvers.run(name, feasible, feasible.lbound, SolverSettings())
    assert x is not None and list(x) == [2, 2, 1, 1] and feasible.calls == 1
    infeasible = Recorded(ubound=(0, 0, 0, 0))
    assert solvers.run(name, infeasible, infeasible.lbound, SolverSettings()) is None
    assert infeasible.calls == 1


@pytest.mark.parametrize("name", ["DE", "NSGA2"])
def test_timeout_during_initialization_keeps_the_seed(name):
    if name == "NSGA2":
        pytest.importorskip("pygmo")
    problem = Recorded(delay=0.02)
    settings = SolverSettings(max_time=0.1, population_size=64, generations=2, max_trials=5, seed=1)
    start = time.perf_counter()
    x = solvers.run(name, problem, SEED, settings)
    assert time.perf_counter() - start < 0.1 + 0.5
    assert x is not None and np.array_equal(x, SEED)  # the seed is feasible and kept


def test_timeout_during_evolution_stops_and_keeps_the_best():
    pytest.importorskip("pygmo")
    problem = Recorded(delay=0.002)
    settings = SolverSettings(max_time=0.4, population_size=64, generations=3, max_trials=1000, seed=1)
    start = time.perf_counter()
    x = solvers.run("NSGA2", problem, SEED, settings)
    assert time.perf_counter() - start < 1.5
    assert x is not None and problem.evaluate(x).feasible
    assert problem.calls < 1000 * 3 * 64


@pytest.mark.parametrize("name", ["DE", "NSGA2"])
def test_permanent_errors_stop_once_and_keep_the_best(name):
    if name == "NSGA2":
        pytest.importorskip("pygmo")
    problem = Recorded(fail_after=1)  # only the seed evaluates
    settings = SolverSettings(max_time=10, population_size=64, generations=2, max_trials=50, seed=1)
    with pytest.raises(solvers.SolverFailed) as info:
        solvers.run(name, problem, SEED, settings)
    assert info.value.best is not None and np.array_equal(info.value.best, SEED)
    assert problem.calls < 200  # no endless retries of the failing evolution


def test_pygmo_configuration_error_is_not_retried():
    pytest.importorskip("pygmo")
    problem = Recorded()
    settings = SolverSettings(max_time=10, population_size=12, generations=2, max_trials=50, seed=1)
    with pytest.raises(solvers.SolverFailed, match="MOEAD"):
        solvers.run("MOEAD", problem, SEED, settings)  # neighbourhood larger than the population
