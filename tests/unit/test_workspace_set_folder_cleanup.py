"""Fast unit tests for Workspaces.set_folder empty own-folder cleanup."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from talyx_sdk import ContractError

from host.workspaces import Workspaces


def test_set_folder_deletes_empty_own_folder_and_preserves_non_empty_folder(tmp_path: Path):
    async def scenario():
        ws = Workspaces(tmp_path / "platform", tmp_path / "workspaces", ())
        opened = await ws.open({"name": "Alpha"})
        ws_id = opened["workspaceId"]

        # 1. Create empty TALYX own folder, then rebind to user directory -> empty own folder is silently deleted.
        own_empty = Path((await ws.folder(ws_id))["path"])
        assert own_empty.is_dir()
        user_dir = tmp_path / "user-research"
        user_dir.mkdir()
        bound = await ws.set_folder(ws_id, str(user_dir))
        assert Path(bound["path"]) == user_dir.resolve()
        assert not own_empty.exists()

        # 2. Switch back to TALYX own folder (None) -> user_dir is NOT an own folder, stays intact.
        own_new = Path((await ws.set_folder(ws_id, None))["path"])
        assert own_new.is_dir()
        assert user_dir.is_dir()

        # 3. Put a user file in own_new, then rebind to another user dir -> non-empty own folder MUST stay intact.
        (own_new / "notes.md").write_text("do not delete", encoding="utf-8")
        user_dir_2 = tmp_path / "user-research-2"
        user_dir_2.mkdir()
        await ws.set_folder(ws_id, str(user_dir_2))
        assert own_new.is_dir()
        assert (own_new / "notes.md").read_text(encoding="utf-8") == "do not delete"

        # 4. Empty own folder when resetting to None -> old empty own folder is cleaned up.
        own_reset_empty = Path((await ws.set_folder(ws_id, None))["path"])
        assert own_reset_empty.is_dir()
        own_reset_next = Path((await ws.set_folder(ws_id, None))["path"])
        assert own_reset_next.is_dir()
        assert own_reset_next != own_reset_empty
        assert not own_reset_empty.exists()

        # 5. Invalid path does NOT delete current empty own folder.
        with pytest.raises(ContractError):
            await ws.set_folder(ws_id, str(tmp_path / "does-not-exist"))
        assert own_reset_next.is_dir()

    asyncio.run(scenario())
