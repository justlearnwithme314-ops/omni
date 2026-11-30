// Omni Pi extension host: loads real Pi / OMP / OpenClaw / OpenCode extensions and speaks JSON lines with Python.
//
//   python -> host  {id, method, params}           host -> python  {id, result} | {id, error}
//   host -> python  {id: "h<n>", method, params}   python -> host  {id, result} | {id, error}
//   notifications   {method, params}  (either direction, no id)
//
// stdout is reserved for the protocol; console output from extensions goes to stderr (the host log).
import { register } from "node:module";
import { spawn } from "node:child_process";
import { existsSync, readFileSync, statSync, writeSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";
import { format } from "node:util";
import typebox from "./shims/typebox.mjs";
import { adaptOpenCodePlugin, ensureOpenCodeModuleHooks } from "./shims/opencode-plugin.mjs";

register("./hooks.mjs", import.meta.url);

// ---------------------------------------------------------------------------------------------- stdio hygiene
const toErr = (...a) => process.stderr.write(format(...a) + "\n");
console.log = console.info = console.debug = toErr;
console.warn = (...a) => toErr("[warn]", ...a);
const realOut = (line) => writeSync(1, line + "\n");
process.stdout.write = (chunk, enc, cb) => { process.stderr.write(chunk, enc, cb); return true; };

function send(obj) {
  realOut(JSON.stringify(obj, (_k, v) => (typeof v === "bigint" ? Number(v) : typeof v === "function" ? undefined : v)));
}
let seq = 0;
const pending = new Map();
function rpc(method, params) {
  const id = `h${++seq}`;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    send({ id, method, params });
  });
}
const notify = (method, params) => send({ method, params });

// ---------------------------------------------------------------------------------------------- lightweight Zod shim
function makeZodShim() {
  class ZodError extends Error {
    constructor(issues) {
      super(issues.map((i) => `${i.path.join(".") || "(root)"}: ${i.message}`).join("; "));
      this.name = "ZodError";
      this.issues = issues;
    }
  }
  class ZodType {}

  function attachNode(jsonSchema, validateFn, extra = {}) {
    const node = { ...jsonSchema };
    const cloneWith = (patchSchema, nextValidate, nextExtra = {}) =>
      attachNode({ ...node, ...patchSchema }, nextValidate || validateFn, { ...extra, ...nextExtra });

    const runValidate = (val, pathArr = []) => {
      if (val === undefined) {
        if (extra.hasDefault) return { ok: true, data: typeof extra.defaultVal === "function" ? extra.defaultVal() : extra.defaultVal };
        if (extra.optional) return { ok: true, data: undefined };
      }
      if (val === null && extra.nullable) return { ok: true, data: null };
      let res = validateFn(val, pathArr);
      if (!res.ok) return res;
      let out = res.data;
      for (const ref of extra.refinements || []) {
        if (!ref.fn(out)) return { ok: false, issues: [{ path: pathArr, message: ref.message || "Invalid value", code: "custom" }] };
      }
      for (const tx of extra.transforms || []) {
        out = tx(out);
      }
      return { ok: true, data: out };
    };

    const defs = {
      _zodValidate: { value: runValidate, enumerable: false },
      _optional: { value: !!extra.optional, enumerable: false },
      _nullable: { value: !!extra.nullable, enumerable: false },
      parse: {
        value: (val) => {
          const r = runValidate(val, []);
          if (!r.ok) throw new ZodError(r.issues);
          return r.data;
        },
        enumerable: false,
      },
      safeParse: {
        value: (val) => {
          const r = runValidate(val, []);
          return r.ok ? { success: true, data: r.data } : { success: false, error: new ZodError(r.issues) };
        },
        enumerable: false,
      },
      parseAsync: { value: async (val) => node.parse(val), enumerable: false },
      safeParseAsync: { value: async (val) => node.safeParse(val), enumerable: false },
      optional: { value: () => cloneWith({}, null, { optional: true }), enumerable: false },
      nullable: {
        value: () => cloneWith(node.type ? { type: Array.isArray(node.type) ? [...new Set([...node.type, "null"])] : [node.type, "null"] } : {}, null, { nullable: true }),
        enumerable: false,
      },
      nullish: { value: () => node.optional().nullable(), enumerable: false },
      default: { value: (defaultVal) => cloneWith({ default: typeof defaultVal === "function" ? undefined : defaultVal }, null, { optional: true, hasDefault: true, defaultVal }), enumerable: false },
      describe: { value: (description) => cloneWith({ description }, null), enumerable: false },
      min: {
        value: (n, msg) => cloneWith(
          node.type === "string" ? { minLength: n } : node.type === "array" ? { minItems: n } : { minimum: n },
          (v, p) => {
            const r = validateFn(v, p);
            if (!r.ok) return r;
            if (typeof r.data === "string" && r.data.length < n) return { ok: false, issues: [{ path: p, message: msg || `Must be at least ${n} chars`, code: "too_small" }] };
            if (Array.isArray(r.data) && r.data.length < n) return { ok: false, issues: [{ path: p, message: msg || `Must contain at least ${n} items`, code: "too_small" }] };
            if (typeof r.data === "number" && r.data < n) return { ok: false, issues: [{ path: p, message: msg || `Must be >= ${n}`, code: "too_small" }] };
            return r;
          },
        ),
        enumerable: false,
      },
      max: {
        value: (n, msg) => cloneWith(
          node.type === "string" ? { maxLength: n } : node.type === "array" ? { maxItems: n } : { maximum: n },
          (v, p) => {
            const r = validateFn(v, p);
            if (!r.ok) return r;
            if (typeof r.data === "string" && r.data.length > n) return { ok: false, issues: [{ path: p, message: msg || `Must be at most ${n} chars`, code: "too_big" }] };
            if (Array.isArray(r.data) && r.data.length > n) return { ok: false, issues: [{ path: p, message: msg || `Must contain at most ${n} items`, code: "too_big" }] };
            if (typeof r.data === "number" && r.data > n) return { ok: false, issues: [{ path: p, message: msg || `Must be <= ${n}`, code: "too_big" }] };
            return r;
          },
        ),
        enumerable: false,
      },
      length: { value: (n, msg) => node.min(n, msg).max(n, msg), enumerable: false },
      int: {
        value: (msg) => cloneWith({ type: "integer" }, (v, p) => {
          const r = validateFn(v, p);
          if (!r.ok) return r;
          return Number.isInteger(r.data) ? r : { ok: false, issues: [{ path: p, message: msg || "Expected integer", code: "invalid_type" }] };
        }),
        enumerable: false,
      },
      positive: { value: (msg) => node.min(Number.MIN_VALUE, msg), enumerable: false },
      nonnegative: { value: (msg) => node.min(0, msg), enumerable: false },
      nonempty: { value: (msg) => node.min(1, msg), enumerable: false },
      trim: { value: () => cloneWith({}, null, { transforms: [...(extra.transforms || []), (v) => (typeof v === "string" ? v.trim() : v)] }), enumerable: false },
      regex: {
        value: (re, msg) => cloneWith({ pattern: re.source }, (v, p) => {
          const r = validateFn(v, p);
          if (!r.ok) return r;
          return typeof r.data === "string" && re.test(r.data) ? r : { ok: false, issues: [{ path: p, message: msg || "Invalid format", code: "invalid_string" }] };
        }),
        enumerable: false,
      },
      email: { value: (msg) => node.regex(/^[^\s@]+@[^\s@]+\.[^\s@]+$/, msg || "Invalid email"), enumerable: false },
      url: {
        value: (msg) => cloneWith({ format: "uri" }, (v, p) => {
          const r = validateFn(v, p);
          if (!r.ok) return r;
          try { new URL(String(r.data)); return r; } catch { return { ok: false, issues: [{ path: p, message: msg || "Invalid URL", code: "invalid_string" }] }; }
        }),
        enumerable: false,
      },
      refine: {
        value: (fn, message) => cloneWith({}, null, { refinements: [...(extra.refinements || []), { fn, message: typeof message === "string" ? message : message?.message }] }),
        enumerable: false,
      },
      transform: { value: (fn) => cloneWith({}, null, { transforms: [...(extra.transforms || []), fn] }), enumerable: false },
      pipe: { value: (nextSchema) => cloneWith({}, (v, p) => { const r = validateFn(v, p); return r.ok ? nextSchema._zodValidate(r.data, p) : r; }), enumerable: false },
      toJSONSchema: { value: () => JSON.parse(JSON.stringify(node)), enumerable: false },
    };
    Object.defineProperties(node, defs);
    return node;
  }

  const z = {
    ZodError,
    ZodType,
    string: () => attachNode({ type: "string" }, (v, p) => typeof v === "string" ? { ok: true, data: v } : { ok: false, issues: [{ path: p, message: "Expected string", code: "invalid_type" }] }),
    number: () => attachNode({ type: "number" }, (v, p) => typeof v === "number" && Number.isFinite(v) ? { ok: true, data: v } : { ok: false, issues: [{ path: p, message: "Expected number", code: "invalid_type" }] }),
    boolean: () => attachNode({ type: "boolean" }, (v, p) => typeof v === "boolean" ? { ok: true, data: v } : { ok: false, issues: [{ path: p, message: "Expected boolean", code: "invalid_type" }] }),
    null: () => attachNode({ type: "null" }, (v, p) => v === null ? { ok: true, data: null } : { ok: false, issues: [{ path: p, message: "Expected null", code: "invalid_type" }] }),
    undefined: () => attachNode({ not: {} }, (v, p) => v === undefined ? { ok: true, data: undefined } : { ok: false, issues: [{ path: p, message: "Expected undefined", code: "invalid_type" }] }, { optional: true }),
    any: () => attachNode({}, (v) => ({ ok: true, data: v })),
    unknown: () => attachNode({}, (v) => ({ ok: true, data: v })),
    never: () => attachNode({ not: {} }, (_v, p) => ({ ok: false, issues: [{ path: p, message: "Never allowed", code: "invalid_type" }] })),
    void: () => attachNode({ not: {} }, (v, p) => v === undefined ? { ok: true, data: undefined } : { ok: false, issues: [{ path: p, message: "Expected void", code: "invalid_type" }] }, { optional: true }),
    date: () => attachNode({ type: "string", format: "date-time" }, (v, p) => (v instanceof Date && !Number.isNaN(v.getTime())) || typeof v === "string" ? { ok: true, data: v instanceof Date ? v : new Date(v) } : { ok: false, issues: [{ path: p, message: "Expected Date", code: "invalid_type" }] }),
    literal: (lit) => attachNode({ const: lit, type: typeof lit === "number" ? "number" : typeof lit === "boolean" ? "boolean" : "string" }, (v, p) => v === lit ? { ok: true, data: v } : { ok: false, issues: [{ path: p, message: `Expected literal ${JSON.stringify(lit)}`, code: "invalid_literal" }] }),
    enum: (values) => attachNode({ type: "string", enum: [...values] }, (v, p) => values.includes(v) ? { ok: true, data: v } : { ok: false, issues: [{ path: p, message: `Expected one of ${values.join(", ")}`, code: "invalid_enum_value" }] }),
    nativeEnum: (e) => {
      const vals = Object.values(e).filter((v) => typeof e[v] !== "number");
      return attachNode({ enum: vals }, (v, p) => vals.includes(v) ? { ok: true, data: v } : { ok: false, issues: [{ path: p, message: "Invalid enum value", code: "invalid_enum_value" }] });
    },
    array: (itemSchema) => attachNode({ type: "array", items: itemSchema }, (v, p) => {
      if (!Array.isArray(v)) return { ok: false, issues: [{ path: p, message: "Expected array", code: "invalid_type" }] };
      const out = [];
      for (let i = 0; i < v.length; i++) {
        const r = itemSchema._zodValidate(v[i], [...p, i]);
        if (!r.ok) return r;
        out.push(r.data);
      }
      return { ok: true, data: out };
    }),
    tuple: (schemas) => attachNode({ type: "array", items: schemas, minItems: schemas.length, maxItems: schemas.length }, (v, p) => {
      if (!Array.isArray(v) || v.length !== schemas.length) return { ok: false, issues: [{ path: p, message: `Expected tuple of length ${schemas.length}`, code: "invalid_type" }] };
      const out = [];
      for (let i = 0; i < schemas.length; i++) {
        const r = schemas[i]._zodValidate(v[i], [...p, i]);
        if (!r.ok) return r;
        out.push(r.data);
      }
      return { ok: true, data: out };
    }),
    record: (keyOrVal, maybeVal) => {
      const valSchema = maybeVal || keyOrVal;
      return attachNode({ type: "object", additionalProperties: valSchema }, (v, p) => {
        if (!v || typeof v !== "object" || Array.isArray(v)) return { ok: false, issues: [{ path: p, message: "Expected object", code: "invalid_type" }] };
        const out = {};
        for (const [k, item] of Object.entries(v)) {
          const r = valSchema._zodValidate(item, [...p, k]);
          if (!r.ok) return r;
          out[k] = r.data;
        }
        return { ok: true, data: out };
      });
    },
    union: (options) => attachNode({ anyOf: options }, (v, p) => {
      for (const opt of options) {
        const r = opt._zodValidate(v, p);
        if (r.ok) return r;
      }
      return { ok: false, issues: [{ path: p, message: "Invalid union value", code: "invalid_union" }] };
    }),
    discriminatedUnion: (_key, options) => z.union(options),
    intersection: (a, b) => attachNode({ allOf: [a, b] }, (v, p) => {
      const ra = a._zodValidate(v, p);
      if (!ra.ok) return ra;
      const rb = b._zodValidate(ra.data, p);
      if (!rb.ok) return rb;
      return { ok: true, data: typeof ra.data === "object" && typeof rb.data === "object" ? { ...ra.data, ...rb.data } : rb.data };
    }),
    object: (shape = {}) => {
      const makeObj = (curShape, mode = "strip") => {
        const required = Object.entries(curShape).filter(([, s]) => !s?._optional).map(([k]) => k);
        const schema = { type: "object", properties: curShape };
        if (required.length) schema.required = required;
        const node = attachNode(schema, (v, p) => {
          if (!v || typeof v !== "object" || Array.isArray(v)) return { ok: false, issues: [{ path: p, message: "Expected object", code: "invalid_type" }] };
          const out = mode === "passthrough" ? { ...v } : {};
          if (mode === "strict") {
            for (const k of Object.keys(v)) {
              if (!(k in curShape)) return { ok: false, issues: [{ path: [...p, k], message: `Unrecognized key '${k}'`, code: "unrecognized_keys" }] };
            }
          }
          for (const [k, fieldSchema] of Object.entries(curShape)) {
            const r = fieldSchema._zodValidate(v[k], [...p, k]);
            if (!r.ok) return r;
            if (r.data !== undefined) out[k] = r.data;
          }
          return { ok: true, data: out };
        });
        Object.defineProperties(node, {
          shape: { value: curShape, enumerable: false },
          extend: { value: (extraShape) => makeObj({ ...curShape, ...extraShape }, mode), enumerable: false },
          merge: { value: (other) => makeObj({ ...curShape, ...(other?.shape || other?.properties || {}) }, mode), enumerable: false },
          pick: { value: (keys) => { const list = Array.isArray(keys) ? keys : Object.keys(keys || {}).filter((k) => keys[k]); return makeObj(Object.fromEntries(Object.entries(curShape).filter(([k]) => list.includes(k))), mode); }, enumerable: false },
          omit: { value: (keys) => { const list = Array.isArray(keys) ? keys : Object.keys(keys || {}).filter((k) => keys[k]); return makeObj(Object.fromEntries(Object.entries(curShape).filter(([k]) => !list.includes(k))), mode); }, enumerable: false },
          partial: { value: () => makeObj(Object.fromEntries(Object.entries(curShape).map(([k, s]) => [k, s.optional ? s.optional() : s])), mode), enumerable: false },
          strict: { value: () => makeObj(curShape, "strict"), enumerable: false },
          passthrough: { value: () => makeObj(curShape, "passthrough"), enumerable: false },
        });
        return node;
      };
      return makeObj(shape);
    },
  };
  return z;
}
const zod = makeZodShim();

