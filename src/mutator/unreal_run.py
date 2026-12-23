"""One-file Unreal mutation runs in a writable, disposable Win64 workspace."""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shutil
import sys

from mutator.crapper_link import ensure_crapper
from mutator.model import Site
from mutator.runner import CommandRunner
from mutator.unreal_batch import Trial, run_batch
from mutator.unreal_stage import StageError, Workspace, check_local_path, check_project_trees, check_writable
from mutator.unreal_timing import UnrealTiming

PLUGIN = 'UBMutatorRunner'
MAX_SITES = 16
_TARGET = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_FILTER = re.compile(r'[A-Za-z0-9_.-]+')
_DIAGNOSTIC = re.compile(r'\b(?:fatal )?error C[0-9]{4}\b')


class UnrealRunError(RuntimeError):
    """The run did not finish; no mutation score should be written."""


class BuildError(UnrealRunError):
    def __init__(self, path: Path, code: int, timed_out: bool, output: str):
        super().__init__(f'UBT {"timed out" if timed_out else f"exited {code}"}; see {path}')
        self.compiler_error = code == 6 and not timed_out and bool(_DIAGNOSTIC.search(output))


@dataclass(frozen=True)
class Setup:
    project: Path
    source: Path
    rules: Path
    target: str
    build_script: Path
    editor: Path
    test_filter: str
    timeout: int
    nullrhi: bool

    @property
    def root(self) -> Path:
        return self.project.parent

    @property
    def module(self) -> str:
        return self.rules.name.removesuffix('.Build.cs')

    @property
    def target_rules(self) -> Path:
        return self.root / 'Source' / f'{self.target}.Target.cs'


def _project(root: Path, config, settings) -> Path:
    if settings.uproject:
        project = Path(os.path.abspath(config.parent.parent / settings.uproject))
    else:
        matches = sorted(root.glob('*.uproject'))
        if len(matches) != 1:
            raise UnrealRunError('use the directory with one .uproject as --root')
        (project,) = matches
    if project.parent != root or project.suffix.lower() != '.uproject' or not project.is_file():
        raise UnrealRunError('the .uproject must be inside --root, not a parent or different project')
    return project


def make_setup(root: Path, source: Path, target: str, test_filter: str | None) -> Setup:
    if os.name != 'nt':
        raise UnrealRunError('Unreal mutation requires Windows and a Win64 editor build')
    if source.suffix.lower() not in {'.cpp', '.cc', '.cxx'}:
        raise UnrealRunError('select one C++ implementation file; headers are scan-only')
    if not _TARGET.fullmatch(target) or not (root / 'Source' / f'{target}.Target.cs').is_file():
        raise UnrealRunError('--unreal-target must name an editor target in Source/')
    crapper = ensure_crapper()
    from crapper.unreal_coverage import CoverageBlocked, engine_root

    module = crapper.unreal.module_dir(source)
    if module is None or not any(module.is_relative_to(root / name) for name in ('Source', 'Plugins')):
        raise UnrealRunError('source is not inside a module under Source/ or Plugins/')
    rules = sorted(module.glob('*.Build.cs'))
    if len(rules) != 1 or not _TARGET.fullmatch(rules[0].name.removesuffix('.Build.cs')):
        raise UnrealRunError(f'expected one .Build.cs with a valid module name in {module}')
    config = crapper.ubconfig.config_for(source)
    settings = crapper.ubconfig.load_settings(config)
    chosen = crapper.ubconfig.resolve_test_filter(source, test_filter)
    if not _FILTER.fullmatch(chosen):
        raise UnrealRunError('choose one automation test filter (letters, digits, dot, underscore or hyphen)')
    project = _project(root, config, settings)
    try:
        engine = engine_root(project, settings).resolve() / 'Engine'
    except CoverageBlocked as exc:
        raise UnrealRunError(str(exc)) from exc
    build = engine / 'Build/BatchFiles/Build.bat'
    editor = engine / 'Binaries/Win64/UnrealEditor-Cmd.exe'
    if not build.is_file() or not editor.is_file() or not (engine / 'Build/InstalledBuild.txt').is_file():
        raise UnrealRunError(f'preview requires an installed Win64 Unreal editor and Build.bat in {engine}')
    if any(char in str(build) + str(project) for char in '"%!^\r\n'):
        raise UnrealRunError('engine and project paths may not contain cmd expansion characters')
    setup = Setup(project, source, rules[0], target, build, editor, chosen, settings.timeout_seconds, settings.nullrhi)
    check_workspace(setup)
    return setup


