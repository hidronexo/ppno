"""Shared fixtures: copies of the bundled examples in folders with spaces."""

import shutil
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = PROJECT_ROOT / "ppno" / "examples"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture
def examples(tmp_path: Path) -> Path:
    """Copy the examples to a folder whose path contains spaces."""
    target = tmp_path / "proyecto con espacios"
    shutil.copytree(EXAMPLES, target)
    return target


@pytest.fixture
def small_project(tmp_path: Path) -> Path:
    """A minimal valid project around the Hanoi model (two decision pipes)."""
    folder = tmp_path / "small case"
    folder.mkdir()
    shutil.copy(EXAMPLES / "HAN.inp", folder / "HAN.inp")
    (folder / "pipes.pnc").write_text(
        "; group diameter roughness price\n"
        "A 304.8 130 45.73\n"
        "A 406.4 130 70.40\n"
        "A 508.0 130 98.39\n"
        "A 609.6 130 129.33\n"
        "A 762.0 130 180.75\n"
        "A 1016.0 130 278.28\n",
        encoding="utf-8",
    )
    path = folder / "case.pno"
    path.write_text(
        "[PROJECT]\napplication = ppno\nname = Small case\n\n"
        "[INP]\nHAN.inp\n\n[PIPE_CATALOG]\npipes.pnc\n\n"
        "[PIPES]\n1 A\n2 A\n3 A\n\n[PRESSURES]\n2 30\n3 30\n[END]\n",
        encoding="utf-8",
    )
    return path