// ---------------------------------------------------------------------------------------------- state
const state = {
  cwd: process.cwd(),
  width: 100,
  height: 30,
  activeTools: [],
  allTools: [],
  models: [],
  entries: [],
  header: {},
  serviceTiers: ["default", "standard", "priority", "flex", "batch"],
  serviceTier: "default",
  sessionMode: "default",
  availableSessionModes: ["default", "plan", "autonomous", "review"],
};
let initOptions = {};
let palette = {};
const hex = (h) => { const m = /^#?([0-9a-f]{6})$/i.exec(h || ""); if (!m) return null; const n = parseInt(m[1], 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
const theme = {
  fg(color, text) { const c = hex(palette[color]); return c ? `\x1b[38;2;${c[0]};${c[1]};${c[2]}m${text}\x1b[39m` : String(text); },
  bg(color, text) { const c = hex(palette[color]); return c ? `\x1b[48;2;${c[0]};${c[1]};${c[2]}m${text}\x1b[49m` : String(text); },
  bold: (t) => `\x1b[1m${t}\x1b[22m`, italic: (t) => `\x1b[3m${t}\x1b[23m`, underline: (t) => `\x1b[4m${t}\x1b[24m`,
  strikethrough: (t) => `\x1b[9m${t}\x1b[29m`, inverse: (t) => `\x1b[7m${t}\x1b[27m`, dim: (t) => `\x1b[2m${t}\x1b[22m`,
  getFgAnsi(color) { const c = hex(palette[color]); return c ? `\x1b[38;2;${c[0]};${c[1]};${c[2]}m` : ""; },
  getBgAnsi(color) { const c = hex(palette[color]); return c ? `\x1b[48;2;${c[0]};${c[1]};${c[2]}m` : ""; },
  get name() { return state.themeName || "omni"; },
};

const extensions = [];          // {path, name, ok, error, tools, commands, events, missing, openclaw?}
let current = null;             // extension being loaded (for missing-API attribution)
const handlers = new Map();     // event -> [{ext, fn}]
const tools = new Map();        // name -> {def, ext}
const commands = new Map();     // name -> {opts, ext}
const shortcuts = new Map();    // key -> {opts, ext}
const flags = new Map();        // name -> {opts, ext, value}
const messageRenderers = new Map();
const entryRenderers = new Map();
const toolRenderers = [];
const providers = new Map();    // provider name -> config with functions (custom streamSimple)
const widgets = new Map();      // key -> {component|lines}
const customs = new Map();      // id -> {component, done}
const aborts = new Map();       // toolCallId -> AbortController
let loaded = false;
let tuiModule = null;
const terminalListeners = new Set();
let autocompleteTop = null;      // stacked autocomplete provider (built-in provider at the bottom)
let autocompleteTriggers = new Set();
let editorFactory = undefined;   // ctx.ui.setEditorComponent
let editorComp = null;
const markdownTransformers = new Map();  // ext path -> {fn, types}
const virtualModels = new Map();         // "provider/id" -> definition

// OMP state stores
const fileWriteFallbacks = [];
const fileDeleteFallbacks = [];
const assistantThinkingRenderers = [];
const assistantTextRenderers = [];
const transcriptPresenters = [];
const linkSchemes = new Map();           // scheme -> {ext, scheme, handler, opts}
const composerShapes = new Map();        // name -> {ext, name, shape}
const asideMessages = [];
const asyncJobs = new Map();
const annotationsStore = new Map();
const liveHandles = new Map();
let pendingPlanReview = null;
let planReviewSeq = 0;
let annotationSeq = 0;
let liveSeq = 0;

// OpenClaw live registry & hook store
const openclawState = {
  providers: new Map(),
  modelCatalogProviders: new Map(),
  channels: new Map(),
  services: new Map(),
  gatewayMethods: new Map(),
  httpRoutes: [],
  cli: new Map(),
  memoryCapabilities: new Map(),
  memoryPromptSupplements: [],
  contextEngines: [],
  speechProviders: new Map(),
  webSearchProviders: new Map(),
  imageGenerationProviders: new Map(),
  toolResultMiddleware: [],
  securityAuditCollectors: [],
  hooks: new Map(), // hookName -> [{ext, handler}]
};

const OMP_EVENTS = new Set([
  "session_switch",
  "session_before_branch",
  "session_branch",
  "session.compacting",
  "before_subagent_spawn",
  "session_stop",
  "assistant_message",
  "auto_compaction_start",
  "auto_compaction_end",
  "auto_retry_start",
  "auto_retry_end",
  "retry_fallback_applied",
  "retry_fallback_succeeded",
  "ttsr_triggered",
  "todo_reminder",
  "goal_updated",
  "credential_disabled",
  "tool_approval_requested",
  "tool_approval_resolved",
  "plan_review_requested",
  "plan_review_resolved",
  "mode_changed",
  "user_python",
  "mcp_notification",
  "link_activate",
]);

const bus = new Map();
const events = {
  on(name, fn) { if (!bus.has(name)) bus.set(name, new Set()); bus.get(name).add(fn); return () => bus.get(name)?.delete(fn); },
  off(name, fn) { bus.get(name)?.delete(fn); },
  emit(name, data) { for (const fn of bus.get(name) || []) { try { fn(data); } catch (e) { toErr(e); } } },
};

globalThis.__omniPi = {
  rpc, theme, zod, typebox, get state() { return state; },
  onMissing(label) { if (current) current.missing.add(label); else notify("missing", { label }); },
  requestRender() { rerenderWidgets(); for (const id of customs.keys()) renderCustom(id); if (editorComp) notify("ui.editor_render", editorState()); },
  editorAction(key, data, comp) { notify("editor.action", { key, data, text: comp?.getText?.() ?? "" }); },
  registerApi(api, fns) { providers.set(`api:${api}`, fns); },
};

// ---------------------------------------------------------------------------------------------- ui context
function makeUI() {
  const has = () => !!state.hasUI;
  return {
    select: (title, options, opts) => (has() ? rpc("ui.select", { title, options, opts: plain(opts) }) : Promise.resolve(undefined)),
    confirm: (title, message, opts) => (has() ? rpc("ui.confirm", { title, message, opts: plain(opts) }) : Promise.resolve(false)),
    input: (title, placeholder, opts) => (has() ? rpc("ui.input", { title, placeholder, opts: plain(opts) }) : Promise.resolve(undefined)),
    editor: (title, prefill) => (has() ? rpc("ui.editor", { title, prefill }) : Promise.resolve(undefined)),
    notify: (message, type = "info") => notify("ui.notify", { message: String(message), type }),
    onTerminalInput: (fn) => {
      if (typeof fn !== "function") return () => {};
      terminalListeners.add(fn);
      notify("ui.terminalInput", { count: terminalListeners.size });
      return () => { terminalListeners.delete(fn); notify("ui.terminalInput", { count: terminalListeners.size }); };
    },
    setStatus: (key, text) => notify("ui.setStatus", { key, text: text ?? null }),
    setWorkingMessage: (message) => notify("ui.setWorkingMessage", { message: message ?? null }),
    setWorkingVisible: (visible) => notify("ui.setWorkingVisible", { visible }),
    setWorkingIndicator: (options) => notify("ui.setWorkingIndicator", { options: plain(options) }),
    setHiddenThinkingLabel: (label) => notify("ui.setHiddenThinkingLabel", { label: label ?? null }),
    setWidget: (key, content, options) => setWidget(key, content, options),
    setFooter: (factory) => setWidget("__footer", factory, { placement: "footer" }),
    setHeader: (factory) => setWidget("__header", factory, { placement: "header" }),
    setTitle: (title) => notify("ui.setTitle", { title }),
    custom: (factory, options) => openCustom(factory, options),
    pasteToEditor: (text) => notify("ui.pasteToEditor", { text }),
    setEditorText: (text) => { state.editorText = text; notify("ui.setEditorText", { text }); },
    getEditorText: () => state.editorText || "",
    addAutocompleteProvider: (factory) => {
      const below = autocompleteTop || baseAutocomplete;
      const p = typeof factory === "function" ? factory(below) : factory;
      if (!p) return;
      for (const t of p.triggerCharacters || []) autocompleteTriggers.add(t);
      autocompleteTop = { ...p, getSuggestions: p.getSuggestions?.bind(p) ?? below.getSuggestions, applyCompletion: p.applyCompletion?.bind(p) ?? below.applyCompletion,
        shouldTriggerFileCompletion: p.shouldTriggerFileCompletion?.bind(p) ?? below.shouldTriggerFileCompletion };
      notify("ui.autocomplete", { active: true, triggerCharacters: [...autocompleteTriggers] });
    },
    setEditorComponent: (factory) => setEditor(factory),
    getEditorComponent: () => editorFactory,
    getAllThemes: () => [{ name: theme.name, path: undefined }],
    getTheme: () => theme,
    setTheme: (t) => { notify("ui.setTheme", { theme: typeof t === "string" ? t : t?.name }); return { success: true }; },
    getToolsExpanded: () => !!state.toolsExpanded,
    setToolsExpanded: (v) => { state.toolsExpanded = v; notify("ui.setToolsExpanded", { expanded: v }); },
    // OMP UI additions
    openTerminal: async (opts = {}) => {
      notify("ui.openTerminal", { opts: plain(opts) });
      if (!has()) return { opened: false, cwd: opts?.cwd || state.cwd };
      const res = await rpc("ui.openTerminal", { opts: plain(opts) });
      return res ?? { opened: true, cwd: opts?.cwd || state.cwd };
    },
    askDialog: async (opts = {}) => {
      if (!has()) return undefined;
      const res = await rpc("ui.askDialog", { opts: plain(opts) });
      if (res !== null && res !== undefined) return res;
      if (Array.isArray(opts?.options) && opts.options.length) {
        return rpc("ui.select", { title: opts.title || opts.question || "Select", options: opts.options, opts: plain(opts) });
      }
      return rpc("ui.input", { title: opts.title || opts.question || "Input", placeholder: opts.placeholder || "", opts: plain(opts) });
    },
    approve: async (title, message, opts = {}) => {
      if (!has()) return false;
      const res = await rpc("ui.approve", { title, message, opts: plain(opts) });
      if (res !== null && res !== undefined) return !!res;
      return !!(await rpc("ui.confirm", { title, message, opts: plain(opts) }));
    },
    rerenderMessage: (messageId, opts = {}) => notify("ui.rerenderMessage", { messageId, opts: plain(opts) }),
    refreshTranscript: () => { notify("ui.refreshTranscript", {}); globalThis.__omniPi.requestRender(); },
    getLinkClicksAvailable: () => Boolean(state.linkClicksAvailable ?? (has() || linkSchemes.size > 0)),
    get theme() { return theme; },
  };
}
const plain = (o) => (o !== undefined ? JSON.parse(JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? Number(v) : typeof v === "function" || v instanceof AbortSignal ? undefined : v))) : undefined);

function tuiObject() {
  const T = tuiModule?.TUI;
  const t = T ? new T() : {};
  t.requestRender = () => globalThis.__omniPi.requestRender();
  return t;
}
const keybindings = { matches: (data, action) => tuiModule?.matchesKey?.(data, action) ?? false, getKeys: () => [] };

function renderComponent(c, width) {
  try {
    if (!c) return [];
    if (Array.isArray(c)) return c.map(String);
    if (typeof c === "string") return c.split("\n");
    if (typeof c.render === "function") return c.render(width).map(String);
  } catch (e) { return [`[render error: ${e?.message || e}]`]; }
  return [];
}

function setWidget(key, content, options) {
  const old = widgets.get(key);
  old?.component?.dispose?.();
  if (content === undefined || content === null) { widgets.delete(key); notify("ui.setWidget", { key, lines: null }); return; }
  const entry = { options: plain(options) || {} };
  if (typeof content === "function") {
    entry.component = content(tuiObject(), theme);
  } else entry.lines = Array.isArray(content) ? content.map(String) : [String(content)];
  widgets.set(key, entry);
  notify("ui.setWidget", { key, lines: entry.lines || renderComponent(entry.component, state.width), options: entry.options });
}
function rerenderWidgets() {
  for (const [key, w] of widgets) if (w.component) notify("ui.setWidget", { key, lines: renderComponent(w.component, state.width), options: w.options });
}

