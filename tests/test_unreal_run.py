from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess

import pytest

from mutator import cli, engine, unreal_run, unreal_stage
from mutator.functions import sites_in_file
from mutator.model import RunResult
from mutator.unreal_batch import BatchProgress, BatchResult, Trial
from mutator.unreal_stage import StageError, Workspace
from mutator.unreal_timing import UnrealTiming

RULES = b'''using UnrealBuildTool;\r\npublic class Demo : ModuleRules {\r\n    public Demo(ReadOnlyTargetRules Target) : base(Target) { }\r\n}\r\n'''
SOURCE = b'''bool boundary(int x) { return x < 3; }\r\nbool flag(bool x) { return !x; }\r\n'''


@pytest.fixture(autouse=True)
def stage_primitive_on_non_windows(monkeypatch):
    if os.name != 'nt':
        # Journal fault injection is portable; the no-clobber moves are tested on Win64.
        def fake(path, swap, displaced):
            os.replace(path, displaced)
            os.replace(swap, path)
        monkeypatch.setattr(unreal_stage, '_replace_retaining', fake)


def _project(root):
    root.mkdir(exist_ok=True)
    descriptor = root / 'Demo.uproject'
    descriptor.write_text('{}', encoding='utf-8')
    module = root / 'Source' / 'Demo'
    module.mkdir(parents=True)
    rules = module / 'Demo.Build.cs'
    rules.write_bytes(RULES)
    source = module / 'Demo.cpp'
    source.write_bytes(SOURCE)
    (root / 'Source/DemoEditor.Target.cs').write_bytes(b'editor rules')
    install = root / 'InstalledUE' / 'Engine'
    editor = install / 'Binaries/Win64/UnrealEditor-Cmd.exe'
    build = install / 'Build/BatchFiles/Build.bat'
    for path in (editor, build, install / 'Build/InstalledBuild.txt'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    setup = unreal_run.Setup(descriptor, source, rules, 'DemoEditor', build, editor, 'Test', 60, True)
    sites = sites_in_file(SOURCE.decode(), source, root, 'Source/Demo/Demo.cpp')
    return setup, sites


def _configure(setup, tests=''):
    config = setup.root / '.ubmode/unreal.toml'
    config.parent.mkdir()
    config.write_text(f'[project]\nengine = {json.dumps(setup.editor.parents[3].as_posix())}\n{tests}', encoding='utf-8')
    # Site discovery in _project happened before the config existed. A real CLI
    # invocation starts fresh, without the negative lookup cached by the fixture.
    unreal_run.ensure_crapper().ubconfig.find_config.cache_clear()


def test_stage_restores_exact_bytes_and_keeps_recovery_copy(tmp_path):
    setup, _ = _project(tmp_path)
    txn = Workspace(tmp_path)
    run = txn.begin()
    with pytest.raises(RuntimeError, match='simulated error'):
        with txn.stage({setup.source: b'replaced', setup.rules: b'rules'}):
            assert setup.source.read_bytes() == b'replaced'
            raise RuntimeError('simulated error')
    assert setup.source.read_bytes() == SOURCE
    assert setup.rules.read_bytes() == RULES
    assert (run / 'stage-1/Source/Demo/Demo.cpp').read_bytes() == SOURCE
    assert (run / 'stage-1/displaced-on-restore/Source/Demo/Demo.cpp').read_bytes() == b'replaced'
    assert txn.marker.exists()
    with pytest.raises(StageError, match='previous mutation not restored'):
        Workspace(tmp_path).begin()
    txn.finish()


def test_stage_does_not_overwrite_intervening_edit(tmp_path):
    setup, _ = _project(tmp_path)
    txn = Workspace(tmp_path)
    txn.begin()
    with pytest.raises(StageError, match='changed outside mutator'):
        with txn.stage({setup.source: b'instrumented'}):
            setup.source.write_bytes(b'user edit')
    assert setup.source.read_bytes() == b'user edit'
    assert txn.restore_failed and txn.marker.exists()


@pytest.mark.parametrize('when', ['stage', 'restore'])
def test_atomic_replace_keeps_save_after_byte_check(tmp_path, monkeypatch, when):
    setup, _ = _project(tmp_path)
    txn = Workspace(tmp_path)
    run = txn.begin()
    primitive = unreal_stage._replace_retaining
    body_runs = []

    def save_then_replace(path, swap, displaced):
        if f'displaced-on-{when}' in displaced.parts:
            path.write_bytes(b'editor save after compare')
        primitive(path, swap, displaced)

    monkeypatch.setattr(unreal_stage, '_replace_retaining', save_then_replace)
    with pytest.raises(StageError, match='displaced edit preserved'):
        with txn.stage({setup.source: b'instrumented'}, expected={setup.source: SOURCE}):
            body_runs.append(True)
    assert bool(body_runs) == (when == 'restore')
    saved = run / 'stage-1' / f'displaced-on-{when}' / setup.source.relative_to(tmp_path)
    assert saved.read_bytes() == b'editor save after compare'
    assert txn.restore_failed and txn.marker.exists()
    with pytest.raises(StageError, match='restore not verified'):
        txn.finish()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows no-clobber rename semantics')
def test_save_between_moves_is_not_overwritten(tmp_path, monkeypatch):
    setup, _ = _project(tmp_path)
    txn = Workspace(tmp_path)
    run = txn.begin()
    rename = Path.rename

    def save_in_gap(path, destination):
        if destination == setup.source:
            assert not destination.exists()
            destination.write_bytes(b'editor save during installation')
        return rename(path, destination)

    monkeypatch.setattr(Path, 'rename', save_in_gap)
    with pytest.raises(FileExistsError):
        with txn.stage({setup.source: b'instrumented'}):
            pytest.fail('must not start the trial')
    assert setup.source.read_bytes() == b'editor save during installation'
    assert (run / 'stage-1/displaced-on-stage/Source/Demo/Demo.cpp').read_bytes() == SOURCE
    assert txn.restore_failed and txn.marker.exists()


def test_late_write_to_displaced_file_keeps_marker(tmp_path):
    setup, _ = _project(tmp_path)
    txn = Workspace(tmp_path)
    run = txn.begin()
    with txn.stage({setup.source: b'instrumented'}):
        pass
    # Models a writer that opened the old file before it was renamed.
    saved = run / 'stage-1/displaced-on-stage/Source/Demo/Demo.cpp'
    saved.write_bytes(b'late save through old handle')
    with pytest.raises(StageError, match='displaced recovery file changed'):
        txn.finish()
    assert txn.marker.exists()
    assert saved.read_bytes() == b'late save through old handle'
    assert setup.source.read_bytes() == SOURCE


def test_staged_descriptor_uses_the_same_preimage_as_the_plan(tmp_path, monkeypatch):
    setup, sites = _project(tmp_path)
    describe = unreal_run._descriptor

    def edit_after_plan(path, original, plugins):
        edited = describe(path, original, plugins)
        path.write_bytes(b'{"Description": "new editor save"}')
        return edited

    monkeypatch.setattr(unreal_run, '_descriptor', edit_after_plan)
    with pytest.raises(StageError, match='changed after mutation planning'):
        unreal_run.execute(setup, SOURCE, sites)
    assert setup.project.read_bytes() == b'{"Description": "new editor save"}'
    assert setup.source.read_bytes() == SOURCE


def _receipt(setup):
    binaries = setup.root / 'Binaries' / 'Win64'
    binaries.mkdir(parents=True)
    receipt = binaries / 'DemoEditor.target'
    valid = dict(TargetName='DemoEditor', TargetType='Editor', Platform='Win64', Configuration='Development',
                 Architecture='x64', TargetBuildEnvironment='Shared', IsTestTarget=False,
                 Project='../../Demo.uproject', Launch='$(EngineDir)/Binaries/Win64/UnrealEditor.exe',
                 LaunchCmd='$(EngineDir)/Binaries/Win64/UnrealEditor-Cmd.exe', Version={'BuildId': 'demo-build'},
                 BuildProducts=[{'Type': 'DynamicLibrary', 'Path': '$(ProjectDir)/Binaries/Win64/UnrealEditor-Demo.dll'}])
    (binaries / 'UnrealEditor.modules').write_text('{"BuildId":"demo-build","Modules":{"Demo":"UnrealEditor-Demo.dll"}}')
    dll = binaries / 'UnrealEditor-Demo.dll'
    dll.touch()
    stamp = max(path.stat().st_mtime_ns for path in (setup.source, setup.rules, setup.target_rules)) + 10_000_000
    os.utime(dll, ns=(stamp, stamp))
    receipt.write_text(json.dumps(valid))
    return receipt, valid, dll


@pytest.mark.parametrize(('field', 'value', 'error'), [
    ('TargetType', 'Game', 'not build a shared'),
    ('TargetName', 'OtherEditor', 'not build a shared'),
    ('TargetBuildEnvironment', 'Unique', 'not build a shared'),
    ('LaunchCmd', '$(ProjectDir)/Binaries/Win64/OtherEditor.exe', 'stock installed editor'),
    ('Project', '../../Other.uproject', 'stock installed editor'),
    ('Version', {'BuildId': 'other-engine'}, 'does not match'),
    ('BuildProducts', [], 'not a build product'),
])
def test_rejects_receipt_not_bound_to_the_selected_target(tmp_path, field, value, error):
    setup, _ = _project(tmp_path)
    receipt, valid, _ = _receipt(setup)
    receipt.write_text(json.dumps({**valid, field: value}))
    with pytest.raises(unreal_run.UnrealRunError, match=error):
        unreal_run.verify_editor_build(setup)


def test_verifies_the_editor_receipt_and_dll_freshness(tmp_path):
    setup, _ = _project(tmp_path)
    _, _, dll = _receipt(setup)
    assert unreal_run.verify_editor_build(setup) == dll
    os.utime(dll, (1, 1))
    with pytest.raises(unreal_run.UnrealRunError, match='stale binaries'):
        unreal_run.verify_editor_build(setup)


@pytest.mark.skipif(os.name != 'nt', reason='requires Win64 editor setup and directory junctions')
@pytest.mark.parametrize('relative', ['target', 'Saved/ubmode', 'Binaries', 'Plugins/P/Binaries', '.metrics'])
def test_cli_rejects_junction_before_locks_coverage_or_build(tmp_path, monkeypatch, capsys, relative):
    setup, _ = _project(tmp_path / 'project')
    outside = tmp_path / 'untouched'
    outside.mkdir()
    link = setup.root / relative
    link.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['cmd.exe', '/D', '/C', 'mklink', '/J', str(link), str(outside)], check=True, capture_output=True)
    _configure(setup)
    crapper = unreal_run.ensure_crapper()

    def unexpected(*args, **kwargs):
        pytest.fail('must reject workspace before locks or any subprocess')

    monkeypatch.setattr(crapper.concurrency, 'project_test_lock', unexpected)
    monkeypatch.setattr(cli, '_prepare_coverage', unexpected)
    monkeypatch.setattr(unreal_run.Backend, 'build', unexpected)
    options = cli.Options('run', project_root=setup.root, unreal_target=setup.target, test_filter=setup.test_filter)
    assert cli._run_unreal(options, setup.root, [setup.source]) == 2
    assert 'linked workspace path' in capsys.readouterr().err
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize('key', ['AdditionalPluginDirectories', 'AdditionalRootDirectories'])
def test_disallows_additional_project_roots(tmp_path, key):
    setup, _ = _project(tmp_path)
    setup.project.write_text(json.dumps({key: ['../other']}))
    with pytest.raises(unreal_run.UnrealRunError, match=key):
        unreal_run.check_workspace(setup)


