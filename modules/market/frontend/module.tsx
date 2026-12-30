import { createRoot } from "react-dom/client";
import { ModuleContextProvider, TxRoot, TxToastProvider, type Json, type ModuleContext } from "@talyx/sdk";
import { IntelligencePanel, StockIntelligence } from "./Intelligence";
import { MonitorPanel } from "./monitor/MonitorPanel";
import { Board, boardStart } from "./board/Board";
import { SearchBox, type SearchViewProps } from "./SearchBox";
import { FetchConfirmView, type FetchConfirmProps } from "./FetchConfirmView";
import { explicitMarketRoute, parseMarketTarget, type MarketRoute } from "./panel/targets";
import { marketPanelStyles } from "./panel/styles";
import { marketStyles } from "./styles";
import { SourcesSettings } from "./SourcesSettings";

export function acceptMarketTarget(
  objectId: string,
  deps: { isScreenerDirty: () => boolean; onRoute: ((route: MarketRoute) => void) | null },
): boolean {
  const route = parseMarketTarget(objectId);
  if (!route) return false;
  if (route.tab === "screener" && deps.isScreenerDirty()) return false;
  deps.onRoute?.(route);
  return true;
}

export async function activate(ctx: ModuleContext): Promise<void> {
  ctx.views.provide("search_box", (element, view) => {
    const root = createRoot(element);
    let props = view.props as SearchViewProps;
    const render = () => root.render(<ModuleContextProvider.Provider value={view}><TxRoot overlay={view.overlayRoot}><style>{marketStyles}</style>
      <SearchBox ctx={view} props={props}
        onSelected={(instrument, series) => view.emit("selected", { instrument, series } as unknown as Json)}
        onCallerAction={(action, instrument) => view.emit("caller_action", { actionId: action.id, instrument } as unknown as Json)}
        onClosed={() => view.emit("closed", {})} /></TxRoot></ModuleContextProvider.Provider>);
    render();
    return { update: next => { props = next as SearchViewProps; render(); }, dispose: () => root.unmount() };
  });
  ctx.views.provide("fetch_confirm", (element, view) => {
    const root = createRoot(element);
    let props = view.props as FetchConfirmProps;
    const render = () => root.render(<ModuleContextProvider.Provider value={view}><TxRoot overlay={view.overlayRoot}><style>{marketStyles}</style>
      <FetchConfirmView ctx={view} props={props}
        onCompleted={payload => view.emit("completed", payload as unknown as Json)}
        onCancelled={() => view.emit("cancelled", {})}
        onFailed={payload => view.emit("failed", payload as unknown as Json)} /></TxRoot></ModuleContextProvider.Provider>);
    render();
    return { update: next => { props = next as FetchConfirmProps; render(); }, dispose: () => root.unmount() };
  });
  ctx.views.provide("sources_settings", (element, view) => {
    const root = createRoot(element);
    root.render(<ModuleContextProvider.Provider value={view}><TxRoot overlay={view.overlayRoot}>
      <style>{marketPanelStyles}</style><SourcesSettings ctx={view} /></TxRoot></ModuleContextProvider.Provider>);
    return { dispose: () => root.unmount() };
  });
  ctx.panels.provide("monitor", (element, panel) => {
    const root = createRoot(element);
    element.style.height = "100%";
    root.render(<ModuleContextProvider.Provider value={panel}><TxRoot overlay={panel.overlayRoot} style={{height:"100%"}}>
      <MonitorPanel ctx={panel} />
    </TxRoot></ModuleContextProvider.Provider>);
    return { captureState: () => null, dispose: () => root.unmount() };
  });
  ctx.panels.provide("intelligence", (element, panel) => {
    const root = createRoot(element);
    element.style.height = "100%";
    let state = panel.initialState;
    const changed = (next: Json) => { state = next; panel.panel?.stateChanged({derived:true}); };
    root.render(<ModuleContextProvider.Provider value={panel}><TxRoot overlay={panel.overlayRoot} style={{height:"100%"}}>
      <IntelligencePanel ctx={panel} initial={panel.initialState} onChange={changed}/></TxRoot></ModuleContextProvider.Provider>);
    return {captureState: () => state, dispose: () => root.unmount()};
  });
  ctx.views.provide("stock_intelligence", (element, view) => {
    const root = createRoot(element);
    const render = (props: Json) => {
      const {symbol,asOf} = props as {symbol:string;asOf:string};
      root.render(<TxRoot overlay={view.overlayRoot}><StockIntelligence ctx={view} symbol={symbol} asOf={asOf}/></TxRoot>);
    };
    render(view.props);
    return {update:render,dispose:()=>root.unmount()};
  });
  ctx.panels.provide("main", (element, panel) => {
    const root = createRoot(element);
    element.style.height = "100%";
    let onRoute: ((route: MarketRoute) => void) | null = null;
    let screenerDirty = false;
    let currentState: Json = panel.initialState;
    const initialRoute = explicitMarketRoute(panel.initialState);
    const onStateChange = (next: Json, notify: boolean) => {
      currentState = next;
      if (notify) panel.panel?.stateChanged({ derived: true });
    };
    root.render(<ModuleContextProvider.Provider value={panel}><TxRoot overlay={panel.overlayRoot} style={{ height: "100%", minHeight: 0 }}>
      <TxToastProvider>
        <Board start={boardStart(panel.initialState)} initialRoute={initialRoute}
          registerRoute={handler => { onRoute = handler; }}
          onStateChange={onStateChange}
          onScreenerDirtyChange={dirty => { screenerDirty = dirty; }} />
      </TxToastProvider>
    </TxRoot></ModuleContextProvider.Provider>);
    return {
      acceptTarget: (objectId: string) => acceptMarketTarget(objectId, { isScreenerDirty: () => screenerDirty, onRoute }),
      captureState: (): Json => currentState,
      dispose: () => root.unmount(),
    };
  });
}