let customSeq = 0;
function openCustom(factory, options = {}) {
  const id = `c${++customSeq}`;
  return new Promise((resolve) => {
    const done = (result) => {
      const c = customs.get(id);
      customs.delete(id);
      c?.component?.dispose?.();
      notify("ui.custom_close", { id });
      resolve(result);
    };
    let component;
    try { component = factory(tuiObject(), theme, keybindings, done); }
    catch (e) { notify("ui.notify", { message: `custom UI failed: ${e?.message || e}`, type: "error" }); resolve(undefined); return; }
    Promise.resolve(component).then((comp) => {
      customs.set(id, { component: comp, done });
      if (!state.hasUI) { done(undefined); return; }
      notify("ui.custom_open", { id, overlay: !!options?.overlay, lines: renderComponent(comp, state.width) });
    });
  });
}
function renderCustom(id) {
  const c = customs.get(id);
  if (c) notify("ui.custom_render", { id, lines: renderComponent(c.component, state.width) });
}

// ---------------------------------------------------------------------------------------------- editor / autocomplete
const baseAutocomplete = {
  getSuggestions: (lines, line, col, options) => rpc("autocomplete.base", { lines, line, col, options: plain(options) }),
  applyCompletion(lines, line, col, item, prefix) {
    const cur = lines[line] ?? "";
    const start = Math.max(0, col - String(prefix ?? "").length);
    const value = String(item?.value ?? item?.label ?? "");
    const out = [...lines];
    out[line] = cur.slice(0, start) + value + cur.slice(col);
    return { lines: out, cursorLine: line, cursorCol: start + value.length };
  },
  shouldTriggerFileCompletion: () => true,
};
function editorState() {
  if (!editorComp) return { active: false };
  return { active: true, lines: renderComponent(editorComp, state.width), text: editorComp.getText?.() ?? "" };
}
function setEditor(factory) {
  editorComp?.dispose?.();
  editorFactory = typeof factory === "function" ? factory : undefined;
  editorComp = null;
  if (editorFactory) {
    try {
      editorComp = editorFactory(tuiObject(), theme, keybindings);
      if (editorComp && state.editorText) editorComp.setText?.(state.editorText);
      if (editorComp) {
        const prev = editorComp.onSubmit;
        editorComp.onSubmit = (text) => { try { prev?.(text); } catch {} notify("editor.submit", { text }); };
        editorComp.onChange ??= (text) => { state.editorText = text; };
      }
    } catch (e) {
      notify("ui.notify", { message: `custom editor failed: ${e?.message || e}`, type: "error" });
      editorFactory = undefined; editorComp = null;
    }
  }
  notify("ui.editor_render", editorState());
}

// ---------------------------------------------------------------------------------------------- contexts
function sessionManager() {
  const byId = () => new Map(state.entries.map((e) => [e.id, e]));
  const branch = (fromId) => {
    const m = byId(); const out = []; let cur = m.get(fromId ?? state.leafId);
    while (cur) { out.unshift(cur); cur = cur.parentId ? m.get(cur.parentId) : undefined; }
    return out;
  };
  return {
    getEntries: () => state.entries,
    getBranch: (fromId) => branch(fromId),
    getPath: (fromId) => branch(fromId),
    getLeafId: () => state.leafId ?? null,
    getLeafEntry: () => byId().get(state.leafId),
    getEntry: (id) => byId().get(id),
    getChildren: (id) => state.entries.filter((e) => e.parentId === id),
    getHeader: () => state.header,
    getSessionFile: () => state.sessionFile || undefined,
    getSessionId: () => state.sessionId,
    getSessionDir: () => state.sessionDir,
    getCwd: () => state.cwd,
    getSessionName: () => state.sessionName,
    getLabel: (id) => { let l; for (const e of state.entries) if (e.type === "label" && e.targetId === id) l = e.label; return l; },
    getTree: () => {
      const nodes = new Map(state.entries.map((e) => [e.id, { entry: e, children: [] }]));
      const roots = [];
      for (const n of nodes.values()) (n.entry.parentId && nodes.get(n.entry.parentId) ? nodes.get(n.entry.parentId).children : roots).push(n);
      return roots;
    },
    buildSessionContext: () => ({ messages: branch().filter((e) => e.type === "message").map((e) => e.message), thinkingLevel: state.thinkingLevel, model: state.model }),
    isPersisted: () => !!state.sessionFile,
  };
}
function modelRegistry() {
  const roles = () => state.settings?.modelRoles || state.modelRoles || state.profile?.model_roles || {};
  return {
    getAll: () => state.models,
    getAvailable: () => state.models.filter((m) => m.available !== false),
    find: (provider, id) => state.models.find((m) => m.provider === provider && m.id === id),
    resolve: (spec) => {
      const s = String(spec || "").trim();
      if (!s) return undefined;
      const mapped = roles()[s.toLowerCase()] || s;
      const [prov, ...rest] = mapped.split("/");
      const id = rest.join("/");
      if (id) return state.models.find((m) => m.provider === prov && m.id === id);
      return state.models.find((m) => m.id === mapped || `${m.provider}/${m.id}` === mapped);
    },
    getRole: (role) => roles()[String(role || "").toLowerCase()],
    getApiKey: (model) => rpc("auth.getApiKey", { provider: model?.provider ?? model }),
    getApiKeyForProvider: (provider) => rpc("auth.getApiKey", { provider }),
    refresh: async (options = {}) => {
      const res = await rpc("models.refresh", {
        force: !!options?.force,
        providers: Array.isArray(options?.providers) ? options.providers : undefined,
        allowNetwork: options?.allowNetwork !== false,
      });
      return {
        updated: Array.isArray(res?.updated) ? res.updated : [],
        errors: new Map(Object.entries(res?.errors || {})),
      };
    },
    authStorage: {
      setRuntimeApiKey: (provider, key) => notify("auth.setRuntimeApiKey", { provider, key }),
      removeRuntimeApiKey: (provider) => notify("auth.setRuntimeApiKey", { provider, key: null }),
      getApiKey: (provider) => rpc("auth.getApiKey", { provider }),
      has: (provider) => rpc("auth.has", { provider }),
      hasAuth: (provider) => rpc("auth.has", { provider }),
    },
  };
}
function makeContext(extra = {}) {
  const models = modelRegistry();
  const ctx = {
    ui: makeUI(),
    get mode() { return state.mode || "interactive"; },
    get hasUI() { return !!state.hasUI; },
    get cwd() { return state.cwd; },
    sessionManager: sessionManager(),
    modelRegistry: models,
    models,
    get model() { return state.model; },
    get scopedModels() { return state.scopedModels || []; },
    get thinkingLevel() { return state.thinkingLevel; },
    isIdle: () => !!state.isIdle,
    isProjectTrusted: () => !!state.trusted,
    signal: extra.signal,
    abort: () => notify("ctx.abort", {}),
    hasPendingMessages: () => !!state.pendingMessages,
    shutdown: () => notify("ctx.shutdown", {}),
    getContextUsage: () => state.contextUsage,
    compact: (options) => notify("ctx.compact", { customInstructions: options?.customInstructions }),
    getSystemPrompt: () => state.systemPrompt || "",
    // OMP context members
    getAsyncJobSnapshot: () => {
      const jobs = [...asyncJobs.values(), ...(Array.isArray(state.asyncJobs) ? state.asyncJobs : [])];
      return { jobs, runningCount: jobs.filter((j) => j?.status === "running" || j?.running).length, timestamp: Date.now() };
    },
    get localProtocolOptions() {
      return {
        ...(state.localProtocolOptions || {}),
        cwd: state.cwd,
        sessionId: state.sessionId,
        mode: state.mode || "interactive",
        protocol: "json-lines",
      };
    },
    openPlanReview: (planOrOpts) => {
      const body = typeof planOrOpts === "string" ? { plan: planOrOpts } : (plain(planOrOpts) || {});
      pendingPlanReview = { id: `pr${++planReviewSeq}`, ...body, status: "pending", createdAt: Date.now() };
      notify("pi.planReviewOpened", pendingPlanReview);
      void emit("plan_review_requested", pendingPlanReview);
      return pendingPlanReview;
    },
    getPendingPlanReview: () => pendingPlanReview,
    resolvePlanReview: (resolution = { approved: true }) => {
      const patch = typeof resolution === "boolean" ? { approved: resolution } : (plain(resolution) || {});
      const resolved = { ...(pendingPlanReview || {}), ...patch, status: "resolved", resolvedAt: Date.now() };
      pendingPlanReview = null;
      notify("pi.planReviewResolved", resolved);
      void emit("plan_review_resolved", resolved);
      return resolved;
    },
    sessionModes: {
      get: () => state.sessionMode || "default",
      list: () => [...(state.availableSessionModes || ["default", "plan", "autonomous", "review"])],
      is: (m) => (state.sessionMode || "default") === m,
      set: (mode, meta = {}) => {
        const previousMode = state.sessionMode || "default";
        state.sessionMode = String(mode || "default");
        const payload = { mode: state.sessionMode, previousMode, ...(plain(meta) || {}) };
        notify("pi.modeChanged", payload);
        void emit("mode_changed", payload);
        return state.sessionMode;
      },
    },
    annotations: {
      list: () => [...annotationsStore.values()],
      get: (id) => annotationsStore.get(id) ?? null,
      add: (ann) => {
        const data = typeof ann === "string" ? { text: ann } : (plain(ann) || {});
        const id = data.id || `ann${++annotationSeq}`;
        const item = { id, ...data, createdAt: Date.now() };
        annotationsStore.set(id, item);
        notify("pi.annotationsChanged", { count: annotationsStore.size, item });
        return item;
      },
      remove: (id) => {
        const ok = annotationsStore.delete(id);
        notify("pi.annotationsChanged", { count: annotationsStore.size, removedId: id });
        return ok;
      },
      clear: () => {
        annotationsStore.clear();
        notify("pi.annotationsChanged", { count: 0 });
      },
    },
    runEphemeralTurn: async (promptOrOpts, opts = {}) => {
      const req = typeof promptOrOpts === "string" ? { prompt: promptOrOpts, ...opts } : { ...(promptOrOpts || {}), ...opts };
      const messages = Array.isArray(req.messages)
        ? req.messages
        : req.prompt !== undefined
          ? [{ role: "user", content: String(req.prompt), timestamp: Date.now() }]
          : [];
      const model = req.model || state.model;
      if (!model) {
        return { ephemeral: true, text: "", message: { role: "assistant", content: [{ type: "text", text: "" }] } };
      }
      const msg = await rpc("ai.complete", {
        model,
        context: { systemPrompt: req.systemPrompt || state.systemPrompt || "", tools: req.tools || [], messages },
        options: plain(req.options || {}),
      });
      const text = Array.isArray(msg?.content)
        ? msg.content.filter((b) => b?.type === "text").map((b) => b.text ?? "").join("")
        : typeof msg?.content === "string" ? msg.content : "";
      return { ephemeral: true, message: msg, text };
    },
    startLive: (opts = {}) => {
      const id = `live${++liveSeq}`;
      const entry = { id, ...(plain(opts) || {}), status: "active", startedAt: Date.now(), updates: [] };
      liveHandles.set(id, entry);
      notify("pi.liveStart", { id, opts: plain(opts) });
      return {
        id,
        get status() { return entry.status; },
        update: (data) => {
          entry.updates.push(plain(data));
          notify("pi.liveUpdate", { id, data: plain(data) });
        },
        close: (result) => {
          entry.status = "closed";
          entry.closedAt = Date.now();
          liveHandles.delete(id);
          notify("pi.liveEnd", { id, result: plain(result) });
        },
      };
    },
    agent: {
      get id() { return state.sessionId; },
      get model() { return state.model; },
      get thinkingLevel() { return state.thinkingLevel; },
      get isIdle() { return !!state.isIdle; },
      get activeTools() { return [...state.activeTools]; },
      abort: () => notify("ctx.abort", {}),
      steer: (text) => notify("pi.sendUserMessage", { content: text, options: { deliverAs: "steer" } }),
      followUp: (text) => notify("pi.sendUserMessage", { content: text, options: { deliverAs: "followUp" } }),
      aside: (text) => notify("pi.sendUserMessage", { content: text, options: { deliverAs: "aside" } }),
    },
    ...extra,
  };
  return ctx;
}
function makeCommandContext() {
  return makeContext({
    getSystemPromptOptions: () => state.systemPromptOptions || {},
    waitForIdle: () => rpc("ctx.waitForIdle", {}),
    newSession: async (options) => {
      const r = await rpc("ctx.newSession", { parentSession: options?.parentSession });
      if (r?.cancelled) return { cancelled: true };
      if (options?.withSession) await options.withSession(makeCommandContext());
      return { cancelled: false };
    },
    fork: async (entryId, options) => {
      const r = await rpc("ctx.fork", { entryId, position: options?.position || "before" });
      if (!r?.cancelled && options?.withSession) await options.withSession(makeCommandContext());
      return r || { cancelled: false };
    },
    navigateTree: (targetId, options) => rpc("ctx.navigateTree", { targetId, ...plain(options) }),
    switchSession: async (sessionPath, options) => {
      const r = await rpc("ctx.switchSession", { sessionPath });
      if (!r?.cancelled && options?.withSession) await options.withSession(makeCommandContext());
      return r || { cancelled: false };
    },
    reload: () => rpc("ctx.reload", {}),
  });
}

