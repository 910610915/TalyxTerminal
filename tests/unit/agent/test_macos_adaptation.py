"""macOS adaptation tests for Agent: platform_open delegation and POSIX/macOS research env allowlist."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from modules.agent.backend import files as agent_files
from modules.agent.backend import research as agent_research
from modules.agent.backend import settings_pages as agent_settings_pages
from modules.agent.backend.bots import api as bots_api
from modules.agent.backend.research import RESEARCH_ENVIRONMENT_VARIABLES, research_tools
from modules.agent.backend.tools import TOOL_CALL
from tests.unit.test_agent_runtime import WORKSPACE, agent


def test_agent_files_bots_and_settings_delegate_to_platform_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revealed: list[Path] = []
    opened: list[Path] = []

    monkeypatch.setattr(agent_files, "reveal_file", lambda p: revealed.append(Path(p)))
    monkeypatch.setattr(bots_api, "reveal_file", lambda p: revealed.append(Path(p)))
    monkeypatch.setattr(bots_api, "open_folder", lambda p: opened.append(Path(p)))
    monkeypatch.setattr(agent_settings_pages, "open_folder", lambda p: opened.append(Path(p)))

    async def _no_extensions(_point: str) -> list[dict]:
        return []

    async def scenario() -> None:
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            service.ctx.extensions = _no_extensions
            ws_dir = Path(await service.ctx.platform.workspace_folder(WORKSPACE))
            note = ws_dir / "memo.md"
            note.write_text("# memo\n", encoding="utf-8")

            # 1. files.py open() without an open_file extension delegates to platform_open.reveal_file.
            cid = service.store.create(WORKSPACE, model="model")["id"]
            assert await service.files.open(WORKSPACE, "/workspace/memo.md", cid) == {}
            assert revealed == [note.resolve()]

            # 2. settings_pages.py open_folder delegates to platform_open.open_folder.
            revealed.clear()
            opened.clear()
            await agent_settings_pages.page_request(service, "open_folder", {"scope": "workspace"}, WORKSPACE)
            assert opened == [ws_dir]
            assert revealed == []

            # 3. bots/api.py experience_open_folder delegates to open_folder when file absent, reveal_file when present.
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "ExpBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            exp_dir, _ = await service.bots.experience.resolve_dir(WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"))

            opened.clear()
            revealed.clear()
            await bots_api.dispatch(service.bots, WORKSPACE, "experience_open_folder", {"id": bot_id})
            assert opened == [exp_dir]
            assert revealed == []

            lessons_file = exp_dir / "lessons.md"
            lessons_file.write_text("- L-001: verify\n", encoding="utf-8")
            opened.clear()
            revealed.clear()
            await bots_api.dispatch(service.bots, WORKSPACE, "experience_open_folder", {"id": bot_id, "file": "lessons"})
            assert revealed == [lessons_file]
            assert opened == []

    asyncio.run(scenario())


def test_agent_research_python_forwards_posix_macos_env_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_vars = {
        "HOME": "/Users/agent-user",
        "USER": "agent-user",
        "LOGNAME": "agent-user",
        "TMPDIR": "/tmp/agent-user",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "SSL_CERT_DIR": "/etc/ssl/certs",
        "DYLD_FALLBACK_LIBRARY_PATH": "/Applications/TALYX.app/Contents/Resources/lib",
        "TALYX_LIBOMP_PATH": "/Applications/TALYX.app/Contents/Resources/lib/libomp.dylib",
        "TALYX_NODE_EXECUTABLE": "/Applications/TALYX.app/Contents/MacOS/TALYX",
        "TALYX_NODE_RUN_AS_NODE": "1",
    }
    for key in expected_vars:
        assert key in RESEARCH_ENVIRONMENT_VARIABLES
        monkeypatch.setenv(key, expected_vars[key])
    monkeypatch.setenv("TALYX_UNRELATED_SECRET", "must-not-leak")

    async def scenario() -> None:
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "check env")
            _, fs_middleware = await service.files.mount(turn)
            py_tool = next(t for t in research_tools(service, turn, fs_middleware) if t.name == "run_python")
            token = TOOL_CALL.set("call-env-check")
            try:
                raw_report = await py_tool.ainvoke({
                    "code": (
                        "import json, os\n"
                        f"keys = {sorted(expected_vars.keys())!r}\n"
                        "out = {k: os.environ.get(k) for k in keys}\n"
                        "out['LEAKED'] = 'TALYX_UNRELATED_SECRET' in os.environ\n"
                        "print(json.dumps(out))\n"
                    )
                })
            finally:
                TOOL_CALL.reset(token)
            report = json.loads(raw_report)
            assert report["exitCode"] == 0
            observed = json.loads(report["stdout"].strip())
            assert observed["LEAKED"] is False
            for key, val in expected_vars.items():
                assert observed[key] == val

    asyncio.run(scenario())
    assert agent_research.RESEARCH_ENVIRONMENT_VARIABLES == RESEARCH_ENVIRONMENT_VARIABLES
