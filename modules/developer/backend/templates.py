"""A new TALYX module from Developer's template: a backend with one action and a panel that calls it, in the folder
where TALYX keeps the modules the user installs, so it is enabled, reloaded and uninstalled like any of them.

The frontend is plain JavaScript (ES modules): TALYX loads it as it is, with React and ``@talyx/sdk`` from the
window, so the module needs no build step."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import mark, t
from talyx_sdk.jobs import spawn

PLATFORM = Path(__file__).resolve().parents[3]
CONTRACT_GENERATE_TIMEOUT = 60.0


MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

BUILTIN_TEMPLATES: tuple[dict[str, str], ...] = (
    {
        "provider": "developer",
        "moduleId": "developer",
        "supportId": "builtin",
        "templateId": "panel_module",
        "title": mark("Module with UI panel"),
        "help": mark("Python backend action paired with a plain JavaScript panel using React and @talyx/sdk (no build step)."),
        "category": "module",
        "icon": "blocks",
    },
    {
        "provider": "developer",
        "moduleId": "developer",
        "supportId": "builtin",
        "templateId": "backend_module",
        "title": mark("Backend-only service module"),
        "help": mark("Python backend declaring public actions, events, or extension implementations without a frontend panel."),
        "category": "module",
        "icon": "terminal",
    },
)


def module_id(name: str) -> str:
    """A module id from its name: lowercase letters, digits and underscores, starting with a letter."""
    value = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    value = re.sub(r"^[^a-z]+", "", value)[:64]
    if not value:
        raise ContractError("invalid_input", t("Name the module with at least one letter, or give its id."))
    return value


def _safe_py_doc(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _safe_js_comment(text: str) -> str:
    return re.sub(r"[\r\n\u2028\u2029]+", " ", text)


def files(identifier: str, name: str, *, author: str | None = None) -> dict[str, str]:
    manifest: dict[str, object] = {
        "manifestVersion": 5,
        "id": identifier,
        "name": name,
        "version": "0.1.0",
        "description": f"{name}, written in Developer.",
        **({"author": author.strip()} if author and author.strip() else {}),
        "entries": {"backend": "backend.entry", "frontend": "frontend/module.js"},
        "panels": {"main": {"title": name, "icon": "module", "launcher": True,
                            "description": f"{name}'s panel."}},
    }
    py_doc = _safe_py_doc(name)
    js_comment = _safe_js_comment(name)
    id_json = json.dumps(identifier)
    greet_action = json.dumps(f"{identifier}.greet")
    backend = f'''"""{py_doc}: what the module offers. Its contract (public/contract.json) and clients are generated from this
file each time the module is reloaded in Developer."""
from talyx_sdk.declare import Model, Module
from talyx_sdk.process import Call

module = Module({id_json})


class GreetInput(Model):
    name: str
    """Who to greet."""


class Greeting(Model):
    message: str


@module.action(effects=["read"])
async def greet(input: GreetInput, call: Call) -> Greeting:
    """Greet someone by name. Example: {{"name": "Ada"}}."""
    return Greeting(message=f"Hello, {{input.name}}!")
'''
    frontend = f'''// {js_comment}'s panel. Plain JavaScript: TALYX loads this file as it is (React and @talyx/sdk come from the window).
import React, {{ useState }} from "react";
import {{ createRoot }} from "react-dom/client";
import {{ TxButton, TxInput, TxRoot }} from "@talyx/sdk";

const h = React.createElement;

function Greeting({{ ctx }}) {{
  const [name, setName] = useState("World");
  const [message, setMessage] = useState("");
  const [problem, setProblem] = useState("");
  const greet = async () => {{
    setProblem("");
    try {{ setMessage((await ctx.actions.call({greet_action}, {{ name }})).message); }}
    catch (error) {{
      const reason = error?.details?.reason;
      setProblem(reason ? `${{error.message}}: ${{reason}}` : error.message);
    }}
  }};
  return h("section", {{ style: {{ padding: 16, display: "grid", gap: 8, maxWidth: 360 }} }},
    h(TxInput, {{ "aria-label": "Name", value: name, onChange: event => setName(event.target.value) }}),
    h(TxButton, {{ variant: "primary", disabled: !name.trim(), onClick: () => void greet() }}, "Greet"),
    h("p", {{ "aria-live": "polite" }}, problem || message));
}}

export function activate(ctx) {{
  ctx.panels.provide("main", (element, panel) => {{
    const root = createRoot(element);
    root.render(h(TxRoot, {{ overlay: panel.overlayRoot }}, h(Greeting, {{ ctx: panel }})));
    return {{ dispose: () => root.unmount() }};
  }});
}}
'''
    instructions = f"""# {name}

