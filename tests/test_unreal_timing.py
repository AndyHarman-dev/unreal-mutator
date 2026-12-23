import json
from pathlib import Path

import pytest

from mutator import unreal_timing
from mutator.unreal_timing import UnrealTiming


class Clock:
    def __init__(self):
        self.now = 10.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _report(timing, root):
    return timing.report(root, target='ExampleEditor', source=Path('Source/Example.cpp'), test_filter='Suite.Logic')


def test_reports_phase_totals_and_other_wall_time(tmp_path, capsys):
    clock = Clock()
    timing = UnrealTiming(clock=clock)
    clock.advance(2)  # preflight and lock wait are part of wall time
    with _report(timing, tmp_path):
        with timing.phase('coverage'):
            clock.advance(3)
        timing.directory = tmp_path / 'target/ubmut-test'
        timing.directory.mkdir(parents=True)
        with timing.phase('baseline_build'):
            clock.advance(5)
        with timing.phase('baseline_editor'):
            clock.advance(10)
        for number, seconds in enumerate((2, 4), 1):
            with timing.phase('mutant_build', trial=number):
                clock.advance(seconds)
        with timing.phase('mutant_editor', trial=1):
            clock.advance(11)
        with timing.phase('clean_rebuild'):
            clock.advance(6)
        clock.advance(1)  # journal and metrics overhead
    path = timing.directory / 'timings.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    assert data['version'] == 1 and data['backend'] == 'physical-edits'
    assert data['status'] == 'completed' and data['wall_seconds'] == 44
    assert data['other_seconds'] == 3
    assert data['target'] == 'ExampleEditor' and data['source'] == 'Source/Example.cpp'
    assert data['test_filter'] == 'Suite.Logic'
    assert data['phase_seconds'] == dict(coverage=3, baseline_build=5, baseline_editor=10,
                                          mutant_build=6, mutant_editor=11, clean_rebuild=6)
    assert [step['trial'] for step in data['steps'] if step['phase'] == 'mutant_build'] == [1, 2]
    err = capsys.readouterr().err
    assert '44.0s total' in err and 'mutant builds 6.0s' in err and str(path) in err


@pytest.mark.parametrize(('failure', 'status'), [(RuntimeError, 'failed'), (KeyboardInterrupt, 'interrupted')])
def test_aborted_run_records_elapsed_work_without_masking_original_exception(tmp_path, failure, status):
    clock = Clock()
    timing = UnrealTiming(clock=clock)
    timing.directory = tmp_path / 'target/ubmut-test'
    timing.directory.mkdir(parents=True)
    with pytest.raises(failure):
        with _report(timing, tmp_path):
            with timing.phase('mutant_editor', trial=2):
                clock.advance(4)
                raise failure('test interruption')
    data = json.loads((timing.directory / 'timings.json').read_text(encoding='utf-8'))
    assert data['status'] == status and data['wall_seconds'] == 4
    assert data['steps'] == [{'phase': 'mutant_editor', 'seconds': 4, 'status': status, 'trial': 2}]


def test_reporting_does_not_create_outputs_before_the_run_directory_exists(tmp_path):
    with pytest.raises(RuntimeError, match='not ready'):
        with _report(UnrealTiming(), tmp_path):
            raise RuntimeError('not ready')
    assert not list(tmp_path.iterdir())


def test_report_write_failure_does_not_change_the_run_outcome(tmp_path, monkeypatch, capsys):
    timing = UnrealTiming()
    timing.directory = tmp_path / 'target/ubmut-test'
    timing.directory.mkdir(parents=True)

    def fail(*args):
        raise PermissionError('timing file denied')

    monkeypatch.setattr(unreal_timing, '_write_json', fail)
    with _report(timing, tmp_path):
        pass
    assert 'timing file denied' in capsys.readouterr().err
    assert not (timing.directory / 'timings.json').exists()