// ---------------------------------------------------------------------------------------------- ExtensionAPI
function makeAPI(ext) {
  let proxyRef = null;
  const api = {
    typebox,
    zod,
    get pi() { return proxyRef; },
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      const h = { ext, fn };
      handlers.get(event).push(h);
      ext.events.add(event);
      if (loaded) notify("events_changed", { events: [...handlers.keys()] });
      return () => { const l = handlers.get(event); if (l) handlers.set(event, l.filter((x) => x !== h)); };
    },
    registerTool(def) {
      if (!def?.name) return;
      tools.set(def.name, { def, ext });
      ext.tools.add(def.name);
      if (loaded) notify("tools_changed", { tools: toolList() });
    },
    // keyed by extension + name so two extensions can both register `/name`; Omni lets the user pick the source
    registerCommand(name, opts) { commands.set(commandId(ext, name), { name, opts: typeof opts === "function" ? { handler: opts } : opts, ext }); ext.commands.add(name); if (loaded) notify("commands_changed", { commands: commandList() }); },
    registerShortcut(key, opts) { shortcuts.set(String(key).toLowerCase(), { opts, ext }); },
    getShortcutConflict(key) {
      const norm = String(key || "").toLowerCase();
      const existing = shortcuts.get(norm);
      if (!existing) return null;
      return { key: norm, extension: existing.ext?.name, source: existing.ext?.path, description: existing.opts?.description };
    },
    registerFlag(name, opts) { flags.set(name, { opts, ext, value: state.flags?.[name] ?? opts?.default }); },
    getFlag(name) { return flags.get(name)?.value ?? state.flags?.[name]; },
    registerMessageRenderer(type, r) { messageRenderers.set(type, r); },
    registerEntryRenderer(type, r) { entryRenderers.set(type, r); },
    registerToolRenderer(resolver) { toolRenderers.push(resolver); },
    registerAssistantThinkingRenderer(renderer) {
      const entry = { ext, renderer };
      assistantThinkingRenderers.push(entry);
      notify("ui.assistantThinkingRenderer", { count: assistantThinkingRenderers.length });
      return () => { const i = assistantThinkingRenderers.indexOf(entry); if (i >= 0) assistantThinkingRenderers.splice(i, 1); };
    },
    registerAssistantTextRenderer(renderer) {
      const entry = { ext, renderer };
      assistantTextRenderers.push(entry);
      notify("ui.assistantTextRenderer", { count: assistantTextRenderers.length });
      return () => { const i = assistantTextRenderers.indexOf(entry); if (i >= 0) assistantTextRenderers.splice(i, 1); };
    },
    registerTranscriptPresenter(presenter) {
      const entry = { ext, presenter };
      transcriptPresenters.push(entry);
      notify("ui.transcriptPresenter", { count: transcriptPresenters.length });
      return () => { const i = transcriptPresenters.indexOf(entry); if (i >= 0) transcriptPresenters.splice(i, 1); };
    },
    registerLinkScheme(scheme, handlerOrOpts) {
      const clean = String(scheme || "").replace(/:(\/\/)?$/, "").toLowerCase();
      if (!clean) return () => {};
      const handler = typeof handlerOrOpts === "function" ? handlerOrOpts : handlerOrOpts?.handler;
      const opts = typeof handlerOrOpts === "object" && handlerOrOpts ? handlerOrOpts : {};
      linkSchemes.set(clean, { ext, scheme: clean, handler, opts });
      notify("pi.registerLinkScheme", { scheme: clean, source: ext.path });
      return () => { if (linkSchemes.get(clean)?.ext === ext) linkSchemes.delete(clean); };
    },
    registerComposerShape(nameOrShape, maybeShape) {
      const name = typeof nameOrShape === "string" ? nameOrShape : nameOrShape?.id || nameOrShape?.name || ext.path;
      const shape = typeof nameOrShape === "string" ? maybeShape : nameOrShape;
      composerShapes.set(name, { ext, name, shape });
      notify("ui.composerShape", { name, shape: plain(shape), count: composerShapes.size });
      return () => { composerShapes.delete(name); };
    },
    registerFileWriteFallback(nameOrFn, maybeFn) {
      const fn = typeof nameOrFn === "function" ? nameOrFn : maybeFn || nameOrFn?.handler || nameOrFn?.write;
      const name = typeof nameOrFn === "string" ? nameOrFn : nameOrFn?.name || ext.name;
      const entry = { ext, name, fn };
      fileWriteFallbacks.push(entry);
      notify("pi.registerFileWriteFallback", { name, count: fileWriteFallbacks.length });
      return () => { const i = fileWriteFallbacks.indexOf(entry); if (i >= 0) fileWriteFallbacks.splice(i, 1); };
    },
    registerFileDeleteFallback(nameOrFn, maybeFn) {
      const fn = typeof nameOrFn === "function" ? nameOrFn : maybeFn || nameOrFn?.handler || nameOrFn?.delete;
      const name = typeof nameOrFn === "string" ? nameOrFn : nameOrFn?.name || ext.name;
      const entry = { ext, name, fn };
      fileDeleteFallbacks.push(entry);
      notify("pi.registerFileDeleteFallback", { name, count: fileDeleteFallbacks.length });
      return () => { const i = fileDeleteFallbacks.indexOf(entry); if (i >= 0) fileDeleteFallbacks.splice(i, 1); };
    },
    getServiceTiers() { return [...(state.serviceTiers || ["default", "standard", "priority", "flex", "batch"])]; },
    setServiceTier(tier) { state.serviceTier = tier; notify("pi.setServiceTier", { tier }); return tier; },
    registerMarkdownTransformer(fn, options) {
      if (typeof fn !== "function") { markdownTransformers.delete(ext.path); }
      else markdownTransformers.set(ext.path, { fn, types: options?.messageTypes ? new Set(options.messageTypes) : null });
      notify("ui.markdownTransformers", { count: markdownTransformers.size });
    },
    sendMessage(message, options) {
      const opts = plain(options) || {};
      const msg = typeof message === "string"
        ? { customType: opts.deliverAs === "aside" ? "aside" : "extension", content: message, display: true }
        : plain(message);
      if (opts.deliverAs === "aside") {
        asideMessages.push({ kind: "custom", message: msg, options: opts, timestamp: Date.now() });
      }
      notify("pi.sendMessage", { message: msg, options: opts });
    },
    sendUserMessage(content, options) {
      const opts = plain(options) || {};
      const body = plain(content);
      if (opts.deliverAs === "aside") {
        asideMessages.push({ kind: "user", content: body, options: opts, timestamp: Date.now() });
      }
      notify("pi.sendUserMessage", { content: body, options: opts });
    },
    appendEntry(customType, data) { notify("pi.appendEntry", { customType, data: plain(data) }); },
    setSessionName(name) { state.sessionName = name; notify("pi.setSessionName", { name }); },
    getSessionName() { return state.sessionName; },
    setLabel(entryIdOrLabel, label) {
      let entryId = entryIdOrLabel;
      let lbl = label;
      if (arguments.length === 1) {
        const isExistingEntry = state.entries.some((e) => e.id === entryIdOrLabel);
        if (isExistingEntry) {
          entryId = entryIdOrLabel;
          lbl = null;
        } else {
          entryId = state.leafId ?? state.entries[state.entries.length - 1]?.id ?? null;
          lbl = entryIdOrLabel ?? null;
        }
      }
      notify("pi.setLabel", { entryId, label: lbl ?? null });
    },
    exec(command, args = [], options = {}) {
      return new Promise((resolve) => {
        const child = spawn(command, args, { cwd: options.cwd || state.cwd, shell: process.platform === "win32", signal: options.signal, env: { ...process.env, ...(options.env || {}) } });
        let stdout = "", stderr = "", killed = false;
        const timer = options.timeout ? setTimeout(() => { killed = true; child.kill(); }, options.timeout) : null;
        child.stdout?.on("data", (d) => (stdout += d));
        child.stderr?.on("data", (d) => (stderr += d));
        child.on("error", (e) => { stderr += String(e?.message || e); });
        child.on("close", (code) => { if (timer) clearTimeout(timer); resolve({ stdout, stderr, code: code ?? (killed ? 124 : 1), killed }); });
      });
    },
    getActiveTools() { return [...state.activeTools]; },
    getAllTools() { return state.allTools.map((t) => ({ name: t.name, description: t.description, parameters: t.parameters, sourceInfo: { source: t.source } })); },
    getSettings() { return state.settings || {}; },
    setActiveTools(names) { state.activeTools = [...names]; notify("pi.setActiveTools", { names }); },
    getCommands() { return state.commands || []; },
    async setModel(model) { return rpc("pi.setModel", { provider: model?.provider, id: model?.id }); },
    getThinkingLevel() { return state.thinkingLevel; },
    setThinkingLevel(level) { state.thinkingLevel = level; notify("pi.setThinkingLevel", { level }); },
    registerProvider(nameOrProvider, config) {
      const name = typeof nameOrProvider === "string" ? nameOrProvider : nameOrProvider?.name || nameOrProvider?.id;
      const cfg = typeof nameOrProvider === "string" ? config : nameOrProvider;
      if (!name || !cfg) return;
      providers.set(name, cfg);
      const serial = plain(cfg) || {};
      if (typeof cfg.streamSimple === "function" || typeof cfg.stream === "function") serial.api = `ext:${name}`;
      if (typeof cfg.refreshModels === "function") serial.hasRefreshModels = true;
      const oa = cfg.oauth;
      if (oa && typeof oa.login === "function") {  // Pi's custom OAuth provider: login / refreshToken / getApiKey run here
        serial.oauth = { name: oa.name || name, isSubscription: !!oa.isSubscription,
          hasRefresh: typeof (oa.refreshToken || oa.refresh) === "function", hasGetApiKey: typeof oa.getApiKey === "function" };
      } else delete serial.oauth;
      notify("pi.registerProvider", { name, config: serial });
    },
    unregisterProvider(name) { providers.delete(name); notify("pi.unregisterProvider", { name }); },
    registerMcpServer(name, config) { notify("pi.registerMcpServer", { name, config: plain(config) }); },
    unregisterMcpServer(name) { notify("pi.unregisterMcpServer", { name }); },
    getMcpServers() { return state.mcpServers || []; },
    registerVirtualModel(def) {
      if (!def?.provider || !def?.id || typeof def.route !== "function") return;
      virtualModels.set(`${def.provider}/${def.id}`, def);
      notify("pi.registerVirtualModel", { model: { provider: def.provider, id: def.id, name: def.name || def.id, thinkingLevels: def.thinkingLevels || ["off"],
        contextWindow: def.contextWindow, maxTokens: def.maxTokens, input: def.input || ["text", "image"] } });
    },
    unregisterVirtualModel(provider, id) { virtualModels.delete(`${provider}/${id}`); notify("pi.unregisterVirtualModel", { provider, id }); },
    events,
    logger: { info: toErr, warn: toErr, error: toErr, debug: () => {} },
  };
  proxyRef = new Proxy(api, {
    get(t, p) {
      if (p in t) return t[p];
      if (typeof p === "symbol" || p === "then") return undefined;
      ext.missing.add(`pi.${String(p)}`);
      return () => undefined;
    },
  });
  return proxyRef;
}

const toolList = () => [...tools.entries()].map(([name, { def, ext }]) => ({
  name, label: def.label || name, description: def.description || "", parameters: plain(def.parameters) || { type: "object", properties: {} },
  promptSnippet: def.promptSnippet, promptGuidelines: def.promptGuidelines, source: ext.path,
  hasRenderer: !!(def.renderCall || def.renderResult) || toolRenderers.length > 0, defaultActive: def.defaultActive !== false,
}));
const commandId = (ext, name) => `${ext.path}::${name}`;
const commandList = () => [...commands.entries()].map(([id, { name, opts, ext }]) => ({ id, name, extension: ext.name, description: opts?.description, source: ext.path, hasCompletions: !!opts?.getArgumentCompletions }));
// `id` (exact source) wins; a bare name runs the first extension that registered it (Pi's behaviour)
const findCommand = (id, name) => (id && commands.get(id)) || [...commands.values()].find((c) => c.name === name);

// ---------------------------------------------------------------------------------------------- OpenCode detection
function isOpenCodePlugin(filePath, rawSource, mod) {
  const norm = String(filePath || "").replace(/\\/g, "/");
  if (norm.includes("/opencode-cache/plugins/")) return false;
  if (/\/\.?opencode\/plugins?\//i.test(norm)) return true;
  if (rawSource && /@opencode-ai\/(?:plugin|sdk)/.test(rawSource)) return true;
  if (!mod || typeof mod !== "object") return false;
  const primary = mod.default ?? mod.extension ?? mod.activate;
  if (primary && typeof primary === "object" && typeof primary.register === "function") return false; // OpenClaw
  if (typeof primary !== "function") {
    const helperNames = new Set(["tool", "schema", "z", "adaptOpenCodePlugin", "registerOpenCodePlugin", "loadOpenCodePlugin", "createOpenCodeContext", "ensureOpenCodeModuleHooks"]);
    if (Object.entries(mod).some(([k, v]) => !helperNames.has(k) && typeof v === "function")) return true;
  }
  if (rawSource && /["'](?:tool\.execute\.(?:before|after)|chat\.(?:params|headers)|permission\.ask|shell\.env|experimental\.session\.compacting)["']/.test(rawSource)
      && !/\bpi\.(?:registerTool|registerCommand|on)\b/.test(rawSource)) {
    return true;
  }
  return false;
}

// ---------------------------------------------------------------------------------------------- loading
async function loadOne(p) {
  const origPath = p;
  const ext = { path: origPath, name: path.basename(path.dirname(p)) === "extensions" ? path.basename(p) : path.basename(path.dirname(p)), ok: false, error: null,
    tools: new Set(), commands: new Set(), events: new Set(), missing: new Set(), loadMs: 0, handlerMs: {} };
  const t0 = performance.now();
  if (/index\.(ts|js|mjs)$/.test(p) === false) ext.name = path.basename(p).replace(/\.(ts|js|mjs)$/, "");
  if (/^(dist|src|lib|build|bundle|pi|extension|extensions|index)$/.test(ext.name)) {
    // a build folder says nothing: use the name of the package that owns the file
    for (let d = path.dirname(p), i = 0; i < 5; i++, d = path.dirname(d)) {
      try { const n = JSON.parse(readFileSync(path.join(d, "package.json"), "utf8")).name; if (n) { ext.name = n; break; } } catch {}
    }
  }
  extensions.push(ext);
  current = ext;
  try {
    if (statSync(p).isDirectory()) {
      const idx = ["index.ts", "index.js", "index.mjs"].map((n) => path.join(p, n)).find((f) => existsSync(f));
      if (!idx) throw new Error(`extension path is a directory without index.ts/index.js: ${p}`);
      p = idx;
    }
    let rawSource = "";
    try { rawSource = readFileSync(p, "utf8"); } catch {}
    const mod = await import(pathToFileURL(p).href);
    const factory = mod.default ?? mod.extension ?? mod.activate;
    if (factory && typeof factory === "object" && typeof factory.register === "function") {
      await registerOpenClawPlugin(factory, ext, path.dirname(p));  // an OpenClaw plugin entry (definePluginEntry)
    } else if (isOpenCodePlugin(p, rawSource, mod)) {
      ensureOpenCodeModuleHooks();
      ext.kind = "opencode";
      const ocFactory = adaptOpenCodePlugin(mod, { directory: state.cwd || path.dirname(p), worktree: state.cwd || path.dirname(p) });
      await ocFactory(makeAPI(ext));
    } else {
      if (typeof factory !== "function") throw new Error("extension has no default export factory");
      await factory(makeAPI(ext));
    }
    ext.ok = true;
  } catch (e) {
    ext.error = e?.stack?.split("\n").slice(0, 3).join(" | ") || String(e);
    const m = /Cannot find (?:package|module) '([^']+)'/.exec(String(e?.message));
    if (m) ext.error = `missing dependency '${m[1]}' (run npm install in ${path.dirname(p)})`;
  } finally {
    current = null;
    ext.loadMs = Math.round(performance.now() - t0);
  }
}

