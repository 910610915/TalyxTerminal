"""Regression tests for Agent script extension whitelist and large text attachment disk spillover."""

from __future__ import annotations

import asyncio
import re

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.files import ATTACHMENT_MAX_BYTES, INLINE_TEXT_ATTACHMENT_BYTES
from tests.unit.test_agent_runtime import WORKSPACE, agent, native, settled


def test_script_extension_whitelist_and_10mb_limit(tmp_path):
    """Agent accepts .pine/.mq4/.mq5/.mqh/.ts/.tsx/.js/.jsx/.yaml/.yml/.toml up to 10 MiB and rejects >10 MiB or non-UTF-8."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            cid = service.store.create(WORKSPACE)["id"]
            extensions = [
                (".pine", "//@version=5\nindicator('Test')\n"),
                (".mq4", "int OnInit() { return(INIT_SUCCEEDED); }\n"),
                (".mq5", "void OnTick() {}\n"),
                (".mqh", "#property strict\n"),
                (".ts", "export const x: number = 1;\n"),
                (".tsx", "export const View = () => <div />;\n"),
                (".js", "export const y = 2;\n"),
                (".jsx", "export const Box = () => <span />;\n"),
                (".yaml", "key: value\n"),
                (".yml", "nested:\n  ok: true\n"),
                (".toml", "[tool]\nname = 'talyx'\n"),
            ]
            for ext, body in extensions:
                # Pass Windows-style wrong or empty MIME (e.g., video/mp2t for .ts) to verify extension normalization
                passed_mime = "video/mp2t" if ext == ".ts" else ("application/javascript" if ext == ".js" else "")
                att = service.attach(cid, WORKSPACE, f"sample{ext}", passed_mime, body.encode("utf-8"))
                assert att["mime"] == "text/plain"
                assert att["size"] == len(body.encode("utf-8"))

            # Non-UTF-8 text file is rejected
            with pytest.raises(ContractError) as bad_utf8:
                service.attach(cid, WORKSPACE, "broken.pine", "text/plain", b"\xff\xfe\x00\x01")
            assert bad_utf8.value.code == "invalid_input"

            # Over 10 MiB is rejected
            with pytest.raises(ContractError) as too_big:
                service.attach(cid, WORKSPACE, "huge.pine", "text/plain", b"a" * (ATTACHMENT_MAX_BYTES + 1))
            assert too_big.value.code == "attachment_too_large"

            # Unsupported binary extension is rejected
            with pytest.raises(ContractError) as bad_ext:
                service.attach(cid, WORKSPACE, "payload.exe", "application/octet-stream", b"MZ\x90\x00")
            assert bad_ext.value.code == "unsupported"

    asyncio.run(scenario())


def test_small_text_inlined_and_large_500kb_pine_spilled_for_chunked_read(tmp_path):
    """<=30 KB text stays inline in prompt context; 500 KB .pine spills to /.agent/attachments/ for chunked read_file."""

    async def scenario():
        small_body = "//@version=5\nindicator('Small')\nplot(close)\n"
        assert len(small_body.encode("utf-8")) <= INLINE_TEXT_ATTACHMENT_BYTES

        # Build a ~500 KB Pine script (>10,000 lines) with distinct sentinel lines near start and end
        lines = [f"// PINE_LINE_{i:05d} " + ("x" * 34) for i in range(1, 10201)]
        lines[0] = "//@version=5 // SENTINEL_HEAD_ALPHA"
        lines[-1] = "plot(close) // SENTINEL_TAIL_OMEGA"
        large_body = "\n".join(lines) + "\n"
        large_bytes = large_body.encode("utf-8")
        assert 480_000 <= len(large_bytes) <= 600_000

        captured_virtual_path: list[str] = []

        # Inspect prompt messages directly first, then run a real multi-step AI turn that calls read_file in chunks
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            model_id = "test-model"
            service.catalogue.put_model({"id": model_id, "connectionId": "local", "model": "test-model", "contextWindow": 128000, "tools": True})
            cid = service.store.create(WORKSPACE, model=model_id)["id"]
            small_att = service.attach(cid, WORKSPACE, "small.pine", "text/plain", small_body.encode("utf-8"))
            large_att = service.attach(cid, WORKSPACE, "mega_indicator.pine", "text/plain", large_bytes)

            conv = service.store.conversation(cid)
            model = service.catalogue.resolve(conv["modelId"])
            turn = service.store.new_turn(cid, WORKSPACE, "Check both scripts", attachments=[small_att["id"], large_att["id"]])
            msgs = await service.input_messages(turn, conv, model)

            materials_text = "\n".join(
                block["text"] for block in msgs[-1].content if isinstance(block, dict) and block.get("type") == "text"
            )
            # Small file is inlined directly
            assert "Attachment small.pine:" in materials_text
            assert "indicator('Small')" in materials_text

            # Large 500 KB .pine file is NOT inlined; metadata with path, bytes, and line count is injected
            assert "SENTINEL_HEAD_ALPHA" not in materials_text
            assert "SENTINEL_TAIL_OMEGA" not in materials_text
            assert f"({len(large_bytes)} bytes, {len(lines)} lines)" in materials_text
            match = re.search(r"(/.agent/attachments/[^\s]+mega_indicator\.pine)", materials_text)
            assert match is not None, materials_text
            captured_virtual_path.append(match.group(1))

        # Now verify the model can read the spilled 500 KB .pine file in chunks using read_file
        large_virtual = captured_virtual_path[0]
        # Compute expected virtual path dynamically in a fresh agent run via tool call
        async with agent(
            tmp_path / "run2",
            [
                AIMessage(content="ack"),
            ],
        ) as (service, _):
            model_id = "test-model"
            service.catalogue.put_model({"id": model_id, "connectionId": "local", "model": "test-model", "contextWindow": 128000, "tools": True})
            cid = service.store.create(WORKSPACE, model=model_id)["id"]
            large_att = service.attach(cid, WORKSPACE, "mega_indicator.pine", "text/plain", large_bytes)
            turn = service.store.new_turn(cid, WORKSPACE, "Inspect tail", attachments=[large_att["id"]])
            conv = service.store.conversation(cid)
            model = service.catalogue.resolve(conv["modelId"])
            msgs = await service.input_messages(turn, conv, model)
            materials_text = "\n".join(
                block["text"] for block in msgs[-1].content if isinstance(block, dict) and block.get("type") == "text"
            )
            match = re.search(r"(/.agent/attachments/[^\s]+mega_indicator\.pine)", materials_text)
            assert match is not None
            vpath = match.group(1)

            backend, _mw = await service.files.mount(turn)
            head_chunk = backend.read(vpath, offset=0, limit=5)
            tail_chunk = backend.read(vpath, offset=10195, limit=10)
            assert head_chunk.error is None and head_chunk.file_data is not None
            assert tail_chunk.error is None and tail_chunk.file_data is not None
            head_text = "\n".join(head_chunk.file_data["content"]) if isinstance(head_chunk.file_data["content"], list) else str(head_chunk.file_data["content"])
            tail_text = "\n".join(tail_chunk.file_data["content"]) if isinstance(tail_chunk.file_data["content"], list) else str(tail_chunk.file_data["content"])
            assert "SENTINEL_HEAD_ALPHA" in head_text
            assert "SENTINEL_TAIL_OMEGA" in tail_text
            assert "SENTINEL_TAIL_OMEGA" not in head_text
            assert large_virtual.endswith("mega_indicator.pine")

        # Also verify end-to-end tool call via Agent graph with read_file on spilled attachment
        fixed_att_id = "a1b2c3d4e5f6" + ("0" * 20)
        expected_vpath = f"/.agent/attachments/{fixed_att_id[:12]}-big_strategy.pine"
        async with agent(
            tmp_path / "run3",
            [
                native("read_file", {"file_path": expected_vpath, "offset": 10198, "limit": 5}, "tc_read_tail"),
                AIMessage(content="Tail verified."),
            ],
        ) as (service, _platform):
            model_id = "test-model"
            service.catalogue.put_model({"id": model_id, "connectionId": "local", "model": "test-model", "contextWindow": 128000, "tools": True})
            cid = service.store.create(WORKSPACE, model=model_id)["id"]
            large_att = service.attach(
                cid, WORKSPACE, "big_strategy.pine", "text/plain", large_bytes, attachment_id=fixed_att_id
            )
            await service.send(cid, WORKSPACE, "Read the tail of the attached Pine script", include_view=False, attachments=[large_att["id"]])
            await settled(service, cid)
            # Confirm step 1 received metadata (not raw 500 KB) and step 2 received the exact tail sentinel via read_file
            requests = service.model_runtime.chat_model.requests
            assert len(requests) >= 2
            tool_texts = [str(m.content) for m in requests[-1] if getattr(m, "tool_call_id", None) == "tc_read_tail"]
            assert tool_texts
            assert any("SENTINEL_TAIL_OMEGA" in txt for txt in tool_texts)

    asyncio.run(scenario())
