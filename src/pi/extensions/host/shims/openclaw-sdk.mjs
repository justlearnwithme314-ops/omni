// Shim for `openclaw/plugin-sdk/*`: entry helpers, parameter/result helpers, lazy runtime modules,
// and common OpenClaw plugin SDK utilities. Anything unimplemented resolves to a recorded stub.
import { namespace, stub } from "./_stub.mjs";
import typebox, { T, Value } from "./typebox.mjs";

const Type = typebox.Type;

function paramError(key, what) {
  const e = new Error(`${key} ${what}`);
  e.name = "ToolInputError";
  return e;
}

export class ToolInputError extends Error {
  constructor(message) {
    super(message);
    this.name = "ToolInputError";
  }
}

export function readStringParam(params, key, opts = {}) {
  const raw = params?.[key];
  if (raw === undefined || raw === null || raw === "") {
    if (opts.required) throw paramError(opts.label || key, "is required");
    return undefined;
  }
  const s = typeof raw === "string" ? raw : String(raw);
  const out = opts.trim === false ? s : s.trim();
  if (!out && opts.required && !opts.allowEmpty) throw paramError(opts.label || key, "is required");
  return out;
}

export function readNumberParam(params, key, opts = {}) {
  const raw = params?.[key];
  if (raw === undefined || raw === null || raw === "") {
    if (opts.required) throw paramError(opts.label || key, "is required");
    return undefined;
  }
  const n = typeof raw === "number" ? raw : Number(raw);
  if (!Number.isFinite(n)) throw paramError(opts.label || key, "must be a number");
  return opts.integer ? Math.trunc(n) : n;
}

function readIntegerInRange(params, key, opts, min) {
  const n = readNumberParam(params, key, { ...opts, integer: true });
  if (n === undefined) return undefined;
  if (n < min) throw paramError(opts?.label || key, `must be >= ${min}`);
  return n;
}

export function readIntegerParam(params, key, opts = {}) {
  return readNumberParam(params, key, { ...opts, integer: true });
}

export function readStringArrayParam(params, key, opts = {}) {
  const raw = params?.[key];
  if (raw === undefined || raw === null) {
    if (opts.required) throw paramError(opts.label || key, "is required");
    return undefined;
  }
  const list = (Array.isArray(raw) ? raw : [raw]).map((v) => String(v).trim()).filter(Boolean);
  if (!list.length && opts.required) throw paramError(opts.label || key, "is required");
  return list;
}

export function readArrayParam(params, key, opts = {}) {
  const raw = params?.[key];
  if (raw === undefined || raw === null) {
    if (opts.required) throw paramError(opts.label || key, "is required");
    return undefined;
  }
  const list = Array.isArray(raw) ? raw : [raw];
  if (!list.length && opts.required) throw paramError(opts.label || key, "is required");
  return list;
}

export function readObjectParam(params, key, opts = {}) {
  const raw = params?.[key];
  if (raw === undefined || raw === null) {
    if (opts.required) throw paramError(opts.label || key, "is required");
    return undefined;
  }
  if (typeof raw !== "object" || Array.isArray(raw)) {
    throw paramError(opts.label || key, "must be an object");
  }
  return raw;
}

export function readEnumParam(params, key, values, opts = {}) {
  const s = readStringParam(params, key, opts);
  if (s === undefined) return undefined;
  if (Array.isArray(values) && values.length && !values.includes(s)) {
    throw paramError(opts.label || key, `must be one of: ${values.join(", ")}`);
  }
  return s;
}

export const readStringOrNumberParam = (params, key, opts) => readStringParam(params, key, opts);
export const readPositiveIntegerParam = (params, key, opts) => readIntegerInRange(params, key, opts, 1);
export const readNonNegativeIntegerParam = (params, key, opts) => readIntegerInRange(params, key, opts, 0);
export const readBooleanParam = (params, key, opts = {}) => {
  const raw = params?.[key];
  if (raw === undefined || raw === null) {
    if (opts.required) throw paramError(opts.label || key, "is required");
    return undefined;
  }
  return raw === true || raw === "true" || raw === 1 || raw === "1";
};

