import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import {
  AgentClient,
  LONG_PASTE_CHAR_THRESHOLD,
  attachmentType,
  createPastedTextAttachment,
} from "./client";

describe("Agent's requests to its own routes", () => {
  it("posts the operation as JSON, and turns a refusal into its code", async () => {
    const answers = [
      Response.json({ id: "turn" }),
      Response.json({ error: { code: "not_found", message: "No such conversation" } }, { status: 404 }),
      new Response("Internal Server Error", { status: 500 }),
    ];
    const fetch = vi.fn(async () => answers.shift()!);
    const client = new AgentClient({ routes: { fetch } } as unknown as ModuleContext);
    await expect(client.send("conversation", "hello", { includeView: false })).resolves.toEqual({ id: "turn" });
    const [route, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(route).toBe("conversation");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ operation: "send", value: { conversationId: "conversation", text: "hello", includeView: false } });
    await expect(client.read("gone")).rejects.toMatchObject({ code: "not_found" });
    await expect(client.read("broken")).rejects.toMatchObject({ code: "handler_error" });
  });

  it("accepts trading/code script extensions and generates unique pasted text attachments", async () => {
    for (const file of [
      "indicator.pine", "ea.mq4", "ea.mq5", "common.mqh",
      "index.ts", "View.tsx", "script.js", "Widget.jsx",
      "config.yaml", "docker.yml", "pyproject.toml",
    ]) {
      expect(attachmentType(file)).toBe("text/plain");
    }
    expect(attachmentType("archive.exe")).toBeNull();

    const fetch = vi.fn();
    const client = new AgentClient({ routes: { fetch } } as unknown as ModuleContext);
    const badFile = new File(["binary"], "bad.exe", { type: "application/octet-stream" });
    await expect(client.upload("conv-1", badFile)).rejects.toMatchObject({ code: "unsupported" });
    expect(fetch).not.toHaveBeenCalled();

    const longText = "a".repeat(LONG_PASTE_CHAR_THRESHOLD + 500);
    const pasted1 = createPastedTextAttachment(longText, []);
    expect(pasted1.name).toBe("pasted-1.txt");
    expect(pasted1.type).toBe("text/plain");
    expect(pasted1.size).toBe(longText.length);

    const pasted2 = createPastedTextAttachment(longText, ["pasted-1.txt"]);
    expect(pasted2.name).toBe("pasted-2.txt");
  });
});
