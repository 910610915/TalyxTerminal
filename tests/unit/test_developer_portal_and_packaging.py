"""Tests for Wave 2 Block 2A: Developer declarative portal, official development_support entries/templates,
and Host-delegated module packaging -> isolated ZIP install."""
from __future__ import annotations

import asyncio
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import authoring as chart_authoring
from modules.developer.backend.app import Developer
from modules.developer.backend.templates import create_module as create_template_module
from modules.market.backend import dev_support as market_dev_support
from modules.quant.backend.development_support import SourceLanguage
from tests.platform.harness import run, running

ROOT = Path(__file__).resolve().parents[2]


def _build_local_wheel(wheels_dir: Path, dist_name: str, module_name: str, value: str) -> Path:
    wheels_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = wheels_dir / f"{dist_name}-1.0.0-py3-none-any.whl"
    dist_info = f"{dist_name}-1.0.0.dist-info"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{module_name}.py", f"VALUE = {value!r}\n")
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: 1.0.0\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", "")
    return wheel_path


class _FakeDeveloperCtx:
    """Minimal Context double for unit-testing Developer portal & supports in isolation."""

    def __init__(
        self,
        *,
        extensions: list[dict],
        module_states: list[dict] | None = None,
        module_sources: list[dict] | None = None,
        extension_handler=None,
        contract_generator=None,
    ) -> None:
        self._extensions = list(extensions)
        self._watchers: list = []
        self._module_states = list(module_states or [])
        self._module_sources = list(module_sources or [])
        self._extension_handler = extension_handler
        self._contract_generator = contract_generator
        self.published: list[tuple[str, dict]] = []

    async def extensions(self, point: str) -> list[dict]:
        return list(self._extensions) if point == "development_support" else []

    def watch_extensions(self, point: str, callback) -> None:
        if point == "development_support":
            self._watchers.append(callback)

    def set_extensions(self, items: list[dict]) -> None:
        self._extensions = list(items)
        for cb in self._watchers:
            cb(list(items))

    async def call_extension(self, point: str, module_id: str, impl_id: str, action: str, payload: dict) -> dict:
        assert self._extension_handler is not None
        return await self._extension_handler(point, module_id, impl_id, action, payload)

    async def call(self, action: str, payload: dict, workspace: str | None = None):
        if action == "platform.modules.list":
            return list(self._module_states)
        if action == "platform.modules.sources":
            return list(self._module_sources)
        if action == "platform.modules.generate_contract":
            assert self._contract_generator is not None
            return await self._contract_generator(Path(payload["path"]))
        raise AssertionError(f"Unexpected platform call: {action}")

    async def publish(self, event: str, payload: dict) -> None:
        self.published.append((event, payload))


