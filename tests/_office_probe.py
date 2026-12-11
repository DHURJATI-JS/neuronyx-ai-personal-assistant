"""Exercise core.versions.save_document failure paths in a separate process (own event loop + DB engine).

Usage (from the repo root, with the test env vars set): python -m tests._office_probe <rel_path>
Prints one JSON line with the observations.
"""

import asyncio
import json
import sys


async def main(rel: str) -> dict:
    from sqlalchemy import func, select

    from neuronyx.core.paths import workspace
    from neuronyx.core.versions import VersionError, save_document
    from neuronyx.db import dispose_engine, init_db, session_scope
    from neuronyx.models import FileVersion, WorkspaceFile
    from neuronyx.services.office import word

    await init_db()
    out: dict = {}
    original = word.markdown_to_docx("# Probe\n\noriginal text")
    record = await save_document(rel, original, author="user", validate=word.validate_docx)
    out["v1"] = record.current_version
    changed = word.markdown_to_docx("# Probe\n\nCHANGED text")
    try:
        await save_document(rel, changed, author="ai", validate=word.validate_docx, _fail_before_commit=True)
        out["fail_raised"] = False
    except VersionError:
        out["fail_raised"] = True
    out["intact_after_commit_failure"] = workspace().read_bytes(rel) == original
    try:
        await save_document(rel, b"definitely not a docx", author="ai", validate=word.validate_docx)
        out["invalid_raised"] = False
    except VersionError:
        out["invalid_raised"] = True
    out["intact_after_invalid"] = workspace().read_bytes(rel) == original
    try:
        await save_document(rel, changed, author="ai", validate=word.validate_docx, expect_version=0)
        out["conflict_raised"] = False
    except VersionError:
        out["conflict_raised"] = True
    out["intact_after_conflict"] = workspace().read_bytes(rel) == original
    async with session_scope() as db:
        out["versions"] = await db.scalar(
            select(func.count(FileVersion.id)).join(WorkspaceFile, WorkspaceFile.id == FileVersion.file_id).where(WorkspaceFile.rel_path == rel)
        )
    leftovers = [p.name for p in workspace().resolve(rel).parent.iterdir() if p.name.startswith(".nyx-")]
    out["temp_leftovers"] = leftovers
    await dispose_engine()
    return out


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(sys.argv[1]))))