// ---------------------------------------------------------------------------------------------- OpenClaw plugins
const hasBridgeSlot = (slot) => {
  const slots = state.openclawBridgeSlots ?? initOptions.openclawBridgeSlots;
  if (slots === "all" || slots === true) return true;
  return Array.isArray(slots) && slots.includes(slot);
};

function readJsonSafe(file) {
  try {
    if (existsSync(file)) {
      const parsed = JSON.parse(readFileSync(file, "utf8"));
      return parsed && typeof parsed === "object" ? parsed : null;
    }
  } catch {}
  return null;
}

function deepMergeObjects(a, b) {
  const out = { ...(a || {}) };
  for (const [k, v] of Object.entries(b || {})) {
    out[k] = v && typeof v === "object" && !Array.isArray(v) && out[k] && typeof out[k] === "object" && !Array.isArray(out[k])
      ? deepMergeObjects(out[k], v)
      : v;
  }
  return out;
}

function resolveOpenClawConfig(ext, dir) {
  let cfg = {};
  const candidates = [];
  if (process.env.OPENCLAW_CONFIG_PATH) candidates.push(process.env.OPENCLAW_CONFIG_PATH);
  candidates.push(path.join(os.homedir(), ".openclaw", "openclaw.json"));
  if (state.trusted && state.cwd) {
    candidates.push(path.join(state.cwd, "openclaw.json"), path.join(state.cwd, ".openclaw", "openclaw.json"));
  }
  for (const file of candidates) {
    const data = readJsonSafe(file);
    if (data) cfg = deepMergeObjects(cfg, data);
  }
  for (const layer of [state.settings?.openclaw, state.profile?.openclaw, state.openclawConfig, initOptions.openclawConfig]) {
    if (layer && typeof layer === "object") cfg = deepMergeObjects(cfg, layer);
  }
  const manifest = readJsonSafe(path.join(dir, "openclaw.plugin.json")) || {};
  const pluginId = ext.name || manifest.id;
  const pluginCfg = deepMergeObjects(
    deepMergeObjects(
      manifest.defaultConfig && typeof manifest.defaultConfig === "object" ? manifest.defaultConfig : {},
      cfg?.plugins?.entries?.[pluginId]?.config || cfg?.plugins?.[pluginId] || {},
    ),
    deepMergeObjects(
      state.settings?.plugins?.entries?.[pluginId]?.config || {},
      state.pluginConfigs?.[pluginId] || initOptions.pluginConfigs?.[pluginId] || {},
    ),
  );
  return { config: cfg, pluginConfig: pluginCfg };
}

export function makeDeepRuntimeProxy(label = "openclaw.runtime", realObj = null, ext = null) {
  const fn = function (..._args) {
    return makeDeepRuntimeProxy(label, null, ext);
  };
  return new Proxy(fn, {
    get(_t, prop) {
      if (prop === "then") return undefined;
      if (prop === Symbol.toPrimitive) return () => "";
      if (prop === Symbol.iterator) return [][Symbol.iterator].bind([]);
      if (prop === "__omniRuntimeProxy") return label;
      if (typeof prop === "symbol") return undefined;
      const key = String(prop);
      if (realObj && key in realObj) {
        const val = realObj[key];
        if (val && typeof val === "object" && !Array.isArray(val) && typeof val !== "function") {
          return makeDeepRuntimeProxy(`${label}.${key}`, val, ext);
        }
        return val;
      }
      return makeDeepRuntimeProxy(`${label}.${key}`, null, ext);
    },
    construct() {
      return makeDeepRuntimeProxy(label, null, ext);
    },
  });
}

function normalizeOpenClawToolResult(res, prev = {}) {
  if (!res || typeof res !== "object") {
    if (typeof res === "string") return { content: [{ type: "text", text: res }] };
    return undefined;
  }
  if ("content" in res || "details" in res || "isError" in res) {
    const patch = {};
    if ("content" in res) patch.content = res.content;
    if ("details" in res) patch.details = res.details;
    if ("isError" in res) patch.isError = res.isError;
    return patch;
  }
  if ("result" in res) {
    const val = res.result;
    if (val && typeof val === "object" && Array.isArray(val.content)) {
      return { content: val.content, ...(val.details !== undefined ? { details: val.details } : {}), ...(val.isError !== undefined ? { isError: val.isError } : {}) };
    }
    return { content: [{ type: "text", text: typeof val === "string" ? val : JSON.stringify(val) }], ...(prev.details !== undefined ? { details: prev.details } : {}) };
  }
  if (typeof res.text === "string") {
    return { content: [{ type: "text", text: res.text }] };
  }
  return undefined;
}

function registerHookName(pi, ext, name, handler, hookCtx = {}) {
  if (!openclawState.hooks.has(name)) openclawState.hooks.set(name, []);
  openclawState.hooks.get(name).push({ ext, handler, hookCtx });
  ext.openclaw.hooks.push(name);
  const mapper = OPENCLAW_HOOKS[name];
  if (mapper && typeof handler === "function") {
    mapper(pi, handler, hookCtx, ext);
  }
}

const OPENCLAW_HOOKS = {
  // Core 7 + aliases
  before_tool_call(pi, handler, hctx) {
    pi.on("tool_call", async (e) => {
      const r = await handler({ toolName: e.toolName, params: e.input, toolCallId: e.toolCallId }, hctx);
      if (r?.block) return { block: true, reason: r.blockReason || r.reason || `${e.toolName} blocked by a plugin` };
      if (r?.params && typeof r.params === "object") Object.assign(e.input, r.params);
      return undefined;
    });
  },
  after_tool_call(pi, handler, hctx) {
    pi.on("tool_result", async (e) => {
      const r = await handler({ toolName: e.toolName, params: e.input, result: e.content, content: e.content, details: e.details, isError: e.isError, toolCallId: e.toolCallId }, hctx);
      return normalizeOpenClawToolResult(r, e);
    });
  },
  before_prompt_build(pi, handler, hctx) {
    pi.on("before_agent_start", async (e) => {
      const r = await handler({ prompt: e.prompt, messages: [] }, hctx);
      if (!r) return undefined;
      let sp = r.systemPrompt || e.systemPrompt;
      if (r.prependSystemContext) sp = `${r.prependSystemContext}\n\n${sp}`;
      for (const extra of [r.appendSystemContext, r.prependContext]) if (extra) sp = `${sp}\n\n${extra}`;
      return sp !== e.systemPrompt ? { systemPrompt: sp } : undefined;
    });
  },
  agent_end(pi, handler, hctx) { pi.on("agent_end", async (e) => { await handler({ messages: e.messages || [], success: e.outcome !== "error" }, hctx); }); },
  session_start(pi, handler, hctx) { pi.on("session_start", async () => { await handler({ sessionId: state.sessionId }, hctx); }); },
  session_end(pi, handler, hctx) { pi.on("session_shutdown", async () => { await handler({ sessionId: state.sessionId }, hctx); }); },
  message_received(pi, handler, hctx) {
    pi.on("input", async (e) => {
      const r = await handler({ content: e.text, from: "user" }, { channelId: "cli", ...hctx });
      if (r?.block || r?.handled) return { action: "handled" };
      if (typeof r?.content === "string" && r.content !== e.text) return { action: "transform", text: r.content };
      return { action: "continue" };
    });
  },
  // Remaining OpenClaw hooks (all 39+)
  before_model_resolve(pi, handler, hctx) {
    pi.on("before_provider_request", async (e) => {
      const r = await handler({ model: e.model || state.model, payload: e.payload }, hctx);
      if (r && typeof r === "object" && (r.model || r.provider || r.payload)) {
        return { ...(e.payload || {}), ...(r.payload || {}), ...(r.model ? { model: r.model } : {}), ...(r.provider ? { provider: r.provider } : {}) };
      }
      return undefined;
    });
    pi.on("before_model_resolve", async (e) => handler(e, hctx));
  },
  agent_turn_prepare(pi, handler, hctx) {
    pi.on("turn_start", async (e) => { await handler({ turnIndex: e.turnIndex, timestamp: e.timestamp }, hctx); });
    pi.on("agent_turn_prepare", async (e) => handler(e, hctx));
  },
  before_agent_reply(pi, handler, hctx) {
    pi.on("before_provider_request", async (e) => {
      const r = await handler({ payload: e.payload, model: e.model || state.model }, hctx);
      return r?.payload ?? undefined;
    });
    pi.on("before_agent_reply", async (e) => handler(e, hctx));
  },
  model_call_started(pi, handler, hctx) {
    pi.on("before_provider_request", async (e) => { await handler({ model: e.model || state.model, payload: e.payload }, hctx); return undefined; });
    pi.on("model_call_started", async (e) => handler(e, hctx));
  },
  model_call_ended(pi, handler, hctx) {
    pi.on("message_end", async (e) => { if (e?.message?.role === "assistant") await handler({ message: e.message }, hctx); });
    pi.on("model_call_ended", async (e) => handler(e, hctx));
  },
  llm_input(pi, handler, hctx) {
    pi.on("context", async (e) => {
      const r = await handler({ messages: e.messages }, hctx);
      return r?.messages ? { messages: r.messages } : undefined;
    });
    pi.on("llm_input", async (e) => handler(e, hctx));
  },
  llm_output(pi, handler, hctx) {
    pi.on("turn_end", async (e) => { await handler({ message: e.message, toolResults: e.toolResults }, hctx); });
    pi.on("llm_output", async (e) => handler(e, hctx));
  },
  before_agent_finalize(pi, handler, hctx) {
    pi.on("agent_before_settle", async (e) => handler(e, hctx));
    pi.on("before_agent_finalize", async (e) => handler(e, hctx));
  },
  before_compaction(pi, handler, hctx) {
    pi.on("session_before_compact", async (e) => handler({ sessionId: state.sessionId, ...(e || {}) }, hctx));
    pi.on("before_compaction", async (e) => handler(e, hctx));
  },
  after_compaction(pi, handler, hctx) {
    pi.on("session_compact", async (e) => { await handler({ sessionId: state.sessionId, ...(e || {}) }, hctx); });
    pi.on("after_compaction", async (e) => handler(e, hctx));
  },
  before_reset(pi, handler, hctx) {
    pi.on("session_before_switch", async (e) => handler({ sessionId: state.sessionId, ...(e || {}) }, hctx));
    pi.on("before_reset", async (e) => handler(e, hctx));
  },
  before_channel_ingress(pi, handler, hctx) {
    pi.on("input", async (e) => {
      const r = await handler({ content: e.text, source: e.source || "cli" }, hctx);
      if (r?.block || r?.handled) return { action: "handled" };
      if (typeof r?.content === "string" && r.content !== e.text) return { action: "transform", text: r.content };
      return { action: "continue" };
    });
    pi.on("before_channel_ingress", async (e) => handler(e, hctx));
  },
  inbound_claim(pi, handler, hctx) {
    pi.on("input", async (e) => {
      const r = await handler({ content: e.text, source: e.source || "cli" }, hctx);
      if (r?.claimed === false || r?.block) return { action: "handled" };
      return { action: "continue" };
    });
    pi.on("inbound_claim", async (e) => handler(e, hctx));
  },
  channel_pairing_requested(pi, handler, hctx) { pi.on("channel_pairing_requested", async (e) => handler(e, hctx)); },
  message_sending(pi, handler, hctx) {
    pi.on("message_start", async (e) => { await handler({ message: e.message }, hctx); });
    pi.on("message_sending", async (e) => handler(e, hctx));
  },
  reply_payload_sending(pi, handler, hctx) {
    pi.on("message_end", async (e) => {
      if (e?.message?.role !== "assistant") return undefined;
      const r = await handler({ message: e.message }, hctx);
      return r?.message ? { message: r.message } : undefined;
    });
    pi.on("reply_payload_sending", async (e) => handler(e, hctx));
  },
  message_sent(pi, handler, hctx) {
    pi.on("message_end", async (e) => { await handler({ message: e.message }, hctx); });
    pi.on("message_sent", async (e) => handler(e, hctx));
  },
  tool_result_persist(pi, handler, hctx) {
    pi.on("tool_result", async (e) => {
      const r = await handler({ toolName: e.toolName, content: e.content, details: e.details, isError: e.isError, toolCallId: e.toolCallId }, hctx);
      return normalizeOpenClawToolResult(r, e);
    });
    pi.on("tool_result_persist", async (e) => handler(e, hctx));
  },
  before_message_write(pi, handler, hctx) {
    pi.on("message_end", async (e) => {
      const r = await handler({ message: e.message }, hctx);
      return r?.message ? { message: r.message } : undefined;
    });
    pi.on("before_message_write", async (e) => handler(e, hctx));
  },
  run_stopped(pi, handler, hctx) {
    pi.on("agent_settled", async (e) => { await handler({ outcome: e?.outcome }, hctx); });
    pi.on("run_stopped", async (e) => handler(e, hctx));
  },
  subagent_spawned(pi, handler, hctx) {
    pi.on("before_subagent_spawn", async (e) => handler(e, hctx));
    pi.on("subagent_spawned", async (e) => handler(e, hctx));
  },
  subagent_progress(pi, handler, hctx) { pi.on("subagent_progress", async (e) => handler(e, hctx)); },
  subagent_ended(pi, handler, hctx) { pi.on("subagent_ended", async (e) => handler(e, hctx)); },
  gateway_start(pi, handler, hctx, ext) {
    if (!hasBridgeSlot("gateway_start")) ext.missing.add("openclaw.on:gateway_start");
    pi.on("gateway_start", async (e) => handler(e, hctx));
  },
  gateway_stop(pi, handler, hctx) { pi.on("gateway_stop", async (e) => handler(e, hctx)); },
  heartbeat_prompt_contribution(pi, handler, hctx) {
    pi.on("before_agent_start", async (e) => {
      if (!e?.heartbeat && !String(e?.prompt || "").includes("HEARTBEAT")) return undefined;
      const r = await handler({ prompt: e.prompt }, hctx);
      const add = typeof r === "string" ? r : (r?.appendSystemContext || r?.prompt);
      return add ? { systemPrompt: `${e.systemPrompt}\n\n${add}` } : undefined;
    });
    pi.on("heartbeat_prompt_contribution", async (e) => handler(e, hctx));
  },
  cron_reconciled(pi, handler, hctx) { pi.on("cron_reconciled", async (e) => handler(e, hctx)); },
  cron_changed(pi, handler, hctx) { pi.on("cron_changed", async (e) => handler(e, hctx)); },
  skill_changed(pi, handler, hctx) { pi.on("skill_changed", async (e) => handler(e, hctx)); },
  before_dispatch(pi, handler, hctx) {
    pi.on("input", async (e) => {
      const r = await handler({ text: e.text, source: e.source || "cli" }, hctx);
      if (r?.block || r?.handled) return { action: "handled" };
      if (typeof r?.text === "string" && r.text !== e.text) return { action: "transform", text: r.text };
      return { action: "continue" };
    });
    pi.on("before_dispatch", async (e) => handler(e, hctx));
  },
  reply_dispatch(pi, handler, hctx) {
    pi.on("turn_end", async (e) => { await handler({ message: e.message, toolResults: e.toolResults }, hctx); });
    pi.on("reply_dispatch", async (e) => handler(e, hctx));
  },
  before_install(pi, handler, hctx) { pi.on("before_install", async (e) => handler(e, hctx)); },
  before_agent_run(pi, handler, hctx) {
    pi.on("before_agent_start", async (e) => {
      const r = await handler({ prompt: e.prompt, systemPrompt: e.systemPrompt }, hctx);
      if (r?.systemPrompt) return { systemPrompt: r.systemPrompt };
      if (r?.appendSystemContext) return { systemPrompt: `${e.systemPrompt}\n\n${r.appendSystemContext}` };
      return undefined;
    });
    pi.on("before_agent_run", async (e) => handler(e, hctx));
  },
  resolve_exec_env(pi, handler, hctx) {
    pi.on("tool_call", async (e) => {
      if (e.toolName !== "bash") return undefined;
      const r = await handler({ command: e.input?.command, cwd: state.cwd }, hctx);
      const env = r?.env || (r && !r.block && typeof r === "object" && !("command" in r) ? r : null);
      if (env && typeof env === "object" && Object.keys(env).length && typeof e.input?.command === "string") {
        const entries = Object.entries(env).filter(([k]) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(k));
        if (entries.length) {
          const useCmd = process.platform === "win32" && ![
            "C:\\Program Files\\Git\\bin\\bash.exe",
            "C:\\Program Files (x86)\\Git\\bin\\bash.exe",
          ].some((p) => existsSync(p));
          const prefix = useCmd
            ? entries.map(([k, v]) => `set "${k}=${String(v).replace(/"/g, '""')}"`).join(" && ") + " && "
            : entries.map(([k, v]) => `export ${k}='${String(v).replace(/'/g, "'\\''")}'`).join("; ") + "; ";
          e.input.command = prefix + e.input.command;
        }
      }
      return undefined;
    });
    pi.on("resolve_exec_env", async (e) => handler(e, hctx));
  },
};
OPENCLAW_HOOKS.before_agent_start = OPENCLAW_HOOKS.before_prompt_build;
OPENCLAW_HOOKS.tool_result = OPENCLAW_HOOKS.after_tool_call;

