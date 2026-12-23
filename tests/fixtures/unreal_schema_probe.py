"""Opt-in UE installed-build probe. Run with PYTHONPATH=src on Windows.

Usage: python tests/fixtures/unreal_schema_probe.py <engine-root> <new-scratch-project-dir> --cli naive
The scorable mode tests a cached value, an unexercised mutant and a compile
rejection in a scratch project. --cli baseline-failure checks the failure path.
Without --cli, run the experimental schema probe (not a gate).
"""

import argparse
from importlib.resources import files
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

from mutator.cpp_schema import HEADER_NAME, build_schema, schema_header
from mutator.cpp_sites import expression_sites
from mutator.crapper_link import ensure_crapper
from mutator.unreal_batch import run_batch

FILTER = 'UBMutator.Probe.Boundary'
MODULE_SOURCE = b'''#include "SchemaProbe.h"
#include "Modules/ModuleManager.h"

bool BelowLimit(int Value) { return Value < 3; }
bool Unexercised(int Value) { return Value < 4; }
IMPLEMENT_PRIMARY_GAME_MODULE(FDefaultGameModuleImpl, SchemaProbe, "SchemaProbe");
'''
TEST_SOURCE = '''#include "SchemaProbe.h"
#include "HAL/IConsoleManager.h"
#include "Misc/AutomationTest.h"
#include "Misc/CommandLine.h"
#include "Misc/Parse.h"
#include "Modules/ModuleManager.h"

IMPLEMENT_MODULE(FDefaultModuleImpl, SchemaProbeTests);

#if WITH_DEV_AUTOMATION_TESTS
IMPLEMENT_SIMPLE_AUTOMATION_TEST(FBoundary, "UBMutator.Probe.Boundary",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FBoundary::RunTest(const FString& Parameters)
{
    int32 Id = 0;
    IConsoleVariable* Standalone = nullptr;
    if (FParse::Value(FCommandLine::Get(), TEXT("SchemaProbeId="), Id))
    {
        Standalone = IConsoleManager::Get().RegisterConsoleVariable(TEXT("ubmut.Active"), Id, TEXT("Probe selector"));
    }
    TestFalse(TEXT("The boundary is not below the limit"), BelowLimit(3));
    if (Standalone)
    {
        IConsoleManager::Get().UnregisterConsoleObject(Standalone, false);
    }
    return true;
}
#endif
'''


def _write(root, relative, data):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def _module(root, name, dependencies, force_include=False):
    modules = ', '.join(f'"{module}"' for module in dependencies)
    include = (f'ForceIncludeFiles.Add(System.IO.Path.Combine(ModuleDirectory, "Private", "{HEADER_NAME}"));'
               if force_include else '')
    _write(root, f'Source/{name}/{name}.Build.cs', f'''using UnrealBuildTool;
public class {name} : ModuleRules
{{
    public {name}(ReadOnlyTargetRules Target) : base(Target)
    {{
        PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;
        PrivateDependencyModuleNames.AddRange(new[] {{ {modules} }});
        {include}
    }}
}}
''')


