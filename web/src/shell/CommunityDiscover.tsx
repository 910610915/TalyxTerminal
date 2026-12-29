import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  language, TxButton, TxIcon, TxIconButton, TxMenu, TxSearch, TxSkeleton, TxTooltip,
  useTxToast, type TxMenuItem,
} from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import type { ModuleEntry } from "./communityData";
import {
  categoryOfItem,
  checkTargetModuleAvailability,
  DOMAIN_FILTER_OPTIONS,
  filterAndSortDiscoverItems,
  formatDomainsLabel,
  isGuideSection,
  orchestrateDiscoverImport,
  pickLocaleText,
  resolveDiscoverPreview,
  selectFeaturedStageItems,
  translateCategoryField,
  visibleRailCategories,
  type CommunityCatalogItem,
  type CommunityCatalogOutput,
  type CommunityCategory,
  type CommunityConflict,
  type CommunityDetailOutput,
  type DiscoverDomainFilter,
  type DiscoverSection,
  type DiscoverSort,
  type DiscoverSourceFilter,
  type DiscoverView,
  type DomainCode,
  type WorkspaceChoice,
} from "./communityDiscoverModel";
import {
  CodeViewer,
  DiscoverConflictDialog,
  DiscoverGuidePage,
  SafeMarkdown,
  WorkspacePickerButton,
} from "./CommunityDiscoverViews";
import { Byline } from "./communityParts";
import { t } from "./i18n";
import { ModuleIcon } from "./ModuleIcon";
import { useIsLightTheme } from "./modulePreview";
import { openPlatformSettings } from "./PlatformControls";
import { savedWhen } from "./workspaceSummary";
import { workspaceWindowCommand } from "./workspaceWindows";

type DetailTab = "overview" | "code";

interface PendingConflict {
  item: CommunityCatalogItem;
  category: CommunityCategory;
  choice: WorkspaceChoice | null;
  openInWorkspace: boolean;
  conflict: CommunityConflict;
}

const errorMessage = (reason: unknown) =>
  reason instanceof Error ? reason.message : String((reason as { message?: unknown })?.message ?? reason);

