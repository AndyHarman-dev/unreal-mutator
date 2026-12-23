"""Pure C++ schema generation. No source, build, or project files are written."""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.resources import files
from typing import Iterable, Protocol

from mutator.cpp_sites import expression_sites


HEADER_NAME = "UBMutatorSchema.h"


def schema_header() -> bytes:
    return files("mutator").joinpath("resources", HEADER_NAME).read_bytes()


class Replacement(Protocol):
    @property
    def start(self) -> int: ...
    @property
    def end(self) -> int: ...
    @property
    def original(self) -> str: ...
    @property
    def mutant(self) -> str: ...


@dataclass(frozen=True)
class Activation:
    id: int
    site: Replacement


@dataclass(frozen=True)
class Excluded:
    site: Replacement
    reason: str


@dataclass(frozen=True)
class Schema:
    source: bytes
    activations: tuple[Activation, ...]
    excluded: tuple[Excluded, ...]


@dataclass
class _Expression:
    start: int
    end: int
    condition: bool = False
    variants: list[Activation] = field(default_factory=list)
    children: list[_Expression] = field(default_factory=list)


def _key(site: Replacement) -> tuple[int, int, str, str]:
    return site.start, site.end, site.original, site.mutant


def _group(source: bytes, path: str, selected: Iterable[Replacement], first_id: int):
    eligible = {_key(item.site): item for item in expression_sites(source.decode("utf-8"), path)}
    groups: dict[tuple[int, int], _Expression] = {}
    accepted: list[Activation] = []
    excluded: list[Excluded] = []
    seen: set[tuple[int, int, str, str]] = set()
    for site in selected:
        key = _key(site)
        if key in seen:
            raise ValueError(f"duplicate C++ site at byte {site.start}")
        seen.add(key)
        item = eligible.get(key)
        if item is None:
            excluded.append(Excluded(site, "not an eligible expression in the current source"))
            continue
        start, end = item.start, item.end
        expr = source[start:end]
        if b"\n" in expr or b"\r" in expr:
            excluded.append(Excluded(site, "multi-line expression; keep source line numbers intact"))
            continue
        if b"__COUNTER__" in expr:
            excluded.append(Excluded(site, "expression uses a compile-time counter"))
            continue
        group = groups.setdefault((start, end), _Expression(start, end))
        group.condition |= item.condition
        activation = Activation(first_id + len(accepted), site)
        group.variants.append(activation)
        accepted.append(activation)
    return groups.values(), tuple(accepted), tuple(excluded)


def _nest(groups: Iterable[_Expression], length: int) -> _Expression:
    root = _Expression(0, length)
    stack = [root]
    for group in sorted(groups, key=lambda group: (group.start, -group.end)):
        while stack[-1].end <= group.start:
            stack.pop()
        parent = stack[-1]
        if group.end > parent.end:
            raise ValueError("C++ schema expression ranges cross")
        parent.children.append(group)
        stack.append(group)
    return root


def _mutant(source: bytes, group: _Expression, site: Replacement) -> bytes:
    replacement = site.mutant.encode("utf-8")
    if (site.start, site.end) != (group.start, group.end):
        # `x+-y` with a mutated `+` must be `x - -y`, not `x--y`.
        replacement = b" " + replacement + b" "
    return source[group.start:site.start] + replacement + source[site.end:group.end]


def _arm(expr: bytes, condition: bool) -> bytes:
    return (b"static_cast<bool>(" if condition else b"") + b"(" + expr + b")" + (b")" if condition else b"")


def _wrap_group(source: bytes, group: _Expression, baseline: bytes) -> bytes:
    if not group.variants:
        return baseline
    # An outer variant uses the original bytes with just its edit. Inner
    # switches only appear in the baseline arm, so no combination is emitted.
    pieces = []
    for activation in group.variants:
        mutant = _mutant(source, group, activation.site)
        pieces.append(b"(")
        if not group.condition:
            pieces.extend((b"UBMUT_CHECK((", source[group.start:group.end], b"), (", mutant, b")), "))
        pieces.append(f"UBMUT_ON({activation.id}) ? ".encode("ascii"))
        pieces.append(_arm(mutant, group.condition))
        pieces.append(b" : ")
    pieces.extend((_arm(baseline, group.condition), b")" * len(group.variants)))
    return b"".join(pieces)


def _render(source: bytes, root: _Expression) -> bytes:
    stack = [(root, False)]
    rendered: dict[int, bytes] = {}
    while stack:
        group, ready = stack.pop()
        if not ready:
            stack.append((group, True))
            stack.extend((child, False) for child in reversed(group.children))
            continue
        cursor = group.start
        pieces = []
        for child in group.children:
            pieces.extend((source[cursor:child.start], rendered.pop(id(child))))
            cursor = child.end
        pieces.append(source[cursor:group.end])
        rendered[id(group)] = _wrap_group(source, group, b"".join(pieces))
    return rendered[id(root)]


def build_schema(source: bytes, path: str, selected: Iterable[Replacement], *, first_id: int = 1) -> Schema:
    """Instrument selected replacements. ID 0 is the unmutated baseline.

    Pass the original bytes (not text with translated newlines). The caller
    must force-include the schema header and validate the compiled baseline
    before running mutants. A compile error is not evidence of a test kill.
    """
    if first_id < 1:
        raise ValueError("C++ mutant IDs start at 1")
    groups, accepted, excluded = _group(source, path, selected, first_id)
    return Schema(_render(source, _nest(groups, len(source))), accepted, excluded)
