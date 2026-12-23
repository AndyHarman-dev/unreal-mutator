"""Run-local wall timings for Unreal physical mutations, separate from scores."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

from mutator.unreal_stage import StageError, _write_json, check_local_path

_LABELS = {
    'coverage': 'coverage',
    'baseline_build': 'baseline build',
    'baseline_editor': 'baseline editor',
    'mutant_build': 'mutant builds',
    'mutant_editor': 'mutant editors',
    'clean_rebuild': 'clean rebuild',
}


@dataclass(frozen=True)
class _Step:
    phase: str
    seconds: float
    status: str
    trial: int | None

    def to_json(self) -> dict:
        data = {'phase': self.phase, 'seconds': round(self.seconds, 3), 'status': self.status}
        if self.trial is not None:
            data['trial'] = self.trial
        return data


def _status(exc: BaseException) -> str:
    return 'interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed'


class UnrealTiming:
    def __init__(self, *, clock: Callable[[], float] = time.perf_counter):
        self._clock = clock
        self._start = clock()
        self._started_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self._steps: list[_Step] = []
        self.directory: Path | None = None  # assigned only after the recovery workspace opens

    @contextmanager
    def phase(self, phase: str, *, trial: int | None = None):
        started = self._clock()
        status = 'completed'
        try:
            yield
        except BaseException as exc:
            status = _status(exc)
            raise
        finally:
            self._steps.append(_Step(phase, self._clock() - started, status, trial))

    @contextmanager
    def report(self, root: Path, *, target: str, source: Path, test_filter: str):
        status = 'completed'
        try:
            yield
        except BaseException as exc:
            status = _status(exc)
            raise
        finally:
            if self.directory is not None:
                self._save(root, self.directory / 'timings.json', status, target, source, test_filter)

    def _save(self, root: Path, path: Path, status: str, target: str, source: Path, test_filter: str) -> None:
        total = self._clock() - self._start
        phases: dict[str, float] = {}
        for step in self._steps:
            phases[step.phase] = phases.get(step.phase, 0.0) + step.seconds
        other = max(0.0, total - sum(phases.values()))
        data = {
            'version': 1,
            'backend': 'physical-edits',
            'started_at': self._started_at,
            'status': status,
            'target': target,
            'source': source.as_posix(),
            'test_filter': test_filter,
            'wall_seconds': round(total, 3),
            'phase_seconds': {key: round(seconds, 3) for key, seconds in phases.items()},
            'other_seconds': round(other, 3),
            'steps': [step.to_json() for step in self._steps],
        }
        try:
            check_local_path(root, path)
            _write_json(path, data)
        except (OSError, StageError, ValueError) as exc:
            print(f'Could not write Unreal timing report {path}: {exc}', file=sys.stderr)
            return
        detail = ', '.join(f'{_LABELS.get(key, key)} {seconds:.1f}s' for key, seconds in phases.items())
        if detail:
            detail += ', '
        print(f'Unreal timing ({status}): {total:.1f}s total; {detail}other {other:.1f}s', file=sys.stderr)
        print(f'Wrote Unreal timing report: {path}', file=sys.stderr)
