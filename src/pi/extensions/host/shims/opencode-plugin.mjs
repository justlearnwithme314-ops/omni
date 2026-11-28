// Shim for OpenCode plugins (.opencode/plugins/*.{js,mjs,ts}, ~/.config/opencode/plugins/*.{js,mjs,ts})
// and `@opencode-ai/plugin`: translates OpenCode plugin factories and hooks onto Pi's ExtensionAPI.
// Zero external npm dependencies.
import { existsSync } from "node:fs";
import * as nodeModule from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const SELF_URL = import.meta.url;
let _hooksInstalled = false;

export function ensureOpenCodeModuleHooks() {
  if (_hooksInstalled) return;
  _hooksInstalled = true;
  if (typeof nodeModule.registerHooks === "function") {
    try {
      nodeModule.registerHooks({
        resolve(specifier, context, nextResolve) {
          if (/^@opencode-ai\/(?:plugin|sdk)(?:\/.*)?$/.test(specifier)) {
            return { url: SELF_URL, shortCircuit: true };
          }
          return nextResolve(specifier, context);
        },
      });
    } catch {
      // Ignore if environment disallows sync module hooks
    }
  }
}

// ---------------------------------------------------------------------------------------------- schema & tool()
function makeSchemaNode(base) {
  const node = { ...base };
  const wrap = (patch) => makeSchemaNode({ ...node, ...patch });
  Object.defineProperties(node, {
    __opencodeSchema: { value: true, enumerable: false },
    __optional: { value: !!base.__optional, enumerable: false, writable: true },
    describe: { value: (description) => wrap({ description }), enumerable: false },
    optional: {
      value: () => {
        const next = makeSchemaNode({ ...node });
        next.__optional = true;
        return next;
      },
      enumerable: false,
    },
    nullable: {
      value: () => wrap(node.type ? { type: [node.type, "null"].flat() } : {}),
      enumerable: false,
    },
    default: { value: (v) => wrap({ default: v }), enumerable: false },
    min: { value: (n) => wrap(node.type === "string" ? { minLength: n } : { minimum: n }), enumerable: false },
    max: { value: (n) => wrap(node.type === "string" ? { maxLength: n } : { maximum: n }), enumerable: false },
    int: { value: () => wrap({ type: "integer" }), enumerable: false },
    nonempty: { value: () => wrap({ minLength: 1 }), enumerable: false },
    toJSONSchema: {
      value: () => stripInternal(node),
      enumerable: false,
    },
  });
  return node;
}

function stripInternal(s) {
  if (!s || typeof s !== "object") return s;
  if (Array.isArray(s)) return s.map(stripInternal);
  const out = {};
  for (const [k, v] of Object.entries(s)) {
    if (k.startsWith("__")) continue;
    if (k === "properties" && v && typeof v === "object") {
      out.properties = Object.fromEntries(Object.entries(v).map(([pk, pv]) => [pk, stripInternal(pv)]));
    } else if (k === "items" && v) {
      out.items = stripInternal(v);
    } else if ((k === "anyOf" || k === "allOf" || k === "oneOf") && Array.isArray(v)) {
      out[k] = v.map(stripInternal);
    } else {
      out[k] = v;
    }
  }
  return out;
}

export const schema = {
  string: (opts) => makeSchemaNode({ type: "string", ...(opts || {}) }),
  number: (opts) => makeSchemaNode({ type: "number", ...(opts || {}) }),
  integer: (opts) => makeSchemaNode({ type: "integer", ...(opts || {}) }),
  boolean: (opts) => makeSchemaNode({ type: "boolean", ...(opts || {}) }),
  any: () => makeSchemaNode({}),
  unknown: () => makeSchemaNode({}),
  literal: (v) => makeSchemaNode({ const: v, type: typeof v }),
  enum: (values) => makeSchemaNode({ type: "string", enum: [...values] }),
  array: (items) => makeSchemaNode({ type: "array", items: stripInternal(items || {}) }),
  record: (_k, v) => makeSchemaNode({ type: "object", additionalProperties: stripInternal(v || {}) }),
  union: (variants) => makeSchemaNode({ anyOf: (variants || []).map(stripInternal) }),
  object: (shape = {}) => {
    const props = {};
    const required = [];
    for (const [k, v] of Object.entries(shape)) {
      props[k] = stripInternal(v);
      const isOpt = v?.__optional || (typeof v === "object" && Object.getOwnPropertySymbols(v).some((s) => String(s).includes("Optional")));
      if (!isOpt) required.push(k);
    }
    const obj = { type: "object", properties: props };
    if (required.length) obj.required = required;
    return makeSchemaNode(obj);
  },
};

