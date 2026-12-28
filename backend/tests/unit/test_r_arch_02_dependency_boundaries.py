"""R-ARCH-02 — Dependency Boundaries regression suite (v1.0)."""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
APP_DIR = BACKEND_DIR / "app"


def _iter_app_modules() -> Iterator[tuple[str, Path]]:
    for dirpath, dirnames, filenames in os.walk(APP_DIR):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                path = Path(dirpath) / fn
                rel = path.relative_to(BACKEND_DIR).with_suffix("")
                parts = list(rel.parts)
                if parts[-1] == "__init__":
                    parts = parts[:-1]
                yield ".".join(parts), path


def _app_imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app" or alias.name.startswith("app."):
                    found.add(alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and (node.module == "app" or node.module.startswith("app."))
        ):
            found.add(node.module)
    return found


def test_providers_never_import_orchestration_or_api_layers() -> None:
    forbidden_prefixes = (
        "app.orchestrator",
        "app.routing",
        "app.services",
        "app.api",
        "app.guardrails",
        "app.finops",
    )
    violations: list[str] = []
    for mod_name, path in _iter_app_modules():
        if not mod_name.startswith("app.providers"):
            continue
        bad = {
            i
            for i in _app_imports(ast.parse(path.read_text(encoding="utf-8")))
            if i.startswith(forbidden_prefixes)
        }
        if bad:
            violations.append(f"{mod_name}: {sorted(bad)}")
    assert not violations, f"Providers import business layers: {violations}"


def test_provider_adapters_delegate_credentials_to_canonical_byok() -> None:
    violations = [
        adapter
        for adapter in ("anthropic.py", "gemini.py", "openai_compatible.py")
        if "app.core.byok"
        not in _app_imports(
            ast.parse((APP_DIR / "providers" / adapter).read_text(encoding="utf-8"))
        )
    ]
    assert not violations, f"Adapter bypassing canonical BYOK authority: {violations}"


def test_orchestrator_never_imports_api_or_web_frameworks() -> None:
    violations: list[str] = []
    for mod_name, path in _iter_app_modules():
        if not mod_name.startswith("app.orchestrator"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        bad = {i for i in _app_imports(tree) if i.startswith("app.api")}
        if bad:
            violations.append(f"{mod_name}: {sorted(bad)}")
    assert not violations, f"Orchestrator imports API layer: {violations}"


def test_no_mock_banking_or_fake_shell_tools_exist() -> None:
    for forbidden_name in (
        "get_account_balance",
        "list_transactions",
        "get_tenant_limits",
        "MockDangerousShellTool",
    ):
        hits = [
            mod_name
            for mod_name, path in _iter_app_modules()
            if forbidden_name in path.read_text(encoding="utf-8")
        ]
        assert not hits, f"Forbidden mock identifier '{forbidden_name}' in {hits}"
