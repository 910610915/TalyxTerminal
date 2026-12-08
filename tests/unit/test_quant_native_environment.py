"""Fixed native wheels keep their exact filenames when the repository relocates; uv steps download through the system proxy."""
import asyncio
from pathlib import Path

import pytest

from modules.quant.backend.native_environment import project_lock
from modules.quant.backend.project_paths import local_path


def test_relocated_local_version_wheel_is_a_real_file(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".python-version").write_text("3.13.13", encoding="utf8")
    runtime = tmp_path / "runtime"
    wheels = runtime / "wheels"
    wheels.mkdir(parents=True)
    filename = "nautilus_trader-2.0.0rc6+talyx.3-cp313-cp313-win_amd64.whl"
    wheel = wheels / filename
    wheel.write_bytes(b"isolated filename fixture")
    monkeypatch.setattr("modules.quant.backend.native_environment.RUNTIME", runtime)
    baseline = runtime / "strategy.lock"
    baseline.write_text("nautilus-trader @ file:///Z:/old/modules/quant/runtime/wheels/" + filename.replace("+", "%2B") + " --hash=sha256:test\n", encoding="utf8")
    lock, origin = asyncio.run(project_lock(None, {"engine": "nautilus", "workbench": "strategy"},
        {"snapshotPath": str(source)}, tmp_path, baseline))
    uri = lock.split(" @ ", 1)[1].split(" ", 1)[0]
    assert local_path(uri) == wheel.resolve()
    assert local_path(uri).read_bytes() == b"isolated filename fixture"
    assert origin["pythonVersion"] == "3.13.13"


def test_repository_relative_bundled_wheel_resolves_against_runtime(tmp_path):
    from modules.quant.backend.native_environment import bundled_wheels
    runtime = tmp_path / "checkout" / "modules/quant/runtime"
    wheel = runtime / "wheels/nautilus_trader-2.0.0rc6+talyx.17-cp313-cp313-win_amd64.whl"
    wheel.parent.mkdir(parents=True)
    wheel.write_bytes(b"fixed")
    lock = ("nautilus-trader @ file:./modules/quant/runtime/wheels/nautilus_trader-2.0.0rc6%2Btalyx.17-cp313-cp313-win_amd64.whl \\\n"
            "    --hash=sha256:test\nnumpy==2.4.6\n")
    resolved = bundled_wheels(lock, runtime)
    uri = resolved.split(" @ ", 1)[1].split(" ", 1)[0]
    assert local_path(uri) == wheel.resolve()
    assert resolved.endswith("--hash=sha256:test\nnumpy==2.4.6\n")


def proxied(monkeypatch):
    """A system proxy for every host, as Windows would report it."""
    from talyx_sdk import network
    monkeypatch.setattr(network, "_windows_proxy_settings", lambda: {"ProxyEnable": 1, "ProxyServer": "socks=proxy.test:1080"})
    monkeypatch.setattr(network.request, "getproxies_environment", lambda: {})


@pytest.mark.slow
def test_adding_packages_resolves_through_the_system_proxy(tmp_path, monkeypatch):
    import shutil
    import sys

    from modules.quant.backend.packages import UserPackages
    proxied(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda name: sys.executable)  # stands in for uv: says the proxy it was given
    code, said = asyncio.run(UserPackages.uv(None, ["-c", "import os,sys; sys.stderr.write(os.environ['HTTPS_PROXY'])"], tmp_path))
    assert (code, said) == (0, "socks5h://proxy.test:1080")


def test_an_original_project_resolves_through_the_system_proxy(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace
    proxied(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda name: "uv")
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text('[project]\nname = "original"\nversion = "1"\n', encoding="utf8")
    launched = []

    class Processes:
        async def start(self, launch):
            launched.append(launch)
            argv = launch["argv"]
            Path(argv[argv.index("--output-file") + 1]).write_text("", encoding="utf8")
            return {"lease": 1}

        async def status(self, lease):
            return {"running": False}

        async def wait(self, lease):
            return 0

        async def close(self, lease):
            pass

    asyncio.run(project_lock(SimpleNamespace(processes=Processes()), {"workbench": "research"},
                             {"snapshotPath": str(source)}, tmp_path, None))
    launch, = launched
    assert launch["argv"][:3] == ["uv", "pip", "compile"]
    assert launch["env"]["HTTP_PROXY"] == launch["env"]["HTTPS_PROXY"] == "socks5h://proxy.test:1080"