A TALYX module (manifest version 5). Select this project in Developer and click Use in TALYX for the first install.
After saving changes, click Reload — contract generation for third-party modules runs purely in Python and requires no
Node.js installation. Read the Module development guide and TALYX SDK references in Developer's Help before changing it.

- `talyx.module.json` is written by hand: id, name, entries, the modules it calls (`requires`), extension points it
  implements (`provides`), its panels and views. `python.requirements` lists extra Python packages; TALYX builds an
  isolated Python environment on top of its own packages.
- `backend/entry.py` declares what the module offers with `talyx_sdk.declare.Module`: actions (typed input and
  output, a docstring people and AI read, and their effects), streams, events, settings, and extension implementations
  (`module.implement("owner.point", id, actions=..., streams=...)`).
- `public/` (`contract.json` and `python/client.py`) is generated from the declarations on Reload without Node. Do not
  edit it by hand; commit `public/contract.json` when packaging a zip or repository for Install from file.
- `frontend/module.js` (omit `entries.frontend` for backend-only modules) exports `activate(ctx)` and provides every
  panel and view the manifest declares. It is loaded as plain JavaScript, with `react`, `react-dom/client` and
  `@talyx/sdk` from the window.
- Other modules are reached only through their public actions, streams and events, and only those listed in `requires`.
- Secrets: store and read API keys through `call.process.ctx.platform` (`set_secret`, `secret`, `secret_configured`)
  instead of plaintext files or environment variables. Pass `None` (not `""`) to delete a secret.
- Implementing `market.data_source`: add `"requires": {{"market": {{}}}}` and declare the source under
  `"provides": {{"market.data_source": [...]}}`. Use the same lowercase venue id across `sourceIds`, `describe()`
  `scope.venues`, and contract `venueId`. Market resolves custom `VENUE:SYMBOL` tickers from `catalog`
  (`type: "contract"`), not `search`. Handle empty `configure({{"sourceId": ..., "values": {{}}}})` calls on startup or
  reload without clearing saved secrets, and return
  `{{"keyConfigured": await call.process.ctx.platform.secret_configured(...)}}`.
"""
    return {"talyx.module.json": json.dumps(manifest, indent=2) + "\n", "backend/__init__.py": "",
            "backend/entry.py": backend, "frontend/module.js": frontend, "AGENTS.md": instructions,
            ".gitignore": "__pycache__/\n*.pyc\ndist/\n"}


def backend_module_files(identifier: str, name: str, *, author: str | None = None) -> dict[str, str]:
    """A pure Python backend TALYX module without a frontend panel."""
    manifest: dict[str, object] = {
        "manifestVersion": 5,
        "id": identifier,
        "name": name,
        "version": "0.1.0",
        "description": f"{name} backend service module.",
        **({"author": author.strip()} if author and author.strip() else {}),
        "entries": {"backend": "backend.entry"},
    }
    py_doc = _safe_py_doc(name)
    id_json = json.dumps(identifier)
    name_literal = repr(name)
    backend = f'''"""{py_doc}: pure Python backend module. Its contract (public/contract.json) is generated from this file."""
from talyx_sdk.declare import Model, Module
from talyx_sdk.process import Call

module = Module({id_json})
MODULE_NAME = {name_literal}


class PingInput(Model):
    message: str = "ping"
    """Optional message to echo back."""


class PingOutput(Model):
    reply: str


@module.action(effects=["read"])
async def ping(input: PingInput, call: Call) -> PingOutput:
    """Echo a message to verify the backend module is running. Example: {{"message": "hello"}}."""
    return PingOutput(reply=f"{{MODULE_NAME}}: {{input.message}}")
'''
    instructions = f"""# {name}

A backend-only TALYX module (manifest version 5). It declares Python actions and optional extension
implementations in `backend/entry.py` and omits `entries.frontend`.

- Click **Use in TALYX** in Developer to install and start it, **Reload** after edits to regenerate
  `public/contract.json` and restart only this module, and **Package ZIP** (`developer.projects.package_module`)
  to export a distributable archive.
- External modules require `entries.backend` (`entries.frontend` is optional).
- Add extra PyPI dependencies under `python.requirements` in `talyx.module.json`; TALYX builds an
  isolated per-module Python environment.
- Optional publishing metadata in `talyx.module.json`: `author`, `homepage`, `repository`
  (`https://github.com/<owner>/<repo>`), and `minPlatformVersion`.
