import subprocess
import sys

from mutator.cli import parse_args, run
from mutator.runner import CommandResult


def test_lines_option_parses_positive_numbers():
    options = parse_args(["--lines", "2, 4", "src/demo.py"])
    assert options.lines == {2, 4}


def test_changed_selects_a_dirty_source_file(tmp_path, monkeypatch, capsys):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "src/demo.py"], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    code = run(["--scan", "--no-coverage", "--changed", "--root", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == 0
    assert "demo.py:2" in captured.out


def test_a_directory_argument_skips_a_named_test_file(tmp_path, capsys):
    src = tmp_path / "pkg" / "app.py"
    src.parent.mkdir()
    src.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    test = tmp_path / "pkg" / "test_app.py"
    test.write_text("def test_place():\n    assert True\n", encoding="utf-8")
    code = run(
        ["--scan", "--no-coverage", "--root", str(tmp_path), str(tmp_path / "pkg"), str(test)]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "Skipping test file" in captured.err
    assert "app.py:2" in captured.out


def test_help_and_conflicting_flags():
    help_options = parse_args(["--help"])
    assert help_options.exit_code == 0
    assert "uml-viewer" in help_options.message
    assert "__pycache__" in help_options.message
    assert "testdata" in help_options.message
    assert "skipped at any depth" in help_options.message
    assert "src/test" in help_options.message
    assert "first component" in help_options.message
    conflict = parse_args(["--mutate-all", "--since-last-run", "src/demo.py"])
    assert conflict.exit_code == 1
    assert run(["--help"]) == 0


def test_scan_lists_sites_without_writing_metrics(tmp_path, monkeypatch):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    code = run(["--scan", "--no-coverage", "--root", str(tmp_path), "src/demo.py"])
    assert code == 0
    assert not (tmp_path / ".metrics").exists()


def test_real_python_mutants_update_the_snapshot(tmp_path, capsys):
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text(
        "def add(a, b):\n"
        "    if a > 0:\n"
        "        return a + b\n"
        "    return 0\n",
        encoding="utf-8",
    )
    command = (
        f"{sys.executable} -c \"import sys; sys.path.insert(0, 'src'); "
        "from demo import add; raise SystemExit(0 if add(2, 3) == 5 else 1)\""
    )
    code = run(
        [
            "--no-coverage",
            "--mutate-all",
            "--root",
            str(tmp_path),
            "--test-command",
            command,
            "src/demo.py",
        ]
    )
    captured = capsys.readouterr()
    assert code == 3
    assert "SURVIVED" in captured.out
    assert "KILLED" in captured.out
    snapshot = tmp_path / ".metrics" / "mutate" / "demo.edn"
    assert snapshot.is_file()
    text = snapshot.read_text(encoding="utf-8")
    assert ":namespace \"demo\"" in text
    assert ":id \"defn/add\"" in text
    assert path.read_text(encoding="utf-8").startswith("def add")


def test_a_failed_coverage_command_does_not_read_the_report(tmp_path, capsys):
    path = tmp_path / "src" / "app.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    report = tmp_path / "target" / "coverage" / "python" / "lcov.info"
    report.parent.mkdir(parents=True)
    report.write_text("SF:src/app.py\nDA:1,1\nDA:2,1\nend_of_record\n", encoding="utf-8")
    code = run(
        [
            "--root",
            str(tmp_path),
            "--coverage-command",
            "exit 3",
            "--test-command",
            "false",
            "src/app.py",
        ]
    )
    captured = capsys.readouterr()
    assert code == 3
    assert "will not be read" in captured.err
    assert "Baseline failed" not in captured.err
    assert path.read_text(encoding="utf-8").startswith("def place")


def test_mutation_holds_the_project_test_lock_and_scan_does_not(tmp_path, monkeypatch):
    """Another agent's coverage or mutation run on this project waits instead of colliding."""

    import os

    from mutator.crapper_link import ensure_crapper

    held = ensure_crapper().concurrency._HELD
    key = os.path.normcase(str((tmp_path / "target" / ".ubmode-tests.lock").resolve()))
    seen = []
    monkeypatch.setattr("mutator.cli._mutate_files", lambda options, root, files: seen.append(bool(held.get(key))) or 0)
    monkeypatch.setattr("mutator.cli._scan", lambda options, root, files: seen.append(bool(held.get(key))) or 0)
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    assert run(["--no-coverage", "--root", str(tmp_path), "src/demo.py"]) == 0
    assert run(["--scan", "--no-coverage", "--root", str(tmp_path), "src/demo.py"]) == 0
    assert seen == [True, False]
    assert not held.get(key)


def test_a_missing_symlink_privilege_stops_the_run_with_a_message(tmp_path, monkeypatch, capsys):
    """Without the Windows symlink privilege, the run says so instead of crashing in a worker."""

    import mutator.cli as cli
    from mutator import workers

    def no_privilege(link, target):
        raise OSError(1314, "A required privilege is not held by the client")

    monkeypatch.setattr(workers, "symlink", no_privilege)
    path = tmp_path / "src" / "demo.py"
    path.parent.mkdir()
    path.write_text("def place(x):\n    return x > 0\n", encoding="utf-8")
    code = cli.run(["--no-coverage", "--root", str(tmp_path), "src/demo.py"])
    assert code == 2
    err = capsys.readouterr().err
    assert "symbolic links" in err and "--scan" in err


def test_blocked_cpp_coverage_is_reported_not_raised(tmp_path, monkeypatch, capsys):
    from mutator.cli import _prepare_coverage
    from mutator.crapper_link import ensure_crapper

    crapper = ensure_crapper()
    from crapper.unreal_coverage import CoverageBlocked

    def blocked(*_args, **_kwargs):
        raise CoverageBlocked("build stale: rebuild first.")

    monkeypatch.setattr(crapper.runners, "run_coverage", blocked)
    options = parse_args(["--root", str(tmp_path), "src/x.cpp"])
    assert _prepare_coverage(options, tmp_path, [tmp_path / "src" / "x.cpp"]) == 3
    assert "C++ coverage could not be measured: build stale" in capsys.readouterr().err
