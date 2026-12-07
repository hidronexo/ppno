import copy
import math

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
    settings = SolverSettings(max_time=10, population_size=12, generations=3, max_trials=4, seed=3)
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
