"""Layout invariants of ``src/`` and ``tools/`` (spacing, flat blocks, call args)."""

import ast
import itertools
from collections.abc import Iterator
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIRECTORIES = ("src", "tools")
MAX_STATEMENTS_WITHOUT_BLANK_LINE = 5
MAX_COMPOUND_BLOCK_LINES = 14
MAX_NESTING_DEPTH = 3
FUNCTION_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
COMPOUND_TYPES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.Match,
)
# Test doubles shipped with the package follow the exemptions of tests.
TEST_DOUBLE_PACKAGES = ("testing",)
SIMPLE_BODY_ATTRIBUTES = ("body", "orelse", "finalbody")


def test_no_long_runs_of_statements_without_a_blank_line() -> None:
    too_long = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{run[0].lineno} {len(run)} statements"
        for path in _source_files()
        for run in _runs(path.read_text(encoding="utf-8"))
        if len(run) > MAX_STATEMENTS_WITHOUT_BLANK_LINE
    ]

    assert not too_long, "split these with blank lines:\n" + "\n".join(too_long)


def test_blank_line_follows_compound_statements() -> None:
    violations = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{lineno} ({kind})"
        for path in _source_files()
        for lineno, kind in _missing_blank_after_compound(
            path.read_text(encoding="utf-8")
        )
    ]

    assert not violations, "add a blank line after compound block:\n" + "\n".join(
        violations
    )


def test_no_inline_conditionals_in_call_arguments() -> None:
    violations = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{lineno} {snippet}"
        for path in _source_files()
        for lineno, snippet in _inline_conditionals_in_calls(
            path.read_text(encoding="utf-8")
        )
    ]

    assert not violations, (
        "assign conditional to a variable before calling:\n" + "\n".join(violations)
    )


def test_no_oversized_compound_blocks() -> None:
    violations = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{lineno} {kind} ({span} lines)"
        for path in _source_files()
        for lineno, kind, span in _oversized_blocks(path.read_text(encoding="utf-8"))
    ]

    assert not violations, "extract long block to a helper:\n" + "\n".join(violations)


def test_no_deep_nesting() -> None:
    violations = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{lineno} {name} (depth {depth})"
        for path in _source_files()
        for lineno, name, depth in _deeply_nested_functions(
            path.read_text(encoding="utf-8")
        )
    ]

    assert not violations, "flatten nested blocks into helpers:\n" + "\n".join(
        violations
    )


def test_the_check_finds_a_long_run() -> None:
    source = "def f():\n" + "".join(f"    x{n} = {n}\n" for n in range(7))

    runs = list(_runs(source))

    assert [len(run) for run in runs] == [7]


def test_a_blank_line_ends_a_run() -> None:
    source = "def f():\n    a = 1\n    b = 2\n\n    c = 3\n    d = 4\n"

    runs = list(_runs(source))

    assert [len(run) for run in runs] == [2, 2]


def test_checks_catch_missing_blank_inline_if_and_long_block() -> None:
    missing = "def f(x):\n    if x:\n        return 1\n    return 2\n"
    assert _missing_blank_after_compound(missing) == [(3, "If")]

    inline = "def g(x):\n    return abs(x if x >= 0 else -x)\n"
    assert len(_inline_conditionals_in_calls(inline)) == 1

    long_body = "".join(f"        x{i} = {i}\n" for i in range(15))
    long_block = f"def h(x):\n    if x:\n{long_body}"
    assert _oversized_blocks(long_block) == [(2, "If", 16)]

    deep = (
        "def d(x):\n"
        "    if x:\n"
        "        for i in x:\n"
        "            if i:\n"
        "                while True:\n"
        "                    break\n"
    )
    assert _deeply_nested_functions(deep) == [(1, "d", 4)]


def _source_files() -> list[Path]:
    return sorted(
        path
        for directory in SOURCE_DIRECTORIES
        for path in (REPOSITORY_ROOT / directory).rglob("*.py")
        if not set(path.parts) & set(TEST_DOUBLE_PACKAGES)
    )


