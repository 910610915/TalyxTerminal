/* Public entry point of the TALYX design system, re-exported through
   `@talyx/sdk` so modules share one React instance with the host. */
export { TxIcon, txIconNames, type IconName } from "./icons";
export { installUiStyles, TX_ROOT_CLASS } from "./inject";
export {
  applyThemeVariables, contrastInk, deriveThemeTokens, isThemeVariable, normalizeHexColor, surfaceContrastColors,
  surfacePolarity, tokenValue, useThemeVersion, watchTheme,
  type SurfaceContrastColors, type ThemeConfig, type ThemePolarity, type ThemeVariables,
} from "./theme";
export { createViewUnavailable } from "./unavailable";
export {
  TxAlert, TxButton, TxCheckbox, TxColorInput, TxDetails, TxDialog, TxDisclosure, TxEmpty, TxFailure, TxField, TxIconButton, TxInput,
  TxKeyNumbers, txDelta, TxContextMenu, TxMenu, TxPanel, TxPopover, TxProgress, TxRoot, TxRow, TxSegmented, TxSelect, TxSheet, TxSkeleton,
  TxSlider, TxStateWord, TxStatus, TxSwitch, TxTable, TxTabs, TxTag, TxTd, TxTextarea, TxTh, TxToastProvider, TxTooltip, TxFieldLayout,
  TxTooltipProvider, useTxToast, TxSettingsGroup, TxSettingsNote, TxSettingsPage,
  type TxButtonProps, type TxCheckboxProps, type TxEmptyProps, type TxFieldProps, type TxIconButtonProps, type TxKeyNumber,
  type TxContextMenuProps, type TxInputProps, type TxColorInputProps, type TxMenuItem, type TxPopoverProps, type TxSearchProps, type TxSegmentedProps, type TxSheetProps, type TxSheetScope, type TxSliderProps, type TxSwitchProps,
  type TxTabsProps, type TxToastOptions, type TxOverlaySize, type TxDensity,
} from "./components";
export { TxPanelOverlayProvider, findPanelOverlayRoot } from "./overlay";
export { TxSearch } from "./components";

export { TxToolbar, TxToolbarDivider, TxSplit, TxInspector, TxSection } from "./workbench";
