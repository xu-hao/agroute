"""scripts/check builds its environment from the lock and runs every step from it.

The gate script runs against stand-in `uv` and `python` programs in a temporary tree, so
the test suite never runs itself.
"""

from pathlib import Path
import os
import shutil
import stat
import subprocess

import pytest

CHECK = Path(__file__).resolve().parents[1] / "scripts" / "check"

FAKE_UV = """#!/bin/sh
echo "uv $* UV_PYTHON=${UV_PYTHON-unset} VIRTUAL_ENV=${VIRTUAL_ENV-unset}" >> "$FAKE_LOG"
n=$(cat "$FAKE_STATE/count" 2>/dev/null || echo 0)
echo $((n + 1)) > "$FAKE_STATE/count"
if [ "${FAKE_UV_MODE-}" = mismatch ]; then
  echo 'The lockfile at uv.lock needs to be updated, but --locked was provided.' >&2
  exit 1
fi
if [ "$((n + 1))" -le "${FAKE_UV_FAILURES-0}" ]; then
  echo "error: failed to fetch: connection refused" >&2
  exit 1
fi
mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
cat > "$UV_PROJECT_ENVIRONMENT/bin/python" <<'PY'
#!/bin/sh
echo "built-python $* VIRTUAL_ENV=$VIRTUAL_ENV FOUND=$(command -v python)" >> "$FAKE_LOG"
case " $* " in *" ${FAKE_FAIL_ON-nothing} "*) exit 3 ;; esac
PY
chmod +x "$UV_PROJECT_ENVIRONMENT/bin/python"
"""

FOREIGN_PYTHON = """#!/bin/sh
echo "foreign-python $*" >> "$FAKE_LOG"
exit 9
"""


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Gate:
    def __init__(self, tmp_path: Path) -> None:
        self.tree = tmp_path / "tree"
        (self.tree / "scripts").mkdir(parents=True)
        shutil.copy(CHECK, self.tree / "scripts" / "check")
        (self.tree / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (self.tree / "uv.lock").write_text("version = 1\n")
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.log = tmp_path / "log"
        self.fake_bin = tmp_path / "fake-bin"
        _executable(self.fake_bin / "uv", FAKE_UV)
        # Another environment, as a submitter's activated virtual environment would be.
        self.foreign = tmp_path / "foreign"
        (self.foreign / "pyvenv.cfg").parent.mkdir(parents=True)
        (self.foreign / "pyvenv.cfg").write_text("home = /nowhere\n")
        _executable(self.foreign / "bin" / "python", FOREIGN_PYTHON)

    def run(self, *, with_uv: bool = True, **extra: str) -> subprocess.CompletedProcess:
        path = [str(self.foreign / "bin")]
        if with_uv:
            path.insert(0, str(self.fake_bin))
        path += ["/usr/bin", "/bin"]
        environment = {
            "PATH": os.pathsep.join(path),
            "HOME": str(self.state),
            "VIRTUAL_ENV": str(self.foreign),
            "PYTHONPATH": str(self.foreign),
            "UV_PYTHON": "foreign-python",
            "FAKE_LOG": str(self.log),
            "FAKE_STATE": str(self.state),
            "AGROUTE_GATE_RETRY_WAIT": "0",
            **extra,
        }
        return subprocess.run(
            ["bash", str(self.tree / "scripts" / "check")],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def uv_calls(self) -> int:
        return int((self.state / "count").read_text()) if (self.state / "count").exists() else 0


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    return Gate(tmp_path)


def test_every_step_runs_from_the_built_environment(gate: Gate) -> None:
    result = gate.run()
    assert result.returncode == 0, result.stderr
    environment = gate.tree / ".venv-gate"
    sync = [line for line in gate.lines() if line.startswith("uv ")]
    assert len(sync) == 1
    assert "sync --locked" in sync[0]
    assert "UV_PYTHON=unset" in sync[0] and "VIRTUAL_ENV=unset" in sync[0]
    steps = [line for line in gate.lines() if line.startswith("built-python ")]
    assert [
        line.split()[2] if line.split()[1] == "-m" else line.split()[1] for line in steps
    ] == ["pytest", "build", "scripts/verify-wheel.py", "scripts/check-plugins.py", "sphinx"]
    assert all(f"VIRTUAL_ENV={environment}" in line for line in steps)
    assert all(f"FOUND={environment}/bin/python" in line for line in steps)
    assert not [line for line in gate.lines() if line.startswith("foreign-python")]


def test_build_that_fails_twice_then_works_passes(gate: Gate) -> None:
    result = gate.run(FAKE_UV_FAILURES="2")
    assert result.returncode == 0, result.stderr
    assert gate.uv_calls() == 3
    assert "attempt 2 of 3 failed" in result.stderr


def test_build_that_never_works_is_an_infrastructure_failure(gate: Gate) -> None:
    result = gate.run(FAKE_UV_FAILURES="99")
    assert result.returncode == 75
    assert gate.uv_calls() == 3
    assert "INFRASTRUCTURE FAILURE, not a test failure" in result.stderr
    assert "failed to fetch: connection refused" in result.stderr
    assert not [line for line in gate.lines() if line.startswith("built-python")]


def test_lock_mismatch_fails_at_once_and_says_how_to_update(gate: Gate) -> None:
    result = gate.run(FAKE_UV_MODE="mismatch")
    assert result.returncode == 1
    assert gate.uv_calls() == 1
    assert "uv.lock does not match pyproject.toml" in result.stderr
    assert "uv lock" in result.stderr
    assert "INFRASTRUCTURE" not in result.stderr


def test_missing_lock_fails_at_once(gate: Gate) -> None:
    (gate.tree / "uv.lock").unlink()
    result = gate.run()
    assert result.returncode == 1
    assert gate.uv_calls() == 0
    assert "uv.lock is missing" in result.stderr


def test_failing_step_fails_the_gate_and_stops(gate: Gate) -> None:
    result = gate.run(FAKE_FAIL_ON="build")
    assert result.returncode == 3
    steps = [line.split()[2] for line in gate.lines() if line.startswith("built-python ")]
    assert steps == ["pytest", "build"]
    assert not [line for line in gate.lines() if "verify-wheel" in line]


def test_missing_uv_is_named_plainly(gate: Gate) -> None:
    result = gate.run(with_uv=False)
    assert result.returncode == 75
    assert "uv is not installed" in result.stderr
    assert "looked for 'uv' in the PATH directories" in result.stderr
    assert f"{gate.state}/.local/bin" in result.stderr
    assert gate.uv_calls() == 0


def test_uv_is_looked_up_on_path_first_then_in_home_local_bin(gate: Gate) -> None:
    home_uv = gate.state / ".local" / "bin" / "uv"
    _executable(home_uv, FAKE_UV.replace("uv $*", "home-uv $*"))
    on_path = gate.run()
    assert on_path.returncode == 0, on_path.stderr
    assert [line for line in gate.lines() if line.startswith("uv ")]
    assert not [line for line in gate.lines() if line.startswith("home-uv ")]
    gate.log.unlink()
    fallback = gate.run(with_uv=False)
    assert fallback.returncode == 0, fallback.stderr
    assert [line for line in gate.lines() if line.startswith("home-uv ")]
