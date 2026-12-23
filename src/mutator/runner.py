"""Run a project's tests, and decide the command for each language."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from mutator.crapper_link import ensure_crapper

Command = str | list[str]


@dataclass(frozen=True)
class CommandResult:
    code: int
    timed_out: bool
    seconds: float
    output: str


def _worker_home(cwd: Path) -> Path | None:
    """The overlay root when cwd is inside target/mutation-workers."""

    for candidate in [cwd, *cwd.parents]:
        parent = candidate.parent
        if not candidate.name.startswith("worker-"):
            continue
        if not parent.name.startswith("run-"):
            continue
        if parent.parent.name == "mutation-workers":
            return candidate
    return None


def _source_entries(cwd: Path, worker: Path) -> list[str]:
    found = []
    for directory in (cwd / "src", cwd, worker / "src", worker):
        text = str(directory)
        if text in found:
            continue
        if directory.is_dir():
            found.append(text)
    return found


def _prefer_worker_sources(cwd: Path, environment: dict) -> None:
    """An editable install would otherwise import the unmutated tree."""

    worker = _worker_home(cwd)
    if worker is None:
        return
    entries = _source_entries(cwd, worker)
    current = environment.get("PYTHONPATH")
    if current:
        entries.append(current)
    if not entries:
        return
    environment["PYTHONPATH"] = os.pathsep.join(entries)


def display_command(command: Command) -> str:
    """A shell-looking rendering. A list is quoted so it can be pasted."""

    if isinstance(command, str):
        return command
    return " ".join(shlex.quote(part) for part in command)


_WINDOWS = os.name == "nt"


def _new_group_options() -> dict:
    """Put the child in its own group so a timeout can take its children too."""

    if _WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _windows_kill_tree(process: subprocess.Popen) -> bool:
    result = subprocess.run(
        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )
    return result.returncode == 0


def kill_tree(process: subprocess.Popen) -> None:
    """Kill `process` and everything it started.

    taskkill can fail - access denied, or the tree already gone - so the
    process itself is always killed afterwards as a fallback.
    """

    if _WINDOWS:
        try:
            killed = _windows_kill_tree(process)
        except subprocess.TimeoutExpired:
            killed = False
        if not killed:
            process.kill()
        return
    os.killpg(process.pid, signal.SIGKILL)


class CommandRunner:
    def __init__(self, verbose: bool = False):
        self.verbose = verbose

    def run(self, command: Command, cwd: Path, timeout: float | None) -> CommandResult:
        """Run `command` in `cwd`.

        A list is an argument vector and does not go through a shell, so a
        path with spaces or metacharacters stays one argument. A string is a
        command the user typed in `--test-command` or `--coverage-command`.
        """

        if self.verbose:
            print(f"+ ({cwd}) {display_command(command)}", file=sys.stderr)
        started = time.monotonic()
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        _prefer_worker_sources(cwd, environment)
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                shell=isinstance(command, str),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",  # a test tool may print bytes no code page covers
                env=environment,
                **_new_group_options(),
            )
        except OSError as exc:
            seconds = time.monotonic() - started
            return CommandResult(code=127, timed_out=False, seconds=seconds, output=str(exc))
        try:
            output, _err = process.communicate(timeout=timeout)
            code = process.returncode if process.returncode is not None else 1
            timed_out = False
        except subprocess.TimeoutExpired:
            kill_tree(process)
            # A grandchild that escaped the tree can still hold the pipe. Do
            # not wait for it: take what is in the buffer and close the pipe.
            try:
                output, _err = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                if process.stdout is not None:
                    process.stdout.close()
                output, _err = "", ""
            code = 124
            timed_out = True
        except KeyboardInterrupt:
            # Ctrl+C while the child runs must not leave its tree behind.
            kill_tree(process)
            raise
        seconds = time.monotonic() - started
        return CommandResult(code=code, timed_out=timed_out, seconds=seconds, output=output or "")


def nearest(start: Path, marker: str, stop: Path) -> Path | None:
    current = start if start.is_dir() else start.parent
    stop = stop.resolve()
    current = current.resolve()
    while True:
        if (current / marker).is_file():
            return current
        if current == stop or current.parent == current:
            return None
        current = current.parent


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _clojure_command(directory: Path) -> list[str]:
    deps = directory / "deps.edn"
    bb = directory / "bb.edn"
    if bb.is_file() and not deps.is_file():
        text = _read(bb)
        if "spec" in text:
            return ["bb", "spec", "--tag", "~no-mutate"]
        return ["bb", "test"]
    text = _read(deps)
    if ":spec" in text and "speclj" in text:
        return ["clj", "-M:spec", "--tag", "~no-mutate"]
    if ":spec" in text:
        return ["clj", "-M:spec"]
    return ["clj", "-M:test"]


def _runs_python(interpreter: str) -> bool:
    """The interpreter starts and runs Python; a stale venv stub does not."""

    try:
        result = subprocess.run(
            [interpreter, "-c", "import sys"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _project_interpreter(directory: Path) -> str:
    """The project's virtualenv, or this process when the project has none.

    The path stays absolute and the symlink is left in place. A worker does
    not link ``.venv``, and resolving ``bin/python`` would leave the virtualenv.
    A venv whose interpreter no longer runs (its base Python was removed) is
    passed over, the way `os.access` executability was meant to work.
    """

    for name in (".venv", "venv"):
        for relative in (("bin", "python"), ("Scripts", "python.exe")):
            candidate = (directory / name / Path(*relative)).absolute()
            if candidate.is_file() and _runs_python(str(candidate)):
                return str(candidate)
    return sys.executable


def _python_command(directory: Path) -> list[str]:
    interpreter = _project_interpreter(directory)
    pyproject = _read(directory / "pyproject.toml")
    if (
        (directory / "pytest.ini").is_file()
        or (directory / "conftest.py").is_file()
        or "pytest" in pyproject
        or (directory / "setup.cfg").is_file() and "pytest" in _read(directory / "setup.cfg")
    ):
        return [interpreter, "-m", "pytest"]
    return [interpreter, "-m", "unittest", "discover"]


def _nearest_marker(source: Path, root: Path, markers: tuple[str, ...]) -> Path:
    for marker in markers:
        found = nearest(source, marker, root)
        if found is not None:
            return found
    return root


def _go_package(directory: Path, source: Path) -> str:
    relative = source.resolve().parent.relative_to(directory.resolve())
    if relative == Path("."):
        return "."
    return "./" + relative.as_posix()


def _clojure_plan(root: Path, source: Path) -> tuple[Command, Path]:
    directory = _nearest_marker(source, root, ("deps.edn", "bb.edn"))
    return _clojure_command(directory), directory


def _java_plan(root: Path, source: Path) -> tuple[Command, Path]:
    directory = _nearest_marker(source, root, ("pom.xml",))
    return ["mvn", "-q", "test", "-DexcludeTags=no-mutate"], directory


def _go_plan(root: Path, source: Path) -> tuple[Command, Path]:
    directory = _nearest_marker(source, root, ("go.mod",))
    return ["go", "test", "-count=1", _go_package(directory, source)], directory


def _typescript_plan(root: Path, source: Path) -> tuple[Command, Path]:
    directory = _nearest_marker(source, root, ("package.json",))
    return ["npm", "test"], directory


def _rust_plan(root: Path, source: Path) -> tuple[Command, Path]:
    directory = _nearest_marker(source, root, ("Cargo.toml",))
    return ["cargo", "test"], directory


def _python_plan(root: Path, source: Path) -> tuple[Command, Path]:
    directory = _nearest_marker(source, root, ("pyproject.toml", "pytest.ini", "setup.cfg"))
    return _python_command(directory), directory


def _xcode_flag(project: Path) -> str:
    if project.suffix == ".xcworkspace":
        return "-workspace"
    return "-project"


def _xcode_scheme(project: Path, requested: str | None) -> str:
    if requested:
        return requested
    schemes = ensure_crapper().runners.xcode_schemes(project)
    if schemes:
        return schemes[0]
    return project.stem


def _xcode_command(project: Path, scheme: str | None, destination: str | None) -> list[str]:
    """The project path is relative to the working directory, which is ``project.parent``.

    An absolute path would name the original tree. The worker maps the working
    directory and would then compile the unmutated project.
    """

    command = [
        "xcodebuild",
        "test",
        _xcode_flag(project),
        project.name,
        "-scheme",
        _xcode_scheme(project, scheme),
    ]
    if destination:
        command.extend(["-destination", destination])
    return command


def _swift_plan(
    root: Path, source: Path, scheme: str | None, destination: str | None
) -> tuple[Command, Path]:
    """SwiftPM uses ``swift test``. An Xcode or iOS project uses ``xcodebuild``.

    A file inside a package is not also sent to xcodebuild. Coverage stays
    with crapper; this command only decides whether the tests pass.
    """

    crapper = ensure_crapper()
    packages = crapper.runners.swift_packages(root, [source])
    if packages:
        return ["swift", "test"], packages[0]
    projects = crapper.runners.xcode_projects(root, [source])
    if not projects:
        return ["swift", "test"], root
    project = projects[0]
    return _xcode_command(project, scheme, destination), project.parent


_PLANS = {
    "clojure": _clojure_plan,
    "java": _java_plan,
    "go": _go_plan,
    "typescript": _typescript_plan,
    "rust": _rust_plan,
    "python": _python_plan,
}


def test_plan(
    root: Path,
    source: Path,
    language: str,
    override: str | None,
    *,
    xcode_scheme: str | None = None,
    xcode_destination: str | None = None,
) -> tuple[Command, Path]:
    """The test command and the directory it runs in.

    A user override stays a shell string. Every generated command is an
    argument vector, so a package path or an Xcode destination is one argument.
    ``xcode_scheme`` and ``xcode_destination`` apply to an Xcode or iOS project.
    iOS needs a destination and a Mac with Xcode.
    """

    root = root.resolve()
    if override:
        return override, root
    if language == "swift":
        return _swift_plan(root, source.resolve(), xcode_scheme, xcode_destination)
    plan = _PLANS.get(language)
    if plan is None:
        return ["false"], root
    return plan(root, source)