export const z = schema;

function toJsonSchema(args) {
  if (!args || typeof args !== "object") return { type: "object", properties: {} };
  if (args.type === "object" && args.properties) return stripInternal(args);
  if (typeof args.toJSONSchema === "function") return args.toJSONSchema();
  const props = {};
  const required = [];
  for (const [k, v] of Object.entries(args)) {
    props[k] = stripInternal(v);
    const isOpt = v?.__optional || (typeof v === "object" && v !== null && Object.getOwnPropertySymbols(v).some((s) => String(s).includes("Optional")));
    if (!isOpt) required.push(k);
  }
  const out = { type: "object", properties: props };
  if (required.length) out.required = required;
  return out;
}

export function tool(def) {
  if (def && typeof def === "object") {
    return { ...def, __opencodeTool: true };
  }
  return def;
}
tool.schema = schema;

// ---------------------------------------------------------------------------------------------- context & $
function quoteShellArg(v) {
  const s = String(v ?? "");
  if (process.platform === "win32" && !hasPosixShell()) {
    return `"${s.replace(/"/g, '\\"')}"`;
  }
  return `'${s.replace(/'/g, "'\\''")}'`;
}

let _hasBashCache;
function hasPosixShell() {
  if (_hasBashCache !== undefined) return _hasBashCache;
  if (process.platform !== "win32") return (_hasBashCache = true);
  _hasBashCache = [
    "C:\\Program Files\\Git\\bin\\bash.exe",
    "C:\\Program Files (x86)\\Git\\bin\\bash.exe",
  ].some((p) => existsSync(p));
  return _hasBashCache;
}

function createShell(pi, defaultCwd) {
  function runCmd(cmdStr, opts = {}) {
    const cwd = opts.cwd || defaultCwd;
    const execOpts = { cwd, env: opts.env };
    const promise = (
      process.platform === "win32"
        ? pi.exec(cmdStr, [], execOpts)
        : pi.exec("/bin/sh", ["-c", cmdStr], execOpts)
    ).then((r) => {
      const stdout = r?.stdout ?? "";
      const stderr = r?.stderr ?? "";
      const exitCode = r?.code ?? 0;
      const out = {
        stdout: Buffer.from(stdout, "utf8"),
        stderr: Buffer.from(stderr, "utf8"),
        exitCode,
        text: () => stdout,
        json: () => JSON.parse(stdout),
      };
      if (exitCode !== 0 && !opts.nothrow) {
        const err = new Error(`Command failed with exit code ${exitCode}: ${stderr || stdout}`);
        err.exitCode = exitCode;
        err.stdout = out.stdout;
        err.stderr = out.stderr;
        throw err;
      }
      return out;
    });
    promise.text = () => promise.then((r) => r.text());
    promise.json = () => promise.then((r) => r.json());
    promise.nothrow = () => runCmd(cmdStr, { ...opts, nothrow: true });
    promise.quiet = () => promise;
    promise.cwd = (d) => runCmd(cmdStr, { ...opts, cwd: d });
    promise.env = (e) => runCmd(cmdStr, { ...opts, env: { ...(opts.env || {}), ...(e || {}) } });
    return promise;
  }

  return function $(strings, ...values) {
    if (typeof strings === "string") return runCmd(strings);
    let cmd = "";
    for (let i = 0; i < strings.length; i++) {
      cmd += strings[i];
      if (i < values.length) {
        const val = values[i];
        if (val && typeof val === "object" && "raw" in val) cmd += String(val.raw);
        else if (Array.isArray(val)) cmd += val.map(quoteShellArg).join(" ");
        else cmd += quoteShellArg(val);
      }
    }
    return runCmd(cmd);
  };
}

