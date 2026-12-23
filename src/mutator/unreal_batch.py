"""Watch a UBMut.Run editor process and read the parts of its report that finished.

A deadline is restarted only when the report advances. A crash, timeout, or
missing test is never treated as an assertion failure here: dispatch alone
is not proof that the test actually ran with the mutant enabled.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import time

from mutator.runner import Command, _new_group_options, kill_tree


@dataclass(frozen=True)
class Trial:
    id: int
    passed: int
    failed: int
    incomplete: int
    tests: tuple[str, ...]

    @property
    def verdict(self) -> str:
        if self.incomplete or self.passed + self.failed == 0:
            return "incomplete"
        if self.id == 0:
            return "baseline-failed" if self.failed else "passed"
        return "killed" if self.failed else "survived"


@dataclass(frozen=True)
class BatchProgress:
    active: int = -1
    results: tuple[Trial, ...] = ()
    complete: bool = False
    module: str = ''


@dataclass(frozen=True)
class BatchResult:
    progress: BatchProgress
    exit_code: int
    timed_out: bool


def _int_field(row: dict, key: str, minimum: int = 0) -> int:
    value = row.get(key)
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid batch report {key!r}")
    return value


def _trial(row) -> Trial:
    if not isinstance(row, dict):
        raise ValueError("batch report result must be an object")
    tests = row.get("tests")
    if not isinstance(tests, list) or not all(isinstance(test, str) and test for test in tests):
        raise ValueError("invalid batch report test list")
    trial = Trial(*(_int_field(row, key) for key in ("id", "passed", "failed", "incomplete")), tuple(tests))
    if not trial.incomplete and (trial.passed + trial.failed != len(trial.tests)
                                 or len(set(trial.tests)) != len(trial.tests)):
        raise ValueError("batch report counts do not match unique test list")
    return trial


def _snapshot(path: Path, ids: tuple[int, ...]) -> BatchProgress | None:
    try:
        report = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, PermissionError, UnicodeError, json.JSONDecodeError):
        return None  # The editor may be replacing the report.
    if not isinstance(report, dict) or not isinstance(report.get("results"), list):
        raise ValueError("invalid batch report")
    active = _int_field(report, "active", -1)
    results = tuple(_trial(row) for row in report["results"])
    prefix = tuple(result.id for result in results)
    if prefix != ids[:len(prefix)] or (active >= 0 and ids[len(prefix):len(prefix) + 1] != (active,)):
        raise ValueError("batch report IDs do not match the requested batch")
    if results and results[0].id == 0:
        baseline = sorted(results[0].tests)
        if any(sorted(trial.tests) != baseline for trial in results[1:] if not trial.incomplete):
            raise ValueError("batch ran a different set of tests from the baseline")
    complete = report.get('complete')
    module = report.get('module')
    if type(complete) is not bool or not isinstance(module, str):
        raise ValueError('invalid batch terminal fields')
    if complete and (active != -1 or prefix != ids or any(trial.verdict == 'incomplete' for trial in results)):
        raise ValueError('terminal batch report has unfinished trials')
    if module and not complete:
        raise ValueError('module path claimed before terminal completion')
    return BatchProgress(active, results, complete, module)


def _advance(previous: BatchProgress, current: BatchProgress) -> bool:
    if previous.complete and current != previous:
        raise ValueError('terminal report changed')
    if previous.results != current.results[:len(previous.results)]:
        raise ValueError("batch report replaced previously recorded results")
    if previous.active >= 0 and current.active < 0 and current.results == previous.results:
        raise ValueError("batch report lost its active trial")
    return current != previous


def _watch(process, report: Path, ids: tuple[int, ...], startup_timeout: float, mutant_timeout: float):
    progress = BatchProgress()
    deadline = time.monotonic() + startup_timeout
    while True:
        exited = process.poll()
        current = _snapshot(report, ids)
        if current is not None and _advance(progress, current):
            progress = current
            deadline = time.monotonic() + mutant_timeout
        if exited is not None:
            if current is None and (progress.complete or exited == 0):
                raise ValueError('editor exited without a readable final report')
            return BatchResult(progress, exited, timed_out=False)
        if time.monotonic() >= deadline:
            kill_tree(process)
            return BatchResult(progress, process.wait(timeout=10), timed_out=True)
        time.sleep(0.15)


def run_batch(
    command: Command,
    cwd: Path,
    report: Path,
    log: Path,
    ids: tuple[int, ...],
    *,
    startup_timeout: float,
    mutant_timeout: float,
) -> BatchResult:
    """Run one editor in a dedicated process group, preserving completed trials."""
    if report.exists():
        raise FileExistsError(report)
    if not ids or len(ids) != len(set(ids)) or any(not 0 <= id_ <= 2**31 - 1 for id_ in ids):
        raise ValueError("expected unique non-negative int32 IDs")
    if 0 in ids[1:] or startup_timeout <= 0 or mutant_timeout <= 0:
        raise ValueError("run baseline first and use positive timeouts")
    with log.open("xb") as output:
        process = subprocess.Popen(command, cwd=cwd, stdout=output, stderr=subprocess.STDOUT, **_new_group_options())
        try:
            return _watch(process, report, ids, startup_timeout, mutant_timeout)
        finally:
            if process.poll() is None:
                kill_tree(process)
                process.wait(timeout=10)