def test_portal_aggregates_entries_templates_third_party_and_hides_disabled(tmp_path: Path) -> None:
    async def scenario() -> None:
        data_dir = tmp_path / "data" / "developer"
        modules_dir = tmp_path / "installed-modules"
        user_dir = tmp_path / "user" / "developer"
        data_dir.mkdir(parents=True)
        modules_dir.mkdir(parents=True)
        user_dir.mkdir(parents=True)

        # Dot-prefixed staging/backup folders in installed-modules/ must never appear in Developer's portal.
        (modules_dir / ".stage-1234").mkdir()
        (modules_dir / ".backup-old-1").mkdir()

        # One unregistered local-dev module and one GitHub-installed external module.
        local_mod = modules_dir / "my_local_tool"
        local_mod.mkdir()
        (local_mod / "talyx.module.json").write_text(
            json.dumps({"manifestVersion": 5, "id": "my_local_tool", "name": "My Local Tool", "version": "0.1.0", "entries": {"backend": "backend.entry"}}),
            encoding="utf-8",
        )
        gh_mod = modules_dir / "ext_feed"
        gh_mod.mkdir()
        (gh_mod / "talyx.module.json").write_text(
            json.dumps({"manifestVersion": 5, "id": "ext_feed", "name": "Ext Feed", "version": "1.2.0", "entries": {"backend": "backend.entry"}}),
            encoding="utf-8",
        )
        zip_mod = modules_dir / "zip_feed"
        zip_mod.mkdir()
        (zip_mod / "talyx.module.json").write_text(
            json.dumps({"manifestVersion": 5, "id": "zip_feed", "name": "Zip Feed", "version": "1.0.0", "entries": {"backend": "backend.entry"}}),
            encoding="utf-8",
        )

        market_manifest = json.loads((ROOT / "modules" / "market" / "talyx.module.json").read_text(encoding="utf-8"))
        quant_manifest = json.loads((ROOT / "modules" / "quant" / "talyx.module.json").read_text(encoding="utf-8"))
        chart_manifest = json.loads((ROOT / "modules" / "chart" / "talyx.module.json").read_text(encoding="utf-8"))

        market_impl = {"moduleId": "market", **market_manifest["provides"]["developer.development_support"][0]}
        quant_impl = {"moduleId": "quant", **quant_manifest["provides"]["developer.development_support"][0]}
        chart_impl = {"moduleId": "chart", **chart_manifest["provides"]["developer.development_support"][0]}
        third_party_impl = {
            "moduleId": "ext_feed",
            "id": "custom_support",
            "descriptor": {
                "name": "Ext Feed scripts",
                "capabilities": ["entry", "template"],
                "entries": [
                    {"id": "feed_rule", "title": "Custom Feed Rule", "help": "Write an Ext Feed rule.", "category": "script"}
                ],
                "templates": [
                    {"templateId": "ext_plugin", "title": "Ext Feed Connector", "help": "Connector template.", "category": "other"}
                ],
            },
        }

        ctx = _FakeDeveloperCtx(
            extensions=[market_impl, quant_impl, chart_impl, third_party_impl],
            module_states=[
                {"id": "my_local_tool", "name": "My Local Tool", "version": "0.1.0", "description": "", "source": "installed", "enabled": True, "state": "ready", "problem": None, "pid": 123},
                {"id": "ext_feed", "name": "Ext Feed", "version": "1.2.0", "description": "External", "source": "installed", "enabled": True, "state": "ready", "problem": None, "pid": 456},
                {"id": "zip_feed", "name": "Zip Feed", "version": "1.0.0", "description": "Local ZIP install", "source": "installed", "enabled": True, "state": "ready", "problem": None, "pid": 789},
            ],
            module_sources=[
                {"moduleId": "ext_feed", "sourceType": "github", "repo": "https://github.com/example/ext-feed"},
                {"moduleId": "zip_feed", "sourceType": "local", "installedAsset": "zip_feed-1.0.0.zip"},
            ],
        )
        dev = Developer(ctx, {"dataDir": str(data_dir), "modulesDir": str(modules_dir), "userDir": str(user_dir)})
        await dev.start()

        portal = await dev.portal()
        template_keys = {(item["provider"], item["templateId"]) for item in portal["templates"]}
        assert ("developer", "panel_module") in template_keys
        assert ("developer", "backend_module") in template_keys
        assert ("market:market_dev", "market_data_source") in template_keys
        assert ("ext_feed:custom_support", "ext_plugin") in template_keys

        entry_keys = {(item["moduleId"], item["entryId"]) for item in portal["entries"]}
        assert entry_keys == {
            ("market", "screener_script"),
            ("quant", "research_code"),
            ("chart", "indicator_script"),
            ("ext_feed", "feed_rule"),
        }

        # Local dev module appears in projects (not externalModules); Community installs (GitHub and local ZIP) appear only in externalModules; dot dirs never appear.
        project_mod_ids = {item["moduleId"] for item in portal["projects"]}
        assert "my_local_tool" in project_mod_ids
        assert "ext_feed" not in project_mod_ids
        assert "zip_feed" not in project_mod_ids
        assert all(not Path(item["root"]).name.startswith(".") for item in portal["projects"])
        assert [item["moduleId"] for item in portal["externalModules"]] == ["ext_feed", "zip_feed"]

        # Disabling Market removes its entry and template immediately via watch_extensions.
        ctx.set_extensions([quant_impl, chart_impl, third_party_impl])
        portal_after = await dev.portal()
        assert ("market", "screener_script") not in {(i["moduleId"], i["entryId"]) for i in portal_after["entries"]}
        assert ("market:market_dev", "market_data_source") not in {(i["provider"], i["templateId"]) for i in portal_after["templates"]}

    asyncio.run(scenario())


