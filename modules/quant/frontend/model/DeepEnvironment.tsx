/* The block under the algorithm list when a neural network is chosen and the deep learning environment is not installed
   (or a CUDA GPU is available while the CPU build is installed): what will be installed, Install, then progress with Cancel;
   a failure says why with Try again (and the CPU build when a card could not be used). */
import { t } from "../i18n";
import { TxButton, TxIcon, TxProgress } from "@talyx/sdk";
import type { DeepEnvironment as Deep } from "./api";

const elapsed = (since: number) => {const seconds = Math.max(0, Math.round((Date.now() - since) / 1000)); return seconds < 60 ? `${seconds} s` : t("{minutes} min {seconds} s", { minutes: Math.floor(seconds / 60), seconds: seconds % 60 });};

export function DeepEnvironment({deep, onInstall, onCancel}: {deep: Deep; onInstall(variant?: string): void; onCancel(): void}) {
  const canUpgradeCuda = deep.installed && deep.variant === "cpu" && deep.offer.variant === "cuda";
  if (deep.installed && !deep.newCard && !canUpgradeCuda) return null;
  const offer = deep.offer;
  const working = deep.installing?.state === "running";
  const heading = working
    ? t("Installing the deep learning environment")
    : deep.installed
      ? t("{label} found", { label: offer.gpu ?? deep.devices.find(item => item.kind === "cuda")?.label ?? t("A new card") })
      : t("Deep learning environment not installed");
  return <div className="mx-deepenv">
    <div className="mx-deephead"><TxIcon name="package" /><b>{heading}</b></div>
    {!working && !deep.failure && <>
      <div className="mx-t3">{offer.label} · {offer.size}</div>
      {offer.reason && <div className="mx-t3">{offer.reason}</div>}
      <div className="mx-deepactions">
        <TxButton size="sm" variant="primary" onClick={() => onInstall(offer.variant)}>{deep.installed ? t("Install the CUDA build") : t("Install")}</TxButton>
        {!deep.installed && offer.variant === "cuda" && <TxButton size="sm" variant="quiet" onClick={() => onInstall("cpu")}>{t("Install the CPU build")}</TxButton>}
      </div></>}
    {working && <div className="mx-deepwork">
      <div className="mx-deepbar">
        <TxProgress label={t("Installing the deep learning environment")} value={typeof deep.installing?.fraction === "number" ? deep.installing.fraction * 100 : null} />
        <TxButton size="sm" variant="quiet" onClick={onCancel}>{t("Cancel")}</TxButton>
      </div>
      <span className="mx-t3">{(typeof deep.installing?.fraction === "number" ? t("{label} · {size} to download · {startedAt} · {percent}%", { label: deep.installing!.label, size: deep.installing!.size, startedAt: elapsed(deep.installing!.startedAt), percent: Math.round(deep.installing.fraction * 100) }) : t("{label} · {size} to download · {startedAt}", { label: deep.installing!.label, size: deep.installing!.size, startedAt: elapsed(deep.installing!.startedAt) }))}</span>
    </div>}
    {!working && deep.failure && <><div className="mx-rowerror" role="alert">{deep.failure}</div>
      <div className="mx-deepactions"><TxButton size="sm" onClick={() => onInstall(offer.variant)}>{t("Try again")}</TxButton>
        {offer.variant !== "cpu" && <TxButton size="sm" variant="quiet" onClick={() => onInstall("cpu")}>{t("Install the CPU build")}</TxButton>}</div></>}
  </div>;
}
