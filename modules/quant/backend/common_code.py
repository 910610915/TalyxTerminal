"""The common code folder: one place, shared by every workspace, whose modules notebooks, research and strategies can import."""
from __future__ import annotations

import asyncio

from .materials import plain
from .project_paths import source_identity


class CommonCode:
    def __init__(self, ctx, records):
        self.ctx, self.records = ctx, records
        # Under the user root, beside the indicators and workspaces, so it is the user's own files and no workspace owns it.
        self.root = ctx.user_dir / "common"
        self.root.mkdir(parents=True, exist_ok=True)

    async def read(self):
        files = await asyncio.to_thread(source_identity, self.root)
        return {"directory": str(self.root), "files": sorted(files)}

    async def open(self):
        """The folder as a Developer project, so it is edited, saved and kept in file history like any other code."""
        opened = plain(await self.ctx.call("developer.projects.open", {"directory": str(self.root), "name": "Common code"}))
        return {"directory": str(self.root), "projectId": opened["projectId"], "contextId": opened["contextId"]}
