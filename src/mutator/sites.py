"""Find mutation sites.

Clojure follows clj-mutate's symbol rules. Go follows mutate4go, including
one-way `*` to `/`. Java follows mutate4java. TypeScript, Rust, Python, and
Swift use the same decisions as Java, spelled in that language. TypeScript
also mutates `??` to `||` and `?.` to `.` (removed on a call or index).
Swift mutates `??` to `||` and wraps a boolean condition of `if`, `guard`,
`while`, or `repeat-while` in `!()`. JavaScript files use the TypeScript
rules.

C++ uses the same operator set, with `nullptr` left alone, and wraps the
condition of `if`, `while`, `for`, and `do`-`while` in `!()`. The sites come
from crapper's C++ parse (macro rewrite, `#if` fallback), so a span always
points at real text: a site inside a rewritten macro's arguments is skipped,
because a mutation there never reaches a compiled expression. See
`cpp_sites` for the excluded contexts.
"""

from __future__ import annotations

from mutator.crapper_link import ensure_crapper

_BINARY = {
    "+": "-",
    "-": "+",
    "*": "/",
    "/": "*",
    ">": ">=",
    ">=": ">",
    "<": "<=",
    "<=": "<",
    "==": "!=",
    "!=": "==",
    "===": "!==",
    "!==": "===",
    "&&": "||",
    "||": "&&",
    "??": "||",
    "and": "or",
    "or": "and",
}

_BINARY_PARENTS = {
    "binary_expression",
    "binary_operator",
    "comparison_operator",
    "boolean_operator",
    "additive_expression",
    "multiplicative_expression",
    "comparison_expression",
    "equality_expression",
    "infix_expression",
    "conjunction_expression",
    "disjunction_expression",
    "nil_coalescing_expression",
}

_UNARY_PARENTS = {"unary_expression", "unary_operator", "not_operator", "prefix_expression"}

# Boolean conditions. A `let` binding is not one of them. `repeat-while` puts
# the condition after the body; the others put it before.
_SWIFT_CONDITIONS = {
    "if_statement",
    "guard_statement",
    "while_statement",
    "repeat_while_statement",
}
_SWIFT_SKIP = {
    "if",
    "else",
    "guard",
    "while",
    "repeat",
    "{",
    "}",
    "statements",
    "if_statement",
    "comment",
}

_BOOLEANS = {"true": "false", "false": "true", "True": "False", "False": "True"}

_NUMBERS = {
    "decimal_integer_literal",
    "integer_literal",
    "int_literal",
    "integer",
    "number",
    "num_lit",
}

_CLOJURE_HEAD = {
    "+": ("-", "arithmetic"),
    "-": ("+", "arithmetic"),
    "*": ("/", "arithmetic"),
    "inc": ("dec", "arithmetic"),
    "dec": ("inc", "arithmetic"),
    ">": (">=", "comparison"),
    ">=": (">", "comparison"),
    "<": ("<=", "comparison"),
    "<=": ("<", "comparison"),
    "=": ("not=", "equality"),
    "not=": ("=", "equality"),
    "if": ("if-not", "conditional"),
    "if-not": ("if", "conditional"),
    "when": ("when-not", "conditional"),
    "when-not": ("when", "conditional"),
    "and": ("or", "logical"),
    "or": ("and", "logical"),
    "double": ("int", "coercion"),
    "int": ("double", "coercion"),
    "first": ("second", "seq"),
    "second": ("first", "seq"),
    "filter": ("remove", "seq"),
    "remove": ("filter", "seq"),
    "take": ("drop", "seq"),
    "drop": ("take", "seq"),
    "rest": ("next", "seq"),
    "next": ("rest", "seq"),
    "every?": ("some", "seq"),
    "some": ("every?", "seq"),
    "min": ("max", "numeric"),
    "max": ("min", "numeric"),
    "pos?": ("neg?", "predicate"),
    "neg?": ("pos?", "predicate"),
    "even?": ("odd?", "predicate"),
    "odd?": ("even?", "predicate"),
    "nil?": ("some?", "predicate"),
    "some?": ("nil?", "predicate"),
}