def _project(root, batch, *, raw=False):
    root.mkdir(exist_ok=False)
    descriptor = {
        'FileVersion': 3,
        'EngineAssociation': '5.8',
        'Modules': [
            {'Name': 'SchemaProbe', 'Type': 'Runtime', 'LoadingPhase': 'Default'},
            {'Name': 'SchemaProbeTests', 'Type': 'Editor', 'LoadingPhase': 'PostEngineInit'},
        ],
    }
    if batch:
        name = 'UBMutatorRunner'
        descriptor['Plugins'] = [{'Name': name, 'Enabled': True}]
        shutil.copytree(files('mutator').joinpath('resources', name), root / 'Plugins' / name)
    project = _write(root, 'SchemaProbe.uproject', json.dumps(descriptor))
    _write(root, 'Source/SchemaProbeEditor.Target.cs', '''using UnrealBuildTool;
public class SchemaProbeEditorTarget : TargetRules
{
    public SchemaProbeEditorTarget(TargetInfo Target) : base(Target)
    {
        Type = TargetType.Editor;
        DefaultBuildSettings = BuildSettingsVersion.Latest;
        IncludeOrderVersion = EngineIncludeOrderVersion.Latest;
        ExtraModuleNames.AddRange(new[] { "SchemaProbe", "SchemaProbeTests" });
    }
}
''')
    _module(root, 'SchemaProbe', ['Core', 'CoreUObject', 'Engine'], force_include=not raw)
    _module(root, 'SchemaProbeTests', ['Core', 'CoreUObject', 'Engine', 'SchemaProbe'])
    _write(root, 'Source/SchemaProbe/Public/SchemaProbe.h', '#pragma once\nSCHEMAPROBE_API bool BelowLimit(int Value);\n')
    path = _write(root, 'Source/SchemaProbe/Private/SchemaProbe.cpp', MODULE_SOURCE)
    if not raw:
        _write(root, f'Source/SchemaProbe/Private/{HEADER_NAME}', schema_header())
        sites = expression_sites(MODULE_SOURCE.decode(), str(path))
        schema = build_schema(MODULE_SOURCE, str(path), [item.site for item in sites if item.site.original == '<'])
        if len(schema.activations) != 2 or schema.excluded:
            raise RuntimeError(f'Unexpected schema: {schema.activations}, {schema.excluded}')
        path.write_bytes(schema.source)
    _write(root, 'Source/SchemaProbeTests/Private/SchemaProbeTests.cpp', TEST_SOURCE)
    return project


def _build(engine, project):
    build = engine / 'Engine/Build/BatchFiles/Build.bat'
    command = f'call "{build}" SchemaProbeEditor Win64 Development -Project="{project}" -WaitMutex -NoHotReloadFromIDE'
    log = project.parent / 'build.txt'
    with log.open('wb') as output:
        result = subprocess.run(command, shell=True, cwd=project.parent, stdout=output, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f'Probe build failed with exit {result.returncode}; see {log}')


def _run(engine, project, mutant_id, expected):
    from crapper.unreal_coverage import Setup, editor_command, read_results

    editor = engine / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe'
    setup = Setup(project, editor, Path(), [], FILTER, True, 180)
    report = project.parent / f'results-{mutant_id}'
    log = project.parent / f'editor-{mutant_id}.log'
    commands = editor_command(setup, FILTER, report, log)
    commands.extend((f'-SchemaProbeId={mutant_id}', '-NoSplash', '-NoLiveCoding'))
    start = time.monotonic()
    subprocess.run(' '.join(commands), cwd=project.parent, timeout=180, check=False)
    result = read_results(report)
    print(f'id {mutant_id}: {result} ({time.monotonic() - start:.1f}s)', flush=True)
    if result is None or (result.succeeded, result.failed, result.not_run) != expected:
        raise RuntimeError(f'Unexpected Automation report; see {log}')


def _run_batch(engine, project):
    editor = engine / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe'
    log = project.parent / 'batch-editor.log'
    report = project.parent / 'batch.json'
    command = (
        f'"{editor}" "{project}" -ExecCmds="UBMut.Run 0+1+2 {FILTER}" -UBMutReport="{report}" '
        f'-abslog="{log}" -unattended -nullrhi -nosplash -nosound -NoP4 -NoLiveCoding'
    )
    start = time.monotonic()
    result = run_batch(command, project.parent, report, project.parent / 'batch-console.txt',
                       (0, 1, 2), startup_timeout=160, mutant_timeout=90)
    print(f'Batch: {result} ({time.monotonic() - start:.1f}s)', flush=True)
    trials = result.progress.results
    if (result.timed_out or result.exit_code or not result.progress.complete
        or [trial.verdict for trial in trials] != ['passed', 'killed', 'survived']
        or any(trial.tests != (FILTER,) for trial in trials)):
        raise RuntimeError(f'Unexpected batch report; see {log}')


