// Stable Host contexts keep home tools independent from user-created workspaces.
const prefix = "talyx-home-module-";
export const homeModuleId = (entry: string) => prefix + entry;
export const isHomeModule = (workspaceId: string) => workspaceId.startsWith(prefix);
