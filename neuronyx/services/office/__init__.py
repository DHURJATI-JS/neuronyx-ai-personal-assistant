"""Office suite engines: Word (.docx), Excel (.xlsx/.csv), PowerPoint (.pptx), pandas analysis, LLM prompts.

Every engine is synchronous (python-docx / openpyxl / python-pptx / pandas are blocking);
callers run them through ``asyncio.to_thread``. Edits are expressed as structured operations
that are validated *as a whole* before anything is applied (all-or-nothing); the resulting
bytes are then persisted with ``core.versions.save_document``.
"""


class OpError(ValueError):
    """An edit batch was rejected. ``problems`` lists every validation error found."""

    def __init__(self, problems: list[str] | str) -> None:
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems[:8]) + (" ..." if len(self.problems) > 8 else ""))


OFFICE_KINDS = ("docx", "xlsx", "pptx", "csv")

__all__ = ["OFFICE_KINDS", "OpError"]
