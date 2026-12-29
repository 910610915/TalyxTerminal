import { spawn } from "node:child_process";
import path from "node:path";

export const INSTALL_WAIT_MS = 180_000;

export function quotePowerShell(text: string): string {
  return `'${text.replaceAll("'", "''")}'`;
}

/** Windows CreateProcess-compatible command-line quoting matching Python `subprocess.list2cmdline`. */
export function joinWindowsArgs(args: readonly string[]): string {
  return args
    .map((arg) => {
      if (arg.length === 0) return '""';
      if (!/[\s"]/.test(arg)) return arg;
      let out = '"';
      let backslashes = 0;
      for (const ch of arg) {
        if (ch === "\\") {
          backslashes += 1;
        } else if (ch === '"') {
          out += "\\".repeat(backslashes * 2 + 1) + '"';
          backslashes = 0;
        } else {
          out += "\\".repeat(backslashes) + ch;
          backslashes = 0;
        }
      }
      out += "\\".repeat(backslashes * 2) + '"';
      return out;
    })
    .join(" ");
}

/** Resolve the command and working directory used to reopen TALYX after an update installer finishes. */
export function resolveRelaunchCommand(opts: {
  packaged: boolean;
  installRoot: string;
  execPath?: string;
  argv?: readonly string[];
  cwd?: string;
}): { command: string[]; workingDir: string } {
  const execPath = opts.execPath ?? process.execPath;
  const argv = opts.argv ?? process.argv;
  if (opts.packaged) {
    // Preserve explicit --data-root / --profile overrides if launched in an isolated environment;
    // normal installed launches pass zero arguments so TALYX reopens with the user's default data root.
    const forwarded: string[] = [];
    for (let i = 1; i < argv.length; i += 1) {
      const token = argv[i];
      if (token === "--data-root" || token === "--profile") {
        if (argv[i + 1]) {
          forwarded.push(token, argv[i + 1]);
          i += 1;
        }
      } else if (token.startsWith("--data-root=") || token.startsWith("--profile=")) {
        forwarded.push(token);
      }
    }
    return {
      command: [execPath, ...forwarded],
      workingDir: opts.installRoot,
    };
  }
  return {
    command: [execPath, ...argv.slice(1)],
    workingDir: opts.cwd ?? process.cwd(),
  };
}

export interface WindowsInstallScriptOptions {
  pid: number;
  installerPath: string;
  version: string;
  resultPath: string;
  command: readonly string[];
  workingDir: string;
  installDir?: string;
}

/** Build the detached PowerShell update script that waits for all installDir processes, runs Inno Setup, writes
 *  `install.json`, and reopens TALYX. */
export function buildWindowsInstallScript(opts: WindowsInstallScriptOptions): string {
  const targetDir = opts.installDir ?? opts.workingDir;
  let waitLine = `try { (Get-Process -Id ${opts.pid} -ErrorAction Stop).WaitForExit(${INSTALL_WAIT_MS}) | Out-Null } catch {}`;
  if (targetDir) {
    const prefix = `${path.resolve(targetDir).replace(/\\+$/, "")}\\`;
    waitLine +=
      `; $installPrefix = ${quotePowerShell(prefix)}`
      + `; $deadline = [DateTime]::UtcNow.AddMilliseconds(${INSTALL_WAIT_MS})`
      + "; while ([DateTime]::UtcNow -lt $deadline) {"
      + " $alive = @();"
      + " try {"
      + " $alive = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {"
      + " $_.ProcessId -ne $PID -and $_.ExecutablePath -and $_.ExecutablePath.StartsWith($installPrefix, [System.StringComparison]::OrdinalIgnoreCase)"
      + " })"
      + " } catch {"
      + " $alive = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {"
      + " if ($_.Id -eq $PID) { return $false };"
      + " try { $p = $_.Path } catch { $p = $null };"
      + " $p -and $p.StartsWith($installPrefix, [System.StringComparison]::OrdinalIgnoreCase)"
      + " })"
      + " };"
      + " if ($alive.Count -eq 0) { break }; Start-Sleep -Milliseconds 250 }";
  }
  const logPath = path.join(path.dirname(opts.resultPath), "install.log");
  const installerArgs = `/SILENT /SUPPRESSMSGBOXES /NORESTART /LOG="${logPath}"`;
  const versionJson = JSON.stringify(opts.version).replaceAll("'", "''");
  const installerNameJson = JSON.stringify(path.basename(opts.installerPath)).replaceAll("'", "''");
  const relaunchArgs = opts.command.length > 1 ? joinWindowsArgs(opts.command.slice(1)) : "";
  const relaunchLine = relaunchArgs
    ? `Start-Process -FilePath ${quotePowerShell(opts.command[0])} -ArgumentList ${quotePowerShell(relaunchArgs)} -WorkingDirectory ${quotePowerShell(opts.workingDir)}`
    : `Start-Process -FilePath ${quotePowerShell(opts.command[0])} -WorkingDirectory ${quotePowerShell(opts.workingDir)}`;

  return [
    "$ErrorActionPreference = 'Continue'",
    waitLine,
    "$code = -1; $err = $null",
    `try { $proc = Start-Process -FilePath ${quotePowerShell(opts.installerPath)} -ArgumentList ${quotePowerShell(installerArgs)} -PassThru -Wait; if ($null -ne $proc -and $null -ne $proc.ExitCode) { $code = $proc.ExitCode } } catch { $err = if ($_.Exception -and $_.Exception.Message) { $_.Exception.Message } else { "$_" } }`,
    `$errPart = if ($err) { ', "error": ' + ($err | ConvertTo-Json -Compress) } else { '' }; [IO.File]::WriteAllText(${quotePowerShell(opts.resultPath)}, '{"version": ${versionJson}, "installer": ${installerNameJson}, "code": ' + $code + $errPart + '}')`,
    relaunchLine,
  ].join("\n");
}

/** Launch the detached PowerShell update installer helper on Windows right before Electron exits. */
export function startUpdateInstall(opts: {
  installerPath: string;
  version: string;
  updatesFolder: string;
  packaged: boolean;
  installRoot: string;
}): void {
  if (process.platform !== "win32") {
    throw new Error("In-app update installation handoff is only supported on Windows in this release");
  }
  const { command, workingDir } = resolveRelaunchCommand({
    packaged: opts.packaged,
    installRoot: opts.installRoot,
  });
  const scriptText = buildWindowsInstallScript({
    pid: process.pid,
    installerPath: opts.installerPath,
    version: opts.version,
    resultPath: path.join(opts.updatesFolder, "install.json"),
    command,
    workingDir,
    installDir: opts.packaged ? opts.installRoot : workingDir,
  });
  const encoded = Buffer.from(scriptText, "utf16le").toString("base64");
  const sysRoot = process.env.SystemRoot || process.env.SYSTEMROOT || "C:\\Windows";
  const powershell = path.join(sysRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
  const child = spawn(
    powershell,
    ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
    {
      detached: true,
      windowsHide: true,
      stdio: "ignore",
    },
  );
  child.unref();
}
