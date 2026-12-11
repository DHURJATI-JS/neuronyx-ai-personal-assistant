"""Canned answers for structured LLM tasks, keyed by the ``TASK_ID`` marker in system prompts.

Each module in this package exposes ``TASKS: dict[str, Callable[[system, user], str]]``.
Feature areas add their own module (mail.py, office.py, ...) - no shared file to edit.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable

TASKS: dict[str, Callable[[str, str], str]] = {}

for _info in pkgutil.iter_modules(__path__):
    _module = importlib.import_module(f"{__name__}.{_info.name}")
    TASKS.update(getattr(_module, "TASKS", {}))
