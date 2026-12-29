"""R-ARCH-00 — Architecture Integrity regression suite (v1.0 single orchestrator)."""

from __future__ import annotations

import ast
import os
from collections import defaultdict
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
APP_DIR = BACKEND_DIR / "app"


def _iter_app_modules() -> list[tuple[str, Path]]:
    modules: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(APP_DIR):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                path = Path(dirpath) / fn
                rel = path.relative_to(BACKEND_DIR).with_suffix("")
                modules.append((rel.as_posix().replace("/", "."), path))
    return modules


def _app_import_graph() -> dict[str, set[str]]:
    graph: dict[str, set[str]] = defaultdict(set)
    for mod, path in _iter_app_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("app"):
                        graph[mod].add(alias.name)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module
                and node.module.startswith("app")
            ):
                graph[mod].add(node.module)
    return graph


def test_no_module_level_import_cycles_in_app_package() -> None:
    graph = _app_import_graph()
    nodes = set(graph)
    color: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[list[str]] = []

    def resolve(import_name: str) -> list[str]:
        if import_name in nodes:
            return [import_name]
        return [n for n in nodes if n.startswith(import_name + ".")]

    def dfs(current: str) -> None:
        color[current] = 1
        stack.append(current)
        for imp in sorted(graph.get(current, ())):
            for target in resolve(imp):
                if target == current:
                    continue
                if color.get(target) == 1 and target in stack:
                    cycles.append([*stack[stack.index(target) :], target])
                elif color.get(target, 0) == 0:
                    dfs(target)
        stack.pop()
        color[current] = 2

    for node in sorted(nodes):
        if color.get(node, 0) == 0:
            dfs(node)

    assert not cycles, f"Module-level import cycles detected: {cycles[:3]}"


def test_no_web_framework_imports_in_orchestrator() -> None:
    forbidden = ("fastapi", "starlette")
    offenders: list[str] = []
    for mod, path in _iter_app_modules():
        if not mod.startswith("app.orchestrator"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(n.split(".")[0] in forbidden for n in names):
                offenders.append(mod)
    assert not offenders, f"Web-framework imports inside orchestrator: {offenders}"


def test_no_langgraph_or_langchain_imports_anywhere_in_app() -> None:
    offenders: list[str] = []
    for mod, path in _iter_app_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(
                n.split(".")[0].startswith(("langgraph", "langchain")) for n in names
            ):
                offenders.append(mod)
    assert not offenders, f"LangGraph/LangChain imported in app/: {offenders}"


def test_superseded_orchestration_packages_deleted() -> None:
    assert not (APP_DIR / "agents").exists()
    assert not (APP_DIR / "agent").exists()
    assert not (APP_DIR / "guardrails" / "rbac_guard.py").exists()
    assert not (APP_DIR / "services" / "resume_bridge.py").exists()
    assert not (APP_DIR / "api" / "v1" / "endpoints" / "coding.py").exists()


@pytest.mark.parametrize(
    ("class_name", "expected_module"),
    [
        ("Orchestrator", "app/orchestrator/engine.py"),
        ("RunManager", "app/orchestrator/run_manager.py"),
        ("OrchestratorVerifier", "app/orchestrator/verifier.py"),
        ("ToolRegistry", "app/orchestrator/tool_registry.py"),
        ("ToolPolicyEngine", "app/orchestrator/tool_registry.py"),
        ("ModelRouter", "app/routing/router.py"),
    ],
)
def test_single_canonical_semantic_authority(
    class_name: str, expected_module: str
) -> None:
    owners: list[str] = []
    for _mod, path in _iter_app_modules():
        rel = path.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                owners.append(rel)
    assert owners == [expected_module], (
        f"Class '{class_name}' expected in '{expected_module}', found: {owners}"
    )