def test_official_development_support_handlers(tmp_path: Path) -> None:
    async def scenario() -> None:
        # Market entry + template
        m_entry = await market_dev_support.invoke(
            {"capability": "entry", "command": "open", "target": {"entryId": "screener_script"}},
            None,
        )
        assert m_entry == {"openTarget": {"module": "market", "panelType": "main", "objectId": "screen:script"}}

        m_tmpl = await market_dev_support.invoke(
            {"capability": "template", "command": "render", "target": {"templateId": "market_data_source", "moduleId": "demo_feed", "name": "Demo Feed", "author": "Alice"}},
            None,
        )
        assert "talyx.module.json" in m_tmpl["files"]
        assert "backend/entry.py" in m_tmpl["files"]
        assert "tests/test_source.py" in m_tmpl["files"]
        manifest = json.loads(m_tmpl["files"]["talyx.module.json"])
        assert manifest["author"] == "Alice"
        assert manifest["provides"]["market.data_source"][0]["descriptor"]["sourceIds"] == ["demo_feed"]

        # Quant entry
        q_lang = SourceLanguage(None, None, None, None, None)
        q_entry = await q_lang.invoke(
            {"capability": "entry", "command": "open", "target": {"entryId": "research_code"}},
            None,
        )
        assert q_entry == {"openTarget": {"module": "quant", "panelType": "workspace", "objectId": "objects"}}

        # Chart entry: folder when empty, newest .py file when present
        user_dir = tmp_path / "user"
        user_dir.mkdir()

        class _Plat:
            async def storage(self) -> dict:
                return {"userDir": str(user_dir)}

        call = SimpleNamespace(process=SimpleNamespace(ctx=SimpleNamespace(platform=_Plat())))
        c_empty = await chart_authoring.invoke(
            {"capability": "entry", "command": "open", "target": {"entryId": "indicator_script"}},
            call,
        )
        assert c_empty["openTarget"]["module"] == "developer"
        assert c_empty["openTarget"]["objectId"].startswith("folder:")
        ind_dir = user_dir / "indicators"
        assert ind_dir.is_dir()

        sample_ind = ind_dir / "my_ema.py"
        sample_ind.write_text("# sample indicator\n", encoding="utf-8")
        c_existing = await chart_authoring.invoke(
            {"capability": "entry", "command": "open", "target": {"entryId": "indicator_script"}},
            call,
        )
        assert c_existing["openTarget"]["module"] == "developer"
        assert c_existing["openTarget"]["objectId"] == "file:" + sample_ind.resolve().as_uri()

    asyncio.run(scenario())