def test_unreal_cli_does_not_pass_without_a_matching_file(tmp_path, capsys):
    assert cli.run(['--root', str(tmp_path), '--unreal-target', 'DemoEditor']) == 1
    assert 'No source file selected' in capsys.readouterr().err


def test_unreal_rejects_history_only_or_stale_coverage_options(tmp_path):
    setup, _ = _project(tmp_path)
    options = cli.Options('run', project_root=setup.root, unreal_target=setup.target)
    for flag in ('since_last_run', 'use_existing_coverage'):
        assert cli._run_unreal(replace(options, **{flag: True}), setup.root, [setup.source]) == 1


@pytest.mark.skipif(os.name != 'nt', reason='requires Win64 editor setup')
@pytest.mark.parametrize(('override', 'expected'), [(None, 'Suite.Mapped'), ('Suite.Override', 'Suite.Override')])
def test_mutator_reuses_the_resolved_filter_for_coverage_and_trials(tmp_path, monkeypatch, capsys, override, expected):
    setup, _ = _project(tmp_path)
    _receipt(setup)
    _configure(setup, '[tests.map]\n"Source/**/Demo.cpp" = "Suite.Mapped"\n')
    calls = []

    def prepare(options, root, files):
        calls.append(('coverage', options.test_filter))
        return 0

    def mutate(settings, root, *, timing, **kwargs):
        calls.append(('trials', settings.test_filter))
        timing.directory = root / 'target/ubmut-test'
        timing.directory.mkdir()
        return RunResult(settings.source.as_posix(), [], [])

    monkeypatch.setattr(cli, '_prepare_coverage', prepare)
    monkeypatch.setattr(cli, 'unreal_covered_lines', lambda *args: set())
    monkeypatch.setattr(cli, 'mutate_unreal_file', mutate)
    options = cli.Options('run', project_root=setup.root, unreal_target=setup.target, test_filter=override)
    assert cli._run_unreal(options, setup.root, [setup.source]) == 0
    assert calls == [('coverage', expected), ('trials', expected)]
    assert f'Unreal test filter: {expected}' in capsys.readouterr().err
    data = json.loads((setup.root / 'target/ubmut-test/timings.json').read_text(encoding='utf-8'))
    assert data['test_filter'] == expected
    assert [step['phase'] for step in data['steps']] == ['coverage']