export function createOpenCodeContext(pi, opts = {}) {
  const dir = opts.directory || globalThis.__omniPi?.state?.cwd || process.cwd();
  const worktree = opts.worktree || dir;
  const $ = createShell(pi, dir);
  const log = (level, message) => {
    const fn = pi?.logger?.[level] || pi?.logger?.info;
    if (typeof fn === "function") fn(`[opencode-plugin] ${message}`);
  };
  const client = {
    app: {
      log: async (input) => {
        const body = input?.body || input || {};
        log(body.level || "info", body.message || JSON.stringify(body));
      },
    },
    session: {
      prompt: async (input) => {
        const parts = input?.body?.parts || input?.parts || [];
        const text = parts.map((p) => p?.text || "").join("\n") || String(input?.text || "");
        if (text) pi.sendUserMessage(text, {});
      },
    },
    tui: {
      showToast: async (input) => {
        const msg = input?.body?.message || input?.message;
        if (msg) log("info", msg);
      },
    },
  };
  return {
    directory: dir,
    worktree,
    project: { id: path.basename(dir) || "project", worktree, vcs: "git" },
    client,
    $,
    serverUrl: opts.serverUrl,
  };
}

// ---------------------------------------------------------------------------------------------- hook translation
function textOfContent(content) {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content.filter((b) => b?.type === "text").map((b) => b.text ?? "").join("\n");
}

function sessionIdOf(ctx) {
  return ctx?.sessionManager?.getSessionId?.() || globalThis.__omniPi?.state?.sessionId || "";
}

function applyToolResult(res) {
  if (res === undefined || res === null) return { content: [{ type: "text", text: "" }] };
  if (typeof res === "string") return { content: [{ type: "text", text: res }] };
  if (Array.isArray(res?.content)) return res;
  return { content: [{ type: "text", text: JSON.stringify(res) }], details: typeof res === "object" ? res : undefined };
}

function injectShellEnvCommand(command, envVars) {
  const entries = Object.entries(envVars || {}).filter(([k]) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(k));
  if (!entries.length) return command;
  if (process.platform === "win32" && !hasPosixShell()) {
    const prefix = entries.map(([k, v]) => `set "${k}=${String(v).replace(/"/g, '""')}"`).join(" && ");
    return `${prefix} && ${command}`;
  }
  const prefix = entries.map(([k, v]) => `export ${k}='${String(v).replace(/'/g, "'\\''")}'`).join("; ");
  return `${prefix}; ${command}`;
}