const optional = (schema) => Type.Optional(schema);

export const definePluginEntry = (entry) => ({ ...entry, __openclawEntry: "plugin" });
export const defineChannelPluginEntry = (entry) => ({ ...entry, __openclawEntry: "channel" });
export const defineBundledChannelEntry = (entry) => ({ ...entry, __openclawEntry: "channel" });
export const defineSetupPluginEntry = (entry) => ({ ...entry, __openclawEntry: "setup" });
export const defineToolPluginEntry = (entry) => ({ ...entry, __openclawEntry: "tool" });
export const defineHookPluginEntry = (entry) => ({ ...entry, __openclawEntry: "hook" });
export const defineGatewayPluginEntry = (entry) => ({ ...entry, __openclawEntry: "gateway" });

export const emptyPluginConfigSchema = () => ({ type: "object", additionalProperties: false, properties: {} });
export const definePluginConfigSchema = (schema) => schema || emptyPluginConfigSchema();
export const pluginConfigSchema = definePluginConfigSchema;

export const jsonResult = (payload) => ({ content: [{ type: "text", text: JSON.stringify(payload, null, 2) }], details: payload });
export const textResult = (text, details) => ({ content: [{ type: "text", text: String(text) }], details });
export const errorResult = (message, details) => ({ content: [{ type: "text", text: String(message) }], details, isError: true });
export const imageResult = (data, mimeType = "image/png", text) => ({
  content: [
    ...(text ? [{ type: "text", text: String(text) }] : []),
    { type: "image", data, mimeType },
  ],
});

export const optionalStringEnum = (values, opts = {}) => optional(Type.Union(values.map((v) => Type.Literal(v)), opts));
export const stringEnum = (values, opts = {}) => Type.Union(values.map((v) => Type.Literal(v)), opts);
export const optionalPositiveIntegerSchema = (opts = {}) => optional(Type.Integer({ minimum: 1, ...opts }));
export const optionalNonNegativeIntegerSchema = (opts = {}) => optional(Type.Integer({ minimum: 0, ...opts }));
export const optionalBooleanSchema = (opts = {}) => optional(Type.Boolean(opts));
export const optionalStringSchema = (opts = {}) => optional(Type.String(opts));
export const optionalNumberSchema = (opts = {}) => optional(Type.Number(opts));
export const stringArraySchema = (opts = {}) => Type.Array(Type.String(), opts);
export const optionalStringArraySchema = (opts = {}) => optional(stringArraySchema(opts));