def _object(data: bytes, path: Path) -> dict:
    value = json.loads(data.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise UnrealRunError(f'expected a JSON object in {path}')
    return value


def _original_project(project: Path, original: bytes) -> dict:
    data = _object(original, project)
    for key, value in data.items():
        if key.casefold() in {'additionalplugindirectories', 'additionalrootdirectories'} and value != []:
            raise UnrealRunError(f'{key} is not supported in the disposable preview workspace')
    references = data.get('Plugins', [])
    if not isinstance(references, list) or not all(isinstance(item, dict) for item in references):
        raise UnrealRunError(f'invalid Plugins list in {project}')
    if any(str(plugin.get('Name', '')).casefold() == PLUGIN.casefold() for plugin in references):
        raise UnrealRunError(f'{project.name} already references {PLUGIN}; remove it from the scratch project')
    return data


def check_workspace(setup: Setup) -> None:
    check_project_trees(setup.root)
    check_writable(setup.root, [setup.project, setup.source])
    for path in (setup.rules, setup.target_rules):
        check_local_path(setup.root, path)
    _original_project(setup.project, setup.project.read_bytes())
    if any((setup.root / 'Plugins').rglob(f'{PLUGIN}.uplugin')):
        raise UnrealRunError(f'remove the existing {PLUGIN} plugin from the scratch project')


def _receipt_path(setup: Setup, value) -> Path | None:
    if isinstance(value, str):
        for prefix, root in (('$(EngineDir)/', setup.editor.parents[2]), ('$(ProjectDir)/', setup.root)):
            if value.startswith(prefix):
                tail = Path(value.removeprefix(prefix))
                if not tail.anchor and '..' not in tail.parts:
                    return root / tail
    return None


def verify_editor_build(setup: Setup) -> Path:
    project_bin = setup.root / 'Binaries' / 'Win64'
    path = project_bin / f'{setup.target}.target'
    check_local_path(setup.root, path)
    receipt = _object(path.read_bytes(), path)
    fields = ('TargetName', 'TargetType', 'Platform', 'Configuration', 'Architecture', 'TargetBuildEnvironment')
    expected = (setup.target, 'Editor', 'Win64', 'Development', 'x64', 'Shared')
    if tuple(receipt.get(key) for key in fields) != expected or receipt.get('IsTestTarget') is not False:
        raise UnrealRunError(f'{setup.target} did not build a shared Win64 x64 Development Editor target')
    project = receipt.get('Project')
    if (not isinstance(project, str) or (project_bin / project).resolve() != setup.project
            or _receipt_path(setup, receipt.get('LaunchCmd')) != setup.editor
            or _receipt_path(setup, receipt.get('Launch')) != setup.editor.with_name('UnrealEditor.exe')):
        raise UnrealRunError(f'{path} does not describe this project and the stock installed editor')
    owner = ensure_crapper().unreal.owner_dir(setup.rules.parent)
    if owner is None:
        raise UnrealRunError(f'cannot determine the editor DLL owner for {setup.rules}')
    binaries = owner / 'Binaries' / 'Win64'
    manifest_path = binaries / 'UnrealEditor.modules'
    dll = binaries / f'UnrealEditor-{setup.module}.dll'
    for item in (manifest_path, dll):
        check_local_path(setup.root, item)
    manifest = _object(manifest_path.read_bytes(), manifest_path)
    modules = manifest.get('Modules')
    version = receipt.get('Version')
    if (not isinstance(modules, dict) or modules.get(setup.module) != dll.name
            or not isinstance(version, dict) or not manifest.get('BuildId')
            or version.get('BuildId') != manifest['BuildId']):
        raise UnrealRunError(f'{setup.module} does not match the selected editor module manifest at {binaries}')
    products = receipt.get('BuildProducts')
    if not isinstance(products, list) or not any(
        isinstance(product, dict) and product.get('Type') == 'DynamicLibrary'
        and _receipt_path(setup, product.get('Path')) == dll for product in products
    ):
        raise UnrealRunError(f'{dll} is not a build product of the selected target')
    if dll.stat().st_mtime_ns < max(path.stat().st_mtime_ns for path in (setup.source, setup.rules, setup.target_rules)):
        raise UnrealRunError(f'{dll} is older than its inputs; refusing to run against stale binaries')
    return dll


def _descriptor(project: Path, original: bytes, plugins: Path) -> bytes:
    data = _original_project(project, original)
    data.setdefault('Plugins', []).append({'Name': PLUGIN, 'Enabled': True})
    data['AdditionalPluginDirectories'] = [plugins.as_posix()]
    return json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8') + b'\n'


def _unchanged(root: Path, inputs: dict[Path, bytes]) -> None:
    for path, content in inputs.items():
        check_local_path(root, path)
        if path.read_bytes() != content:
            raise StageError(f'build input changed outside mutator: {path}')


def _identity(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


@dataclass
class Backend:
    setup: Setup
    log_dir: Path
    verbose: bool = False
    _builds: int = 0
    _editors: int = 0
    _baseline_tests: tuple[str, ...] | None = None

    def build(self, inputs: dict[Path, bytes]) -> Path:
        self._builds += 1
        s = self.setup
        check_project_trees(s.root)
        _unchanged(s.root, inputs)
        log = self.log_dir / f'build-{self._builds}.txt'
        command = (f'call "{s.build_script}" {s.target} Win64 Development -Project="{s.project}" '
                   '-WaitMutex -NoHotReloadFromIDE -NoEngineChanges')
        print(f'Building {s.target} (log: {log})', file=sys.stderr, flush=True)
        result = CommandRunner(verbose=self.verbose).run(command, s.root, s.timeout)
        log.write_text(result.output, encoding='utf-8')
        _unchanged(s.root, inputs)
        if result.code or result.timed_out:
            raise BuildError(log, result.code, result.timed_out, result.output)
        return verify_editor_build(s)

    def tests(self, mutant_id: int, dll: Path, inputs: dict[Path, bytes]) -> Trial:
        self._editors += 1
        s = self.setup
        check_project_trees(s.root)
        _unchanged(s.root, inputs)
        stamp = _identity(dll)
        directory = self.log_dir / f'editor-{self._editors}'
        directory.mkdir()
        report = directory / 'batch.json'
        command = (
            f'"{s.editor}" "{s.project}" -ExecCmds="UBMut.Run {mutant_id} {s.test_filter}" '
            f'-UBMutPhysical -UBMutModule={s.module} -UBMutReport="{report}" -abslog="{directory / "editor.log"}" '
            '-unattended -nosplash -nosound -NoP4 -NoLiveCoding'
        ) + (' -nullrhi' if s.nullrhi else '')
        print(f'Running Unreal trial (log: {directory})', file=sys.stderr, flush=True)
        result = run_batch(command, s.root, report, directory / 'console.log', (mutant_id,),
                           startup_timeout=s.timeout, mutant_timeout=s.timeout)
        _unchanged(s.root, inputs)
        progress = result.progress
        if (result.timed_out or result.exit_code != 0 or not progress.complete or progress.active != -1
                or len(progress.results) != 1):
            raise UnrealRunError(f'Unreal {"baseline failed" if mutant_id == 0 else "trial did not complete cleanly"}; see {directory}')
        loaded = Path(progress.module)
        if not loaded.is_absolute() or loaded.resolve() != dll or _identity(dll) != stamp:
            raise UnrealRunError(f'Unreal did not verify the selected build DLL; see {directory}')
        (trial,) = progress.results
        if trial.verdict == 'incomplete':
            raise UnrealRunError(f'Unreal did not run all selected tests; see {directory}')
        names = tuple(sorted(trial.tests))
        if mutant_id == 0:
            if trial.verdict != 'passed':
                raise UnrealRunError(f'Unreal baseline failed; see {directory}')
            self._baseline_tests = names
        elif self._baseline_tests != names:
            raise UnrealRunError(f'Unreal test selection changed between editor boots; see {directory}')
        return trial


@dataclass
class Outcome:
    verdicts: dict[str, str] = field(default_factory=dict)
    excluded: dict[str, str] = field(default_factory=dict)


def _naive(
    backend: Backend, workspace: Workspace, inputs: dict[Path, bytes], sites: list[Site], timing: UnrealTiming,
) -> Outcome:
    outcome = Outcome()
    source = backend.setup.source
    original = inputs[source]
    with timing.phase('baseline_build'):
        baseline = backend.build(inputs)
    with timing.phase('baseline_editor'):
        backend.tests(0, baseline, inputs)
    for number, site in enumerate(sites, 1):
        start, end = site.start, site.end
        if original[start:end] != site.original.encode():
            raise UnrealRunError(f'mutation source changed at byte {start}')
        replacement = site.mutant.encode()
        if site.category in {'unary', 'arithmetic', 'logical', 'comparison', 'equality'}:
            replacement = b' ' + replacement + b' '
        changed = original[:start] + replacement + original[end:]
        try:
            with workspace.stage({source: changed}, expected={source: original}):
                mutant_inputs = {**inputs, source: changed}
                with timing.phase('mutant_build', trial=number):
                    dll = backend.build(mutant_inputs)
                with timing.phase('mutant_editor', trial=number):
                    trial = backend.tests(1, dll, mutant_inputs)
        except BuildError as exc:
            if not exc.compiler_error:
                raise
            outcome.excluded[site.mutation_id] = str(exc)
        else:
            outcome.verdicts[site.mutation_id] = trial.verdict
    return outcome


def execute(
    setup: Setup, original: bytes, sites: list[Site], *, verbose: bool = False, timing: UnrealTiming | None = None,
) -> Outcome:
    if len(sites) > MAX_SITES:
        raise UnrealRunError(f'{len(sites)} sites selected; limit to {MAX_SITES} with --lines for this preview')
    clean = {setup.source: original, **{path: path.read_bytes() for path in
                                       (setup.project, setup.rules, setup.target_rules)}}
    check_workspace(setup)
    _unchanged(setup.root, clean)
    if not sites:
        raise UnrealRunError('no eligible C++ sites selected; no snapshot written')
    timing = timing if timing is not None else UnrealTiming()
    workspace = Workspace(setup.root)
    log_dir = workspace.begin()
    timing.directory = log_dir
    backend = Backend(setup, log_dir, verbose)
    plugins = log_dir / 'plugins'
    entered = False
    try:
        shutil.copytree(files('mutator').joinpath('resources', PLUGIN), plugins / PLUGIN)
        descriptor = _descriptor(setup.project, clean[setup.project], plugins)
        with workspace.stage({setup.project: descriptor}, expected={setup.project: clean[setup.project]}):
            entered = True
            return _naive(backend, workspace, {**clean, setup.project: descriptor}, sites, timing)
    finally:
        if not workspace.restore_failed:
            if entered:
                workspace.verify_restore()
                with timing.phase('clean_rebuild'):
                    backend.build(clean)  # verifies original bytes before and after the restore build
            workspace.finish()
        else:
            print(f'Unreal workspace restore not verified; see {workspace.marker}', file=sys.stderr)
