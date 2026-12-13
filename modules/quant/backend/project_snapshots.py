"""Copy and verify one immutable project or common-code tree."""
import shutil

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files
from .project_paths import source_identity


def capture(source, destination, expected=None):
    destination.mkdir(parents=True)
    if source is None:
        return {}
    if not source.is_dir():
        raise ContractError("unavailable", t("The project directory is unavailable."))
    identity = source_identity(source)
    if len(identity) > 10_000:
        raise ContractError("invalid_input", t("Runtime project contains too many files"))
    if sum((source / name).stat().st_size for name in identity) > 1024 ** 3:
        raise ContractError("invalid_input", t("Runtime project snapshot exceeds 1 GiB"))
    if expected is not None and identity != expected:
        raise ContractError("conflict", t("The code saved with this run changed. It cannot be restored."))
    for name in identity:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(edit_files.file_path(source, name), target)
    if identity != source_identity(destination) or identity != source_identity(source):
        raise ContractError("conflict", t("The project changed while reading."))
    return identity


def common_identity(snapshot):
    return {entry["path"]: entry["sha256"] for entry in snapshot["files"]}