class RawSite:
    def __init__(
        self, line: int, start: int, end: int, original: str, mutant: str, category: str, anchor_line: int
    ):
        self.line = line
        # The line its statement starts on. LCOV marks only that line of a multi-line statement.
        self.anchor_line = anchor_line or line
        self.start = start
        self.end = end
        self.original = original
        self.mutant = mutant
        self.category = category


def _grammar(language: str, path: str) -> str:
    if language == "typescript":
        if path.endswith(".tsx"):
            return "tsx"
        if path.endswith((".js", ".jsx", ".mjs", ".cjs")):
            return "javascript"
        return "typescript"
    if language == "go":
        return "go"
    return language


def _text(data: bytes, node) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8")


def _category(token: str) -> str:
    if token in {"+", "-", "*", "/"}:
        return "arithmetic"
    if token in {">", ">=", "<", "<="}:
        return "comparison"
    if token in {"==", "!=", "===", "!=="}:
        return "equality"
    if token in {"&&", "||", "??", "and", "or"}:
        return "logical"
    return "arithmetic"


def _binary_mutant(language: str, token: str) -> str | None:
    if language == "go" and token == "/":
        return None
    if token == "??" and language not in {"typescript", "swift"}:
        return None
    return _BINARY.get(token)


def _optional_mutant(node) -> str | None:
    """`a?.b` becomes `a.b`. A call or index drops `?.`, so `a?.()` becomes `a()`."""

    parent = node.parent
    if parent is None:
        return None
    host = parent.parent if parent.type == "optional_chain" else parent
    if host is None:
        return None
    if host.type == "member_expression":
        return "."
    if host.type in {"call_expression", "subscript_expression"}:
        return ""
    return None


def _add(found: list[RawSite], node, original: str, mutant: str, category: str) -> None:
    if mutant == original:
        return
    found.append(
        RawSite(
            line=node.start_point[0] + 1,
            start=node.start_byte,
            end=node.end_byte,
            original=original,
            mutant=mutant,
            category=category,
            anchor_line=_statement_line(node),
        )
    )


def _is_statement(node_type: str) -> bool:
    return node_type.endswith("_statement") or node_type.endswith("_declaration")


def _statement_line(node) -> int:
    current = node.parent
    while current is not None:
        if _is_statement(current.type):
            return current.start_point[0] + 1
        current = current.parent
    return node.start_point[0] + 1


# A literal in a TypeScript type, such as `{ ok: true }` in a return type, never runs.
_TYPE_NODES = {
    "type_annotation",
    "type_alias_declaration",
    "interface_declaration",
    "type_arguments",
    "type_parameters",
    "literal_type",
}