export function normalizePluginId(id) {
  return String(id || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

export function resolvePluginConfig(api, defaults = {}) {
  const cfg = api?.pluginConfig && typeof api.pluginConfig === "object" && Object.keys(api.pluginConfig).length
    ? api.pluginConfig
    : api?.config && typeof api.config === "object"
      ? api.config
      : {};
  return { ...(defaults || {}), ...cfg };
}

export function createPluginRuntimeStore(_name) {
  let value = undefined;
  return {
    get: () => value,
    set: (next) => { value = next; return value; },
    clear: () => { value = undefined; },
    current: () => value,
    has: () => value !== undefined,
  };
}
export const createRuntimeStore = createPluginRuntimeStore;

export function createSubsystemLogger(subsystem = "openclaw") {
  const prefix = subsystem ? `[${subsystem}]` : "[openclaw]";
  const log = (level) => (...args) => {
    const fn = console[level] || console.error;
    fn(prefix, ...args);
  };
  return {
    info: log("info"),
    warn: log("warn"),
    error: log("error"),
    debug: () => {},
    child: (sub) => createSubsystemLogger(subsystem ? `${subsystem}:${sub}` : sub),
  };
}
export const createPluginLogger = createSubsystemLogger;

export function registerPluginHooks(api, hooks) {
  if (!api || typeof api.on !== "function" || !hooks || typeof hooks !== "object") return;
  for (const [name, handler] of Object.entries(hooks)) {
    if (typeof handler === "function") api.on(name, handler);
  }
}

export const noop = () => {};
export const identity = (x) => x;

/**
 * Create a lazily resolved runtime module wrapper compatible with OpenClaw's plugin-sdk/lazy-runtime.
 * Supports:
 * - `const load = createLazyRuntimeModule(() => import("./impl.mjs")); const mod = await load();`
 * - `const mod = createLazyRuntimeModule(() => ({ ping: () => "pong" })); mod.ping();`
 * - `const mod = createLazyRuntimeModule("media-runtime");` (safe stub fallback)
 */
export function createLazyRuntimeModule(loaderOrSpec, fallback = null) {
  let cachedPromise = null;
  let resolvedValue = undefined;
  let hasResolved = false;

  const load = async () => {
    if (hasResolved) return resolvedValue;
    if (!cachedPromise) {
      cachedPromise = (async () => {
        if (typeof loaderOrSpec === "function") {
          const out = await loaderOrSpec();
          resolvedValue = out ?? fallback ?? {};
          hasResolved = true;
          return resolvedValue;
        }
        if (typeof loaderOrSpec === "string") {
          if (fallback && typeof fallback === "object") {
            resolvedValue = fallback;
            hasResolved = true;
            return resolvedValue;
          }
          resolvedValue = stub(`openclaw.lazy:${loaderOrSpec}`);
          hasResolved = true;
          return resolvedValue;
        }
        resolvedValue = loaderOrSpec ?? fallback ?? {};
        hasResolved = true;
        return resolvedValue;
      })();
    }
    return cachedPromise;
  };

  // Eagerly resolve synchronous non-promise loader results if someone reads a property directly.
  const trySync = () => {
    if (hasResolved) return resolvedValue;
    if (loaderOrSpec && typeof loaderOrSpec === "object") {
      resolvedValue = loaderOrSpec;
      hasResolved = true;
      return resolvedValue;
    }
    return undefined;
  };

  const fn = function (...args) {
    if (args.length === 0) return load();
    return load().then((mod) => {
      if (typeof mod === "function") return mod(...args);
      if (typeof mod?.default === "function") return mod.default(...args);
      return mod;
    });
  };
  fn.load = load;
  fn.reset = () => {
    cachedPromise = null;
    resolvedValue = undefined;
    hasResolved = false;
  };

  return new Proxy(fn, {
    get(t, prop) {
      if (prop === "then") return undefined;
      if (typeof prop === "symbol") return t[prop];
      if (prop in t) return t[prop];
      const syncMod = trySync();
      if (syncMod && prop in syncMod) return syncMod[prop];
      const member = function (...args) {
        return load().then((mod) => {
          const target = mod?.[prop] ?? mod?.default?.[prop];
          if (typeof target === "function") return target.apply(mod, args);
          return target;
        });
      };
      return member;
    },
  });
}

export { Type, T, Value };

const real = {
  definePluginEntry,
  defineChannelPluginEntry,
  defineBundledChannelEntry,
  defineSetupPluginEntry,
  defineToolPluginEntry,
  defineHookPluginEntry,
  defineGatewayPluginEntry,
  emptyPluginConfigSchema,
  definePluginConfigSchema,
  pluginConfigSchema,
  jsonResult,
  textResult,
  errorResult,
  imageResult,
  readStringParam,
  readNumberParam,
  readIntegerParam,
  readStringArrayParam,
  readArrayParam,
  readObjectParam,
  readEnumParam,
  readStringOrNumberParam,
  readPositiveIntegerParam,
  readNonNegativeIntegerParam,
  readBooleanParam,
  optionalStringEnum,
  stringEnum,
  optionalPositiveIntegerSchema,
  optionalNonNegativeIntegerSchema,
  optionalBooleanSchema,
  optionalStringSchema,
  optionalNumberSchema,
  stringArraySchema,
  optionalStringArraySchema,
  normalizePluginId,
  resolvePluginConfig,
  createPluginRuntimeStore,
  createRuntimeStore,
  createSubsystemLogger,
  createPluginLogger,
  registerPluginHooks,
  createLazyRuntimeModule,
  noop,
  identity,
  ToolInputError,
  Type,
  T,
  Value,
};

export default namespace(real, "openclaw-sdk");