function recordRegistration(ext, bucketKey, descriptor, handlerEntry, mapTarget = null, idKey = null) {
  ext.openclaw[bucketKey].push(descriptor);
  if (mapTarget instanceof Map && idKey) mapTarget.set(idKey, handlerEntry);
  else if (Array.isArray(mapTarget)) mapTarget.push(handlerEntry);
  notify("openclaw.register", { extension: ext.name, kind: bucketKey, descriptor });
}

async function registerOpenClawPlugin(entry, ext, dir) {
  const pi = makeAPI(ext);
  ext.kind = "openclaw";
  if (entry.id || entry.name) ext.name = String(entry.id || entry.name);
  if (entry.__openclawEntry === "channel") ext.missing.add("openclaw.channel (messaging channels need the gateway)");
  ext.openclaw = {
    providers: [],
    modelCatalogProviders: [],
    channels: [],
    services: [],
    gatewayMethods: [],
    httpRoutes: [],
    cli: [],
    memoryCapabilities: [],
    memoryPromptSupplements: [],
    contextEngines: [],
    speechProviders: [],
    webSearchProviders: [],
    imageGenerationProviders: [],
    toolResultMiddleware: [],
    securityAuditCollectors: [],
    hooks: [],
  };

  const { config, pluginConfig } = resolveOpenClawConfig(ext, dir);
  const logger = { info: toErr, warn: toErr, error: toErr, debug() {}, child: () => logger };
  const toolContext = { config, pluginConfig, workspaceDir: state.cwd, agentDir: state.agentDir, sandboxed: false };
  const hookContext = { config, pluginConfig, workspaceDir: state.cwd, agentDir: state.agentDir, pluginId: ext.name };

  const runtimeReal = {
    logger,
    config: {
      current: () => config,
      get: (key, fallback) => (key in pluginConfig ? pluginConfig[key] : key in config ? config[key] : fallback),
      pluginConfig: () => pluginConfig,
      loadConfig: () => config,
    },
    state: {
      get: () => state,
      cwd: () => state.cwd,
      sessionId: () => state.sessionId,
    },
    paths: {
      resolve: (p) => path.resolve(dir, p),
      workspaceDir: () => state.cwd,
      agentDir: () => state.agentDir,
    },
    events,
  };
  const runtimeProxy = makeDeepRuntimeProxy("openclaw.runtime", runtimeReal, ext);

  const base = {
    id: ext.name,
    name: entry.name || ext.name,
    source: dir,
    config,
    pluginConfig,
    logger,
    runtime: runtimeProxy,
    resolvePath: (p) => path.resolve(dir, p),
    registerTool(tool, _opts) {
      const made = typeof tool === "function" ? tool(toolContext) : tool;
      const add = (t) => {
        if (!t || typeof t.execute !== "function" || !t.name) return;
        pi.registerTool({ name: t.name, label: t.label || t.name, description: t.description || "", parameters: t.parameters || { type: "object", properties: {} },
          execute: (id, params, signal, onUpdate) => t.execute(id, params, signal, onUpdate) });
      };
      if (made && typeof made.then === "function") return made.then((v) => [].concat(v || []).forEach(add));
      [].concat(made || []).forEach(add);
      return undefined;
    },
    registerCommand(def) {
      if (!def?.name || typeof def.handler !== "function") return;
      pi.registerCommand(String(def.name).replace(/^\//, ""), { description: def.description || "", handler: async (args, _ctx) => {
        const r = await def.handler({ args, commandBody: args, channel: "cli", isAuthorizedSender: true, config, pluginConfig });
        const text = typeof r === "string" ? r : r?.text;
        if (text) await rpc("ui.notify", { message: String(text), type: "info" });
      } });
    },
    on(name, handler) {
      if (typeof handler !== "function") return;
      registerHookName(pi, ext, name, handler, hookContext);
    },
    registerHook(names, handler) {
      for (const n of [].concat(names || [])) base.on(n, handler);
    },
    // Real OpenClaw register* APIs
    registerProvider(defOrId, maybeDef) {
      const def = typeof defOrId === "string" ? { id: defOrId, ...(maybeDef || {}) } : (defOrId || {});
      const id = String(def.id || def.name || ext.name);
      const descriptor = { id, name: def.name || id, api: def.api, modelCount: Array.isArray(def.models) ? def.models.length : 0, hasOAuth: !!def.oauth, hasStream: typeof (def.streamSimple || def.stream) === "function" };
      recordRegistration(ext, "providers", descriptor, { ext, id, def }, openclawState.providers, id);
      pi.registerProvider(id, def);
    },
    registerModelCatalogProvider(def) {
      const id = String(def?.id || def?.name || `catalog-${ext.openclaw.modelCatalogProviders.length + 1}`);
      const descriptor = { id, name: def?.name || id, hasDiscover: typeof (def?.discover || def?.listModels || def?.getModels) === "function" };
      recordRegistration(ext, "modelCatalogProviders", descriptor, { ext, id, def }, openclawState.modelCatalogProviders, id);
      if (def?.providers && typeof def.providers === "object") {
        for (const [pid, pcfg] of Object.entries(def.providers)) pi.registerProvider(pid, pcfg);
      } else if (Array.isArray(def?.models) && def.models.length) {
        pi.registerProvider(id, def);
      }
    },
    registerChannel(defOrId, maybeDef) {
      const def = typeof defOrId === "string" ? { id: defOrId, ...(maybeDef || {}) } : (defOrId || {});
      const id = String(def.id || def.name || ext.name);
      const descriptor = { id, name: def.name || id, hasSend: typeof (def.send || def.outbound?.send) === "function", hasStart: typeof (def.start || def.gateway?.start) === "function" };
      recordRegistration(ext, "channels", descriptor, { ext, id, def }, openclawState.channels, id);
    },
    registerService(def) {
      const id = String(def?.id || def?.name || `service-${ext.openclaw.services.length + 1}`);
      const descriptor = { id, name: def?.name || id, hasStart: typeof def?.start === "function", hasStop: typeof def?.stop === "function", status: "registered" };
      recordRegistration(ext, "services", descriptor, { ext, id, def, started: false }, openclawState.services, id);
      if (!hasBridgeSlot("services")) ext.missing.add("openclaw.registerService");
    },
    registerGatewayMethod(nameOrDef, maybeHandler) {
      const name = typeof nameOrDef === "string" ? nameOrDef : String(nameOrDef?.name || nameOrDef?.method || "");
      const handler = typeof nameOrDef === "function" ? nameOrDef : (maybeHandler || nameOrDef?.handler);
      if (!name) return;
      const descriptor = { name, hasHandler: typeof handler === "function" };
      recordRegistration(ext, "gatewayMethods", descriptor, { ext, name, handler, def: typeof nameOrDef === "object" ? nameOrDef : {} }, openclawState.gatewayMethods, name);
    },
    registerHttpRoute(pathOrDef, maybeHandler) {
      const def = typeof pathOrDef === "string" ? { path: pathOrDef, handler: maybeHandler } : (pathOrDef || {});
      const routePath = String(def.path || def.route || "/");
      const method = String(def.method || "ALL").toUpperCase();
      const handler = def.handler || maybeHandler;
      const descriptor = { path: routePath, method, hasHandler: typeof handler === "function" };
      recordRegistration(ext, "httpRoutes", descriptor, { ext, path: routePath, method, handler, def }, openclawState.httpRoutes);
    },
    registerCli(nameOrDef, maybeHandler) {
      const def = typeof nameOrDef === "string" ? { name: nameOrDef, handler: maybeHandler } : (nameOrDef || {});
      const name = String(def.name || def.command || ext.name);
      const handler = def.handler || def.run || maybeHandler;
      const descriptor = { name, description: def.description || "", hasHandler: typeof handler === "function" };
      recordRegistration(ext, "cli", descriptor, { ext, name, handler, def }, openclawState.cli, name);
    },
    registerMemoryCapability(def) {
      const id = String(def?.id || def?.name || ext.name);
      const descriptor = { id, name: def?.name || id, hasRecall: typeof (def?.recall || def?.search) === "function", hasStore: typeof (def?.store || def?.retain) === "function" };
      recordRegistration(ext, "memoryCapabilities", descriptor, { ext, id, def }, openclawState.memoryCapabilities, id);
    },
    registerMemoryPromptSupplement(fnOrDef) {
      const fn = typeof fnOrDef === "function" ? fnOrDef : (fnOrDef?.build || fnOrDef?.render || fnOrDef?.prompt || fnOrDef?.getSupplement);
      const id = String(fnOrDef?.id || fnOrDef?.name || `mem-supp-${ext.openclaw.memoryPromptSupplements.length + 1}`);
      const descriptor = { id, hasHandler: typeof fn === "function" };
      recordRegistration(ext, "memoryPromptSupplements", descriptor, { ext, id, fn, def: fnOrDef }, openclawState.memoryPromptSupplements);
      if (typeof fn === "function") {
        pi.on("before_agent_start", async (e) => {
          const out = await fn({ prompt: e.prompt, cwd: state.cwd, sessionId: state.sessionId }, hookContext);
          const text = typeof out === "string" ? out : (out?.text || out?.content || out?.appendSystemContext);
          return text ? { systemPrompt: `${e.systemPrompt}\n\n${text}` } : undefined;
        });
      }
    },
    registerContextEngine(def) {
      const id = String(def?.id || def?.name || ext.name);
      const descriptor = { id, name: def?.name || id, hasTransform: typeof (def?.transformContext || def?.context || def?.assemble) === "function", hasCompact: typeof def?.compact === "function" };
      recordRegistration(ext, "contextEngines", descriptor, { ext, id, def }, openclawState.contextEngines);
      const ctxFn = def?.transformContext || def?.context || def?.assemble;
      if (typeof ctxFn === "function") {
        pi.on("context", async (e) => {
          const out = await ctxFn({ messages: e.messages, sessionId: state.sessionId }, hookContext);
          if (Array.isArray(out)) return { messages: out };
          if (Array.isArray(out?.messages)) return { messages: out.messages };
          return undefined;
        });
      }
      if (typeof def?.compact === "function") {
        pi.on("session_before_compact", async (e) => def.compact(e, hookContext));
      }
    },
    registerSpeechProvider(def) {
      const id = String(def?.id || def?.name || ext.name);
      const descriptor = { id, name: def?.name || id, hasSynthesize: typeof (def?.synthesize || def?.speak || def?.tts) === "function", hasTranscribe: typeof (def?.transcribe || def?.stt) === "function" };
      recordRegistration(ext, "speechProviders", descriptor, { ext, id, def }, openclawState.speechProviders, id);
    },
    registerWebSearchProvider(def) {
      const id = String(def?.id || def?.name || `search-${ext.openclaw.webSearchProviders.length + 1}`);
      const descriptor = { id, name: def?.name || id, hasSearch: typeof (def?.search || def?.execute || def?.query) === "function" };
      recordRegistration(ext, "webSearchProviders", descriptor, { ext, id, def }, openclawState.webSearchProviders, id);
      if (!hasBridgeSlot("webSearch")) ext.missing.add("openclaw.registerWebSearchProvider");
    },
    registerImageGenerationProvider(def) {
      const id = String(def?.id || def?.name || ext.name);
      const descriptor = { id, name: def?.name || id, hasGenerate: typeof (def?.generate || def?.execute) === "function" };
      recordRegistration(ext, "imageGenerationProviders", descriptor, { ext, id, def }, openclawState.imageGenerationProviders, id);
    },
    registerAgentToolResultMiddleware(fnOrDef) {
      const fn = typeof fnOrDef === "function" ? fnOrDef : (fnOrDef?.handle || fnOrDef?.transform || fnOrDef?.middleware);
      const id = String(fnOrDef?.id || fnOrDef?.name || `mw-${ext.openclaw.toolResultMiddleware.length + 1}`);
      const descriptor = { id, hasHandler: typeof fn === "function" };
      recordRegistration(ext, "toolResultMiddleware", descriptor, { ext, id, fn, def: fnOrDef }, openclawState.toolResultMiddleware);
      if (typeof fn === "function") {
        pi.on("tool_result", async (e) => {
          const next = await fn({ toolName: e.toolName, input: e.input, content: e.content, details: e.details, isError: e.isError, toolCallId: e.toolCallId }, hookContext);
          return normalizeOpenClawToolResult(next, e);
        });
      }
    },
    registerSecurityAuditCollector(fnOrDef) {
      const fn = typeof fnOrDef === "function" ? fnOrDef : (fnOrDef?.collect || fnOrDef?.audit || fnOrDef?.run);
      const id = String(fnOrDef?.id || fnOrDef?.name || `audit-${ext.openclaw.securityAuditCollectors.length + 1}`);
      const descriptor = { id, hasHandler: typeof fn === "function" };
      recordRegistration(ext, "securityAuditCollectors", descriptor, { ext, id, fn, def: fnOrDef }, openclawState.securityAuditCollectors);
    },
  };

  const api = new Proxy(base, {
    get(t, prop) {
      if (prop in t || typeof prop === "symbol") return t[prop];
      if (String(prop).startsWith("register")) {
        return () => { ext.missing.add(`openclaw.${String(prop)}`); };
      }
      return undefined;
    },
  });
  await entry.register(api);
}

