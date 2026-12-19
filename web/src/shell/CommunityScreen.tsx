import { t } from "./i18n";
import { useLayoutEffect, useRef, useState, type MutableRefObject } from "react";
import { TxRoot, TxSegmented, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
import { useModules } from "./communityData";
import { Discover } from "./CommunityDiscover";
import { Installed } from "./CommunityInstalled";
import { Glass } from "./communityParts";
import "./CommunityScreen.css";

type Half = "discover" | "installed";
/* Community: Discover (the official modules and what people share) and Installed (module management).
   Both halves stay mounted, so switching keeps the place in each. */
export default function CommunityScreen({ onOpenModule, initialFocus, backRef }: { backRef?: MutableRefObject<(() => boolean) | null>; onOpenModule: (id: string) => void; initialFocus: string | null }) {
  const [half, setHalf] = useState<Half>(initialFocus ? "installed" : "discover");
  const [focus, setFocus] = useState(initialFocus);
  const [discoverReset, setDiscoverReset] = useState(0);
  const { modules, error, reload } = useModules();
  const discover = useRef<(() => boolean) | null>(null);
  const installed = useRef<(() => boolean) | null>(null);
  useLayoutEffect(() => {
    if (!backRef) return;
    backRef.current = () => {
      if (half === "discover") return discover.current?.() ?? false;
      if (!installed.current?.()) setHalf("discover");
      return true;
    };
    return () => { backRef.current = null; };
  }, [half, backRef]);

  const handleHalfChange = (next: Half) => {
    if (next === "discover" && half === "discover") setDiscoverReset(count => count + 1);
    setHalf(next);
  };

  return <TxRoot className="cm-root">
    <TxToastProvider>
      <TxTooltipProvider>
        <div className="cm-shell">
          <header className="cm-head">
            <Glass><TxSegmented label={t("Community")} value={half} onChange={handleHalfChange} options={[
              { value: "discover", label: t("Discover") },
              { value: "installed", label: t("Installed") },
            ]} /></Glass>
          </header>
          <div className="cm-body" hidden={half !== "discover"}>
            <Discover backRef={discover}
              modules={modules ?? []}
              active={half === "discover"}
              resetSignal={discoverReset}
              onOpenOfficial={onOpenModule}
              onManage={id => { setFocus(id); setHalf("installed"); }}
            />
          </div>
          <div className="cm-body" hidden={half !== "installed"}>
            <Installed backRef={installed} key={focus ?? ""} modules={modules} error={error} onChanged={reload} focus={focus} />
          </div>
        </div>
      </TxTooltipProvider>
    </TxToastProvider>
  </TxRoot>;
}
