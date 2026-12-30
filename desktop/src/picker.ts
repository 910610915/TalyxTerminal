import path from "node:path";
import { dialog, type BrowserWindow } from "electron";
import { buildDefaultPath, normalizePickOptions } from "./pickOptions";

export { normalizePickOptions, type NormalizedPickOptions, type PickMode } from "./pickOptions";

/** Open a native file, folder, or save-file dialog on Windows or macOS. */
export async function pickPath(rawOptions: unknown, owner?: BrowserWindow): Promise<string | null> {
  const options = normalizePickOptions(rawOptions);
  const defaultPath = buildDefaultPath(options);

  if (options.mode === "save_file") {
    const dialogOpts: Electron.SaveDialogOptions = {
      ...(options.title ? { title: options.title } : {}),
      ...(defaultPath ? { defaultPath } : {}),
      ...(options.filters.length > 0 ? { filters: options.filters } : {}),
    };
    const result = owner
      ? await dialog.showSaveDialog(owner, dialogOpts)
      : await dialog.showSaveDialog(dialogOpts);
    if (result.canceled || !result.filePath) return null;
    let chosen = result.filePath;
    if (options.defaultExtension && !path.extname(chosen)) {
      chosen = `${chosen}.${options.defaultExtension}`;
    }
    return chosen;
  }

  const openOpts: Electron.OpenDialogOptions = {
    properties: [options.mode === "folder" ? "openDirectory" : "openFile"],
    ...(options.title ? { title: options.title } : {}),
    ...(defaultPath ? { defaultPath } : {}),
    ...(options.mode === "file" && options.filters.length > 0 ? { filters: options.filters } : {}),
  };
  const result = owner
    ? await dialog.showOpenDialog(owner, openOpts)
    : await dialog.showOpenDialog(openOpts);
  if (result.canceled || result.filePaths.length === 0) return null;
  return result.filePaths[0] ?? null;
}
