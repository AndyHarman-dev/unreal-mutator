"""Stage Unreal source/rules/descriptor changes with a durable recovery journal."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import tempfile


class StageError(RuntimeError):
    """The workspace cannot be staged or could not be restored safely."""


def _replace_retaining(path: Path, swap: Path, displaced: Path) -> None:
    """Move the live file to recovery, then install without overwriting a new save."""
    if os.name != 'nt':
        raise StageError('no-clobber staging requires Windows rename semantics')
    # Windows os.rename fails if the destination exists. If an editor saves
    # between these two moves, its new file stays in place. If interrupted
    # while the path is absent, the journal retains the file we moved away.
    path.rename(displaced)
    swap.rename(path)


def _atomic(path: Path, content: bytes, *, displaced: Path | None = None) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}.ubmut-', dir=path.parent)
    swap = Path(name)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        if mode is not None:
            swap.chmod(mode)
        if displaced is None:
            os.replace(swap, path)
        else:
            _replace_retaining(path, swap, displaced)
    finally:
        # Keep the prepared file if a journaled installation was interrupted.
        if displaced is None:
            swap.unlink(missing_ok=True)


def _write_json(path: Path, data: dict) -> None:
    _atomic(path, json.dumps(data, indent=2).encode('utf-8'))


# Tools write to these trees; plugin build and intermediate output can be nested.
_PROJECT_TREES = ('target', 'Saved', 'Binaries', 'Intermediate', 'DerivedDataCache',
                  '.metrics', '.ubmode', 'Plugins', 'Source', 'Config', 'Content')


def _check_entry(path: Path, info: os.stat_result) -> None:
    if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or stat.S_ISLNK(info.st_mode)):
        raise StageError(f'linked workspace path is not supported: {path}')
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise StageError(f'not a singly linked regular workspace file: {path}')


def check_local_path(root: Path, path: Path) -> None:
    if not path.is_relative_to(root):
        raise StageError(f'path is outside the workspace: {path}')
    for part in (*reversed(path.parents), path):
        if part.is_relative_to(root):
            try:
                _check_entry(part, part.lstat())
            except FileNotFoundError:
                return


def check_project_trees(root: Path) -> None:
    """Reject redirection before anything creates locks or writes outputs."""
    check_local_path(root, root)
    pending = [root / name for name in _PROJECT_TREES]
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        _check_entry(path, info)
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())


def check_writable(root: Path, paths: list[Path]) -> None:
    for path in paths:
        check_local_path(root, path)
        if not path.is_file():
            raise StageError(f'not a regular workspace file: {path}')
        if not path.stat().st_mode & stat.S_IWRITE or not os.access(path, os.W_OK):
            raise StageError(f'{path} is read-only; use a writable disposable workspace')


class Workspace:
    """Owns a pending marker while changed project binaries might exist."""

    def __init__(self, root: Path):
        self.root = root
        self.marker = root / 'target' / 'ubmut-pending.json'
        self.log_dir: Path | None = None
        self._outstanding = 0
        self._number = 0
        self._displaced: dict[Path, bytes] = {}

    @property
    def restore_failed(self) -> bool:
        # Default to unverified even when a BaseException interrupted cleanup.
        return self._outstanding != 0

    def begin(self) -> Path:
        check_local_path(self.root, self.marker)
        self.marker.parent.mkdir(exist_ok=True)
        if self.marker.exists():
            raise StageError(f'previous mutation not restored; inspect {self.marker} before rebuilding')
        self.log_dir = Path(tempfile.mkdtemp(prefix='ubmut-', dir=self.marker.parent))
        _write_json(self.marker, {'run': str(self.log_dir), 'required': 'restore staged files and rebuild the clean editor target'})
        return self.log_dir

    def verify_restore(self) -> None:
        if self.restore_failed:
            raise StageError(f'restore not verified; see {self.marker}')
        for path, expected in self._displaced.items():
            check_local_path(self.root, path)
            if not path.is_file() or path.read_bytes() != expected:
                raise StageError(f'a displaced recovery file changed; preserve it before rebuilding: {path}')

    def finish(self) -> None:
        self.verify_restore()
        self.marker.unlink()

    @contextmanager
    def stage(self, edits: dict[Path, bytes], *, expected: dict[Path, bytes] | None = None):
        """Restore only what we wrote. Backups stay available on interruption."""
        assert self.log_dir is not None
        self._number += 1
        backup = self.log_dir / f'stage-{self._number}'
        backup.mkdir()
        entries = []
        check_writable(self.root, list(edits))
        for path, replacement in edits.items():
            relative = path.relative_to(self.root)
            original = path.read_bytes()
            if expected is not None and path in expected and original != expected[path]:
                raise StageError(f'file changed after mutation planning: {path}')
            copy = backup / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            _atomic(copy, original)
            entries.append((path, original, replacement))
        _write_json(backup / 'journal.json', {'files': [str(path.relative_to(self.root)) for path in edits]})
        placed = []
        in_flight = False
        self._outstanding += 1
        try:
            for path, original, replacement in entries:
                check_writable(self.root, [path])
                if path.read_bytes() != original:
                    raise StageError(f'file changed before staging: {path}')
                in_flight = True
                self._swap(path, original, replacement, backup / 'displaced-on-stage')
                placed.append((path, original, replacement))
                in_flight = False
            yield
        finally:
            failed = []
            for path, original, replacement in reversed(placed):
                try:
                    self._restore(path, original, replacement, backup / 'displaced-on-restore')
                except (OSError, StageError) as exc:
                    failed.append(str(exc))
            if failed:
                raise StageError(f'restore incomplete; backups at {backup}: ' + '; '.join(failed))
            if not in_flight:
                _write_json(backup / 'restored.json', {'restored': True})
                self._outstanding -= 1

    def _swap(self, path: Path, expected: bytes, content: bytes, directory: Path) -> None:
        displaced = directory / path.relative_to(self.root)
        displaced.parent.mkdir(parents=True, exist_ok=True)
        _atomic(path, content, displaced=displaced)
        if displaced.read_bytes() != expected:
            raise StageError(f'{path} changed during replacement; displaced edit preserved at {displaced}')
        if path.read_bytes() != content:
            raise StageError(f'{path} changed after replacement; left as-is')
        self._displaced[displaced] = expected

    def _restore(self, path: Path, original: bytes, replacement: bytes, directory: Path) -> None:
        check_writable(self.root, [path])
        current = path.read_bytes()
        if current == original:
            return
        if current != replacement:
            raise StageError(f'{path} changed outside mutator; left as-is')
        self._swap(path, replacement, original, directory)
