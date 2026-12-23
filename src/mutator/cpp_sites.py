"""C++ mutation sites and the complete expressions needed to switch them at runtime."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mutator.crapper_link import ensure_crapper
from mutator.sites import RawSite, _add, _BINARY, _BOOLEANS, _category, _flip01, _text


@dataclass(frozen=True)
class ExpressionSite:
    site: RawSite
    start: int
    end: int
    condition: bool


_SKIP = frozenset({
    "array_declarator", "attribute_declaration", "enumerator", "field_declaration_list",
    "noexcept", "optional_parameter_declaration", "requires_clause", "requires_expression",
    "sizeof_expression", "alignof_expression", "decltype", "static_assert_declaration",
    "template_argument_list", "template_parameter_list",
})
_UE_MACROS = re.compile(
    r"(?:check|verify)(?:f|Slow|fSlow|Code|NoEntry|NoReentry|NoRecursion)?"
    r"|ensure(?:Msgf|Always|AlwaysMsgf)?|unimplemented"
    r"|UE_C?V?LOG[A-Z_]*|(?:QUICK_)?SCOPE_CYCLE_COUNTER"
    r"|TRACE_CPUPROFILER_EVENT_SCOPE[A-Z_]*|CSV_SCOPED_[A-Z_]+"
    r"|TEXT|UTF8TEXT|UTF16TEXT|WIDETEXT|UPROPERTY|LOCTEXT|NSLOCTEXT|meta"
)


def _constant_context(node) -> bool:
    return any(
        child.type in {"constexpr", "consteval", "constinit"}
        or any(leaf.type in {"constexpr", "consteval", "constinit"} for leaf in child.children)
        for child in node.children
        if child.type in {"type_qualifier", "constexpr", "consteval", "constinit"}
    )


def _is_ue_macro(node, data: bytes) -> bool:
    if node.type != "call_expression":
        return False
    callee = node.child_by_field_name("function")
    return callee is not None and callee.type == "identifier" and bool(
        _UE_MACROS.fullmatch(_text(data, callee))
    )


def _skip(node, data: bytes, unreal: bool) -> bool:
    if node.type in _SKIP or node.type.startswith("preproc_"):
        return True
    if node.type in {"declaration", "function_definition", "if_statement"} and _constant_context(node):
        return True
    return unreal and _is_ue_macro(node, data)


def _body_nodes(root):
    # Don't descend into a broken definition or treat its local classes as top-level functions.
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            body = node.child_by_field_name("body")
            if body is not None and not node.has_error and not _constant_context(node):
                yield body
            continue
        stack.extend(reversed(node.named_children))


def _condition(node):
    if node.type not in {"if_statement", "while_statement", "for_statement", "do_statement"}:
        return None
    field = node.child_by_field_name("condition")
    if field is None:
        return None
    if field.type == "condition_clause":
        field = field.child_by_field_name("value")
    if field is None or field.type == "declaration":
        return None
    if node.type == "do_statement":
        # The parentheses belong to the statement. Inserting `!` before them is invalid.
        values = [child for child in field.named_children if child.type != "comment"]
        return values[0] if len(values) == 1 else None
    return field


def _append(result, node, expression, data, mutant, category):
    raw: list[RawSite] = []
    _add(raw, node, _text(data, node), mutant, category)
    if raw:
        result.append(ExpressionSite(raw[0], expression.start_byte, expression.end_byte, category == "conditional"))


def _operator(node, data, result):
    op = node.child_by_field_name("operator")
    if op is None:
        return
    token = _text(data, op)
    if node.type == "unary_expression":
        if token in {"!", "-"}:
            _append(result, op, node, data, "", "unary")
    elif token in _BINARY:
        _append(result, op, node, data, _BINARY[token], _category(token))


def _emit(node, data, result):
    if node.type in {"binary_expression", "unary_expression"}:
        _operator(node, data, result)
    elif node.type in {"true", "false"}:
        _append(result, node, node, data, _BOOLEANS[node.type], "boolean")
    elif node.type == "number_literal" and (token := _text(data, node)) in {"0", "1"}:
        _append(result, node, node, data, _flip01(token), "constant")
    condition = _condition(node)
    if condition is not None:
        _append(result, condition, condition, data, f"!({_text(data, condition)})", "conditional")


def _walk(body, data, unreal, result):
    stack = [body]
    while stack:
        node = stack.pop()
        if _skip(node, data, unreal):
            continue
        _emit(node, data, result)
        label = node.child_by_field_name("value") if node.type == "case_statement" else None
        stack.extend(child for child in reversed(node.named_children) if child != label)


def _untouched(candidate: ExpressionSite, original: bytes, parsed) -> bool:
    start, end = candidate.start, candidate.end
    return original[start:end] == parsed.data[start:end] and not any(
        span.start_byte < end and start < span.end_byte for span in parsed.rewrites
    )


def expression_sites(source: str, path: str) -> list[ExpressionSite]:
    """Use only clean definitions in the full parse, never a synthetic #if branch."""

    crapper = ensure_crapper()
    if crapper.unreal.has_generated_banner(source):
        return []
    parsed = crapper.languages.cpp.parse_file(source, path)
    candidates: list[ExpressionSite] = []
    for body in _body_nodes(parsed.tree.root_node):
        _walk(body, parsed.data, parsed.profile == "unreal", candidates)
    original = source.encode("utf-8")
    kept = [candidate for candidate in candidates if _untouched(candidate, original, parsed)]
    return sorted(kept, key=lambda item: (item.site.start, item.site.end))
