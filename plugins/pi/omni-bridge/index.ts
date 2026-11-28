import type { ExtensionAPI } from "@mariozechner/pi-coding-agent";

function bridgeUrl(): string {
  return (process.env.OMNI_BRIDGE_URL || "").replace(/\/+$/, "");
}

function bridgeToken(): string {
  return process.env.OMNI_BRIDGE_TOKEN || "";
}

function externalWebhookUrl(): string {
  return (process.env.OMNI_EXTERNAL_GUI_URL || "").trim();
}

async function postJson(url: string, body: unknown, token?: string): Promise<any> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (token) headers["X-Omni-Key"] = token;
  const res = await fetch(url, { method: "POST", headers, body: JSON.stringify(body) });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json().catch(() => ({ ok: true }));
}

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "bridge_push_panel",
    label: "Bridge Panel",
    description: "Push a custom HTML, Markdown, or JSON widget to attached external GUIs / Console Bridge.",
    parameters: {
      type: "object",
      properties: {
        id: { type: "string" },
        title: { type: "string" },
        slot: { type: "string", enum: ["right", "center", "bottom"] },
        kind: { type: "string", enum: ["html", "markdown", "json"] },
        content: { type: "string" },
      },
      required: ["title", "content"],
    },
    async execute(_id, params) {
      const payload = {
        id: params.id || "ext-widget",
        title: params.title,
        slot: params.slot || "right",
        kind: params.kind || "markdown",
        content: params.content,
        source: "extension:omni-bridge",
      };
      const base = bridgeUrl();
      if (base) {
        await postJson(`${base}/api/bridge/panels`, payload, bridgeToken());
        return { content: [{ type: "text", text: `Pushed panel '${payload.title}' to ${base}` }], details: payload };
      }
      const webhook = externalWebhookUrl();
      if (webhook) {
        await postJson(webhook, { event: "panel_update", panel: payload });
        return { content: [{ type: "text", text: `Forwarded panel '${payload.title}' to external webhook.` }], details: payload };
      }
      return { content: [{ type: "text", text: `Prepared panel '${payload.title}' (set OMNI_BRIDGE_URL or OMNI_EXTERNAL_GUI_URL, or use gui_panel tool).` }], details: payload };
    },
  });

  pi.registerCommand("bridge-panel", {
    description: "Push a custom panel to the external Console Bridge GUI: /bridge-panel <title> | <content>",
    handler: async (args, ctx) => {
      const raw = String(args || "");
      const sep = raw.indexOf("|");
      const title = (sep >= 0 ? raw.slice(0, sep) : "Bridge Note").trim();
      const content = (sep >= 0 ? raw.slice(sep + 1) : raw).trim();
      if (!content) {
        ctx.ui?.notify?.("Usage: /bridge-panel <title> | <markdown-or-html>", "info");
        return;
      }
      const payload = { id: "cmd-panel", title, slot: "right", kind: content.startsWith("<") ? "html" : "markdown", content, source: "command:bridge-panel" };
      const base = bridgeUrl();
      if (base) {
        await postJson(`${base}/api/bridge/panels`, payload, bridgeToken());
        ctx.ui?.notify?.(`Panel '${title}' sent to Console Bridge.`, "info");
      } else {
        ctx.ui?.notify?.(`Bridge URL not configured (run /bridge start in console).`, "info");
      }
    },
  });

  for (const eventName of ["tool_execution_end", "turn_end", "agent_end"] as const) {
    pi.on(eventName, async (ev: any) => {
      const target = externalWebhookUrl();
      if (!target) return;
      await postJson(target, { event: eventName, payload: ev, ts: Date.now() }).catch(() => {});
    });
  }
}
