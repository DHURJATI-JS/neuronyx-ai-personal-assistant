"""Project-wide policies: no regex anywhere in our code, no N+1 queries, lazy loads raise."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers import queries

ROOT = Path(__file__).resolve().parent.parent
PY_DIRS = [ROOT / "neuronyx", ROOT / "scripts", ROOT / "tests"]


def test_no_regex_in_python():
    offenders = []
    for folder in PY_DIRS:
        for path in folder.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(alias.name in ("re", "regex") for alias in node.names):
                    offenders.append(f"{path}:{node.lineno}")
                if isinstance(node, ast.ImportFrom) and node.module in ("re", "regex"):
                    offenders.append(f"{path}:{node.lineno}")
    assert not offenders, f"regex imports found: {offenders}"


def test_relationships_are_lazy_raise():
    from sqlalchemy import inspect

    from neuronyx import models

    for mapper in models.Base.registry.mappers:
        for rel in inspect(mapper.class_).relationships:
            assert rel.lazy == "raise", f"{mapper.class_.__name__}.{rel.key} must be lazy='raise'"


@pytest.mark.asyncio
@pytest.mark.parametrize("create,listing", [
    ("/api/todos", "/api/todos?show=all"),
    ("/api/notes", "/api/notes"),
])
async def test_list_endpoints_constant_queries(client, create, listing):
    first = await client.get(listing)
    for index in range(15):
        body = {"title": f"item {index}", "body": "x"} if "notes" in create else {"title": f"item {index}"}
        assert (await client.post(create, json=body)).status_code == 200
    second = await client.get(listing)
    assert queries(second) == queries(first), f"{listing} query count grows with rows"


@pytest.mark.asyncio
async def test_static_endpoints_constant_queries(client):
    for path in ("/api/notifications", "/api/jobs?limit=100", "/api/apikeys", "/api/reminders", "/api/memory/facts", "/api/actions/pending"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        assert queries(resp) <= 4, f"{path} used {queries(resp)} queries"