def _simulate_backend(monkeypatch, setup, *, unbuildable=b'  x', clean_fails=False):
    trace = []

    def build(self, expected):
        unreal_run._unchanged(setup.root, expected)
        data = setup.source.read_bytes()
        original_descriptor = setup.project.read_bytes() == b'{}'
        trace.append(('build', data, original_descriptor))
        if (unbuildable and unbuildable in data) or (clean_fails and original_descriptor):
            raise unreal_run.BuildError(self.log_dir / 'build.txt', 6, False, 'error C2027: incompatible type')
        return setup.root / 'fake.dll'

    def tests(self, mutant_id, dll, expected):
        unreal_run._unchanged(setup.root, expected)
        trace.append(('test', setup.source.read_bytes(), mutant_id))
        return Trial(mutant_id, int(mutant_id == 0), int(mutant_id != 0), 0, ('Test',))

    monkeypatch.setattr(unreal_run.Backend, 'build', build)
    monkeypatch.setattr(unreal_run.Backend, 'tests', tests)
    return trace


def test_naive_tests_raw_baseline_and_excludes_compile_failure(tmp_path, monkeypatch):
    setup, sites = _project(tmp_path)
    trace = _simulate_backend(monkeypatch, setup)
    timing = UnrealTiming()
    with timing.report(tmp_path, target=setup.target, source=setup.source.relative_to(tmp_path), test_filter=setup.test_filter):
        result = unreal_run.execute(setup, SOURCE, sites, timing=timing)
    mutant = SOURCE.replace(b' < ', b'  <=  ')
    assert trace == [('build', SOURCE, False), ('test', SOURCE, 0), ('build', mutant, False), ('test', mutant, 1),
                     ('build', SOURCE.replace(b'!x', b'  x'), False), ('build', SOURCE, True)]
    assert result.verdicts == {sites[0].mutation_id: 'killed'}
    assert list(result.excluded) == [sites[1].mutation_id]
    data = json.loads((timing.directory / 'timings.json').read_text(encoding='utf-8'))
    assert data['status'] == 'completed' and 'coverage' not in data['phase_seconds']
    assert [(step['phase'], step.get('trial'), step['status']) for step in data['steps']] == [
        ('baseline_build', None, 'completed'), ('baseline_editor', None, 'completed'),
        ('mutant_build', 1, 'completed'), ('mutant_editor', 1, 'completed'),
        ('mutant_build', 2, 'failed'), ('clean_rebuild', None, 'completed'),
    ]
    assert setup.source.read_bytes() == SOURCE and setup.rules.read_bytes() == RULES
    assert not (tmp_path / 'target/ubmut-pending.json').exists()


