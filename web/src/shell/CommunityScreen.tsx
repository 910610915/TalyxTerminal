import { t } from "./i18n";
import { useLayoutEffect, type MutableRefObject, useCallback, useEffect, useState } from "react";
import { TxButton, TxIcon, TxRoot, TxSegmented, TxToastProvider, TxTooltipProvider, type CommunityOpenTarget } from "@talyx/sdk";
import { useModules } from "./communityData";
import { Discover } from "./CommunityDiscover";
import { Installed } from "./CommunityInstalled";
import { Glass } from "./communityParts";
import "./CommunityScreen.css";

type Half = "discover" | "installed";

function resolveTarget(target: CommunityOpenTarget): { half: Half; focus: string | null; category: string | null } {
  if (typeof target === "string") {
    return { half: "installed", focus: target, category: null };
  }
  if (target && typeof target === "object") {
    const half: Half = target.half ?? (target.moduleId ? "installed" : "discover");
    return {
      half,
      focus: target.moduleId ?? null,
      category: typeof target.category === "string" && target.category.trim() ? target.category.trim() : null,
    };
  }
  return { half: "discover", focus: null, category: null };
}

/* Community: Discover (open-source community works & guides) and Installed (module management).
   Both halves stay mounted, so switching keeps the place in each. */
export default function CommunityScreen({
  onOpenModule,
  initialTarget = null,
  navSeq = 0, backRef,
}: {
  onOpenModule: (id: string) => void;
  initialTarget?: CommunityOpenTarget;
  navSeq?: number;
  backRef?: MutableRefObject<(() => boolean) | null>;
}) {
  const initial = resolveTarget(initialTarget);
  const [half, setHalf] = useState<Half>(initial.half);
  const [focus, setFocus] = useState<string | null>(initial.focus);
  const [focusSeq, setFocusSeq] = useState(navSeq);
  const [discoverCategory, setDiscoverCategory] = useState<string | null>(initial.category);
  const [discoverCategorySeq, setDiscoverCategorySeq] = useState(initial.category ? Math.max(1, navSeq) : 0);
  const [discoverReset, setDiscoverReset] = useState(0);
  const [discoverHeadEl, setDiscoverHeadEl] = useState<HTMLDivElement | null>(null);
  const [installedDetailOpen, setInstalledDetailOpen] = useState(Boolean(initial.focus));
  const [installedCloseSeq, setInstalledCloseSeq] = useState(0);
  const { modules, error, reload } = useModules();

  useEffect(() => {
    if (navSeq === 0) return;
    const resolved = resolveTarget(initialTarget);
    setHalf(resolved.half);
    setFocus(resolved.focus);
    setFocusSeq(navSeq);
    if (resolved.half === "discover") {
      setDiscoverCategory(resolved.category);
      setDiscoverCategorySeq(seq => seq + 1);
      setDiscoverReset(count => count + 1);
    }
  }, [navSeq, initialTarget]);

  const handleHalfChange = (next: Half) => {
    if (next === "discover" && half === "discover") setDiscoverReset(count => count + 1);
    if (next === "installed" && half === "installed" && installedDetailOpen) {
      setInstalledCloseSeq(count => count + 1);
    }
    setHalf(next);
  };

  const handleManageFromDiscover = useCallback((id: string) => {
    setFocus(id);
    setFocusSeq(seq => seq + 1);
    setHalf("installed");
  }, []);

  const handleSwitchToInstalled = useCallback(() => {
    setFocus(null);
    setInstalledCloseSeq(count => count + 1);
    setHalf("installed");
  }, []);

  const showInstalledBack = half === "installed" && installedDetailOpen;
  useLayoutEffect(() => {
    if (!backRef) return;
    backRef.current = () => {
      if (!showInstalledBack) return false;
      setInstalledCloseSeq(count => count + 1);
      return true;
    };
    return () => { backRef.current = null; };
  }, [backRef, showInstalledBack]);

  return <TxRoot className="cm-root">
    <TxToastProvider>
      <TxTooltipProvider>
        <div className="cm-shell">
          <header className="cm-head" data-mode={half}>
            <div className="cm-head-left">
              <Glass><TxSegmented label={t("Community")} value={half} onChange={handleHalfChange} options={[
                { value: "discover", label: t("Discover") },
                { value: "installed", label: t("Installed") },
              ]} /></Glass>
            </div>
            {half === "discover" && <div className="cm-head-main" ref={setDiscoverHeadEl} />}
            {showInstalledBack && <>
              <span className="cm-head-sep" aria-hidden="true" />
              <TxButton size="sm" variant="quiet" className="cm-head-back" onClick={() => setInstalledCloseSeq(count => count + 1)}>
                <TxIcon name="arrow-left" />
                <span className="cm-back-label">{t("Back")}</span>
                <span className="cm-back-sep" aria-hidden="true">·</span>
                <span className="cm-back-dest">{t("Installed modules")}</span>
              </TxButton>
            </>}
          </header>
          <div className="cm-body" hidden={half !== "discover"}>
            <Discover
              modules={modules ?? []}
              active={half === "discover"}
              initialCategory={discoverCategory}
              categorySeq={discoverCategorySeq}
              resetSignal={discoverReset}
              headerSlot={discoverHeadEl}
              onManage={handleManageFromDiscover}
              onSwitchToInstalled={handleSwitchToInstalled}
            />
          </div>
          <div className="cm-body" hidden={half !== "installed"}>
            <Installed
              modules={modules}
              error={error}
              active={half === "installed"}
              focus={focus}
              focusSeq={focusSeq}
              closeDetailSignal={installedCloseSeq}
              onDetailChange={setInstalledDetailOpen}
              onOpenModule={onOpenModule}
              onChanged={reload}
            />
          </div>
        </div>
      </TxTooltipProvider>
    </TxToastProvider>
  </TxRoot>;
}
