"""Installing a downloaded update once the desktop has quit, then opening TALYX again.

The installer replaces the program's own Python and files (installer/setup.iss) and will not run while TALYX holds its
mutex, so neither it nor what waits for it can be part of TALYX: a hidden Windows PowerShell, started as the desktop
ends, waits for this process to exit, runs the installer silently (Inno Setup still shows its progress window), writes
the installer's name and exit code for the next start (``install.json``, read by host/updates.py: an update package
that refused this installation is followed by the full installer) and opens TALYX the way it was opened: the installed
launcher, or in a checkout the same command line.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

WAIT_MS = 180_000   # how long the helper waits for the desktop to end before installing anyway (the installer then refuses)


def relaunch() -> tuple[list[str], str]:
    """The command that opens TALYX again, and its working folder."""
    launcher = os.environ.get("TALYX_RELEASE_LAUNCHER")
    if launcher:
        return [str(Path(sys.executable).with_name("pythonw.exe")), "-B", "-X", "utf8", launcher], str(Path(launcher).parent)
    return [sys.executable, *sys.orig_argv[1:]], os.getcwd()


def quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _install_dir_for(command: list[str], folder: str) -> Path | None:
    launcher = os.environ.get("TALYX_RELEASE_LAUNCHER")
    if launcher:
        return Path(launcher).resolve().parent
    exe = Path(command[0]).resolve() if command else None
    if exe is not None and exe.parent.name.lower() == "scripts" and exe.parent.parent.name.lower() == ".venv":
        return exe.parent.parent.parent
    return Path(folder).resolve() if folder else None


def script(
    pid: int,
    installer: Path,
    version: str,
    result: Path,
    command: list[str],
    folder: str,
    install_dir: Path | None = None,
) -> str:
    target_dir = install_dir if install_dir is not None else _install_dir_for(command, folder)
    wait_line = f"try {{ (Get-Process -Id {pid} -ErrorAction Stop).WaitForExit({WAIT_MS}) | Out-Null }} catch {{}}"
    if target_dir is not None:
        prefix = str(target_dir).rstrip("\\") + "\\"
        wait_line += (
            f"; $installPrefix = {quoted(prefix)}"
            f"; $deadline = [DateTime]::UtcNow.AddMilliseconds({WAIT_MS})"
            "; while ([DateTime]::UtcNow -lt $deadline) {"
            " $alive = @();"
            " try {"
            " $alive = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {"
            " $_.ProcessId -ne $PID -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($installPrefix, [System.StringComparison]::OrdinalIgnoreCase)"
            " })"
            " } catch {"
            " $alive = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {"
            " if ($_.Id -eq $PID) { return $false };"
            " try { $p = $_.Path } catch { $p = $null };"
            " $p -and $p.StartsWith($installPrefix, [System.StringComparison]::OrdinalIgnoreCase)"
            " })"
            " };"
            " if ($alive.Count -eq 0) { break }; Start-Sleep -Milliseconds 250 }"
        )
    log_path = result.parent / "install.log"
    installer_args = f'/SILENT /SUPPRESSMSGBOXES /NORESTART /LOG="{log_path}"'
    version_json = json.dumps(version).replace("'", "''")
    installer_json = json.dumps(installer.name).replace("'", "''")
    return "\n".join([
        "$ErrorActionPreference = 'Continue'",
        wait_line,
        "$code = -1; $err = $null",
        f"try {{ $proc = Start-Process -FilePath {quoted(str(installer))} -ArgumentList {quoted(installer_args)} -PassThru -Wait; if ($null -ne $proc -and $null -ne $proc.ExitCode) {{ $code = $proc.ExitCode }} }} catch {{ $err = if ($_.Exception -and $_.Exception.Message) {{ $_.Exception.Message }} else {{ \"$_\" }} }}",
        f"$errPart = if ($err) {{ ', \"error\": ' + ($err | ConvertTo-Json -Compress) }} else {{ '' }}; [IO.File]::WriteAllText({quoted(str(result))}, '{{\"version\": {version_json}, \"installer\": {installer_json}, \"code\": ' + $code + $errPart + '}}')",
        f"Start-Process -FilePath {quoted(command[0])} -ArgumentList {quoted(subprocess.list2cmdline(command[1:]))} -WorkingDirectory {quoted(folder)}",
    ])


def start(installer: Path, version: str, folder: Path) -> None:
    """Leave the helper running; this process is about to end."""
    command, working = relaunch()
    text = script(os.getpid(), installer, version, folder / "install.json", command, working)
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    args = [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand",
            base64.b64encode(text.encode("utf-16-le")).decode("ascii")]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # Out of any job this process is in, so closing it does not end the helper.
        subprocess.Popen(args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    except OSError:   # a job that allows no breakaway; one that kills on close would end the helper too, as before
        subprocess.Popen(args, creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
