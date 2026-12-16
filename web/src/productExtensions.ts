import { createContext, useContext, type ComponentType } from "react";

type Tile = { id: string; name: string };
export type HomeEntry = Tile & { owner: string; panelType?: string; icon?: "bell" };
export type OpenModule = (id: string, item?: string) => void;

/** Optional desktop contributions. The shell also works with plain manifest launchers. */
export interface ProductExtensions {
  homeEntries: (modules: Tile[]) => HomeEntry[];
  Overview?: ComponentType<{ open: OpenModule }>;
  Artwork?: ComponentType<{ module: string }>;
  resolveSheet?: (id: string, item: string) => Promise<{ panelType: string; objectId: string }>;
  groupSheets?: (kind: string, beside: boolean, target?: string) => boolean;
  projectDefaultsOwner?: string;
}

export const ProductContext = createContext<ProductExtensions>({
  homeEntries: modules => modules.map(tile => ({ ...tile, owner: tile.id })),
});

export const useProduct = () => useContext(ProductContext);