function wireHooks(pi, hooks, ctxObj) {
  // 1. Custom tools
  if (hooks.tool && typeof hooks.tool === "object") {
    for (const [name, tdef] of Object.entries(hooks.tool)) {
      if (!tdef || typeof tdef.execute !== "function") continue;
      pi.registerTool({
        name,
        label: tdef.label || name,
        description: tdef.description || "",
        parameters: toJsonSchema(tdef.parameters || tdef.args),
        async execute(toolCallId, params, signal, _onUpdate, ctx) {
          const toolCtx = {
            sessionID: sessionIdOf(ctx),
            messageID: toolCallId,
            agent: "build",
            directory: ctx?.cwd || ctxObj.directory,
            worktree: ctxObj.worktree,
            abort: signal,
            metadata: () => {},
            ask: async () => {},
          };
          const out = await tdef.execute(params || {}, toolCtx);
          return applyToolResult(out);
        },
      });
    }
  }

  // 2. Lifecycle event stream
  if (typeof hooks.event === "function") {
    const emitOc = async (type, properties = {}) => {
      await hooks.event({ event: { type, properties } });
    };
    pi.on("session_start", (_e, c) => emitOc("session.created", { info: { id: sessionIdOf(c) } }));
    pi.on("session_shutdown", (_e, c) => emitOc("session.deleted", { sessionID: sessionIdOf(c) }));
    pi.on("agent_start", (_e, c) => emitOc("session.status", { sessionID: sessionIdOf(c), status: { type: "busy" } }));
    pi.on("agent_end", (e, c) => emitOc("session.idle", { sessionID: sessionIdOf(c), outcome: e?.outcome }));
    pi.on("turn_end", (e, c) => emitOc("message.updated", { sessionID: sessionIdOf(c), message: e?.message }));
    pi.on("tool_execution_end", (e, c) =>
      emitOc("tool.executed", { sessionID: sessionIdOf(c), tool: e?.toolName, callID: e?.toolCallId, isError: !!e?.isError }));
    pi.on("session_compact", (e, c) => emitOc("session.compacted", { sessionID: sessionIdOf(c), entry: e?.compactionEntry }));
    pi.on("model_select", (e) => emitOc("model.selected", { model: e?.model }));
  }

  // 3. tool.execute.before
  if (typeof hooks["tool.execute.before"] === "function") {
    const fn = hooks["tool.execute.before"];
    pi.on("tool_call", async (e, c) => {
      const args = { ...(e.input || {}) };
      const output = { args };
      try {
        await fn({ tool: e.toolName, sessionID: sessionIdOf(c), callID: e.toolCallId }, output);
      } catch (err) {
        return { block: true, reason: err?.message || String(err) || `Blocked ${e.toolName} by OpenCode plugin` };
      }
      if (output?.cancel || output?.block) {
        return { block: true, reason: output.reason || `Blocked ${e.toolName} by OpenCode plugin` };
      }
      if (output.args && typeof output.args === "object") {
        for (const k of Object.keys(e.input || {})) {
          if (!(k in output.args)) delete e.input[k];
        }
        Object.assign(e.input, output.args);
      }
      return undefined;
    });
  }

  // 4. tool.execute.after
  if (typeof hooks["tool.execute.after"] === "function") {
    const fn = hooks["tool.execute.after"];
    pi.on("tool_result", async (e, c) => {
      const beforeText = textOfContent(e.content);
      const output = { title: e.toolName, output: beforeText, metadata: e.details ? { ...e.details } : {} };
      await fn({ tool: e.toolName, sessionID: sessionIdOf(c), callID: e.toolCallId, args: e.input || {} }, output);
      const changedText = output.output !== beforeText;
      const changedMeta = JSON.stringify(output.metadata || {}) !== JSON.stringify(e.details || {});
      if (!changedText && !changedMeta) return undefined;
      const patch = {};
      if (changedText) patch.content = [{ type: "text", text: String(output.output ?? "") }];
      if (changedMeta) patch.details = output.metadata;
      return patch;
    });
  }

  // 5. chat.params & chat.headers
  if (typeof hooks["chat.params"] === "function" || typeof hooks["chat.headers"] === "function") {
    const paramsFn = hooks["chat.params"];
    const headersFn = hooks["chat.headers"];
    pi.on("before_provider_request", async (e, c) => {
      const payload = { ...(e.payload || {}) };
      let changed = false;
      const input = {
        sessionID: sessionIdOf(c),
        agent: "build",
        model: e.model,
        provider: e.model?.provider,
        message: {},
      };
      if (typeof paramsFn === "function") {
        const output = {
          temperature: payload.temperature,
          topP: payload.topP,
          topK: payload.topK,
          options: { ...(payload.options || {}) },
        };
        await paramsFn(input, output);
        for (const k of ["temperature", "topP", "topK"]) {
          if (output[k] !== undefined && output[k] !== payload[k]) {
            payload[k] = output[k];
            changed = true;
          }
        }
        if (output.options && JSON.stringify(output.options) !== JSON.stringify(payload.options || {})) {
          payload.options = output.options;
          changed = true;
        }
      }
      if (typeof headersFn === "function") {
        const output = { headers: { ...(payload.headers || {}) } };
        await headersFn(input, output);
        if (output.headers && JSON.stringify(output.headers) !== JSON.stringify(payload.headers || {})) {
          payload.headers = output.headers;
          changed = true;
        }
      }
      return changed ? payload : undefined;
    });
  }

  // 6. shell.env
  if (typeof hooks["shell.env"] === "function") {
    const fn = hooks["shell.env"];
    pi.on("tool_call", async (e, c) => {
      if (e.toolName !== "bash") return undefined;
      const output = { env: {} };
      await fn({ cwd: c?.cwd || ctxObj.directory, sessionID: sessionIdOf(c) }, output);
      if (output.env && typeof output.env === "object" && Object.keys(output.env).length > 0 && typeof e.input?.command === "string") {
        e.input.command = injectShellEnvCommand(e.input.command, output.env);
      }
      return undefined;
    });
  }

  // 7. experimental.session.compacting
  if (typeof hooks["experimental.session.compacting"] === "function") {
    const fn = hooks["experimental.session.compacting"];
    pi.on("session_before_compact", async (_e, c) => {
      const output = { context: [], prompt: undefined };
      await fn({ sessionID: sessionIdOf(c) }, output);
      if (output.cancel) return { cancel: true };
      if (Array.isArray(output.context) && output.context.length > 0) {
        pi.appendEntry("opencode-compacting", { context: output.context, prompt: output.prompt });
      }
      if (typeof output.compaction === "object" && output.compaction?.summary) {
        return { compaction: output.compaction };
      }
      return undefined;
    });
  }

  // 8. permission.ask
  if (typeof hooks["permission.ask"] === "function") {
    const fn = hooks["permission.ask"];
    pi.on("tool_call", async (e, c) => {
      let status = "ask";
      let changed = false;
      const output = {
        get status() { return status; },
        set status(v) { status = v; changed = true; },
        reason: undefined,
      };
      const pattern = String(e.input?.command || e.input?.path || e.input?.url || "");
      await fn(
        {
          id: e.toolCallId,
          type: e.toolName,
          title: e.toolName,
          pattern,
          metadata: e.input || {},
          sessionID: sessionIdOf(c),
        },
        output,
      );
      if (!changed || status === "allow") return undefined;
      if (status === "deny") {
        return { block: true, reason: output.reason || `Permission denied for ${e.toolName} by OpenCode plugin` };
      }
      if (status === "ask") {
        if (c?.hasUI) {
          const pick = await c.ui.select(`OpenCode plugin asks permission for ${e.toolName}: ${pattern}`, ["Allow once", "Deny"]);
          if (pick === "Allow once") return undefined;
          return { block: true, reason: `User denied ${e.toolName} (${pattern})` };
        }
        return { block: true, reason: `Blocked: OpenCode plugin requires approval for ${e.toolName} (${pattern}) without interactive UI` };
      }
      return undefined;
    });
  }
}

