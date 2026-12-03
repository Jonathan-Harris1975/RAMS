"""Tests for repo_mgmt.validation_runner."""

from pathlib import Path
from repo_mgmt.validation_runner import run_commands


def test_passing_command(tmp_path: Path) -> None:
    result = run_commands(["printf ok"], cwd=tmp_path)
    assert result.passed is True
    assert "ok" in result.output_tail


def test_failing_command(tmp_path: Path) -> None:
    result = run_commands(["false"], cwd=tmp_path)
    assert result.passed is False


def test_stops_on_first_failure(tmp_path: Path) -> None:
    sentinel = tmp_path / "sentinel.txt"
    commands = ["false", f"touch {sentinel}"]
    result = run_commands(commands, cwd=tmp_path)
    assert result.passed is False
    assert not sentinel.exists(), "Second command should not have run"


def test_output_tail_present(tmp_path: Path) -> None:
    result = run_commands(["printf 'hello from test'"], cwd=tmp_path)
    assert "hello from test" in result.output_tail


def test_empty_commands_passes(tmp_path: Path) -> None:
    result = run_commands([], cwd=tmp_path)
    assert result.passed is True


def test_output_is_bounded_by_lines_and_bytes(tmp_path: Path) -> None:
    result = run_commands(
        ["python -c \"print('x' * 1000); [print(i) for i in range(50)]\""],
        cwd=tmp_path,
        max_output_lines=5,
        max_output_bytes=128,
    )
    assert result.passed is True
    assert len(result.output_tail.encode()) <= 128
    assert len(result.output_tail.splitlines()) <= 5


def test_timeout_terminates_command(tmp_path: Path) -> None:
    result = run_commands(
        ['python -c "import time; time.sleep(5)"'],
        cwd=tmp_path,
        timeout_seconds=1,
    )
    assert result.passed is False
    assert result.return_code == 124
    assert "TIMEOUT" in result.output_tail


def test_shell_operators_are_rejected_without_execution(tmp_path: Path) -> None:
    sentinel = tmp_path / "should-not-exist"
    result = run_commands([f"printf ok > {sentinel}"], cwd=tmp_path)
    assert result.passed is False
    assert result.return_code == 2
    assert "shell operators are not allowed" in result.output_tail
    assert not sentinel.exists()


def test_command_substitution_is_rejected(tmp_path: Path) -> None:
    result = run_commands(["printf $(whoami)"], cwd=tmp_path)
    assert result.passed is False
    assert result.return_code == 2
    assert "shell control syntax" in result.output_tail


def _node_fixture(tmp_path):
    manifest = tmp_path / "package.json"
    manifest.write_text('{"scripts":{"test":"node --test *.test.js","build":"node build.js"}}')
    lockfile = tmp_path / "package-lock.json"
    lockfile.write_text(
        '{"lockfileVersion":3,"packages":{"node_modules/fixture":{"version":"1.0.0"}}}'
    )
    (tmp_path / "build.js").write_text('console.log("NODE_BUILD_PASSED");')
    return manifest, lockfile


def test_legacy_node_script_commands_validate_hydrated_checkout(tmp_path):
    import shutil

    import pytest

    if not shutil.which("node"):
        pytest.skip("Node is exercised by the production image smoke")
    _, lockfile = _node_fixture(tmp_path)
    fixture = tmp_path / "node_modules" / "fixture"
    fixture.mkdir(parents=True)
    (fixture.parent / ".package-lock.json").write_text(lockfile.read_text())
    (fixture / "package.json").write_text('{"name":"fixture","version":"1.0.0"}')
    (fixture / "index.js").write_text("module.exports = 42;")
    (tmp_path / "sample.test.js").write_text(
        'require("node:assert/strict").equal(require("fixture"), 42);'
    )

    result = run_commands(["npm test", "npm run build"], cwd=tmp_path)

    assert result.passed, result.output_tail
    assert "NODE_BUILD_PASSED" in result.output_tail


def test_node_test_fails_closed_without_hydrated_lock(tmp_path):
    _node_fixture(tmp_path)

    result = run_commands(["node --run test"], cwd=tmp_path)

    assert not result.passed
    assert "not hydrated" in result.output_tail


def test_node_test_fails_closed_when_installed_lock_is_stale(tmp_path):
    _node_fixture(tmp_path)
    fixture = tmp_path / "node_modules" / "fixture"
    fixture.mkdir(parents=True)
    (fixture / "package.json").write_text('{"name":"fixture","version":"0.1.0"}')
    (fixture.parent / ".package-lock.json").write_text(
        '{"lockfileVersion":3,"packages":{"node_modules/fixture":{"version":"0.1.0"}}}'
    )

    result = run_commands(["npm test"], cwd=tmp_path)

    assert not result.passed
    assert "not hydrated" in result.output_tail


def test_governed_node_script_does_not_silently_skip_npm_hooks(tmp_path):
    manifest, _ = _node_fixture(tmp_path)
    manifest.write_text('{"scripts":{"build":"node build.js","prebuild":"node prebuild.js"}}')

    result = run_commands(["npm run build"], cwd=tmp_path)

    assert not result.passed
    assert "does not emulate npm lifecycle hooks" in result.output_tail


def test_unrecognized_legacy_npm_command_is_not_remapped(tmp_path):
    result = run_commands(["npm run lint"], cwd=tmp_path)

    assert not result.passed
    assert "npm/npx are not available" in result.output_tail
