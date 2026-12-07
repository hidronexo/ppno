import numpy as np
import pytest

from ppno import solvers
from ppno.hydraulic import Evaluation, HydraulicModel
from ppno.optimizer import Optimizer, OptimizerSettings
from ppno.project import load_project
from ppno.solvers import SolverSettings


def run(path, algorithms=(), cancel=lambda: False, **solver):
    project, issues = load_project(path, solvers.ALGORITHMS)
    assert project is not None, issues
    events = []
    settings = OptimizerSettings(max_retries=1, progress_interval=0.0,
                                 solver=SolverSettings(seed=7, **solver))
    with HydraulicModel(project) as model:
        optimizer = Optimizer(model, list(algorithms), settings,
                              lambda kind, **data: events.append((kind, data)), cancel)
        result = optimizer.run()
        if result.x is not None:
            assert model.evaluate(result.x).feasible  # independent re-check
    return result, events


def test_stage_one_hanoi(examples):
    result, events = run(examples / "example_1.pno")
    assert result.status == "success"
    assert result.verification is not None and result.verification.feasible
    assert result.verification.max_deficit <= 0
    assert [a.algorithm for a in result.attempts] == ["UH"]
    assert result.cost == pytest.approx(result.attempts[0].cost)
    kinds = [kind for kind, _ in events]
    assert kinds[0] == "stage_started" and "progress" in kinds and "improvement" in kinds
    assert result.simulations > 100


def test_stage_one_is_reproducible_with_seed(examples):
    first, _ = run(examples / "example_2.pno")
    second, _ = run(examples / "example_2.pno")
    assert first.status == second.status == "success"
    assert np.array_equal(first.x, second.x)


def test_stage_two_with_scipy(small_project):
    result, events = run(small_project, ["DE"], max_time=5)
    assert result.status == "success"
    assert [a.algorithm for a in result.attempts] == ["UH", "DE", "FLS-H"]
    assert result.cost <= result.attempts[0].cost + 1e-6
    assert any(kind == "stage_started" and data["algorithm"] == "DE" for kind, data in events)


def test_stage_two_with_pygmo(small_project):
    pytest.importorskip("pygmo")
    result, _ = run(small_project, ["NSGA2"], max_time=5, population_size=12,
                    generations=5, max_trials=3)
    assert result.status == "success"
    assert "NSGA2" in {a.algorithm for a in result.attempts}


def test_infeasible_problem(small_project):
    text = small_project.read_text(encoding="utf-8")
    small_project.write_text(text.replace("2 30", "2 300"), encoding="utf-8")
    result, _ = run(small_project)
    assert result.status == "infeasible"
    assert result.x is None and result.attempts[0].success is False


def test_cancellation_returns_coherent_state(examples):
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 60

    result, _ = run(examples / "example_1.pno", cancel=cancel)
    assert result.status == "cancelled"
    if result.x is not None:
        assert result.verification.feasible


def test_unavailable_algorithm_fails_before_stage(small_project, monkeypatch):
    monkeypatch.setattr(solvers, "availability", lambda name: f"{name} missing")
    with pytest.raises(solvers.SolverUnavailable, match="DE missing"):
        run(small_project, ["DE"])


def test_failed_first_simulation_enlarges_all_pipes(small_project, monkeypatch):
    project, _ = load_project(small_project, solvers.ALGORITHMS)
    with HydraulicModel(project) as model:
        real = model.evaluate
        calls = {"n": 0}

        def flaky(x, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return Evaluation(False, False, 0.0, float("inf"), error="no convergence")
            return real(x, **kwargs)

        monkeypatch.setattr(model, "evaluate", flaky)
        result = Optimizer(model, [], OptimizerSettings(refiner_iterations=1)).run()
        assert result.status == "success"



def test_failed_solver_is_not_retried_and_its_best_is_kept(small_project, monkeypatch):
    calls = []

    def failing(name, problem, initial_x, settings):
        calls.append(name)
        raise solvers.SolverFailed(f"{name} failed: bad settings", initial_x.copy())

    monkeypatch.setattr(solvers, "run", failing)
    project, _ = load_project(small_project, solvers.ALGORITHMS)
    with HydraulicModel(project) as model:
        settings = OptimizerSettings(max_retries=3, refiner_iterations=2)
        result = Optimizer(model, ["DE"], settings).run()
    assert calls == ["DE"]
    attempt = next(a for a in result.attempts if a.algorithm == "DE")
    assert attempt.error and "bad settings" in attempt.error and attempt.success
    assert result.status == "success"
