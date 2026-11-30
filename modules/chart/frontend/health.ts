import { t } from "./i18n";
/* Chart's status items (platform.status_item) from the workspace stream's health: shown only while something is wrong. */
import type { ModuleContext } from "@talyx/sdk";
import { store } from "./store";
import type { Health } from "./wire";

export function reportHealth(ctx: ModuleContext): () => void {
  let deadline: ReturnType<typeof setTimeout> | undefined;
  let restarting = false;
  const show = (health: Health | null) => {
    const pine = health?.pine;
    const down = () => ctx.status.set("indicators", { level: "error", text: t("Indicators can't run"), tooltip: [t("Restart"), pine?.reason].filter(Boolean).join("\n") });
    if (pine?.state === "restarting") {
      if (!restarting) {
        ctx.status.set("indicators", { level: "warn", text: t("Indicators restarting…"), tooltip: [t("Restart"), pine?.reason].filter(Boolean).join("\n") });
        deadline = setTimeout(down, 30_000);
      }
      restarting = true;
    } else {
      clearTimeout(deadline);
      restarting = false;
      if (pine?.state === "down") down();
      else ctx.status.set("indicators", { level: "ok", visible: false });
    }
    const alertStore = health?.alertStore;
    if (alertStore?.state === "failing") ctx.status.set("alert_store", { level: "error", text: t("Alerts couldn't be saved"), tooltip: [t("Retry"), alertStore.reason].filter(Boolean).join("\n") });
    else ctx.status.set("alert_store", { level: "ok", visible: false });
  };
  show(store.getState().health);
  const unsubscribe = store.subscribe((state, previous) => { if (state.health !== previous.health) show(state.health); });
  return () => { clearTimeout(deadline); unsubscribe(); };
}
