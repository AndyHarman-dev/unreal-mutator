"""Schema selection, rendering and the real compiler comparison used by the spike."""

import os
import shutil
import subprocess
from dataclasses import replace

import pytest

from mutator.cpp_schema import HEADER_NAME, build_schema, schema_header
from mutator.cpp_sites import expression_sites


def _sites(source: bytes, path: str):
    return [entry.site for entry in expression_sites(source.decode("utf-8"), path)]


def test_uses_complete_expressions_preserves_crlf_and_assigns_ids_in_selection_order():
    path = "fixture.cpp"
    source = '// café\r\nint choose(int x) { if (x < 1) return x+-x; return 0; }\r\n'.encode()
    sites = _sites(source, path)
    selected = [next(site for site in sites if site.original == token) for token in ('0', '+', '<', 'x < 1')]
    result = build_schema(source, path, selected, first_id=20)
    assert [a.id for a in result.activations] == [20, 21, 22, 23]
    assert not result.excluded
    text = result.source.decode()
    assert text.startswith('// café\r\n')
    assert text.count('\n') == text.count('\r\n') == 2
    assert 'UBMUT_CHECK((0), (1)), UBMUT_ON(20) ? (1) : (0)' in text
    assert 'UBMUT_CHECK((x+-x), (x - -x)), UBMUT_ON(21) ? (x - -x) : (x+-x)' in text
    assert '(UBMUT_ON(22) ? static_cast<bool>((x  <=  1))' in text
    assert '(UBMUT_ON(23) ? static_cast<bool>((!(x < 1))) : static_cast<bool>((x < 1)))' in text
    assert source.endswith(b'return 0; }\r\n')


def test_stale_and_multiline_sites_do_not_patch_source():
    path = "fixture.cpp"
    source = b'int f(int x) { return x\n    < 4; }\n'
    (site,) = _sites(source, path)
    stale = replace_like(site, original='>')
    result = build_schema(source, path, [site, stale])
    assert result.source == source
    assert result.activations == ()
    assert [item.reason for item in result.excluded] == [
        "multi-line expression; keep source line numbers intact",
        "not an eligible expression in the current source",
    ]


def replace_like(site, *, original):
    from mutator.model import Site

    bound = Site('fixture.cpp', 'fixture', 'defn/f', 'f', site.line, site.start, site.end,
                 site.original, site.mutant, site.category, '', site.anchor_line)
    return replace(bound, original=original)


def test_cpp_conditions_are_expressions_and_switch_labels_stay_constant():
    path = "fixture.cpp"
    source = b'''int f(int *p, int x) {
        if (int *q = p) return *q;
        do { --x; } while (x > 0);
        if constexpr (1 == 1) return 1;
        switch (x) { case 1 + 1: return 0; }
        return x;
    }'''
    sites = _sites(source, path)
    assert [site.original for site in sites if site.category == 'conditional'] == ['x > 0']
    assert not any(site.line == 4 or site.original == '+' for site in sites)
    assert build_schema(source, path, sites).source.count(b'UBMUT_ON(') == len(sites)


@pytest.mark.skipif(not (shutil.which('cl') if os.name == 'nt' else shutil.which('c++')), reason='C++ compiler not on PATH')
def test_compiled_schema_matches_an_unmutated_and_naive_build(tmp_path):
    source = b'''#include <cstdlib>
int active = 0;
#define UBMUT_ON(id) (active == (id))
#include "UBMutatorSchema.h"
int calls = 0;
int observe(int x) { ++calls; return x; }
int f(int x) {
    if (observe(x) < 1) return 7;
    do { --x; if (x < -3) break; } while (observe(x) > 2);
    if (int *p = &x) return *p + 1;
    return 99;
}
int main(int argc, char **argv) {
    active = std::atoi(argv[1]);
    const int value = f(std::atoi(argv[2]));
    return 10 * value + calls;
}
'''
    path = 'fixture.cpp'
    sites = _sites(source, path)
    selected = [site for site in sites if site.line in (7, 8, 9)]
    schema = build_schema(source, path, selected)
    assert not schema.excluded
    assert len(schema.activations) >= 7
    original_exe = _compile(tmp_path, 'original', source)
    schema_exe = _compile(tmp_path, 'schema', schema.source)
    for value in (0, 1, 4):
        assert _run(schema_exe, 0, value) == _run(original_exe, 0, value)
    for activation in schema.activations:
        site = activation.site
        mutated = source[:site.start] + site.mutant.encode() + source[site.end:]
        naive_exe = _compile(tmp_path, f'naive{activation.id}', mutated)
        # 0 and 1 exercise the < / <= boundary; a larger value reaches the loop.
        for value in (0, 1, 4):
            assert _run(schema_exe, activation.id, value) == _run(naive_exe, 0, value)


def _compile_result(root, name, source):
    src = root / f'{name}.cpp'
    exe = root / f'{name}.exe'
    src.write_bytes(source)
    if os.name == 'nt':
        args = ['cl', '/nologo', '/std:c++20', '/EHsc', str(src), f'/Fe:{exe}']
    else:
        args = ['c++', '-std=c++20', str(src), '-o', str(exe)]
    (root / HEADER_NAME).write_bytes(schema_header())
    run = subprocess.run(args, cwd=root, capture_output=True, text=True, errors='replace', timeout=60)
    return run, exe


def _compile(root, name, source):
    result, exe = _compile_result(root, name, source)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return exe


@pytest.mark.skipif(not (shutil.which('cl') if os.name == 'nt' else shutil.which('c++')), reason='C++ compiler not on PATH')
def test_a_variant_with_a_different_type_fails_the_schema_build(tmp_path):
    source = b'''#define UBMUT_ON(id) false
#include "UBMutatorSchema.h"
int f(int x) { return !x; }
int main() { return f(0); }
'''
    (site,) = [site for site in _sites(source, 'fixture.cpp') if site.original == '!']
    schema = build_schema(source, 'fixture.cpp', [site])
    _compile(tmp_path, 'original', source)
    _compile(tmp_path, 'naive', source[:site.start] + source[site.end:])
    result, _ = _compile_result(tmp_path, 'schema', schema.source)
    assert result.returncode != 0
    assert 'SameType' in result.stdout + result.stderr


def _run(exe, mutant_id, value):
    return subprocess.run([str(exe), str(mutant_id), str(value)], timeout=5).returncode
