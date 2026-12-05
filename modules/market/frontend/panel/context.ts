import { useContext } from "react";
import { ModuleContextProvider, type ModuleContext } from "@talyx/sdk";

export function usePanelContext(): ModuleContext {
  const ctx = useContext(ModuleContextProvider);
  if (!ctx) throw new Error("The Market panel needs its module context");
  return ctx;
}