def _in_type(node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in _TYPE_NODES:
            return True
        current = current.parent
    return False


def _clojure_head(node, data: bytes) -> str | None:
    for child in node.children:
        if child.type == "sym_lit":
            return _text(data, child)
    return None


def _is_head(node) -> bool:
    parent = node.parent
    if parent is None or parent.type != "list_lit":
        return False
    # The symbol is one of these children, so this loop returns.
    for child in parent.children:
        if child.type == "sym_lit":
            return child.id == node.id


def _clojure_skipped(node, data: bytes) -> bool:
    current = node
    while current is not None:
        if any(part in current.type for part in ("comment", "quot", "string", "str_lit", "char_lit")):
            return True
        if current.type == "list_lit":
            head = _clojure_head(current, data)
            if head in {"comment", "quote"}:
                return True
        current = current.parent
    return False


def _clojure_text(node, data: bytes) -> str:
    if node.type in {"sym_lit", "bool_lit", "num_lit"}:
        return _text(data, node)
    return ""


def _flip01(text: str) -> str:
    if text == "0":
        return "1"
    return "0"


def _clojure_node(node, data: bytes, found: list[RawSite]) -> None:
    if _clojure_skipped(node, data):
        return
    text = _clojure_text(node, data)
    if node.type == "sym_lit" and _is_head(node) and text in _CLOJURE_HEAD:
        mutant, category = _CLOJURE_HEAD[text]
        _add(found, node, text, mutant, category)
        return
    if node.type == "bool_lit" and text in _BOOLEANS:
        _add(found, node, text, _BOOLEANS[text], "boolean")
        return
    if node.type == "num_lit" and text in {"0", "1"}:
        _add(found, node, text, _flip01(text), "constant")


def _visit_clojure(node, data: bytes, found: list[RawSite]) -> None:
    # An explicit stack: a 1,200-deep form must not raise RecursionError.
    stack = [node]
    while stack:
        current = stack.pop()
        _clojure_node(current, data, found)
        stack.extend(reversed(current.children))


def _parent_type(node) -> str:
    if node.parent is None:
        return ""
    return node.parent.type


def _visit_binary(node, token: str, parent: str, language: str, found: list[RawSite]) -> None:
    if parent not in _BINARY_PARENTS:
        return
    mutant = _binary_mutant(language, token)
    if mutant is not None:
        _add(found, node, token, mutant, _category(token))


def _visit_optional(node, token: str, language: str, found: list[RawSite]) -> None:
    if language != "typescript" or token != "?.":
        return
    optional = _optional_mutant(node)
    if optional is not None:
        _add(found, node, "?.", optional, "optional")


def _visit_not(node, token: str, parent: str, found: list[RawSite]) -> None:
    if token in {"!", "not"} and parent in _UNARY_PARENTS | {"comparison_operator"}:
        _add(found, node, token, "", "unary")


def _visit_negation(node, token: str, parent: str, found: list[RawSite]) -> None:
    if token == "-" and parent in _UNARY_PARENTS:
        _add(found, node, token, "", "unary")


def _visit_boolean_token(node, token: str, found: list[RawSite]) -> None:
    if node.type in {"true", "false"} and token in _BOOLEANS:
        _add(found, node, token, _BOOLEANS[token], "boolean")


def _visit_constant(node, token: str, found: list[RawSite]) -> None:
    if node.type in _NUMBERS and token in {"0", "1"}:
        _add(found, node, token, _flip01(token), "constant")


def _visit_bool_lit(node, data: bytes, found: list[RawSite]) -> None:
    if node.type != "bool_lit":
        return
    text = _text(data, node)
    if text in _BOOLEANS:
        _add(found, node, text, _BOOLEANS[text], "boolean")


def _visit_leaf(node, data: bytes, language: str, found: list[RawSite]) -> None:
    # A literal sits inside the same expression as an operator, so these
    # checks are independent. `0` is a child of `a > 0`, not an operator.
    token = _text(data, node)
    parent = _parent_type(node)
    _visit_binary(node, token, parent, language, found)
    _visit_optional(node, token, language, found)
    _visit_not(node, token, parent, found)
    _visit_negation(node, token, parent, found)
    _visit_boolean_token(node, token, found)
    _visit_constant(node, token, found)


def _ends_swift_conditions(node, child) -> bool:
    if node.type == "repeat_while_statement":
        return False
    return child.type in {"{", "statements"}


def _swift_conditions(node):
    if node.type not in _SWIFT_CONDITIONS:
        return []
    found = []
    binding = False
    for child in node.children:
        if _ends_swift_conditions(node, child):
            break
        if child.type == ",":
            binding = False
            continue
        if child.type in _SWIFT_SKIP:
            continue
        if child.type == "value_binding_pattern":
            binding = True
            continue
        if binding:
            continue
        found.append(child)
    return found


def _negate_condition(node, data: bytes, found: list[RawSite]) -> None:
    original = _text(data, node)
    if not original.strip():
        return
    _add(found, node, original, f"!({original})", "conditional")


def _visit_swift_conditions(node, data: bytes, found: list[RawSite]) -> None:
    for condition in _swift_conditions(node):
        _negate_condition(condition, data, found)


def _visit_node(node, data: bytes, language: str, found: list[RawSite]) -> None:
    if language == "typescript" and _in_type(node):
        return
    if language == "swift":
        _visit_swift_conditions(node, data, found)
    if node.child_count == 0:
        _visit_leaf(node, data, language, found)
    else:
        _visit_bool_lit(node, data, found)


def _visit(node, data: bytes, language: str, found: list[RawSite]) -> None:
    # An explicit stack: a 1,200-term expression must not raise RecursionError.
    stack = [node]
    while stack:
        current = stack.pop()
        _visit_node(current, data, language, found)
        stack.extend(reversed(current.children))


# --- C++ ----------------------------------------------------------------------


_CPP_CONDITION_HOSTS = frozenset({"if_statement", "while_statement", "for_statement", "do_statement"})
# A mutation here is either uncompilable (a cheap fake kill) or not runtime
# behavior. Values compile into declarations and types; `static_assert` and
# `constexpr` fold at compile time; preprocessor lines are not code.
_CPP_EXCLUDED = frozenset(
    {
        "preproc_if",
        "preproc_ifdef",
        "preproc_else",
        "preproc_elif",
        "preproc_call",
        "static_assert_declaration",
        "array_declarator",
        "enumerator",
        "optional_parameter_declaration",
        "template_argument_list",
        "template_parameter_list",
    }
)
_CPP_STATEMENT_MACROS = frozenset(
    {
        "check",
        "checkf",
        "checkSlow",
        "checkfSlow",
        "checkCode",
        "verify",
        "verifyf",
        "verifySlow",
        "verifyfSlow",
        "ensure",
        "ensureMsgf",
        "ensureAlways",
        "ensureAlwaysMsgf",
        "UE_LOG",
        "UE_CLOG",
        "UE_VLOG",
        "SCOPE_CYCLE_COUNTER",
        "QUICK_SCOPE_CYCLE_COUNTER",
        "TRACE_CPUPROFILER_EVENT_SCOPE",
    }
)


def _cpp_in_excluded(node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in _CPP_EXCLUDED:
            return True
        if current.type == "case_statement" and node in current.children and _before_colon(current, node):
            return True
        current = current.parent
    return False


def _before_colon(case, node) -> bool:
    for child in case.children:
        if child.type == ":":
            return False
        if child.id == node.id:
            return True
    return False


def _cpp_in_constexpr(node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in ("declaration", "function_definition"):
            for child in current.children:
                if child.type == "type_qualifier":
                    text = " ".join(_qualifier_leaves(child))
                    if "constexpr" in text or "consteval" in text:
                        return True
        current = current.parent
    return False


def _qualifier_leaves(node):
    stack = [node]
    while stack:
        current = stack.pop()
        if current.child_count == 0:
            yield current.type
        stack.extend(reversed(current.children))


def _cpp_call_name(data: bytes, node) -> str | None:
    function = node.child_by_field_name("function")
    if function is None or function.type != "identifier":
        return None
    return data[function.start_byte : function.end_byte].decode("utf-8")


def _cpp_in_statement_macro(data: bytes, node) -> bool:
    """Inside the arguments of a check/ensure/verify/logging macro call."""

    current = node.parent
    while current is not None:
        if current.type == "argument_list":
            call = current.parent
            if call is not None and call.type == "call_expression":
                name = _cpp_call_name(data, call)
                if name is not None and name in _CPP_STATEMENT_MACROS:
                    return True
        current = current.parent
    return False


def _cpp_condition(node):
    """The expression a condition host tests: `condition_clause`'s value, a
    `do`-`while`'s parenthesized expression, a `for`'s condition field."""

    value = node.child_by_field_name("condition")
    if value is not None and node.type == "do_statement":
        return value
    if node.type == "for_statement":
        return value
    clause = node.child_by_field_name("condition")
    if clause is not None and clause.type == "condition_clause":
        inner = clause.child_by_field_name("value")
        return inner
    return None


def _cpp_condition_of(node):
    """The tested expression for an if/while (condition_clause) or do/for (field)."""

    if node.type in {"if_statement", "while_statement"}:
        clause = node.child_by_field_name("condition")
        if clause is not None and clause.type == "condition_clause":
            return clause.child_by_field_name("value")
        return None
    if node.type in {"for_statement", "do_statement"}:
        return node.child_by_field_name("condition")
    return None  # a switch compares one value against labels; no condition to negate


def _cpp_visit(node, data: bytes, found: list[RawSite]) -> None:
    """Sites in one node: conditions first (whole expression), then leaves."""

    condition = _cpp_condition_of(node)
    if condition is not None and condition.type not in ("condition_clause",):
        original = _text(data, condition)
        if original.strip() and not _cpp_skip_node(condition, data):
            _add(found, condition, original, f"!({original})", "conditional")

    if node.child_count == 0:
        token = _text(data, node)
        parent = _parent_type(node)
        if _cpp_skip_node(node, data):
            return
        _visit_binary(node, token, parent, "cpp", found)
        _visit_not(node, token, parent, found)
        _visit_negation(node, token, parent, found)
        _visit_boolean_token(node, token, found)
        _visit_constant(node, token, found)


def _cpp_skip_node(node, data: bytes) -> bool:
    return _cpp_in_excluded(node) or _cpp_in_constexpr(node) or _cpp_in_statement_macro(data, node)


def _visit_cpp(root, data: bytes, found: list[RawSite]) -> None:
    # An explicit stack: a 1,200-term expression must not raise RecursionError.
    stack = [root]
    while stack:
        current = stack.pop()
        _cpp_visit(current, data, found)
        stack.extend(reversed(current.children))


def _in_span(start: int, end: int, spans) -> bool:
    return any(span.start_byte <= start < span.end_byte or span.start_byte < end <= span.end_byte for span in spans)


def cpp_sites(source: str, path: str) -> list[RawSite]:
    """C++ mutation sites, from crapper's parse of the file.

    crapper rewrites Unreal macros before parsing, keeping byte offsets, so a
    site's span always points at the same bytes in the original file. A site
    inside a rewritten macro's span (the macro's own arguments, e.g. the
    format expression inside `UE_LOG(...)`) is dropped: mutating those bytes
    changes the macro call's arguments, not a compiled expression in the
    function's body. Sites in the rest of the tree are real text.
    """

    crapper = ensure_crapper()
    parsed = crapper.languages.cpp.parse_file(source, path)
    found: list[RawSite] = []
    _visit_cpp(parsed.tree.root_node, parsed.data, found)
    kept = [site for site in found if not _is_rewritten_span(site, parsed.rewrites)]
    kept.sort(key=lambda site: (site.line, site.start, site.end))
    return kept


def _is_rewritten_span(site: RawSite, rewrites) -> bool:
    """True when the rewriter blanked or replaced the site's bytes.

    `erase` and `stub` blank a macro's whole call, `unwrap` (TEXT) blanks the
    name and parentheses, and `rewrite` replaces the name's bytes. A site in
    those bytes would patch text the compiler never sees as that expression.
    """

    for rewrite in rewrites:
        if rewrite.action in ("unwrap", "rewrite"):
            continue  # the arguments are kept as written
        if rewrite.start_byte <= site.start < rewrite.end_byte:
            return True
    return False


def discover_raw(source: str, language: str, path: str) -> list[RawSite]:
    """Mutation sites in source order. Offsets are UTF-8 byte offsets."""

    crapper = ensure_crapper()
    data = source.encode("utf-8")
    grammar = _grammar(language, path)
    found: list[RawSite] = []
    if language == "cpp":
        return cpp_sites(source, path)
    _data, tree = crapper.languages.treesitter.parse(source, grammar)
    if language == "clojure":
        _visit_clojure(tree.root_node, data, found)
    else:
        _visit(tree.root_node, data, language, found)
    found.sort(key=lambda site: (site.line, site.start, site.end))
    return found


def apply_site(source: str, start: int, end: int, mutant: str) -> str:
    data = source.encode("utf-8")
    updated = data[:start] + mutant.encode("utf-8") + data[end:]
    return updated.decode("utf-8")