function hasOpenOverlay(doc: Document): boolean {
  return Boolean(doc.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"], dialog[open], .tx-dialog, .tx-sheet, .tx-popover'));
}

function domainLabelMap(): Record<DiscoverDomainFilter, string> {
  return {
    all: t("All asset classes"),
    universal: t("Universal (all)"),
    us: t("US Equities"),
    cn: t("A-Shares"),
    hktw: t("HK & TW"),
    crypto: t("Crypto"),
    fx: t("FX & Commodities"),
  };
}

function shortDomainLabelMap(): Record<DomainCode, string> {
  return {
    universal: t("Universal"),
    us: t("US Equities"),
    cn: t("A-Shares"),
    hktw: t("HK & TW"),
    crypto: t("Crypto"),
    fx: t("FX & Commodities"),
  };
}

function DiscoverAuthor({ item, size = "xs" }: { item: CommunityCatalogItem; size?: "xs" | "sm" }) {
  if (item.official) {
    if (!item.author.name || item.author.name === "TALYX") {
      return <Byline size={size} />;
    }
    return (
      <span className="cm-byline" data-size={size}>
        <span className="cm-byline-name">{item.author.name}</span>
        <TxIcon name="verified" className="cm-byline-verified" />
      </span>
    );
  }
  return <span className="cm-byline-name">{item.author.name}</span>;
}

function DiscoverImage({
  src,
  alt,
  moduleId,
  className,
  eager = false,
}: {
  src: string | null;
  alt: string;
  moduleId: string;
  className?: string;
  eager?: boolean;
}) {
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  if (src && failedSrc !== src) {
    return (
      <img
        className={className}
        src={src}
        alt={alt}
        loading={eager ? "eager" : "lazy"}
        decoding="async"
        onError={() => setFailedSrc(src)}
      />
    );
  }
  return (
    <span className="cm-mod-fallback-cover" aria-hidden="true">
      <ModuleIcon module={moduleId} />
    </span>
  );
}

export function Discover({
  modules,
  active = true,
  initialCategory = null,
  categorySeq = 0,
  resetSignal = 0,
  headerSlot = null,
  onManage,
  onSwitchToInstalled,
}: {
  modules: ModuleEntry[];
  active?: boolean;
  initialCategory?: string | null;
  categorySeq?: number;
  resetSignal?: number;
  headerSlot?: HTMLElement | null;
  onManage: (moduleId: string) => void;
  onSwitchToInstalled: () => void;
}) {
  const toast = useTxToast();
  const light = useIsLightTheme();
  const locale = language();
  const mainRef = useRef<HTMLDivElement>(null);

  const [catalog, setCatalog] = useState<CommunityCatalogOutput | null>(null);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogRefreshing, setCatalogRefreshing] = useState(false);
  const [catalogError, setCatalogError] = useState<string | null>(null);
  const catalogReqRef = useRef(0);

  const [section, setSection] = useState<DiscoverSection>(initialCategory || "all");
  const [openedId, setOpenedId] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [sourceFilter, setSourceFilter] = useState<DiscoverSourceFilter>("all");
  const [domainFilter, setDomainFilter] = useState<DiscoverDomainFilter>("all");
  const [tagFilter, setTagFilter] = useState<string | null>(null);
  const [authorFilter, setAuthorFilter] = useState<string | null>(null);
  const [sort, setSort] = useState<DiscoverSort>("featured");
  const [view, setView] = useState<DiscoverView>("grid");

  const [detail, setDetail] = useState<CommunityDetailOutput | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const detailReqRef = useRef(0);

  const [importing, setImporting] = useState(false);
  const [pendingConflict, setPendingConflict] = useState<PendingConflict | null>(null);

  const loadCatalog = useCallback(async (refresh: boolean) => {
    const seq = ++catalogReqRef.current;
    if (refresh) setCatalogRefreshing(true);
    else setCatalogLoading(true);
    setCatalogError(null);
    try {
      const result = await platformRuntime().platform["community.catalog"]({ refresh });
      if (seq !== catalogReqRef.current) return;
      setCatalog(result);
    } catch (reason) {
      if (seq !== catalogReqRef.current) return;
      const msg = errorMessage(reason);
      setCatalogError(msg);
      if (refresh) {
        toast({ title: t("Couldn't refresh community catalog"), detail: msg, tone: "failed" });
      }
    } finally {
      if (seq === catalogReqRef.current) {
        setCatalogLoading(false);
        setCatalogRefreshing(false);
      }
    }
  }, [toast]);

  useEffect(() => {
    void loadCatalog(false);
  }, [loadCatalog]);

  const loadDetail = useCallback(async (itemId: string, refresh: boolean) => {
    const seq = ++detailReqRef.current;
    setDetailLoading(true);
    setDetailError(null);
    try {
      const result = await platformRuntime().platform["community.detail"]({
        itemId,
        locale: language(),
        refresh,
      });
      if (seq !== detailReqRef.current) return;
      setDetail(result);
    } catch (reason) {
      if (seq !== detailReqRef.current) return;
      setDetailError(errorMessage(reason));
    } finally {
      if (seq === detailReqRef.current) {
        setDetailLoading(false);
      }
    }
  }, []);

  // Respond to targeted category navigation from installed modules.
  useEffect(() => {
    if (categorySeq === 0) return;
    setSection(initialCategory || "all");
    setOpenedId(null);
    setTagFilter(null);
    setAuthorFilter(null);
    setQuery("");
    setSourceFilter("all");
    setDomainFilter("all");
  }, [categorySeq, initialCategory]);

  // Clicking the already-selected Discover segment returns from detail to list.
  useEffect(() => {
    if (resetSignal > 0) setOpenedId(null);
  }, [resetSignal]);

  // Scroll to top when changing section or opening/closing detail.
  useEffect(() => {
    mainRef.current?.scrollTo({ top: 0 });
  }, [section, openedId]);

  const categories = catalog?.categories ?? [];
  const items = catalog?.items ?? [];
  const catalogStatus = catalog?.status ?? "offline_empty";
  const isOfflineEmpty = catalog !== null && catalog.status === "offline_empty";
  const isOfflineCached = catalog !== null && catalog.status === "cached";

  const openedItem = useMemo(
    () => (openedId ? items.find(entry => entry.id === openedId) ?? null : null),
    [openedId, items],
  );

  useEffect(() => {
    if (!openedItem) {
      detailReqRef.current += 1;
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      return;
    }
    setDetail(null);
    void loadDetail(openedItem.id, false);
  }, [openedItem?.id, loadDetail]);

  // Esc closes an open detail view unless an overlay or input owns the key.
  useEffect(() => {
    if (!active || !openedItem) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.repeat) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (!mainRef.current || mainRef.current.getClientRects().length === 0) return;
      if (hasOpenOverlay(document)) return;
      const target = event.target as HTMLElement | null;
      if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
      event.preventDefault();
      setOpenedId(null);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [active, openedItem]);

  const railCategories = useMemo(
    () => visibleRailCategories(categories, items, catalogStatus),
    [categories, items, catalogStatus],
  );

  const categoryLabel = useCallback((catId: string): string => {
    const found = categories.find(entry => entry.category === catId);
    return found ? translateCategoryField(found, found.label) : catId;
  }, [categories]);

  const sectionTitle = useMemo(() => {
    if (section === "all") return t("All");
    if (section === "3m") return t("Third-party modules");
    if (section === "submit") return t("Submit work");
    if (section === "forum") return t("Discussions");
    return categoryLabel(section);
  }, [section, categoryLabel]);

  const shownItems = useMemo(
    () => filterAndSortDiscoverItems(items, {
      section,
      query,
      sourceFilter,
      domainFilter,
      tagFilter,
      authorFilter,
      sort,
      locale,
    }),
    [items, section, query, sourceFilter, domainFilter, tagFilter, authorFilter, sort, locale],
  );

  const hasFilters = Boolean(
    query.trim()
    || sourceFilter !== "all"
    || domainFilter !== "all"
    || tagFilter
    || authorFilter,
  );

  const featuredStageItems = useMemo(
    () => selectFeaturedStageItems(items, categories),
    [items, categories],
  );

  const showFeaturedStage = (
    section === "all"
    && !hasFilters
    && view === "grid"
    && sort === "featured"
    && featuredStageItems.length > 0
  );

  const resetFilters = () => {
    setQuery("");
    setSourceFilter("all");
    setDomainFilter("all");
    setTagFilter(null);
    setAuthorFilter(null);
  };

  const selectSection = (next: DiscoverSection) => {
    setSection(next);
    setOpenedId(null);
    setTagFilter(null);
    setAuthorFilter(null);
  };

  const runImport = useCallback(async (
    item: CommunityCatalogItem,
    category: CommunityCategory,
    choice: WorkspaceChoice | null,
    openInWorkspace: boolean,
    conflictResolution: "ask" | "overwrite" | "copy" = "ask",
    skipConflictPrecheck = false,
  ) => {
    if (importing) return;
    setImporting(true);
    try {
      const platform = platformRuntime().platform;
      const outcome = await orchestrateDiscoverImport({
        item,
        category,
        choice,
        openInWorkspace,
        conflictResolution,
        skipConflictPrecheck,
        deps: {
          checkConflict: itemId => platform["community.check_conflict"]({ itemId }),
          importItem: input => platform["community.import"](input),
          runWindowCommand: workspaceWindowCommand,
          untitledName: t("Untitled"),
          formatError: errorMessage,
        },
      });
      if (outcome.kind === "conflict") {
        setPendingConflict({
          item,
          category,
          choice: outcome.choice,
          openInWorkspace: outcome.openInWorkspace,
          conflict: outcome.conflict,
        });
        return;
      }
      setPendingConflict(null);
      if (outcome.kind === "failed") {
        if (!outcome.shownInTargetWorkspace && outcome.message) {
          toast({ title: t("Import failed"), detail: outcome.message, tone: "failed" });
        }
        return;
      }
      if (!outcome.navigatedToWorkspace) {
        const name = outcome.result.importedName || pickLocaleText(item, locale).title;
        toast({
          title: outcome.result.notice?.message || t("Added {name}", { name }),
          tone: "info",
        });
      }
    } finally {
      setImporting(false);
    }
  }, [importing, locale, toast]);

  const handleResolveConflict = (resolution: "overwrite" | "copy") => {
    if (!pendingConflict) return;
    const { item, category, choice, openInWorkspace } = pendingConflict;
    setPendingConflict(null);
    void runImport(item, category, choice, openInWorkspace, resolution, true);
  };

  const domainLabels = domainLabelMap();
  const shortDomains = shortDomainLabelMap();
  const sortLabels: Record<DiscoverSort, string> = {
    featured: t("Featured"),
    updated: t("Recently updated"),
    name: t("Name"),
  };

  const domainMenuItems: TxMenuItem[] = DOMAIN_FILTER_OPTIONS.map(code => ({
    id: code,
    label: domainLabels[code],
    checked: domainFilter === code,
    onSelect: () => setDomainFilter(code),
  }));
  const sortMenuItems: TxMenuItem[] = (["featured", "updated", "name"] as const).map(id => ({
    id,
    label: sortLabels[id],
    checked: sort === id,
    onSelect: () => setSort(id),
  }));

  const isGuide = !openedItem && isGuideSection(section);
  const headerContent = openedItem ? (
    <TxButton size="sm" variant="quiet" className="cm-head-back" onClick={() => setOpenedId(null)}>
      <TxIcon name="arrow-left" />
      <span className="cm-back-label">{t("Back")}</span>
      <span className="cm-back-sep" aria-hidden="true">·</span>
      <span className="cm-back-dest">{t("Discover · {section}", { section: sectionTitle })}</span>
    </TxButton>
  ) : !isGuide ? (
    <>
      <h1 className="cm-head-title">{sectionTitle}</h1>
      {!catalogLoading && !isOfflineEmpty && catalog !== null && (
        <span className="cm-count">{shownItems.length}</span>
      )}
      {!isOfflineEmpty && (
        <div className="cm-list-tools">
          <TxSearch
            className="cm-search"
            value={query}
            onValueChange={setQuery}
            aria-label={t("Search community")}
            placeholder={t("Search title, summary, tags, or author")}
          />
          <TxTooltip label={t("Refresh community catalog")}>
            <TxIconButton
              icon="refresh"
              label={t("Refresh")}
              disabled={catalogRefreshing}
              onClick={() => void loadCatalog(true)}
            />
          </TxTooltip>
        </div>
      )}
    </>
  ) : null;

  const railButton = (id: DiscoverSection, label: string, count?: number) => {
    const isCurrent = section === id && !openedItem;
    const isParent = section === id && Boolean(openedItem);
    return (
      <TxButton
        key={id}
        variant="row"
        className="cm-rail-item"
        aria-current={isCurrent ? "page" : undefined}
        data-parent={isParent ? "true" : undefined}
        onClick={() => selectSection(id)}
      >
        <span>{label}</span>
        {count !== undefined && <span className="cm-rail-count">{count}</span>}
      </TxButton>
    );
  };

  const renderCard = (item: CommunityCatalogItem) => {
    const loc = pickLocaleText(item, locale);
    const cat = categoryOfItem(item, categories);
    const catName = cat ? translateCategoryField(cat, cat.label) : item.category;
    const domainText = formatDomainsLabel(item.domains, code => shortDomains[code]);
    const hasImg = cat ? cat.hasImage : Boolean(item.previewUrl || item.previewLightUrl);
    const preview = hasImg ? resolveDiscoverPreview(item, light) : { src: null, darkOnly: false };

    if (view === "list") {
      return (
        <button
          key={item.id}
          type="button"
          className="cm-list-row cm-surface-card"
          data-item-id={item.id}
          onClick={() => setOpenedId(item.id)}
        >
          <span className={`cm-list-thumb${preview.darkOnly ? " cm-shot-framed" : ""}`}>
            {preview.src
              ? <DiscoverImage src={preview.src} alt="" moduleId={item.module} />
              : <span className="cm-list-thumb-code"><ModuleIcon module={item.module} /></span>}
          </span>
          <span className="cm-list-body">
            <span className="cm-list-title">{loc.title}</span>
            <span className="cm-list-desc">{loc.summary}</span>
          </span>
          <span className="cm-list-meta">
            <DiscoverAuthor item={item} size="xs" />
            <span className="cm-dl-stat">{catName} · {domainText}</span>
            {!item.compatible
              ? <span className="cm-card-incompat">{t("Requires v{version}+", { version: item.minPlatformVersion })}</span>
              : <span className="cm-mono cm-list-date">{item.updatedAt}</span>}
          </span>
        </button>
      );
    }

    if (!hasImg) {
      return (
        <button
          key={item.id}
          type="button"
          className="cm-rule-card cm-surface-card"
          data-item-id={item.id}
          onClick={() => setOpenedId(item.id)}
        >
          <div className="cm-card-pad">
            <div className="cm-card-name" title={loc.title}>{loc.title}</div>
            {loc.summary && <div className="cm-card-summary cm-card-summary-1">{loc.summary}</div>}
            {item.ruleSnippet && <pre className="cm-rule-snippet">{item.ruleSnippet}</pre>}
            <div className="cm-card-foot-upgrade">
              <DiscoverAuthor item={item} size="xs" />
              {!item.compatible
                ? <span className="cm-card-incompat">{t("Requires v{version}+", { version: item.minPlatformVersion })}</span>
                : <span className="cm-dl-stat">{catName} · {domainText}</span>}
            </div>
          </div>
        </button>
      );
    }

    return (
      <button
        key={item.id}
        type="button"
        className="cm-card cm-card-upgrade cm-surface-card"
        data-item-id={item.id}
        onClick={() => setOpenedId(item.id)}
      >
        <div className={`cm-cover-shot${preview.darkOnly ? " cm-shot-framed" : ""}`}>
          <DiscoverImage src={preview.src} alt={loc.title} moduleId={item.module} />
        </div>
        <div className="cm-card-pad">
          <div className="cm-card-name" title={loc.title}>{loc.title}</div>
          {loc.summary && <div className="cm-card-summary cm-card-summary-1">{loc.summary}</div>}
          <div className="cm-card-foot-upgrade">
            <DiscoverAuthor item={item} size="xs" />
            {!item.compatible
              ? <span className="cm-card-incompat">{t("Requires v{version}+", { version: item.minPlatformVersion })}</span>
              : <span className="cm-dl-stat">{catName} · {domainText}</span>}
          </div>
        </div>
      </button>
    );
  };

  return (
    <div className="cm-discover">
      {active && headerSlot && createPortal(headerContent, headerSlot)}

      <nav className="cm-rail" aria-label={t("Discover categories")}>
        {railButton("all", t("All"), catalog && !isOfflineEmpty ? items.length : undefined)}
        {railCategories.map(({ category, count }) =>
          railButton(category.category, translateCategoryField(category, category.label), count),
        )}
        {railButton("3m", t("Third-party modules"))}
        <div className="cm-rail-gap" />
        {railButton("submit", t("Submit work"))}
        {railButton("forum", t("Discussions"))}
      </nav>

      <div className="cm-main" ref={mainRef} data-detail={openedItem ? "true" : undefined}>
        {openedItem ? (
          <DiscoverItemDetail
            key={openedItem.id}
            item={openedItem}
            category={categoryOfItem(openedItem, categories)}
            catalogStatus={catalogStatus}
            platformVersion={catalog?.platformVersion ?? ""}
            modules={modules}
            detail={detail}
            detailLoading={detailLoading}
            detailError={detailError}
            importing={importing}
            light={light}
            locale={locale}
            domainText={formatDomainsLabel(openedItem.domains, code => shortDomains[code])}
            onRetryDetail={() => void loadDetail(openedItem.id, true)}
            onClickTag={tag => { setTagFilter(tag); setOpenedId(null); }}
            onClickAuthor={author => { setAuthorFilter(author); setOpenedId(null); }}
            onManageModule={onManage}
            onGoInstalled={onSwitchToInstalled}
            onImport={(cat, choice, openInWs) => void runImport(openedItem, cat, choice, openInWs)}
          />
        ) : isGuideSection(section) ? (
          <DiscoverGuidePage
            section={section}
            onGoSubmit={() => selectSection("submit")}
            onGoInstalled={onSwitchToInstalled}
          />
        ) : catalogLoading && !catalog ? (
          <div className="cm-list-page">
            <div className="cm-grid">
              {Array.from({ length: 6 }, (_, index) => (
                <div key={index} className="cm-card-upgrade cm-surface-card" aria-hidden="true">
                  <div className="cm-cover-shot" />
                  <div className="cm-card-pad">
                    <TxSkeleton width="60%" />
                    <TxSkeleton width="88%" />
                  </div>
                </div>
              ))}
            </div>
          </div>
        ) : catalogError && !catalog ? (
          <div className="cm-list-page">
            <div className="cm-empty" role="status">
              <div className="cm-empty-title">{t("Unable to load Community catalog")}</div>
              <p className="cm-empty-sub">{catalogError}</p>
              <div className="cm-editorial-actions">
                <TxButton variant="primary" onClick={() => void loadCatalog(true)}>
                  <TxIcon name="refresh" />
                  <span>{t("Retry")}</span>
                </TxButton>
              </div>
            </div>
          </div>
        ) : isOfflineEmpty ? (
          <div className="cm-list-page">
            <div className="cm-empty" role="status">
              <div className="cm-empty-title">{t("Unable to connect to the Community repository")}</div>
              <p className="cm-empty-sub" title={catalog?.staleReason ?? undefined}>
                {t("Check your network connection or Settings › General › Network proxy and try again.")}
              </p>
              <div className="cm-editorial-actions">
                <TxButton variant="primary" loading={catalogRefreshing} onClick={() => void loadCatalog(true)}>
                  <TxIcon name="refresh" />
                  <span>{t("Retry")}</span>
                </TxButton>
                <TxButton onClick={() => openPlatformSettings("general")}>
                  <TxIcon name="settings" />
                  <span>{t("Network settings")}</span>
                </TxButton>
              </div>
            </div>
          </div>
        ) : (
          <div className={showFeaturedStage ? "cm-front" : "cm-list-page"}>
            <div className="cm-discover-controls">
              {isOfflineCached && (
                <div className="cm-offline-bar" role="status" title={catalog?.staleReason ?? undefined}>
                  <span>
                    <strong>{t("Offline")}</strong>
                    {" · "}
                    {catalog?.fetchedAt
                      ? t("Showing cached catalog ({when})", { when: savedWhen(catalog.fetchedAt).label })
                      : t("Unable to reach the Community repository. Showing the cached catalog.")}
                  </span>
                  <TxButton size="sm" disabled={catalogRefreshing} onClick={() => void loadCatalog(true)}>
                    <TxIcon name="refresh" />
                    <span>{t("Refresh")}</span>
                  </TxButton>
                </div>
              )}

              <div className="cm-filter-row-inst">
                <div className="cm-filter-tabs" role="group" aria-label={t("Source filter")}>
                  {([
                    ["all", t("All")],
                    ["official", t("Official picks")],
                    ["community", t("Community authors")],
                  ] as const).map(([value, label]) => (
                    <button
                      key={value}
                      type="button"
                      className="cm-ftab"
                      aria-pressed={sourceFilter === value}
                      onClick={() => setSourceFilter(value)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                <span className="cm-filter-sep" aria-hidden="true" />
                <TxMenu
                  label={t("Asset class filter")}
                  items={domainMenuItems}
                  trigger={
                    <button type="button" className="cm-menu-trigger-flat" data-active={domainFilter !== "all" || undefined}>
                      <span>{domainLabels[domainFilter]}</span>
                      <TxIcon name="chevron-down" />
                    </button>
                  }
                />
                {tagFilter && (
                  <button
                    type="button"
                    className="cm-filter-active-chip"
                    onClick={() => setTagFilter(null)}
                  >
                    #{tagFilter} ×
                  </button>
                )}
                {authorFilter && (
                  <button
                    type="button"
                    className="cm-filter-active-chip"
                    onClick={() => setAuthorFilter(null)}
                  >
                    {t("Author: {name}", { name: authorFilter })} ×
                  </button>
                )}
                {hasFilters && (
                  <TxButton variant="quiet" size="sm" onClick={resetFilters}>
                    {t("Reset")}
                  </TxButton>
                )}
                <div className="cm-filter-right">
                  <TxMenu
                    label={t("Sort works")}
                    align="end"
                    items={sortMenuItems}
                    trigger={
                      <button type="button" className="cm-menu-trigger-flat">
                        <span>{sortLabels[sort]}</span>
                        <TxIcon name="chevron-down" />
                      </button>
                    }
                  />
                  <span className="cm-filter-sep" aria-hidden="true" />
                  <div className="cm-view-btns" role="group" aria-label={t("View layout")}>
                    <TxTooltip label={t("Grid view")}>
                      <button
                        type="button"
                        className="cm-vbtn"
                        aria-label={t("Grid view")}
                        aria-pressed={view === "grid"}
                        onClick={() => setView("grid")}
                      >
                        <TxIcon name="grid" />
                      </button>
                    </TxTooltip>
                    <TxTooltip label={t("List view")}>
                      <button
                        type="button"
                        className="cm-vbtn"
                        aria-label={t("List view")}
                        aria-pressed={view === "list"}
                        onClick={() => setView("list")}
                      >
                        <TxIcon name="list" />
                      </button>
                    </TxTooltip>
                  </div>
                </div>
              </div>
            </div>

            {showFeaturedStage && (
              <FeaturedStage
                items={featuredStageItems}
                categories={categories}
                locale={locale}
                light={light}
                shortDomains={shortDomains}
                onOpen={setOpenedId}
              />
            )}

            {shownItems.length > 0 ? (
              <div className={view === "list" ? "cm-list-view" : "cm-grid"} aria-label={sectionTitle}>
                {shownItems.map(renderCard)}
              </div>
            ) : (
              <div className="cm-nothing">
                {hasFilters
                  ? t("No works match the current filters")
                  : t("No works in this category yet")}
              </div>
            )}
          </div>
        )}
      </div>

      <DiscoverConflictDialog
        conflict={pendingConflict?.conflict ?? null}
        busy={importing}
        onCancel={() => setPendingConflict(null)}
        onResolve={handleResolveConflict}
      />
    </div>
  );
}

/* ── Maintainer Featured Stage (Left 1 Hero + Right 2 Picks) ─────────────── */

function FeaturedStage({
  items,
  categories,
  locale,
  light,
  shortDomains,
  onOpen,
}: {
  items: readonly CommunityCatalogItem[];
  categories: readonly CommunityCategory[];
  locale: string;
  light: boolean;
  shortDomains: Record<DomainCode, string>;
  onOpen: (id: string) => void;
}) {
  const [hero, ...picks] = items;
  if (!hero) return null;
  const heroLoc = pickLocaleText(hero, locale);
  const heroCat = categoryOfItem(hero, categories);
  const heroCatLabel = heroCat ? translateCategoryField(heroCat, heroCat.label) : hero.category;
  const heroDomains = formatDomainsLabel(hero.domains, code => shortDomains[code]);
  const heroPreview = resolveDiscoverPreview(hero, light);

  return (
    <div className="cm-stage">
      <section className="cm-featured" aria-label={t("Featured")}>
        <button type="button" className="cm-feature" data-item-id={hero.id} onClick={() => onOpen(hero.id)}>
          {heroPreview.src && (
            <DiscoverImage src={heroPreview.src} alt="" moduleId={hero.module} className="cm-feature-shot-bg" eager />
          )}
          <span className="cm-feature-text">
            <span className="cm-kicker">
              <span className="cm-rank-num">{t("Featured")}</span>
              {" · "}
              {heroCatLabel}
              {" · "}
              {heroDomains}
            </span>
            <span className="cm-feature-name">{heroLoc.title}</span>
            <span className="cm-feature-summary">{heroLoc.summary}</span>
            <span className="cm-feature-meta">
              <DiscoverAuthor item={hero} size="sm" />
              <span className="cm-dl-stat">v{hero.version} · {hero.license}</span>
            </span>
          </span>
          <span className="cm-feature-go" aria-hidden="true">
            <TxIcon name="arrow-right" />
          </span>
        </button>

        {picks.length > 0 && (
          <div className="cm-picks">
            {picks.map(pick => {
              const pickLoc = pickLocaleText(pick, locale);
              const pickCat = categoryOfItem(pick, categories);
              const pickCatLabel = pickCat ? translateCategoryField(pickCat, pickCat.label) : pick.category;
              const pickDomains = formatDomainsLabel(pick.domains, code => shortDomains[code]);
              const pickPreview = resolveDiscoverPreview(pick, light);
              return (
                <button key={pick.id} type="button" className="cm-pick" data-item-id={pick.id} onClick={() => onOpen(pick.id)}>
                  <span className={`cm-pick-thumb${pickPreview.darkOnly ? " cm-shot-framed" : ""}`}>
                    <DiscoverImage src={pickPreview.src} alt="" moduleId={pick.module} className="cm-pick-thumb-img" eager />
                  </span>
                  <span className="cm-pick-text">
                    <span className="cm-pick-kicker-row">
                      <span className="cm-kicker">{pickCatLabel} · {pickDomains}</span>
                    </span>
                    <span className="cm-pick-name" title={pickLoc.title}>{pickLoc.title}</span>
                    <span className="cm-pick-meta">
                      <DiscoverAuthor item={pick} size="xs" />
                      <span className="cm-dl-stat">{pick.updatedAt}</span>
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}

/* ── Unified Discover Item Detail Page ───────────────────────────────────── */

function DiscoverItemDetail({
  item,
  category,
  catalogStatus,
  platformVersion,
  modules,
  detail,
  detailLoading,
  detailError,
  importing,
  light,
  locale,
  domainText,
  onRetryDetail,
  onClickTag,
  onClickAuthor,
  onManageModule,
  onGoInstalled,
  onImport,
}: {
  item: CommunityCatalogItem;
  category: CommunityCategory | null;
  catalogStatus: CommunityCatalogOutput["status"];
  platformVersion: string;
  modules: readonly ModuleEntry[];
  detail: CommunityDetailOutput | null;
  detailLoading: boolean;
  detailError: string | null;
  importing: boolean;
  light: boolean;
  locale: string;
  domainText: string;
  onRetryDetail: () => void;
  onClickTag: (tag: string) => void;
  onClickAuthor: (author: string) => void;
  onManageModule: (moduleId: string) => void;
  onGoInstalled: () => void;
  onImport: (category: CommunityCategory, choice: WorkspaceChoice | null, openInWorkspace: boolean) => void;
}) {
  const [tab, setTab] = useState<DetailTab>("overview");
  const [failedSrc, setFailedSrc] = useState<string | null>(null);

  const loc = pickLocaleText(item, locale);
  const catLabel = category ? translateCategoryField(category, category.label) : item.category;
  const moduleAvail = checkTargetModuleAvailability(item.module, modules);
  const offlineUncached = detail !== null && !detail.cached;
  const isOfflineCached = catalogStatus === "cached" && Boolean(detail?.cached);
  const canImport = Boolean(
    category
    && item.compatible
    && moduleAvail.ready
    && detail?.cached
    && !detailLoading
    && !importing,
  );

  const hasImg = category ? category.hasImage : Boolean(item.previewUrl || item.previewLightUrl);
  const preview = hasImg ? resolveDiscoverPreview(item, light) : { src: null, darkOnly: false };
  const showImageStage = Boolean(preview.src && failedSrc !== preview.src);
  const showRuleStage = !showImageStage && Boolean(item.ruleSnippet);
  const noMediaStage = !showImageStage && !showRuleStage;

  const fileCount = !detailLoading && detail?.cached ? detail.files.length : null;
  const authorGithubUrl = `https://github.com/${item.author.github}`;

  const primaryLabel = category?.primaryLabel
    ? translateCategoryField(category, category.primaryLabel)
    : category?.scope === "global"
      ? t("Add")
      : t("Open in workspace…");
  const openInWorkspaceLabel = category?.openInWorkspaceLabel
    ? translateCategoryField(category, category.openInWorkspaceLabel)
    : null;

  return (
    <article className="cm-det-page" aria-label={loc.title}>
      <header className="cm-det-head">
        <div className="cm-det-title-col">
          <h1>{loc.title}</h1>
          {loc.summary && <p className="cm-det-lead">{loc.summary}</p>}
          <div className="cm-det-meta">
            <button
              type="button"
              className="cm-link"
              title={t("Filter works by this author")}
              onClick={() => onClickAuthor(item.author.name)}
            >
              <DiscoverAuthor item={item} size="sm" />
            </button>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <a className="cm-link" href={authorGithubUrl} target="_blank" rel="noreferrer">
              {/* i18n-ignore */}{`github.com/${item.author.github} ↗`}
            </a>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <span className="cm-mono">v{item.version}</span>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <span className="cm-mono">{item.license}</span>
            <span className="cm-det-dot" aria-hidden="true">·</span>
            <span>{t("Updated {date}", { date: item.updatedAt })}</span>
            {!item.compatible && (
              <>
                <span className="cm-det-dot" aria-hidden="true">·</span>
                <span className="cm-mod-state-err">{t("Requires TALYX v{version}+", { version: item.minPlatformVersion })}</span>
              </>
            )}
          </div>
        </div>

        <div className="cm-det-actions">
          {category?.scope === "global" ? (
            <>
              {openInWorkspaceLabel && (
                <WorkspacePickerButton
                  label={openInWorkspaceLabel}
                  primary={false}
                  disabled={!canImport}
                  loading={importing}
                  onPick={choice => onImport(category, choice, true)}
                />
              )}
              <TxButton
                variant="primary"
                disabled={!canImport}
                loading={importing}
                onClick={() => onImport(category, null, false)}
              >
                <TxIcon name="plus" />
                <span>{primaryLabel}</span>
              </TxButton>
            </>
          ) : (
            <WorkspacePickerButton
              label={primaryLabel}
              primary
              disabled={!canImport}
              loading={importing}
              onPick={choice => { if (category) onImport(category, choice, true); }}
            />
          )}
        </div>
      </header>

      {/* Single-line status notices: version mismatch, target module unavailable, offline/error */}
      {!item.compatible && (
        <div className="cm-det-notice" data-tone="danger" role="status">
          <div className="cm-det-notice-row">
            <span>
              <strong>{t("Upgrade required")}</strong>
              {" · "}
              {t("This item requires TALYX v{required} or newer (current: v{current}).", {
                required: item.minPlatformVersion,
                current: platformVersion || "—",
              })}
            </span>
          </div>
        </div>
      )}

      {!moduleAvail.ready && (
        <div className="cm-det-notice" data-tone={moduleAvail.kind === "failed" ? "danger" : "warn"} role="status">
          <div className="cm-det-notice-row">
            <span>
              <strong>
                {moduleAvail.kind === "missing"
                  ? t("Module not installed")
                  : moduleAvail.kind === "disabled"
                    ? t("Module disabled")
                    : moduleAvail.kind === "failed"
                      ? t("Module failed to start")
                      : t("Module starting")}
              </strong>
              {" · "}
              {moduleAvail.kind === "missing"
                ? t("Install module “{module}” before importing this item.", { module: item.module })
                : moduleAvail.kind === "disabled"
                  ? t("Enable {name} in Installed modules before importing.", { name: moduleAvail.module.name })
                  : moduleAvail.kind === "failed"
                    ? t("{name} is not running. Check its status in Installed modules before importing.", { name: moduleAvail.module.name })
                    : t("{name} is still starting. Wait a moment before importing.", { name: moduleAvail.module.name })}
            </span>
            {moduleAvail.kind === "missing" ? (
              <TxButton size="sm" variant="quiet" onClick={onGoInstalled}>
                {t("Open Installed")}
              </TxButton>
            ) : moduleAvail.kind !== "starting" ? (
              <TxButton size="sm" variant="quiet" onClick={() => onManageModule(item.module)}>
                {t("Manage module")}
              </TxButton>
            ) : null}
          </div>
        </div>
      )}

      {detailError && (
        <div className="cm-det-notice" data-tone="danger" role="alert">
          <div className="cm-det-notice-row">
            <span><strong>{t("Couldn't load details")}</strong>{" · "}{detailError}</span>
            <TxButton size="sm" variant="quiet" onClick={onRetryDetail}>
              <TxIcon name="refresh" />
              <span>{t("Retry")}</span>
            </TxButton>
          </div>
        </div>
      )}

      {offlineUncached && (
        <div className="cm-det-notice" data-tone="warn" role="status" title={detail?.staleReason ?? undefined}>
          <div className="cm-det-notice-row">
            <span>
              <strong>{t("Offline")}</strong>
              {" · "}
              {t("This item's details and source code are not cached locally. Connect and refresh to inspect or import.")}
            </span>
            <TxButton size="sm" variant="quiet" onClick={onRetryDetail}>
              <TxIcon name="refresh" />
              <span>{t("Retry")}</span>
            </TxButton>
          </div>
        </div>
      )}

      {isOfflineCached && (
        <div className="cm-det-notice" data-tone="warn" role="status">
          <div className="cm-det-notice-row">
            <span>
              <strong>{t("Offline")}</strong>
              {" · "}
              {t("Viewing a locally cached copy. You can still inspect source code and import.")}
            </span>
            <TxButton size="sm" variant="quiet" onClick={onRetryDetail}>
              <TxIcon name="refresh" />
              <span>{t("Refresh")}</span>
            </TxButton>
          </div>
        </div>
      )}

      <div className="cm-det-tabs" role="tablist">
        <button
          type="button"
          role="tab"
          className="cm-det-tab"
          aria-selected={tab === "overview"}
          onClick={() => setTab("overview")}
        >
          {t("Overview")}
        </button>
        <button
          type="button"
          role="tab"
          className="cm-det-tab"
          aria-selected={tab === "code"}
          onClick={() => setTab("code")}
        >
          <span>{t("Source code")}</span>
          {fileCount !== null && fileCount > 0 && <span className="cm-det-tab-count">{fileCount}</span>}
        </button>
      </div>

      {tab === "code" ? (
        <div className="cm-det-full">
          <CodeViewer
            files={detail?.files ?? []}
            loading={detailLoading}
            offlineUncached={offlineUncached}
            onRetry={onRetryDetail}
          />
        </div>
      ) : (
        <>
          <section className="cm-det-stage cm-surface-panel" data-no-media={noMediaStage ? "true" : undefined}>
            {noMediaStage ? (
              <div className="cm-det-stage-flat">
                <div>
                  <span className="cm-det-flat-k">{t("Category")}</span>
                  <span className="cm-det-flat-v">{catLabel}</span>
                </div>
                <div>
                  <span className="cm-det-flat-k">{t("Asset classes")}</span>
                  <span className="cm-det-flat-v">{domainText}</span>
                </div>
                {detail?.dataRequirements && (
                  <div>
                    <span className="cm-det-flat-k">{t("Data requirements")}</span>
                    <span className="cm-det-flat-v">{detail.dataRequirements}</span>
                  </div>
                )}
                {detail?.extraPackages && detail.extraPackages.length > 0 && (
                  <div>
                    <span className="cm-det-flat-k">{t("Extra packages")}</span>
                    <span className="cm-det-flat-v cm-mono">{detail.extraPackages.join(", ")}</span>
                  </div>
                )}
                <div>
                  <span className="cm-det-flat-k">{t("Minimum TALYX")}</span>
                  <span className="cm-det-flat-v cm-mono">v{item.minPlatformVersion}</span>
                </div>
                {item.tags.length > 0 && (
                  <div>
                    <span className="cm-det-flat-k">{t("Tags")}</span>
                    <span className="cm-det-tags">
                      {item.tags.map(tag => (
                        <button key={tag} type="button" className="cm-detail-tag-btn" onClick={() => onClickTag(tag)}>
                          #{tag}
                        </button>
                      ))}
                    </span>
                  </div>
                )}
              </div>
            ) : (
              <>
                <div className={`cm-det-stage-media${preview.darkOnly ? " cm-shot-framed" : ""}${showRuleStage ? " is-code" : ""}`}>
                  {showImageStage && preview.src ? (
                    <img src={preview.src} alt={loc.title} decoding="async" onError={() => setFailedSrc(preview.src)} />
                  ) : (
                    <div className="cm-det-rule-stage">
                      <div className="cm-det-rule-kicker">{t("Rule preview")}</div>
                      <pre className="cm-det-rule-pre">{item.ruleSnippet}</pre>
                    </div>
                  )}
                </div>

                <div className="cm-det-stage-info">
                  {detail?.methodology ? (
                    <>
                      <div className="cm-det-spec-group">
                        <div className="cm-det-spec-heading">{t("Example methodology")}</div>
                        <dl className="cm-det-specs">
                          <div><dt>{t("Universe")}</dt><dd>{detail.methodology.universe}</dd></div>
                          <div><dt>{t("Period")}</dt><dd className="cm-mono">{detail.methodology.period}</dd></div>
                          <div><dt>{t("Timeframe")}</dt><dd>{detail.methodology.timeframe}</dd></div>
                          <div><dt>{t("Costs")}</dt><dd>{detail.methodology.costs}</dd></div>
                          <div><dt>{t("Data source")}</dt><dd>{detail.methodology.source}</dd></div>
                        </dl>
                      </div>
                      <div className="cm-det-spec-foot">
                        <div className="cm-det-spec-inline">
                          <span>{catLabel}</span>
                          <span>{domainText}</span>
                          <span className="cm-mono">TALYX v{item.minPlatformVersion}+</span>
                          {detail.extraPackages.length > 0 && (
                            <span className="cm-mono">{detail.extraPackages.join(", ")}</span>
                          )}
                        </div>
                        {item.tags.length > 0 && (
                          <div className="cm-det-tags">
                            {item.tags.map(tag => (
                              <button key={tag} type="button" className="cm-detail-tag-btn" onClick={() => onClickTag(tag)}>
                                #{tag}
                              </button>
                            ))}
                          </div>
                        )}
                      </div>
                    </>
                  ) : (
                    <>
                      <div className="cm-det-spec-group">
                        <div className="cm-det-spec-heading">{t("Specifications")}</div>
                        <dl className="cm-det-specs">
                          <div><dt>{t("Category")}</dt><dd>{catLabel}</dd></div>
                          <div><dt>{t("Asset classes")}</dt><dd>{domainText}</dd></div>
                          {detail?.dataRequirements && (
                            <div><dt>{t("Data")}</dt><dd>{detail.dataRequirements}</dd></div>
                          )}
                          {detail?.extraPackages && detail.extraPackages.length > 0 && (
                            <div><dt>{t("Packages")}</dt><dd className="cm-mono">{detail.extraPackages.join(", ")}</dd></div>
                          )}
                          <div><dt>{t("Minimum")}</dt><dd className="cm-mono">TALYX v{item.minPlatformVersion}</dd></div>
                        </dl>
                      </div>
                      {item.tags.length > 0 && (
                        <div className="cm-det-spec-foot">
                          <div className="cm-det-tags">
                            {item.tags.map(tag => (
                              <button key={tag} type="button" className="cm-detail-tag-btn" onClick={() => onClickTag(tag)}>
                                #{tag}
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
              </>
            )}
          </section>

          <div className="cm-det-content">
            {detailLoading ? (
              <section className="cm-det-section" aria-label={t("Loading details")}>
                <TxSkeleton width="28%" />
                <TxSkeleton width="90%" />
                <TxSkeleton width="76%" />
              </section>
            ) : (
              <>
                {detail?.readmeMarkdown && (
                  <section className="cm-det-section">
                    <h2>{t("Description")}</h2>
                    <SafeMarkdown markdown={detail.readmeMarkdown} />
                    {detail.methodology && detail.dataRequirements && (
                      <p className="cm-det-note-line">
                        {t("Data requirements: {text}", { text: detail.dataRequirements })}
                      </p>
                    )}
                  </section>
                )}

                {detail?.params && detail.params.length > 0 && (
                  <section className="cm-det-section">
                    <h2>{t("Parameters")}</h2>
                    <table className="cm-param-table">
                      <thead>
                        <tr>
                          <th>{t("Parameter")}</th>
                          <th>{t("Default")}</th>
                          <th>{t("Description")}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {detail.params.map(param => (
                          <tr key={param.name}>
                            <td>{param.name}</td>
                            <td className="cm-mono">{param.default}</td>
                            <td>{param.description}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </section>
                )}
              </>
            )}
          </div>
        </>
      )}
    </article>
  );
}