def _cli_probe(engine, project, mode):
    root = project.parent
    rel = 'Source/SchemaProbe/Private/SchemaProbe.cpp'
    # The boundary result is computed only once per process; an in-process
    # schema batch could let the mutation survive using the baseline's value.
    source = MODULE_SOURCE.replace(b'return Value < 3;', b'static const bool Cached = Value < 3; return Cached;')
    source += b'''struct FNegationOnly {};
static bool operator!(FNegationOnly) { return {}; }
bool NotConvertible(FNegationOnly Value) { return !Value; }
'''
    _write(root, rel, source)
    tests = TEST_SOURCE.replace('    int32 Id = 0;', '''    static int32 Runs = 0;
    TestEqual(TEXT("Fresh editor process"), ++Runs, 1);
    int32 Id = 0;''')
    if mode == 'baseline-failure':
        tests = tests.replace('    return true;', '    AddError(TEXT("Intentional baseline failure"));\n    return true;')
    _write(root, 'Source/SchemaProbeTests/Private/SchemaProbeTests.cpp', tests)
    expected = {path: path.read_bytes() for path in (project, root / rel, root / 'Source/SchemaProbe/SchemaProbe.Build.cs')}
    _write(root, '.ubmode/unreal.toml', f'[project]\nengine = {json.dumps(engine.as_posix())}\n')
    command = [sys.executable, '-m', 'mutator', '--root', str(root), '--unreal-target', 'SchemaProbeEditor',
               '--test-filter', FILTER, '--no-coverage', rel]
    start = time.monotonic()
    result = subprocess.run(command, capture_output=True, text=True, errors='replace')
    _write(root, 'cli-out.txt', result.stdout)
    _write(root, 'cli-err.txt', result.stderr)
    print(result.stderr, end='')
    print(result.stdout, end='')
    print(f'CLI {mode}: {time.monotonic() - start:.1f}s (exit {result.returncode})')
    marked = [line.split()[0] for line in result.stdout.splitlines() if line.startswith(('KILLED', 'SURVIVED'))]
    snapshots = list((root / '.metrics/mutate').glob('*.edn'))
    reports = sorted((root / 'target').glob('ubmut-*/editor-*/batch.json'))
    if mode == 'baseline-failure':
        if result.returncode != 2 or marked or snapshots or len(reports) != 1 or 'baseline failed' not in result.stderr:
            raise RuntimeError('failed baseline did not block scoring')
    else:
        if result.returncode != 3 or marked != ['KILLED', 'SURVIVED'] or not snapshots:
            raise RuntimeError(f'unexpected CLI result: {marked}')
        if result.stderr.count('EXCLUDED ') != 1:
            raise RuntimeError('the compiler-rejected physical variant was not excluded')
        payloads = [json.loads(path.read_text(encoding='utf-8-sig')) for path in reports]
        if (len(payloads) != 3 or any(not report['complete'] or not report['module'] for report in payloads)
                or [report['results'][0]['id'] for report in payloads] != [0, 1, 1]):
            raise RuntimeError('expected one terminal report per isolated baseline and compilable mutation')
    if any(path.read_bytes() != content for path, content in expected.items()):
        raise RuntimeError('source, rules, or project descriptor was not restored')
    if (root / 'target/ubmut-pending.json').exists():
        raise RuntimeError('clean rebuild did not clear the pending marker')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('engine', type=Path)
    parser.add_argument('scratch', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--batch', action='store_true')
    mode.add_argument('--cli', choices=('naive', 'baseline-failure'))
    args = parser.parse_args()
    ensure_crapper()
    project = _project(args.scratch.resolve(), args.batch, raw=bool(args.cli))
    engine = args.engine.resolve()
    if args.cli:
        _cli_probe(engine, project, args.cli)
        return
    started = time.monotonic()
    _build(engine, project)
    print(f'Build: {time.monotonic() - started:.1f}s', flush=True)
    if args.batch:
        _run_batch(engine, project)
    else:
        _run(engine, project, 0, (1, 0, 0))
        _run(engine, project, 1, (0, 1, 0))
        _run(engine, project, 2, (1, 0, 0))


if __name__ == '__main__':
    main()
