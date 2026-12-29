"""TALYX keeps only its own named configurations in a project's VS Code launch.json."""
import json

import pytest
from talyx_sdk import ContractError

from modules.developer.backend import vscode
from modules.developer.backend.vscode import module_attach, write_launch


def test_attach_configuration_merges_into_a_commented_launch_file(tmp_path):
    launch = tmp_path / ".vscode" / "launch.json"
    launch.parent.mkdir()
    launch.write_text('{\n  // Use IntelliSense\n  "version": "0.2.0",\n  "configurations": [\n'
                      '    {"name": "Mine", "type": "node", "url": "http://host//path", /* kept */},\n  ],\n}\n', encoding="utf-8")
    write_launch(tmp_path, [module_attach(tmp_path, "Signals", 101)])
    written = launch.stat().st_mtime_ns
    write_launch(tmp_path, [module_attach(tmp_path, "Signals", 101)])
    assert launch.stat().st_mtime_ns == written
    write_launch(tmp_path, [module_attach(tmp_path / "moved", "Signals", 202)])
    configurations = json.loads(launch.read_text(encoding="utf-8"))["configurations"]
    assert configurations[0] == {"name": "Mine", "type": "node", "url": "http://host//path"}
    assert [item["name"] for item in configurations] == ["Mine", "TALYX: Signals"]
    attach = configurations[1]
    assert attach["type"] == "debugpy" and attach["request"] == "attach" and attach["processId"] == 202
    assert attach["pathMappings"] == [{"localRoot": "${workspaceFolder}", "remoteRoot": str(tmp_path / "moved")}]


@pytest.mark.parametrize("content", ['{"configurations": [', '[]', '{"configurations": {}}', '{"configurations": ["Mine"]}'])
def test_a_launch_file_talyx_cannot_merge_into_is_reported_and_left_alone(tmp_path, content):
    launch = tmp_path / ".vscode" / "launch.json"
    launch.parent.mkdir()
    launch.write_text(content, encoding="utf-8")
    with pytest.raises(ContractError) as raised:
        write_launch(tmp_path, [module_attach(tmp_path, "Signals", 101)])
    assert raised.value.code == "invalid_input"
    assert launch.read_text(encoding="utf-8") == content


def test_a_launch_file_held_by_another_program_is_reported(tmp_path, monkeypatch):
    from talyx_sdk import atomic

    def denied(source, target, **_kwargs):
        raise PermissionError(13, "Access is denied", str(target))
    monkeypatch.setattr(atomic, "replace_atomic", denied)
    with pytest.raises(ContractError) as raised:
        write_launch(tmp_path, [module_attach(tmp_path, "Signals", 101)])
    assert raised.value.code == "unavailable"
    assert list((tmp_path / ".vscode").iterdir()) == []


def test_macos_vscode_discovery_and_open_folder(tmp_path, monkeypatch):
    import sys

    assert str(vscode.MACOS_SYSTEM_CODE).replace("\\", "/") == "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
    assert vscode.MACOS_USER_CODE_REL.as_posix() == "Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"

    # 1. PATH `code` always wins on all platforms.
    monkeypatch.setattr(vscode.shutil, "which", lambda name: "/usr/local/bin/code" if name == "code" else None)
    assert vscode.find_code_command(platform="darwin", home=tmp_path) == "/usr/local/bin/code"

    # 2. On darwin without `code` on PATH, discovers ~/Applications/Visual Studio Code.app/.../bin/code.
    monkeypatch.setattr(vscode.shutil, "which", lambda _name: None)
    user_code = tmp_path / vscode.MACOS_USER_CODE_REL
    user_code.parent.mkdir(parents=True)
    user_code.write_text("#!/bin/sh\n", encoding="utf-8")
    user_code.chmod(0o755)
    assert vscode.find_code_command(platform="darwin", home=tmp_path) == str(user_code)

    # 3. System /Applications bundle takes precedence over ~/Applications bundle when both exist.
    sys_code = tmp_path / "sys_apps" / "Visual Studio Code.app" / "Contents" / "Resources" / "app" / "bin" / "code"
    sys_code.parent.mkdir(parents=True)
    sys_code.write_text("#!/bin/sh\n", encoding="utf-8")
    sys_code.chmod(0o755)
    assert vscode.find_code_command(platform="darwin", macos_candidates=(sys_code, user_code)) == str(sys_code)

    # 4. On win32 without `code` on PATH, does not probe macOS app bundles and open_folder raises unavailable.
    assert vscode.find_code_command(platform="win32", home=tmp_path) is None
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(ContractError) as exc:
        vscode.open_folder(tmp_path)
    assert exc.value.code == "unavailable"
    assert "Add to PATH" in exc.value.message

    # 4b. On darwin without VS Code installed, error message uses macOS-appropriate guidance (never 'Add to PATH').
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(vscode.Path, "home", classmethod(lambda cls: tmp_path / "empty_home"))
    monkeypatch.setattr(vscode, "MACOS_SYSTEM_CODE", tmp_path / "missing-system-code")
    with pytest.raises(ContractError) as mac_exc:
        vscode.open_folder(tmp_path)
    assert mac_exc.value.code == "unavailable"
    assert "Add to PATH" not in mac_exc.value.message
    assert "Applications" in mac_exc.value.message or "Shell Command" in mac_exc.value.message

    # 5. On darwin, open_folder invokes spawn_detached with discovered bundle path and no Windows creationflags.
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(vscode.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(vscode, "MACOS_SYSTEM_CODE", tmp_path / "missing-system-code")
    spawned: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(vscode, "spawn_detached", lambda args, **kw: spawned.append((list(args), dict(kw))))
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    vscode.open_folder(project_dir)
    assert spawned == [([str(user_code), str(project_dir)], {})]


def test_debug_route_reads_the_selected_modules_current_pid_on_each_click(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from fastapi.testclient import TestClient

    from modules.developer.backend.app import Developer

    call = AsyncMock(side_effect=[
        [{"id": "other", "pid": 91}, {"id": "signals", "pid": 1234}],
        [{"id": "signals", "pid": 5678}], [{"id": "signals", "pid": None}], [],
    ])
    developer = Developer(SimpleNamespace(call=call), {
        "dataDir": str(tmp_path / "data/modules/developer"), "userDir": str(tmp_path / "user/developer"),
        "modulesDir": str(tmp_path / "modules")})
    root = tmp_path / "signals"
    root.mkdir()
    (root / "talyx.module.json").write_text('{"id":"signals","name":"Signals"}')
    project = developer.projects.open(str(root))
    url = f"/projects/{project['projectId']}/debug"
    opener = Mock()
    monkeypatch.setattr(vscode, "open_folder", opener)
    launch = root / ".vscode/launch.json"
    with TestClient(developer.routes()) as client:
        for pid in (1234, 5678):
            assert client.post(url).status_code == 200
            config, = json.loads(launch.read_bytes())["configurations"]
            assert config["processId"] == pid
            opener.assert_called_with(root)
        previous = launch.read_bytes()
        for _ in range(2):
            response = client.post(url)
            assert response.status_code == 503 and response.json()["error"]["code"] == "unavailable"
        assert launch.read_bytes() == previous
        assert opener.call_count == 2