def _runs(source: str) -> Iterator[list[ast.stmt]]:
    """Yield the runs of statements, in function bodies, with no blank line between."""
    lines = source.splitlines()
    for body in _function_bodies(ast.parse(source)):
        run: list[ast.stmt] = []
        for statement in _without_docstring(body):
            previous_line = lines[statement.lineno - 2]
            continues_run = bool(run) and previous_line.strip() != ""
            if not continues_run and run:
                yield run
                run = []

            run.append(statement)

        if run:
            yield run


def _missing_blank_after_compound(source: str) -> list[tuple[int, str]]:
    lines = source.splitlines()
    found: list[tuple[int, str]] = []
    for block in _statement_lists(ast.parse(source)):
        for previous, current in itertools.pairwise(block):
            if not isinstance(previous, COMPOUND_TYPES):
                continue

            end_lineno = previous.end_lineno or previous.lineno
            has_blank = any(
                lines[i].strip() == "" for i in range(end_lineno, current.lineno - 1)
            )
            if not has_blank:
                found.append((end_lineno, type(previous).__name__))

    return found


def _inline_conditionals_in_calls(source: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue

        arguments = [*node.args, *(kw.value for kw in node.keywords)]
        found.extend(
            (arg.lineno, ast.unparse(arg))
            for arg in arguments
            if isinstance(arg, ast.IfExp)
        )

    return found


def _oversized_blocks(source: str) -> list[tuple[int, str, int]]:
    found: list[tuple[int, str, int]] = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, FUNCTION_TYPES):
            continue

        for sub in _direct_compound_nodes(function):
            span = (sub.end_lineno or sub.lineno) - sub.lineno + 1
            if span > MAX_COMPOUND_BLOCK_LINES:
                found.append((sub.lineno, type(sub).__name__, span))

    return found


def _direct_compound_nodes(node: ast.AST) -> Iterator[ast.stmt]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (*FUNCTION_TYPES, ast.ClassDef)):
            continue

        if isinstance(child, COMPOUND_TYPES):
            yield child

        yield from _direct_compound_nodes(child)


def _deeply_nested_functions(source: str) -> list[tuple[int, str, int]]:
    found: list[tuple[int, str, int]] = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, FUNCTION_TYPES):
            continue

        depth = _compound_nesting_depth(function)
        if depth > MAX_NESTING_DEPTH:
            found.append((function.lineno, function.name, depth))

    return found


def _compound_nesting_depth(node: ast.AST, current: int = 0) -> int:
    deepest = current
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (*FUNCTION_TYPES, ast.ClassDef)):
            continue

        is_elif = (
            isinstance(node, ast.If)
            and isinstance(child, ast.If)
            and child in node.orelse
            and child.col_offset == node.col_offset
        )
        next_depth = (
            current + 1
            if isinstance(child, COMPOUND_TYPES) and not is_elif
            else current
        )
        deepest = max(deepest, _compound_nesting_depth(child, next_depth))

    return deepest


def _statement_lists(tree: ast.AST) -> Iterator[list[ast.stmt]]:
    for node in ast.walk(tree):
        for attribute in SIMPLE_BODY_ATTRIBUTES:
            block = getattr(node, attribute, None)
            if isinstance(block, list) and block:
                yield [stmt for stmt in block if isinstance(stmt, ast.stmt)]

        if isinstance(node, ast.Try):
            for handler in node.handlers:
                if handler.body:
                    yield handler.body

        if isinstance(node, ast.Match):
            for case in node.cases:
                if case.body:
                    yield case.body


def _function_bodies(tree: ast.AST) -> Iterator[list[ast.stmt]]:
    """Yield every statement list inside a function: its body and nested blocks."""
    for function in ast.walk(tree):
        if not isinstance(function, FUNCTION_TYPES):
            continue

        yield function.body

        for node in ast.walk(function):
            for attribute in SIMPLE_BODY_ATTRIBUTES:
                block = getattr(node, attribute, None)
                if isinstance(block, list) and block and block is not function.body:
                    yield [
                        statement
                        for statement in block
                        if isinstance(statement, ast.stmt)
                    ]


def _without_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    first = body[0]
    is_docstring = (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    )
    return body[1:] if is_docstring else body