def test_market_template_create_add_requirement_package_and_install_in_isolated_host(tmp_path: Path) -> None:
    """End-to-end Wave 2 Block 2A criterion:
    Market template -> add extra python.requirements -> Host-delegated package_module (strips __pycache__/.git,
    rejects unsaved buffers, builds contract in target module's own venv) -> install ZIP cleanly in isolated Host."""
    async def scenario() -> None:
        wheels_dir = tmp_path / "wheels"
        wheel = _build_local_wheel(wheels_dir, "talyx_pkg_probe", "talyx_pkg_probe", "from-custom-venv")

        # Minimal official root with a stub "market" so Host starts in < 1s while validating real dependencies.
        fake_official = tmp_path / "fake-official"
        dummy_market = fake_official / "market"
        dummy_market.mkdir(parents=True)
        (dummy_market / "talyx.module.json").write_text(
            json.dumps({"manifestVersion": 5, "id": "market", "name": "Market", "version": "1.0.0", "entries": {"backend": "backend.entry"}}),
            encoding="utf-8",
        )
        (dummy_market / "backend").mkdir()
        (dummy_market / "backend" / "__init__.py").write_text("", encoding="utf-8")
        (dummy_market / "backend" / "entry.py").write_text(
            'from talyx_sdk.declare import Module\nmodule = Module("market")\n',
            encoding="utf-8",
        )
        (dummy_market / "public").mkdir()
        (dummy_market / "public" / "contract.json").write_text(
            json.dumps({"contractVersion": 5, "module": "market", "actions": {}, "streams": {}, "events": {}, "extensionPoints": {}, "settings": {}, "$defs": {}}),
            encoding="utf-8",
        )

        # Host 1: authoring environment where Developer creates and packages the module.
        async with running(tmp_path / "author-app", official_root=fake_official, wait=("market",)) as author_plat:
            author_host = author_plat.host

            async def ext_handler(point: str, module_id: str, impl_id: str, action: str, payload: dict) -> dict:
                assert (point, module_id, impl_id, action) == ("development_support", "market", "market_dev", "invoke")
                return await market_dev_support.invoke(payload, None)

            market_manifest = json.loads((ROOT / "modules" / "market" / "talyx.module.json").read_text(encoding="utf-8"))
            market_impl = {"moduleId": "market", **market_manifest["provides"]["developer.development_support"][0]}
            ctx = _FakeDeveloperCtx(
                extensions=[market_impl],
                extension_handler=ext_handler,
                contract_generator=lambda p: author_host.generate_contract(str(p)),
            )
            dev_dir = tmp_path / "author-dev-data"
            dev_dir.mkdir(parents=True)
            dev = Developer(
                ctx,
                {
                    "dataDir": str(dev_dir),
                    "modulesDir": str(author_host.catalog.installed_root),
                    "userDir": str(tmp_path / "author-user" / "developer"),
                },
            )
            await dev.start()

            created = await dev.create_module(
                "Sample Feed",
                "sample_feed",
                template_provider="market:market_dev",
                template_id="market_data_source",
                author="Test Author",
            )
            mod_dir = Path(created["directory"])
            assert (mod_dir / "public" / "contract.json").is_file()

            # Verify the template's generated offline tests actually pass as generated (in a worker thread so asyncio.run works).
            def _run_template_tests() -> None:
                import importlib
                sys.path.insert(0, str(mod_dir.parent))
                try:
                    test_mod = importlib.import_module("sample_feed.tests.test_source")
                    test_mod.test_configure_preserves_and_clears_secret()
                    test_mod.test_describe_catalog_history_and_quotes()
                finally:
                    sys.path.remove(str(mod_dir.parent))

            await asyncio.to_thread(_run_template_tests)

            # Add a real local wheel requirement and import it in backend/entry.py so contract generation
            # MUST run inside the target module's dedicated venv via Host (not Developer's own sys.executable).
            manifest = json.loads((mod_dir / "talyx.module.json").read_text(encoding="utf-8"))
            manifest["python"] = {"requirements": [str(wheel)]}
            (mod_dir / "talyx.module.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            entry_src = (
                (mod_dir / "backend" / "entry.py").read_text(encoding="utf-8")
                + "\nimport talyx_pkg_probe\nfrom talyx_sdk.declare import Model\n\n\n"
                + "class ProbeIn(Model):\n    pass\n\n\nclass ProbeOut(Model):\n    value: str\n\n\n"
                + '@module.action(effects=["read"])\n'
                + 'async def probe(input: ProbeIn, call: Call) -> ProbeOut:\n'
                + '    """Return value from the module venv wheel."""\n'
                + '    return ProbeOut(value=talyx_pkg_probe.VALUE)\n'
            )
            (mod_dir / "backend" / "entry.py").write_text(entry_src, encoding="utf-8")

            # Drop junk directories/files that package_module must exclude.
            (mod_dir / "__pycache__").mkdir(exist_ok=True)
            (mod_dir / "__pycache__" / "junk.pyc").write_bytes(b"pyc")
            (mod_dir / ".git").mkdir(exist_ok=True)
            (mod_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (mod_dir / ".venv").mkdir(exist_ok=True)
            (mod_dir / ".venv" / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")

            # Unsaved buffer in project must block packaging cleanly.
            opened = await dev.documents.open({"source": {"kind": "file", "uri": (mod_dir / "AGENTS.md").resolve().as_uri()}}, None)
            await dev.documents.edit({"documentId": opened["documentId"], "expectedVersion": opened["version"], "content": "# edited\n"}, None)
            with pytest.raises(ContractError) as exc_info:
                await dev.package_module(created["projectId"])
            assert exc_info.value.code == "conflict"
            await dev.documents.save({"documentId": opened["documentId"]}, None)

            # Package ZIP (delegating contract generation to Host's per-module venv!).
            packaged = await dev.package_module(created["projectId"])
            zip_path = Path(packaged["file"]["path"])
            assert zip_path.is_file()
            assert packaged["moduleId"] == "sample_feed"
            assert packaged["version"] == "0.1.0"
            assert packaged["filesCount"] >= 6

            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                assert "sample_feed/talyx.module.json" in names
                assert "sample_feed/public/contract.json" in names
                assert all("__pycache__" not in n and ".git/" not in n and ".venv/" not in n and not n.endswith(".pyc") for n in names)
                contract_in_zip = json.loads(zf.read("sample_feed/public/contract.json").decode("utf-8"))
                assert "probe" in contract_in_zip["actions"]

        # Host 2: fresh isolated environment installs the packaged ZIP via inspect_source + install!
        async with running(tmp_path / "consumer-app", official_root=fake_official, wait=("market",)) as consumer_plat:
            consumer_host = consumer_plat.host
            inspected = await consumer_host.inspect_source(str(zip_path))
            assert inspected["id"] == "sample_feed"
            assert inspected["hasContract"] is True
            assert inspected["compatible"] is True
            state = await consumer_host.install(None, staging_token=inspected["stagingToken"], source_kind="local")
            assert state["id"] == "sample_feed"
            await consumer_plat.ready("sample_feed")
            reply = await consumer_plat.call("sample_feed.probe", {})
            assert reply == {"value": "from-custom-venv"}

    run(scenario())


def test_builtin_backend_module_template_generates_valid_contract(tmp_path: Path) -> None:
    async def scenario() -> None:
        from modules.developer.backend.templates import render_builtin_template

        files, open_file = render_builtin_template("backend_module", "pure_svc", "Pure Service", author="Dev")
        assert open_file == "backend/entry.py"
        manifest = json.loads(files["talyx.module.json"])
        assert "frontend" not in manifest["entries"]
        assert manifest["author"] == "Dev"

        mod_id, directory = await create_template_module(tmp_path, "Pure Service", "pure_svc", rendered_files=files)
        assert mod_id == "pure_svc"
        contract = json.loads((directory / "public" / "contract.json").read_text(encoding="utf-8"))
        assert "ping" in contract["actions"]

    asyncio.run(scenario())


def test_market_template_passes_source_admin_and_relative_package_path(tmp_path: Path) -> None:
    import importlib.util

    from modules.developer.backend.packaging import _resolve_output_path
    from modules.market.backend.app import Market
    from modules.market.backend.sources.extension import ExtensionSource

    # 1. Relative outputPath resolves under project root, not process CWD
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    resolved = _resolve_output_path(proj_root, "demo_src", "0.1.0", "out/custom")
    assert resolved == (proj_root / "out" / "custom.zip").resolve()

    # 2. Freshly generated Market Data Source template passes SourceAdmin.test() with zero failures
    rendered = market_dev_support.render_market_data_source("tpl_feed", "Template Feed")
    mod_dir = tmp_path / "tpl_feed"
    for rel, content in rendered["files"].items():
        p = mod_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    manifest = json.loads((mod_dir / "talyx.module.json").read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location("tpl_feed_entry", mod_dir / "backend" / "entry.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FakePlatform:
        def __init__(self) -> None:
            self._s: dict[str, str] = {}

        async def secret(self, k: str):
            return self._s.get(k)

        async def set_secret(self, k: str, v: str | None):
            if v is None:
                self._s.pop(k, None)
            else:
                self._s[k] = v

        async def secret_configured(self, k: str) -> bool:
            return k in self._s

    from modules.market.backend.models.sources import SourceQuotesOutput

    class _TplCtx:
        def __init__(self) -> None:
            self.platform = _FakePlatform()

        async def call_extension(self, _point, _mod_id, _impl_id, method, payload):
            call = SimpleNamespace(process=SimpleNamespace(ctx=self))
            ans = await getattr(mod, method)(payload, call)
            if method == "quotes":
                SourceQuotesOutput.model_validate(ans)
            return ans

    async def scenario() -> None:
        market = Market(_TplCtx(), tmp_path / "mkt")
        await market.start(load_catalogs=False)
        try:
            ext_item = {"moduleId": "tpl_feed", **manifest["provides"]["market.data_source"][0]}
            market.registry.add(ExtensionSource(market, ext_item))
            result = await market.admin.test("tpl_feed")
            assert result["failed"] == [], f"Template failed SourceAdmin checks: {result['failed']}"
            assert result["passed"] >= 10
            await market.registry.refresh("tpl_feed")
            found = await market.instruments.search({"query": "TPL_FEED:BTC"})
            assert any(r["instrument"]["venueId"] == "tpl_feed" and r["instrument"]["symbol"] == "BTC" for r in found["results"])
        finally:
            await market.close()

    asyncio.run(scenario())


def test_packaging_preserves_manifest_referenced_dist_and_build_dirs_only(tmp_path: Path) -> None:
    from modules.developer.backend.packaging import package_module_dir

    async def fake_generate_contract(directory: Path) -> None:
        (directory / "public").mkdir(exist_ok=True)
        (directory / "public" / "contract.json").write_text(
            json.dumps({"contractVersion": 5, "module": "built_ui", "actions": {}, "streams": {}, "events": {}, "extensionPoints": {}, "settings": {}, "$defs": {}}),
            encoding="utf-8",
        )

    async def scenario() -> None:
        mod_dir = tmp_path / "built_ui"
        (mod_dir / "backend").mkdir(parents=True)
        (mod_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
        (mod_dir / "backend" / "entry.py").write_text('from talyx_sdk.declare import Module\nmodule = Module("built_ui")\n', encoding="utf-8")
        # Frontend entry lives inside frontend/dist/, with a sibling chunk and asset.
        (mod_dir / "frontend" / "dist" / "assets").mkdir(parents=True)
        (mod_dir / "frontend" / "dist" / "module.js").write_text("export function activate() {}\n", encoding="utf-8")
        (mod_dir / "frontend" / "dist" / "chunk.js").write_text("export const x = 1;\n", encoding="utf-8")
        (mod_dir / "frontend" / "dist" / "assets" / "icon.svg").write_text("<svg/>\n", encoding="utf-8")
        # Unreferenced top-level dist/ and build/ artifacts must still be skipped.
        (mod_dir / "dist").mkdir()
        (mod_dir / "dist" / "stale.bin").write_bytes(b"old")
        (mod_dir / "build").mkdir()
        (mod_dir / "build" / "temp.o").write_bytes(b"obj")
        (mod_dir / "talyx.module.json").write_text(
            json.dumps({
                "manifestVersion": 5,
                "id": "built_ui",
                "name": "Built UI",
                "version": "1.0.0",
                "entries": {"backend": "backend.entry", "frontend": "frontend/dist/module.js"},
            }),
            encoding="utf-8",
        )

        packaged = await package_module_dir(mod_dir, output_path=None, generate_contract_fn=fake_generate_contract)
        zip_path = Path(packaged["file"]["path"])
        assert zip_path.is_file()
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
        assert "built_ui/frontend/dist/module.js" in names
        assert "built_ui/frontend/dist/chunk.js" in names
        assert "built_ui/frontend/dist/assets/icon.svg" in names
        assert "built_ui/dist/stale.bin" not in names
        assert "built_ui/build/temp.o" not in names

        # Also verify top-level build/ is preserved when entries.frontend points directly to build/module.js.
        (mod_dir / "build" / "module.js").write_text("export function activate() {}\n", encoding="utf-8")
        (mod_dir / "talyx.module.json").write_text(
            json.dumps({
                "manifestVersion": 5,
                "id": "built_ui",
                "name": "Built UI",
                "version": "1.0.1",
                "entries": {"backend": "backend.entry", "frontend": "build/module.js"},
            }),
            encoding="utf-8",
        )
        out_zip = tmp_path / "custom-out.zip"
        packaged2 = await package_module_dir(mod_dir, output_path=str(out_zip), generate_contract_fn=fake_generate_contract)
        with zipfile.ZipFile(packaged2["file"]["path"]) as zf:
            names2 = set(zf.namelist())
        assert "built_ui/build/module.js" in names2
        assert "built_ui/frontend/dist/module.js" not in names2
        assert "built_ui/dist/stale.bin" not in names2

        # When entries.frontend lives directly under top-level dist/, prior dist/*.zip packages
        # must NEVER be recursively packed into subsequent version builds.
        (mod_dir / "dist" / "module.js").write_text("export function activate() {}\n", encoding="utf-8")
        (mod_dir / "talyx.module.json").write_text(
            json.dumps({
                "manifestVersion": 5,
                "id": "built_ui",
                "name": "Built UI",
                "version": "2.0.0",
                "entries": {"backend": "backend.entry", "frontend": "dist/module.js"},
            }),
            encoding="utf-8",
        )
        pkg_v200 = await package_module_dir(mod_dir, output_path=None, generate_contract_fn=fake_generate_contract)
        assert Path(pkg_v200["file"]["path"]).name == "built_ui-2.0.0.zip"

        (mod_dir / "talyx.module.json").write_text(
            json.dumps({
                "manifestVersion": 5,
                "id": "built_ui",
                "name": "Built UI",
                "version": "2.0.1",
                "entries": {"backend": "backend.entry", "frontend": "dist/module.js"},
            }),
            encoding="utf-8",
        )
        pkg_v201 = await package_module_dir(mod_dir, output_path=None, generate_contract_fn=fake_generate_contract)
        with zipfile.ZipFile(pkg_v201["file"]["path"]) as zf:
            names3 = set(zf.namelist())
        assert "built_ui/dist/module.js" in names3
        assert "built_ui/dist/built_ui-2.0.0.zip" not in names3
        assert "built_ui/dist/built_ui-2.0.1.zip" not in names3

    asyncio.run(scenario())


def test_templates_safely_escape_quotes_braces_and_backslashes_in_module_name(tmp_path: Path) -> None:
    import ast
    import importlib.util

    from modules.developer.backend.templates import backend_module_files
    from modules.developer.backend.templates import files as panel_module_files

    tricky_names = [
        'Alpha "Beta" {evil}',
        'Quote """Triple""" \\ {1/0}',
        "Line1\nLine2 'Single' \"Double\" {x}",
    ]
    for idx, tricky in enumerate(tricky_names):
        mod_id = f"tricky_mod_{idx}"
        for rendered in (panel_module_files(mod_id, tricky), backend_module_files(mod_id, tricky)):
            src = rendered["backend/entry.py"]
            ast.parse(src)  # Must never produce SyntaxError

        # Execute backend_module_files ping action to confirm runtime output is exact and never evaluates {braces}.
        backend_rendered = backend_module_files(mod_id, tricky)
        entry_path = tmp_path / f"{mod_id}_entry.py"
        entry_path.write_text(backend_rendered["backend/entry.py"], encoding="utf-8")
        mod_name = f"test_{mod_id}"
        spec = importlib.util.spec_from_file_location(mod_name, entry_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
            reply = asyncio.run(mod.ping(mod.PingInput(message="ok"), None))
            assert reply.reply == f"{tricky}: ok"
        finally:
            sys.modules.pop(mod_name, None)


def test_external_local_module_reload_syncs_updated_source_directory(tmp_path: Path) -> None:
    """Editing an external module folder outside installed-modules/ and running the Developer external reload
    sequence (generate_contract + local upgrade) updates installed-modules/<id> and runs the new code."""
    from modules.developer.backend.templates import backend_module_files

    async def scenario() -> None:
        ext_root = tmp_path / "external_projects" / "ext_counter"
        ext_root.mkdir(parents=True)
        for rel, content in backend_module_files("ext_counter", "Ext Counter").items():
            target = ext_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        fake_official = tmp_path / "fake-official"
        fake_official.mkdir()
        async with running(tmp_path / "host-app", official_root=fake_official, wait=()) as plat:
            state = await plat.call("platform.modules.install", {"path": str(ext_root), "sourceKind": "local"})
            assert state["id"] == "ext_counter"
            await plat.ready("ext_counter")
            first = await plat.call("ext_counter.ping", {"message": "v1"})
            assert first == {"reply": "Ext Counter: v1"}

            # Edit the external source directory (NOT installed-modules/ext_counter), keeping the same version.
            entry_file = ext_root / "backend" / "entry.py"
            updated_src = entry_file.read_text(encoding="utf-8").replace(
                'return PingOutput(reply=f"{MODULE_NAME}: {input.message}")',
                'return PingOutput(reply=f"UPDATED-{MODULE_NAME}: {input.message}")',
            )
            entry_file.write_text(updated_src, encoding="utf-8")

            # Developer's external-directory reload sequence: generate_contract + local upgrade.
            await plat.call("platform.modules.generate_contract", {"path": str(ext_root)})
            reloaded = await plat.call(
                "platform.modules.upgrade",
                {
                    "path": str(ext_root),
                    "sourceKind": "local",
                    "allowDowngrade": True,
                    "expectedId": "ext_counter",
                },
            )
            assert reloaded["state"] == "ready"
            second = await plat.call("ext_counter.ping", {"message": "v2"})
            assert second == {"reply": "UPDATED-Ext Counter: v2"}

    run(scenario())
