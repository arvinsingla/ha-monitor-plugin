#!/usr/bin/env python3
"""Blocking-I/O lint check for ha-monitor custom component.

Flags patterns that must never run on the HA event loop:
  - time.sleep(...)           — anywhere
  - import requests /
    from requests import ...  — anywhere
  - open(...)                 — inside async def (bare open on the event loop)
  - psutil.<anything>(...)    — inside async def
  - subprocess.<anything>(...) — inside async def

"Inside async def" means the call appears directly in the body of an async
function.  Calls nested inside a *synchronous* def that is itself nested in
an async def are allowed — the sync function can be dispatched to an executor.

Exit codes:
  0 — clean (no violations)
  1 — one or more violations found

Usage:
  python scripts/check_blocking_io.py [path ...]

  Defaults to scanning custom_components/ha_monitor/ when no paths are given.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path


# ---------------------------------------------------------------------------
# AST visitor
# ---------------------------------------------------------------------------


class _Violation:
    __slots__ = ("filename", "lineno", "message")

    def __init__(self, filename: str, lineno: int, message: str) -> None:
        self.filename = filename
        self.lineno = lineno
        self.message = message

    def __str__(self) -> str:
        return f"{self.filename}:{self.lineno}: {self.message}"


class BlockingIOVisitor(ast.NodeVisitor):
    """Walk a module AST and collect blocking-I/O violations."""

    def __init__(self, filename: str) -> None:
        self.filename = filename
        self.violations: list[_Violation] = []
        # Track nesting: async functions push True, sync functions push False.
        # A call is "in async context" when the top of the stack is True.
        self._fn_stack: list[bool] = []

    # ------------------------------------------------------------------
    # Function-definition visitors — maintain async-context stack
    # ------------------------------------------------------------------

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._fn_stack.append(True)
        self.generic_visit(node)
        self._fn_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        # A regular def resets the async context for its own body, even if
        # it is nested inside an async def.  The sync function can be handed
        # off to hass.async_add_executor_job — blocking calls are fine there.
        self._fn_stack.append(False)
        self.generic_visit(node)
        self._fn_stack.pop()

    def _in_async_context(self) -> bool:
        """True when the innermost enclosing function is async."""
        return bool(self._fn_stack) and self._fn_stack[-1]

    # ------------------------------------------------------------------
    # Import visitors — flag requests imports anywhere
    # ------------------------------------------------------------------

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "requests" or alias.name.startswith("requests."):
                self._add(
                    node,
                    f"BIO001 'import {alias.name}' — use aiohttp, not sync requests",
                )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if module == "requests" or module.startswith("requests."):
            self._add(
                node,
                f"BIO001 'from {module} import ...' — use aiohttp, not sync requests",
            )
        self.generic_visit(node)

    # ------------------------------------------------------------------
    # Call visitor — flag blocking calls
    # ------------------------------------------------------------------

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func

        # time.sleep(...) — flag anywhere (never acceptable on event loop or
        # even in tests/scripts that could be imported)
        if self._is_attr_call(func, "time", "sleep"):
            self._add(node, "BIO002 time.sleep() — use asyncio.sleep() in async code")

        if self._in_async_context():
            # open(...) directly on the event loop
            if isinstance(func, ast.Name) and func.id == "open":
                self._add(
                    node,
                    "BIO003 open() inside async def — dispatch via "
                    "hass.async_add_executor_job()",
                )

            # psutil.<anything>(...)
            if self._is_module_call(func, "psutil"):
                self._add(
                    node,
                    "BIO004 psutil call inside async def — dispatch via "
                    "hass.async_add_executor_job()",
                )

            # subprocess.<anything>(...)
            if self._is_module_call(func, "subprocess"):
                self._add(
                    node,
                    "BIO005 subprocess call inside async def — dispatch via "
                    "hass.async_add_executor_job()",
                )

        self.generic_visit(node)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_attr_call(func: ast.expr, obj_name: str, attr_name: str) -> bool:
        """Return True for calls of the form ``obj_name.attr_name(...)``."""
        return (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == obj_name
            and func.attr == attr_name
        )

    @staticmethod
    def _is_module_call(func: ast.expr, module_name: str) -> bool:
        """Return True for calls of the form ``module_name.<anything>(...)``."""
        return (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == module_name
        )

    def _add(self, node: ast.AST, message: str) -> None:
        lineno = getattr(node, "lineno", 0)
        self.violations.append(_Violation(self.filename, lineno, message))


# ---------------------------------------------------------------------------
# File-level scanner
# ---------------------------------------------------------------------------


def check_file(path: Path) -> list[_Violation]:
    """Parse *path* and return any violations found."""
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [_Violation(str(path), exc.lineno or 0, f"SyntaxError: {exc}")]

    visitor = BlockingIOVisitor(str(path))
    visitor.visit(tree)
    return visitor.violations


def main(argv: list[str] | None = None) -> int:
    """Entry point.  Returns 0 for clean, 1 for violations."""
    args = argv if argv is not None else sys.argv[1:]

    if args:
        paths = [Path(p) for p in args]
    else:
        # Default: scan the custom component directory relative to this script.
        repo_root = Path(__file__).parent.parent
        paths = sorted((repo_root / "custom_components" / "ha_monitor").rglob("*.py"))

    all_violations: list[_Violation] = []
    for path in paths:
        if path.is_file():
            all_violations.extend(check_file(path))

    if all_violations:
        for v in all_violations:
            print(v, file=sys.stderr)
        print(
            f"\n{len(all_violations)} blocking-I/O violation(s) found.",
            file=sys.stderr,
        )
        return 1

    scanned = len([p for p in paths if p.is_file()])
    print(f"Blocking-I/O check passed ({scanned} file(s) scanned).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
