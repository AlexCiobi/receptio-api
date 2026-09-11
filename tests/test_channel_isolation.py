"""Structural guard on the product's core technical bet.

Voice, WhatsApp and website chat must be thin adapters over one shared brain.
The failure mode this prevents is gradual: someone adds "just one" WhatsApp-only
prompt tweak, then a voice-only intent branch, and six months later the three
channels disagree about the cancellation policy.

Convention does not survive that. A test does.
"""

from __future__ import annotations

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
CHANNELS_DIR = APP_DIR / "channels"

#: The playground is not a channel, but it is held to the same rule: it puts a
#: visitor in front of the orchestrator and adds nothing the core does not do.
GUARDED_DIRS = (CHANNELS_DIR, APP_DIR / "playground")

#: A channel adapter may not reach for these. It receives text, calls
#: `orchestrator.respond`, and renders the reply.
FORBIDDEN_PREFIXES = (
    "anthropic",  # no channel talks to the model directly
    "app.core.prompt",  # no channel-local prompt text
    "app.core.tools",  # no channel-local tool definitions
    "app.kb",  # no channel reads the KB directly
)

#: The single sanctioned entry point.
ALLOWED_CORE_IMPORTS = {"app.core.orchestrator", "app.core.deps"}


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def _channel_files() -> list[Path]:
    return sorted(
        p for d in GUARDED_DIRS for p in d.rglob("*.py") if p.name != "__init__.py"
    )


def test_channels_directory_exists() -> None:
    assert CHANNELS_DIR.is_dir(), f"missing {CHANNELS_DIR}"


def test_channels_do_not_bypass_the_orchestrator() -> None:
    violations: list[str] = []

    for path in _channel_files():
        for module in _imported_modules(path):
            if module.startswith("app.core.") and module not in ALLOWED_CORE_IMPORTS:
                violations.append(f"{path.relative_to(APP_DIR.parent)} -> {module}")
                continue
            if any(
                module == prefix or module.startswith(prefix + ".")
                for prefix in FORBIDDEN_PREFIXES
            ):
                violations.append(f"{path.relative_to(APP_DIR.parent)} -> {module}")

    assert not violations, (
        "Channel adapters must go through app.core.orchestrator.respond(). "
        "Forbidden imports found:\n  " + "\n  ".join(violations)
    )


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """Docstrings explain the adapter; they are not smuggled prompt text."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def test_prompt_text_lives_only_in_core() -> None:
    """No channel file may carry a system-prompt-sized string literal."""
    offenders: list[str] = []

    for path in _channel_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if len(node.value) > 400 and id(node) not in docstrings:
                    offenders.append(f"{path.name}:{node.lineno}")

    assert not offenders, (
        "Large string literals in channel adapters usually mean prompt text has "
        "leaked out of app/core/prompt.py: " + ", ".join(offenders)
    )
