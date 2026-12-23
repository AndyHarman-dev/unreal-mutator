import json
from pathlib import Path
import sys

import pytest

from mutator.unreal_batch import Trial, _snapshot, run_batch


def _report(active, *results, complete=False, module=''):
    return json.dumps({'active': active, 'results': results, 'complete': complete, 'module': module})


def _trial(mutant_id, *, passed=1, failed=0, tests=('Fixture',)):
    return dict(id=mutant_id, passed=passed, failed=failed, incomplete=0, tests=tests)


@pytest.mark.parametrize('bad', [
    _report(-1, _trial(1)),
    _report(2, _trial(0)),
    _report(-1, _trial(0), _trial(1, passed=0, failed=1, tests=('DifferentTest',))),
    _report(-1, _trial(0, passed=0, failed=0)),
    _report(-1, _trial(0, passed=2, tests=('Fixture', 'Fixture'))),
    _report(-1, _trial(0), complete=True),
    _report(1, _trial(0), module='unexpected.dll'),
])
def test_rejects_mismatched_results_and_test_selection(tmp_path, bad):
    report = tmp_path / 'out.json'
    report.write_text(bad, encoding='utf-8')
    with pytest.raises(ValueError):
        _snapshot(report, (0, 1, 2))


def test_distinguishes_failed_baseline_incomplete_result_and_mutant_kill():
    assert Trial(0, 0, 1, 0, ('Fixture',)).verdict == 'baseline-failed'
    assert Trial(1, 0, 1, 1, ('Fixture',)).verdict == 'incomplete'
    assert Trial(2, 0, 1, 0, ('Fixture',)).verdict == 'killed'


def _run(root: Path, payload: str, ending: str):
    report = root / 'out.json'
    body = f'from pathlib import Path; Path("out.json").write_text({payload!r}, encoding="utf-8"); {ending}'
    return run_batch([sys.executable, '-c', body], root, report, root / 'console.log', (0, 1, 2),
                     startup_timeout=5.0, mutant_timeout=0.5)


def test_keeps_completed_results_if_editor_later_crashes(tmp_path):
    result = _run(tmp_path, _report(1, _trial(0)), 'raise SystemExit(17)')
    assert result.exit_code == 17
    assert not result.timed_out
    assert result.progress.active == 1
    assert [trial.verdict for trial in result.progress.results] == ['passed']


def test_kills_own_stalled_process_without_counting_a_mutation_kill(tmp_path):
    result = _run(tmp_path, _report(2, _trial(0), _trial(1, passed=0, failed=1)), 'import time; time.sleep(60)')
    assert result.timed_out
    assert result.progress.active == 2
    assert [trial.verdict for trial in result.progress.results] == ['passed', 'killed']


def test_terminal_report_does_not_hide_abnormal_exit(tmp_path):
    report = _report(-1, _trial(0), _trial(1, passed=0, failed=1), _trial(2), complete=True)
    result = _run(tmp_path, report, 'raise SystemExit(17)')
    assert result.progress.complete and result.exit_code == 17