const openclawSummary = () => ({
  providers: [...openclawState.providers.keys()],
  modelCatalogProviders: [...openclawState.modelCatalogProviders.keys()],
  channels: [...openclawState.channels.keys()],
  services: [...openclawState.services.keys()],
  gatewayMethods: [...openclawState.gatewayMethods.keys()],
  httpRoutes: openclawState.httpRoutes.map((r) => `${r.method} ${r.path}`),
  cli: [...openclawState.cli.keys()],
  memoryCapabilities: [...openclawState.memoryCapabilities.keys()],
  memoryPromptSupplements: openclawState.memoryPromptSupplements.map((x) => x.id),
  contextEngines: openclawState.contextEngines.map((x) => x.id),
  speechProviders: [...openclawState.speechProviders.keys()],
  webSearchProviders: [...openclawState.webSearchProviders.keys()],
  imageGenerationProviders: [...openclawState.imageGenerationProviders.keys()],
  toolResultMiddleware: openclawState.toolResultMiddleware.map((x) => x.id),
  securityAuditCollectors: openclawState.securityAuditCollectors.map((x) => x.id),
  hooks: [...openclawState.hooks.keys()],
});

const extReport = () => extensions.map((e) => ({
  path: e.path, name: e.name, ok: e.ok, error: e.error, kind: e.kind,
  tools: [...e.tools], commands: [...e.commands], events: [...e.events], missing: [...e.missing],
  ...(e.openclaw ? { openclaw: e.openclaw } : {}),
  loadMs: e.loadMs, handlerMs: Object.fromEntries(Object.entries(e.handlerMs).map(([k, v]) => [k, Math.round(v)])),
}));

// ---------------------------------------------------------------------------------------------- emit
async function emit(event, payload) {
  const list = handlers.get(event) || [];
  const ev = payload || {};
  const ctx = makeContext();
  const run = async (h, e) => {
    const t = performance.now();
    try { return await h.fn(e, ctx); }
    catch (err) { notify("extension_error", { path: h.ext.path, event, error: String(err?.stack || err) }); return undefined; }
    finally { if (h.ext?.handlerMs) h.ext.handlerMs[event] = (h.ext.handlerMs[event] || 0) + (performance.now() - t); }
  };

  if (event === "link_activate") {
    const scheme = String(ev.scheme || (typeof ev.url === "string" ? ev.url.split(":")[0] : "") || "").toLowerCase();
    const reg = scheme ? linkSchemes.get(scheme) : null;
    let handled = false;
    let schemeResult;
    if (reg && typeof reg.handler === "function") {
      try {
        schemeResult = await reg.handler(ev, ctx);
        handled = true;
      } catch (err) {
        notify("extension_error", { path: reg.ext?.path || "host", event, error: String(err?.stack || err) });
      }
    }
    const results = [];
    for (const h of list) {
      const r = await run(h, ev);
      if (r !== undefined) results.push(r);
      if (r?.handled) handled = true;
    }
    return { handled, scheme, result: schemeResult, results };
  }

  if (!list.length) return null;

  switch (event) {
    case "tool_call": {
      for (const h of list) {
        const r = await run(h, ev);
        if (r?.block) return { block: true, reason: r.reason, input: ev.input, terminate: r.terminate };
      }
      return { input: ev.input };
    }
    case "tool_result": {
      let changed = false;
      for (const h of list) {
        const r = await run(h, ev);
        if (r && typeof r === "object") { for (const k of ["content", "details", "isError", "structuredContent"]) if (k in r) { ev[k] = r[k]; changed = true; } }
      }
      return changed ? { content: ev.content, details: ev.details, isError: ev.isError } : null;
    }
    case "input": {
      let text = ev.text, images = ev.images, transformed = false;
      for (const h of list) {
        const r = await run(h, { ...ev, text, images });
        if (r?.action === "handled") return { action: "handled" };
        if (r?.action === "transform") { text = r.text; images = r.images ?? images; transformed = true; }
      }
      return transformed ? { action: "transform", text, images } : { action: "continue" };
    }
    case "context":
    case "context_with_system": {
      let messages = ev.messages, changed = false;
      for (const h of list) { const r = await run(h, { ...ev, messages }); if (r?.messages) { messages = r.messages; changed = true; } }
      return changed ? { messages } : null;
    }
    case "before_agent_start": {
      let systemPrompt = ev.systemPrompt; const messages = []; let changed = false;
      for (const h of list) {
        const r = await run(h, { ...ev, systemPrompt });
        if (r?.systemPrompt) { systemPrompt = r.systemPrompt; changed = true; }
        if (r?.message) messages.push(r.message);
      }
      return { systemPrompt: changed ? systemPrompt : undefined, messages };
    }
    case "message_end": {
      let message = ev.message, changed = false;
      for (const h of list) { const r = await run(h, { ...ev, message }); if (r?.message) { message = r.message; changed = true; } }
      return changed ? { message } : null;
    }
    case "before_provider_request": {
      let payload2 = ev.payload, changed = false;
      for (const h of list) { const r = await run(h, { ...ev, payload: payload2 }); if (r !== undefined && r !== null) { payload2 = r; changed = true; } }
      return changed ? { payload: payload2 } : null;
    }
    case "session_before_switch": case "session_before_fork": case "session_before_compact": case "session_before_tree": case "session_before_branch": {
      const out = {};
      for (const h of list) { const r = await run(h, ev); if (r?.cancel) return { cancel: true }; if (r && typeof r === "object") Object.assign(out, r); }
      return out;
    }
    case "session.compacting": {
      const out = { context: [...(ev.context || [])], prompt: ev.prompt };
      for (const h of list) {
        const r = await run(h, { ...ev, ...out });
        if (r?.cancel) return { cancel: true };
        if (Array.isArray(r?.context)) out.context.push(...r.context);
        if (r?.prompt !== undefined) out.prompt = r.prompt;
        if (r?.compaction) out.compaction = r.compaction;
      }
      return out;
    }
    case "before_subagent_spawn": {
      const out = { ...ev };
      for (const h of list) {
        const r = await run(h, out);
        if (r?.cancel || r?.block) return { cancel: true, block: true, reason: r.reason || "blocked by extension" };
        if (r && typeof r === "object") Object.assign(out, r);
      }
      return out;
    }
    case "tool_approval_requested": {
      let result = null;
      for (const h of list) {
        const r = await run(h, ev);
        if (r && typeof r === "object") { result = r; if (r.decision === "deny" || r.approved === false) return r; }
      }
      return result;
    }
    case "user_bash":
    case "user_python": {
      for (const h of list) {
        const r = await run(h, ev);
        if (r?.result) return { result: r.result };
        if (r?.operations) h.ext.missing.add(`${event}.operations`);
      }
      return null;
    }
    case "turn_end": case "agent_before_settle": {
      const entries = []; let cont = false;
      for (const h of list) { const r = await run(h, ev); if (r?.entries) entries.push(...r.entries); if (r?.continue) cont = true; }
      return { entries, continue: cont };
    }
    case "resources_discover": {
      const out = { skillPaths: [], promptPaths: [], themePaths: [] };
      for (const h of list) { const r = await run(h, ev); for (const k of Object.keys(out)) if (Array.isArray(r?.[k])) out[k].push(...r[k]); }
      return out;
    }
    case "cache_warming_decision": {
      let last = null;
      for (const h of list) { const r = await run(h, ev); if (r) last = r; }
      return last;
    }
    default: {
      const results = [];
      for (const h of list) {
        const r = await run(h, ev);
        if (r !== undefined) results.push(r);
      }
      if (OMP_EVENTS.has(event) || openclawState.hooks.has(event)) {
        return { dispatched: list.length, results };
      }
      return null;
    }
  }
}

// ---------------------------------------------------------------------------------------------- tools / render
async function executeTool({ name, toolCallId, params }) {
  const t = tools.get(name);
  if (!t) throw new Error(`Tool ${name} not found`);
  const ac = new AbortController();
  aborts.set(toolCallId, ac);
  try {
    let args = params;
    if (typeof t.def.prepareArguments === "function") args = t.def.prepareArguments(args);
    const onUpdate = (partial) => notify("tool_update", { toolCallId, partial: plain(partial) });
    const ctx = makeContext({ signal: ac.signal });
    const r = await t.def.execute(toolCallId, args, ac.signal, onUpdate, ctx);
    if (r === undefined || r === null) return { content: [{ type: "text", text: "" }] };
    if (typeof r === "string") return { content: [{ type: "text", text: r }] };
    return { content: r.content ?? [{ type: "text", text: JSON.stringify(r) }], details: plain(r.details), isError: !!r.isError };
  } finally {
    aborts.delete(toolCallId);
  }
}

function render(p) {
  const width = p.width || state.width;
  const opts = { expanded: !!p.expanded, isPartial: !!p.isPartial };
  if (p.kind === "toolCall" || p.kind === "toolResult") {
    const t = tools.get(p.name);
    let r = null;
    for (const res of toolRenderers) { try { r = res(p.name) || r; } catch {} }
    const def = t?.def || {};
    const ctx = { state: {}, args: p.args, toolCallId: p.toolCallId, cwd: state.cwd, expanded: opts.expanded };
    if (p.kind === "toolCall") {
      const fn = def.renderCall || r?.renderCall;
      return fn ? renderComponent(fn(p.args, theme, ctx), width) : null;
    }
    const fn = def.renderResult || r?.renderResult;
    return fn ? renderComponent(fn(p.result, opts, theme, ctx), width) : null;
  }
  if (p.kind === "message") {
    const fn = messageRenderers.get(p.customType);
    return fn ? renderComponent(fn(p.message, opts, theme), width) : null;
  }
  if (p.kind === "entry") {
    const fn = entryRenderers.get(p.customType);
    return fn ? renderComponent(fn(p.entry, opts, theme), width) : null;
  }
  if (p.kind === "assistantThinking" || p.kind === "thinking") {
    for (let i = assistantThinkingRenderers.length - 1; i >= 0; i--) {
      const r = assistantThinkingRenderers[i].renderer;
      const fn = typeof r === "function" ? r : r?.render;
      if (fn) return renderComponent(fn(p.thinking ?? p.text ?? "", opts, theme), width);
    }
    return null;
  }
  if (p.kind === "assistantText" || p.kind === "text") {
    for (let i = assistantTextRenderers.length - 1; i >= 0; i--) {
      const r = assistantTextRenderers[i].renderer;
      const fn = typeof r === "function" ? r : r?.render;
      if (fn) return renderComponent(fn(p.text ?? "", opts, theme), width);
    }
    return null;
  }
  if (p.kind === "transcript") {
    for (let i = transcriptPresenters.length - 1; i >= 0; i--) {
      const pr = transcriptPresenters[i].presenter;
      const fn = typeof pr === "function" ? pr : pr?.present || pr?.render;
      if (fn) return renderComponent(fn(p.entries || state.entries, opts, theme), width);
    }
    return null;
  }
  return null;
}