def test_interrupted_inner_restore_never_rebuilds_or_clears_marker(tmp_path, monkeypatch):
    setup, sites = _project(tmp_path)
    trace = _simulate_backend(monkeypatch, setup)
    restore = Workspace._restore

    def interrupt(self, path, original, replacement, directory):
        if path == setup.source:
            raise KeyboardInterrupt
        restore(self, path, original, replacement, directory)

    monkeypatch.setattr(Workspace, '_restore', interrupt)
    with pytest.raises(KeyboardInterrupt):
        unreal_run.execute(setup, SOURCE, sites[:1])
    assert setup.source.read_bytes() != SOURCE
    assert setup.project.read_bytes() == b'{}'
    assert (tmp_path / 'target/ubmut-pending.json').exists()
    assert not any(kind == 'build' and clean for kind, _, clean in trace)


def test_clean_rebuild_failure_keeps_marker_and_original_bytes(tmp_path, monkeypatch):
    setup, sites = _project(tmp_path)
    _simulate_backend(monkeypatch, setup, clean_fails=True)
    with pytest.raises(unreal_run.BuildError):
        unreal_run.execute(setup, SOURCE, sites[:1])
    assert setup.source.read_bytes() == SOURCE
    assert setup.rules.read_bytes() == RULES
    assert setup.project.read_bytes() == b'{}'
    assert (tmp_path / 'target/ubmut-pending.json').exists()


