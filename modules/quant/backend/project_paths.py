"""Canonical local paths and source-tree identity shared by objects, runs and materials."""
import hashlib
import os
from pathlib import Path
from urllib.parse import unquote, urlparse

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

MODULE = Path(__file__).resolve().parents[1]
REPO_ROOT = next((parent for parent in Path(__file__).resolve().parents if (parent / "vocabulary").is_dir()), MODULE.parents[1])
EXCLUDED = {".venv", "node_modules", ".git", "__pycache__", "mlruns", "output", "dist"}


def with_repo_pythonpath(env: dict[str, str]) -> dict[str, str]:
    """Ensure worker subprocesses can import top-level shared packages such as `vocabulary`."""
    root = str(REPO_ROOT)
    existing = env.get("PYTHONPATH") or os.environ.get("PYTHONPATH") or ""
    parts = [part for part in existing.split(os.pathsep) if part]
    if root not in parts:
        parts.insert(0, root)
    return {**env, "PYTHONPATH": os.pathsep.join(parts)}


def local_path(uri):
    parsed = urlparse(uri)
    if parsed.scheme == "file":
        path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc != "localhost":
            path = "//" + parsed.netloc + path
        elif len(path) > 2 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return Path(path).resolve()
    return Path(uri).resolve()


def filesystem_path(path):
    """Use Windows extended paths for IO while keeping ordinary file URIs."""
    absolute = Path(path).resolve()
    value = str(absolute)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return absolute
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)


def source_identity(root):
    root = filesystem_path(root)

    def unreadable(error):
        raise ContractError("unavailable", t("The project directory is unavailable.")) from error

    result = {}
    for folder, children, files in root.walk(on_error=unreadable):
        children[:] = [name for name in children if name not in EXCLUDED]
        for name in (*children, *files):
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise ContractError("invalid_input", t("Runtime project snapshots do not follow symbolic links"),
                                    {"path": str(path)})
        for name in files:
            if name.endswith(".pyc"):
                continue
            path = folder / name
            with path.open("rb") as stream:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result
