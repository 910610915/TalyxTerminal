/* The desktop window has no system title bar: the shell's top bar is its title bar, and its presses move or resize the
   native window. A dialog opened from the bar (the settings gear) portals its content to the document body, but React
   still bubbles its pointer events up the component tree, so a press on that dialog would reach the bar's handler too.
   On a maximized window a native caption drag restores the window, shrinking the whole app. Only a press whose DOM
   target lives inside the bar itself may move the window. */

export interface TitleBarTargets {
  /** Whether the bar element contains the pressed node (DOM containment, not React-tree containment). */
  contains(node: Node | null): boolean;
}

/** Whether a press that reached the title bar belongs to the bar itself rather than to a dialog portalled out of it. */
export function pressBelongsToBar(bar: TitleBarTargets, target: unknown): boolean {
  if (!target) return false;
  if (typeof Node !== "undefined" && !(target instanceof Node)) return false;
  return bar.contains(target as Node);
}