@pytest.mark.parametrize(('complete', 'exit_code', 'correct_dll', 'test_name', 'error'), [
    (False, 0, True, 'Test', 'did not complete cleanly'),
    (True, 17, True, 'Test', 'did not complete cleanly'),
    (True, 0, False, 'Test', 'did not verify'),
    (True, 0, True, 'OtherTest', 'test selection changed'),
])
def test_mutant_failure_must_have_terminal_report_clean_exit_and_same_tests(
    tmp_path, monkeypatch, complete, exit_code, correct_dll, test_name, error,
):
    setup, _ = _project(tmp_path)
    _, _, dll = _receipt(setup)
    backend = unreal_run.Backend(setup, tmp_path)
    backend._baseline_tests = ('Test',)
    report = BatchProgress(-1, (Trial(1, 0, 1, 0, (test_name,)),), complete,
                           str(dll if correct_dll else tmp_path / 'other.dll'))
    monkeypatch.setattr(unreal_run, 'run_batch', lambda *args, **kwargs: BatchResult(report, exit_code, False))
    with pytest.raises(unreal_run.UnrealRunError, match=error):
        backend.tests(1, dll, {setup.source: SOURCE})


def test_old_kill_is_not_reused_when_filter_changes(tmp_path, monkeypatch):
    setup, sites = _project(tmp_path)
    seen = []

    def execute(settings, source, selected, **kwargs):
        assert source == SOURCE and selected == sites[:1]
        seen.append(settings.test_filter)
        status = 'killed' if settings.test_filter == 'Test' else 'survived'
        return unreal_run.Outcome({selected[0].mutation_id: status})

    monkeypatch.setattr(unreal_run, 'execute', execute)
    for config, verdict in ((setup, 'killed'), (replace(setup, test_filter='OtherTest'), 'survived')):
        result = engine.mutate_unreal_file(config, tmp_path, covered_lines=None, ignore_coverage=True,
                                           lines={sites[0].line}, verbose=False)
        assert result.statuses[sites[0].mutation_id] == verdict
        assert sites[1].mutation_id not in engine.load_history(tmp_path, 'Source/Demo/Demo.cpp').outcomes
    assert seen == ['Test', 'OtherTest']