// ---------------------------------------------------------------------------------------------- public API
const HELPER_EXPORTS = new Set([
  "tool", "schema", "z", "adaptOpenCodePlugin", "registerOpenCodePlugin",
  "loadOpenCodePlugin", "createOpenCodeContext", "ensureOpenCodeModuleHooks",
]);

function collectFactories(modOrFactory) {
  if (typeof modOrFactory === "function") return [modOrFactory];
  if (!modOrFactory || typeof modOrFactory !== "object") return [];
  const seen = new Set();
  const out = [];
  const add = (fn) => {
    if (typeof fn === "function" && !seen.has(fn)) {
      seen.add(fn);
      out.push(fn);
    }
  };
  if (typeof modOrFactory.default === "function") add(modOrFactory.default);
  for (const [k, v] of Object.entries(modOrFactory)) {
    if (k === "default" || HELPER_EXPORTS.has(k)) continue;
    add(v);
  }
  return out;
}

export async function registerOpenCodePlugin(pi, modOrFactory, opts = {}) {
  const ctx = createOpenCodeContext(pi, opts);
  const factories = collectFactories(modOrFactory);
  if (!factories.length) throw new Error("OpenCode plugin exports no factory function");
  for (const factory of factories) {
    const hooks = await factory(ctx);
    if (hooks && typeof hooks === "object") {
      wireHooks(pi, hooks, ctx);
    }
  }
}

export function adaptOpenCodePlugin(modOrFactory, opts = {}) {
  return async function openCodePluginExtension(pi) {
    await registerOpenCodePlugin(pi, modOrFactory, opts);
  };
}

export async function loadOpenCodePlugin(pluginPathOrUrl, pi, opts = {}) {
  ensureOpenCodeModuleHooks();
  const url = String(pluginPathOrUrl).startsWith("file:")
    ? String(pluginPathOrUrl)
    : pathToFileURL(path.resolve(String(pluginPathOrUrl))).href;
  const mod = await import(url);
  const dir = opts.directory || globalThis.__omniPi?.state?.cwd || path.dirname(fileURLToPath(url));
  await registerOpenCodePlugin(pi, mod, { ...opts, directory: dir });
}

export default adaptOpenCodePlugin;