- Store API keys via `call.process.ctx.platform.set_secret` / `secret` / `secret_configured`, never in
  plaintext files or logs.
"""
    return {
        "talyx.module.json": json.dumps(manifest, indent=2) + "\n",
        "backend/__init__.py": "",
        "backend/entry.py": backend,
        "AGENTS.md": instructions,
        ".gitignore": "__pycache__/\n*.pyc\ndist/\n",
    }


def render_builtin_template(
    template_id: str,
    identifier: str,
    name: str,
    *,
    author: str | None = None,
) -> tuple[dict[str, str], str]:
    if template_id == "panel_module":
        return files(identifier, name, author=author), "backend/entry.py"
    if template_id == "backend_module":
        return backend_module_files(identifier, name, author=author), "backend/entry.py"
    raise ContractError("not_found", t("Unknown built-in module template: {templateId}", templateId=template_id))


def validate_rendered_files(rendered: dict[str, str]) -> dict[str, str]:
    if not isinstance(rendered, dict) or not rendered:
        raise ContractError("invalid_module", t("The template returned no files."))
    cleaned: dict[str, str] = {}
    for raw_path, content in rendered.items():
        if not isinstance(raw_path, str) or not isinstance(content, str):
            raise ContractError("invalid_module", t("Template files must map relative paths to UTF-8 text."))
        norm = raw_path.replace("\\", "/").strip("/")
        pure = PurePosixPath(norm)
        if not norm or pure.is_absolute() or ".." in pure.parts or any(":" in part or "\x00" in part for part in pure.parts):
            raise ContractError("invalid_module", t("Template file path is invalid: {path}", path=raw_path))
        cleaned[pure.as_posix()] = content
    if "talyx.module.json" not in cleaned:
        raise ContractError("invalid_module", t("Template output must include talyx.module.json."))
    return cleaned


async def generate_contract(directory: Path) -> None:
    """Write the module's contract and clients from its declarations (what reloading it does too)."""
    options: dict[str, object] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
        "cwd": str(PLATFORM),
    }
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc, job = await spawn(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(PLATFORM / "scripts" / "contracts" / "generate.py"),
                "--module-dir",
                str(directory),
            ],
            **options,
        )
    except OSError as exc:
        raise ContractError("unavailable", "Its contract could not be generated: " + str(exc)) from exc
    try:
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), timeout=CONTRACT_GENERATE_TIMEOUT)
        except TimeoutError as exc:
            raise ContractError(
                "unavailable",
                "Its contract could not be generated: timed out after " + str(int(CONTRACT_GENERATE_TIMEOUT)) + " s.",
            ) from exc
    finally:
        async def _reap_tree() -> None:
            await job.ended()
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

        try:
            job.terminate()
            reap_task = asyncio.create_task(_reap_tree())
            cancelled = False
            while not reap_task.done():
                try:
                    await asyncio.shield(reap_task)
                except asyncio.CancelledError:
                    cancelled = True
            reap_task.result()
            if cancelled:
                raise asyncio.CancelledError
        finally:
            job.close()
    if proc.returncode != 0:
        raise ContractError("invalid_module", "Its contract could not be generated:\n" + output.decode("utf-8", errors="replace")[-3000:])


async def create_module(
    modules_dir: Path,
    name: str,
    identifier: str | None,
    *,
    rendered_files: dict[str, str] | None = None,
    generate_contract_fn: Callable[[Path], Awaitable[object]] | None = None,
) -> tuple[str, Path]:
    """Write a new module into ``modules_dir/<id>``, contract included; only into a folder that does not exist."""
    name = name.strip()
    if not name:
        raise ContractError("invalid_input", t("Name the module with at least one letter, or give its id."))
    identifier = identifier or module_id(name)
    if not MODULE_ID_RE.fullmatch(identifier):
        raise ContractError("invalid_input", t("Use lowercase letters, numbers and underscores; start with a letter."))
    root = Path(modules_dir).resolve()
    directory = (root / identifier).resolve()
    if directory.parent != root:
        raise ContractError("invalid_input", t("Use lowercase letters, numbers and underscores; start with a letter."))
    if directory.exists():
        raise ContractError("conflict", t("{directory} already exists. Choose another name or id.", directory=directory))
    to_write = validate_rendered_files(rendered_files) if rendered_files is not None else files(identifier, name)
    staging = root / f".new-{uuid4().hex}"
    try:
        for relative, content in to_write.items():
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        staging.rename(directory)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    try:
        if generate_contract_fn is not None:
            await generate_contract_fn(directory)
        else:
            await generate_contract(directory)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return identifier, directory
