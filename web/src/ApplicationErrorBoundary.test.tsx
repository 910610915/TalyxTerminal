import { describe, expect, it, vi } from "vitest";
import {
  APPLICATION_FAILURE_STYLES,
  ApplicationFailure,
  renderStaticApplicationFailure,
} from "./ApplicationErrorBoundary";

class FakeElement {
  className = "";
  textContent = "";
  type = "";
  style: Record<string, string> = {};
  attributes = new Map<string, string>();
  children: FakeElement[] = [];
  listeners = new Map<string, Array<() => void>>();

  constructor(readonly tagName: string) {}

  setAttribute(name: string, value: string): void {
    this.attributes.set(name, value);
  }

  addEventListener(event: string, listener: () => void): void {
    const list = this.listeners.get(event) ?? [];
    list.push(listener);
    this.listeners.set(event, list);
  }

  append(...nodes: FakeElement[]): void {
    this.children.push(...nodes);
  }

  replaceChildren(...nodes: FakeElement[]): void {
    this.children = [...nodes];
  }
}

describe("ApplicationErrorBoundary fallback styles", () => {
  it("applies self-contained dark fallback styles with theme vars in renderStaticApplicationFailure", () => {
    const fakeDocument = {
      createElement: (tag: string) => new FakeElement(tag),
    };
    const container = Object.assign(new FakeElement("div"), { ownerDocument: fakeDocument });
    const onReload = vi.fn();

    renderStaticApplicationFailure(container as unknown as HTMLElement, onReload);

    expect(container.children).toHaveLength(1);
    const main = container.children[0];
    expect(main.className).toBe("application-failure");
    expect(main.attributes.get("role")).toBe("alert");
    expect(main.style.background).toBe(APPLICATION_FAILURE_STYLES.root.background);
    expect(main.style.color).toBe(APPLICATION_FAILURE_STYLES.root.color);
    expect(main.style.background).toContain("--tx-bg");
    expect(main.style.color).toContain("--tx-text");

    const panel = main.children[0];
    expect(panel.className).toBe("application-failure__panel");
    expect(panel.style.background).toBe(APPLICATION_FAILURE_STYLES.panel.background);
    expect(panel.style.border).toContain("--tx-line-2");

    const [heading, message, button] = panel.children;
    expect(heading.style.color).toContain("--tx-text");
    expect(message.style.color).toContain("--tx-text-2");
    expect(button.style.background).toContain("--tx-ember");
    expect(button.style.color).toContain("--tx-ember-ink");

    button.listeners.get("click")?.forEach(fn => fn());
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("applies matching self-contained fallback styles in ApplicationFailure React output", () => {
    const onReload = vi.fn();
    const element = ApplicationFailure({ onReload });
    expect(element.props.className).toBe("application-failure");
    expect(element.props.style).toEqual(APPLICATION_FAILURE_STYLES.root);
    const panel = element.props.children;
    expect(panel.props.className).toBe("application-failure__panel");
    expect(panel.props.style).toEqual(APPLICATION_FAILURE_STYLES.panel);
    const [heading, message, button] = panel.props.children;
    expect(heading.props.style).toEqual(APPLICATION_FAILURE_STYLES.title);
    expect(message.props.style).toEqual(APPLICATION_FAILURE_STYLES.message);
    expect(button.props.style).toEqual(APPLICATION_FAILURE_STYLES.button);
    expect(button.props.onClick).toBe(onReload);
  });
});