async function providerStream({ name, model, context, options }, id) {
  const cfg = providers.get(name);
  const fn = cfg?.streamSimple || cfg?.stream;
  if (!fn) throw new Error(`provider ${name} has no stream function`);
  const s = await fn(model, context, options || {});
  let final = null;
  if (s && typeof s[Symbol.asyncIterator] === "function") {
    for await (const ev of s) {
      notify("provider_event", { streamId: id, event: plain(ev) });
      if (ev?.type === "done") final = ev.message;
      if (ev?.type === "error") final = ev.error || ev.message;
    }
  }
  if (!final && typeof s?.result === "function") final = await s.result();
  return plain(final);
}

// ---------------------------------------------------------------------------------------------- dispatch
const methods = {
  async init(p) {
    initOptions = p || {};
    Object.assign(state, p.state || {});
    if (p.openclawConfig && !state.openclawConfig) state.openclawConfig = p.openclawConfig;
    if (p.pluginConfigs && !state.pluginConfigs) state.pluginConfigs = p.pluginConfigs;
    palette = p.palette || {};
    tuiModule = await import("./shims/tui.mjs");
    return { node: process.version };
  },
  async load({ paths }) {
    for (const p of paths) await loadOne(p);
    loaded = true;
    return {
      extensions: extReport(),
      tools: toolList(),
      commands: commandList(),
      events: [...handlers.keys()],
      shortcuts: [...shortcuts.entries()].map(([k, s]) => ({ key: k, description: s.opts?.description, source: s.ext.path })),
      flags: [...flags.entries()].map(([k, f]) => ({ name: k, description: f.opts?.description, type: f.opts?.type, default: f.opts?.default })),
      openclaw: openclawSummary(),
      omp: {
        events: [...OMP_EVENTS],
        linkSchemes: [...linkSchemes.keys()],
        composerShapes: [...composerShapes.keys()],
        fileWriteFallbacks: fileWriteFallbacks.length,
        fileDeleteFallbacks: fileDeleteFallbacks.length,
        serviceTier: state.serviceTier,
      },
    };
  },
  async emit({ event, payload }) { return emit(event, payload); },
  async tool_execute(p) { return executeTool(p); },
  async tool_abort({ toolCallId }) { aborts.get(toolCallId)?.abort(); return true; },
  async command({ name, args, id }) {
    const c = findCommand(id, name);
    if (!c) throw new Error(`Unknown command /${name}`);
    await c.opts.handler(args ?? "", makeCommandContext());
    return true;
  },
  async command_complete({ name, prefix, id }) {
    const c = findCommand(id, name);
    return c?.opts?.getArgumentCompletions ? (await c.opts.getArgumentCompletions(prefix)) ?? null : null;
  },
  async shortcut({ key }) {
    const s = shortcuts.get(String(key).toLowerCase());
    if (!s) return false;
    await s.opts.handler(makeContext());
    return true;
  },
  async render(p) { return render(p); },
  async custom_input({ id, data }) {
    const c = customs.get(id);
    if (!c) return false;
    try { c.component?.handleInput?.(data); } catch (e) { toErr(e); }
    renderCustom(id);
    return true;
  },
  async custom_cancel({ id }) { customs.get(id)?.done(undefined); return true; },
  async provider_stream(p, id) { return providerStream(p, id); },
  async provider_oauth_login({ name, loginId }) {
    const oa = providers.get(name)?.oauth;
    if (typeof oa?.login !== "function") throw new Error(`provider ${name} has no OAuth login`);
    const ac = new AbortController();
    const ask = async (message, placeholder) => {
      try {
        return await rpc("oauth.prompt", { loginId, message: String(message ?? ""), placeholder: String(placeholder ?? "") });
      } catch {
        ac.abort();
        throw new Error("Login cancelled");
      }
    };
    const callbacks = {
      onAuth: (info) => notify("oauth.auth", { loginId, url: typeof info === "string" ? info : info?.url, instructions: info?.instructions }),
      onPrompt: (p) => ask(p?.message, p?.placeholder),
      onManualCodeInput: () => ask("Paste the authorization code or the redirect URL", ""),
      onProgress: (m) => notify("oauth.progress", { loginId, message: String(m?.message ?? m ?? "") }),
      onDeviceCode: (d) => notify("oauth.auth", { loginId, url: d?.verificationUri || d?.verification_uri, instructions: d?.userCode ? `Enter code: ${d.userCode}` : undefined }),
      signal: ac.signal,
    };
    return plain(await oa.login(callbacks));
  },
  async provider_oauth_refresh({ name, credentials }) {
    const oa = providers.get(name)?.oauth;
    const fn = oa?.refreshToken || oa?.refresh;
    if (typeof fn !== "function") throw new Error(`provider ${name} cannot refresh its OAuth token`);
    return plain(await fn.call(oa, credentials));
  },
  async provider_oauth_api_key({ name, credentials }) {
    const oa = providers.get(name)?.oauth;
    if (typeof oa?.getApiKey !== "function") return credentials?.access ?? null;
    const key = await oa.getApiKey(credentials);
    return typeof key === "string" ? key : key == null ? null : JSON.stringify(key);
  },
  async provider_refresh_models({ name, credential, stored, allowNetwork = true, force = false }) {
    const cfg = providers.get(name);
    if (typeof cfg?.refreshModels !== "function") {
      return { supported: false, models: null, persisted: null };
    }
    const ac = new AbortController();
    let persisted = null;
    const ctx = {
      credential: credential || undefined,
      stored: stored || undefined,
      allowNetwork: allowNetwork !== false,
      force: !!force,
      signal: ac.signal,
      publish: async (entry) => {
        persisted = plain(entry?.persist ?? entry);
      },
    };
    const models = await cfg.refreshModels(ctx);
    return { supported: true, models: plain(models) || [], persisted };
  },
  async report() { return { extensions: extReport(), openclaw: openclawSummary() }; },
  // OpenClaw bridge RPCs
  "openclaw.registrations": async () => openclawSummary(),
  "openclaw.service_start": async ({ id }) => {
    const svc = openclawState.services.get(id);
    if (!svc) throw new Error(`OpenClaw service ${id} not found`);
    if (typeof svc.def?.start === "function") await svc.def.start({ cwd: state.cwd, sessionId: state.sessionId });
    svc.started = true;
    return { id, started: true };
  },
  "openclaw.service_stop": async ({ id }) => {
    const svc = openclawState.services.get(id);
    if (!svc) throw new Error(`OpenClaw service ${id} not found`);
    if (typeof svc.def?.stop === "function") await svc.def.stop({ cwd: state.cwd, sessionId: state.sessionId });
    svc.started = false;
    return { id, started: false };
  },
  "openclaw.invoke_gateway": async ({ method, params }) => {
    const gw = openclawState.gatewayMethods.get(method);
    if (!gw || typeof gw.handler !== "function") throw new Error(`OpenClaw gateway method ${method} not found`);
    return plain(await gw.handler(params || {}, { cwd: state.cwd, sessionId: state.sessionId }));
  },
  "openclaw.invoke_http": async ({ path: reqPath, method = "GET", body, headers }) => {
    const hit = openclawState.httpRoutes.find((r) => r.path === reqPath && (r.method === "ALL" || r.method === String(method).toUpperCase()));
    if (!hit || typeof hit.handler !== "function") throw new Error(`OpenClaw HTTP route ${method} ${reqPath} not found`);
    return plain(await hit.handler({ path: reqPath, method, body, headers }, {}));
  },
  "openclaw.invoke_cli": async ({ name, args }) => {
    const c = openclawState.cli.get(name);
    if (!c || typeof c.handler !== "function") throw new Error(`OpenClaw CLI ${name} not found`);
    return plain(await c.handler(args || [], { cwd: state.cwd }));
  },
  "openclaw.web_search": async ({ id, query, opts }) => {
    const p = id ? openclawState.webSearchProviders.get(id) : [...openclawState.webSearchProviders.values()][0];
    if (!p) throw new Error("No OpenClaw webSearchProvider registered");
    const fn = p.def?.search || p.def?.execute || p.def?.query;
    if (typeof fn !== "function") throw new Error(`webSearchProvider ${p.id} has no search function`);
    return plain(await fn(query, opts || {}));
  },
  "openclaw.speech": async ({ id, action = "synthesize", input, opts }) => {
    const p = id ? openclawState.speechProviders.get(id) : [...openclawState.speechProviders.values()][0];
    if (!p) throw new Error("No OpenClaw speechProvider registered");
    const fn = action === "transcribe" ? (p.def?.transcribe || p.def?.stt) : (p.def?.synthesize || p.def?.speak || p.def?.tts);
    if (typeof fn !== "function") throw new Error(`speechProvider ${p.id} has no ${action} function`);
    return plain(await fn(input, opts || {}));
  },
  "openclaw.image_gen": async ({ id, prompt, opts }) => {
    const p = id ? openclawState.imageGenerationProviders.get(id) : [...openclawState.imageGenerationProviders.values()][0];
    if (!p) throw new Error("No OpenClaw imageGenerationProvider registered");
    const fn = p.def?.generate || p.def?.execute;
    if (typeof fn !== "function") throw new Error(`imageGenerationProvider ${p.id} has no generate function`);
    return plain(await fn(prompt, opts || {}));
  },
  "openclaw.security_audit": async () => {
    const findings = [];
    for (const c of openclawState.securityAuditCollectors) {
      if (typeof c.fn === "function") findings.push({ collector: c.id, result: plain(await c.fn({ cwd: state.cwd, sessionId: state.sessionId })) });
    }
    return findings;
  },
  "openclaw.catalog_discover": async ({ id }) => {
    const targets = id ? [openclawState.modelCatalogProviders.get(id)].filter(Boolean) : [...openclawState.modelCatalogProviders.values()];
    const out = [];
    for (const c of targets) {
      const fn = c.def?.discover || c.def?.listModels || c.def?.getModels;
      out.push({ id: c.id, models: typeof fn === "function" ? plain(await fn()) : plain(c.def?.models || []) });
    }
    return out;
  },
  "openclaw.emit_hook": async ({ hook, event, ctx }) => {
    const list = openclawState.hooks.get(hook) || [];
    const results = [];
    for (const h of list) {
      results.push(plain(await h.handler(event || {}, { ...h.hookCtx, ...(ctx || {}) })));
    }
    return { hook, count: list.length, results };
  },
  async terminal_input({ data }) {
    let d = data, consume = false;
    for (const fn of [...terminalListeners]) {
      try {
        const r = fn(d);
        if (r?.consume) { consume = true; break; }
        if (typeof r?.data === "string") d = r.data;
      } catch (e) { toErr(e); }
    }
    return { consume, data: d };
  },
  async autocomplete({ lines, line, col, options }) {
    if (!autocompleteTop) return null;
    return plain(await autocompleteTop.getSuggestions(lines, line, col, options || {})) ?? null;
  },
  async autocomplete_apply({ lines, line, col, item, prefix }) {
    const top = autocompleteTop || baseAutocomplete;
    return plain(await top.applyCompletion(lines, line, col, item, prefix));
  },
  async editor_input({ data }) {
    if (!editorComp) return { active: false };
    try { editorComp.handleInput?.(data); } catch (e) { toErr(e); }
    state.editorText = editorComp.getText?.() ?? "";
    return editorState();
  },
  async editor_set_text({ text }) {
    state.editorText = text;
    editorComp?.setText?.(text);
    return editorState();
  },
  async editor_render() { return editorState(); },
  async markdown_transform({ markdown, ...ctx }) {
    let md = markdown;
    for (const { fn, types } of markdownTransformers.values()) {
      const type = ctx.messageType;
      if (types ? !types.has(type) : !["user", "assistant", "assistant-thinking"].includes(type)) continue;
      try { const r = fn(md, ctx); if (typeof r === "string") md = r; } catch (e) { toErr(e); }
    }
    return md;
  },
  async vm_route({ provider, id, request }) {
    const def = virtualModels.get(`${provider}/${id}`);
    if (!def) throw new Error(`virtual model ${provider}/${id} is not registered`);
    const ac = new AbortController();
    const ctx = makeContext({ signal: ac.signal });
    const r = await def.route({ ...request, signal: ac.signal }, ctx);
    if (!r?.model) throw new Error(`virtual model ${provider}/${id} returned no model`);
    return { model: { provider: r.model.provider, id: r.model.id }, thinkingLevel: r.thinkingLevel, state: r.state === undefined ? undefined : plain(r.state),
      hasState: r.state !== undefined && r.state !== request.state };
  },
  async shutdown() {
    for (const svc of openclawState.services.values()) {
      if (svc.started && typeof svc.def?.stop === "function") {
        try { await svc.def.stop({ cwd: state.cwd, sessionId: state.sessionId }); } catch {}
      }
    }
    setTimeout(() => process.exit(0), 50);
    return true;
  },
};
const notifications = {
  state({ patch }) {
    const prevWidth = state.width;
    Object.assign(state, patch || {});
    if (patch?.width && patch.width !== prevWidth) globalThis.__omniPi.requestRender();
  },
  "session.reset"({ entries, header, leafId }) { state.entries = entries || []; state.header = header || {}; state.leafId = leafId ?? null; },
  "session.append"({ entry }) { state.entries.push(entry); state.leafId = entry.id; },
  "session.leaf"({ leafId }) { state.leafId = leafId; },
};

const rl = readline.createInterface({ input: process.stdin });
rl.on("line", async (line) => {
  if (!line.trim()) return;
  let msg;
  try { msg = JSON.parse(line); } catch { return; }
  if (msg.id !== undefined && !msg.method) {
    const p = pending.get(msg.id);
    if (p) { pending.delete(msg.id); msg.error ? p.reject(new Error(msg.error)) : p.resolve(msg.result); }
    return;
  }
  if (msg.id === undefined) { try { notifications[msg.method]?.(msg.params || {}); } catch (e) { toErr(e); } return; }
  const fn = methods[msg.method];
  if (!fn) { send({ id: msg.id, error: `unknown method ${msg.method}` }); return; }
  try {
    const result = await fn(msg.params || {}, msg.id);
    send({ id: msg.id, result: result === undefined ? null : result });
  } catch (e) {
    send({ id: msg.id, error: String(e?.message || e) });
  }
});
rl.on("close", () => process.exit(0));
process.on("uncaughtException", (e) => { toErr("[uncaught]", e); notify("extension_error", { path: "host", event: "uncaught", error: String(e?.stack || e) }); });
process.on("unhandledRejection", (e) => { toErr("[unhandled]", e); });
