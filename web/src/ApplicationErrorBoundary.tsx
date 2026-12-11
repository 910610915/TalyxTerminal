import { t } from "./i18n";
import { Component, type CSSProperties, type ErrorInfo, type ReactNode } from "react";
import { reportFrontendError, type FrontendErrorReporter } from "./applicationErrorDiagnostics";

export const APPLICATION_FAILURE_STYLES = {
  root: {
    boxSizing: "border-box",
    minHeight: "100vh",
    width: "100%",
    display: "flex",
    alignItems: "center",
    justifyContent: "center",
    padding: "24px",
    background: "var(--tx-bg, #050506)",
    color: "var(--tx-text, #f4f3f0)",
    fontFamily: "var(--tx-font, 'Inter', -apple-system, 'Segoe UI', system-ui, sans-serif)",
  },
  panel: {
    boxSizing: "border-box",
    width: "100%",
    maxWidth: "440px",
    padding: "24px",
    borderRadius: "10px",
    background: "var(--tx-panel, #0b0b0d)",
    border: "1px solid var(--tx-line-2, rgba(255, 255, 255, 0.14))",
    color: "var(--tx-text, #f4f3f0)",
  },
  title: {
    margin: "0 0 10px",
    fontSize: "18px",
    fontWeight: "600",
    lineHeight: "1.35",
    color: "var(--tx-text, #f4f3f0)",
  },
  message: {
    margin: "0 0 18px",
    fontSize: "13px",
    lineHeight: "1.5",
    color: "var(--tx-text-2, #a8a6a1)",
  },
  button: {
    appearance: "none",
    padding: "8px 14px",
    borderRadius: "6px",
    border: "1px solid var(--tx-ember-line, rgba(243, 107, 33, 0.5))",
    background: "var(--tx-ember, #f36b21)",
    color: "var(--tx-ember-ink, #160700)",
    fontFamily: "inherit",
    fontSize: "13px",
    fontWeight: "600",
    lineHeight: "1.2",
    cursor: "pointer",
  },
} as const satisfies Record<string, CSSProperties>;

interface ApplicationFailureProps {
  message?: string;
  onReload?: () => void;
  title?: string;
}

export function ApplicationFailure({
  message = t("The workspace stopped before it could finish loading. Reload TALYX to try again."),
  onReload = () => window.location.reload(),
  title = t("TALYX encountered a problem"),
}: ApplicationFailureProps) {
  return (
    <main
      className="application-failure"
      style={APPLICATION_FAILURE_STYLES.root}
      aria-live="assertive"
      role="alert"
    >
      <section className="application-failure__panel" style={APPLICATION_FAILURE_STYLES.panel}>
        <h1 style={APPLICATION_FAILURE_STYLES.title}>{title}</h1>
        <p style={APPLICATION_FAILURE_STYLES.message}>{message}</p>
        <button type="button" style={APPLICATION_FAILURE_STYLES.button} onClick={onReload}>
          {t("Reload TALYX")}
        </button>
      </section>
    </main>
  );
}

interface ApplicationErrorBoundaryProps {
  children: ReactNode;
  onError?: FrontendErrorReporter;
  onReload?: () => void;
}

interface ApplicationErrorBoundaryState {
  failed: boolean;
}

export class ApplicationErrorBoundary extends Component<
  ApplicationErrorBoundaryProps,
  ApplicationErrorBoundaryState
> {
  state: ApplicationErrorBoundaryState = { failed: false };

  static getDerivedStateFromError(_error: unknown): ApplicationErrorBoundaryState {
    return { failed: true };
  }

  componentDidCatch(error: unknown, info: ErrorInfo): void {
    (this.props.onError ?? reportFrontendError)("react", error, {
      componentStack: info.componentStack ?? "",
    });
  }

  render(): ReactNode {
    if (this.state.failed) {
      return <ApplicationFailure onReload={this.props.onReload} />;
    }
    return this.props.children;
  }
}

export function renderStaticApplicationFailure(
  container: HTMLElement,
  onReload: () => void = () => window.location.reload(),
): void {
  const document = container.ownerDocument;
  const main = document.createElement("main");
  const panel = document.createElement("section");
  const title = document.createElement("h1");
  const message = document.createElement("p");
  const reload = document.createElement("button");

  main.className = "application-failure";
  Object.assign(main.style, APPLICATION_FAILURE_STYLES.root);
  main.setAttribute("aria-live", "assertive");
  main.setAttribute("role", "alert");
  panel.className = "application-failure__panel";
  Object.assign(panel.style, APPLICATION_FAILURE_STYLES.panel);
  Object.assign(title.style, APPLICATION_FAILURE_STYLES.title);
  title.textContent = t("TALYX encountered a problem");
  Object.assign(message.style, APPLICATION_FAILURE_STYLES.message);
  message.textContent =
    t("The workspace stopped before it could finish loading. Reload TALYX to try again.");
  reload.type = "button";
  Object.assign(reload.style, APPLICATION_FAILURE_STYLES.button);
  reload.textContent = t("Reload TALYX");
  reload.addEventListener("click", onReload);

  panel.append(title, message, reload);
  main.append(panel);
  container.replaceChildren(main);
}
