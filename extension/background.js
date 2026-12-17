// ConProx: dials the resident link that ConProx.py starts and evaluates what arrives over it.
// Attaches to the running browser as-is: no marionette, no restart, nothing to register.
const PORT = 9223, TOKEN = "4e9c59939ba253b33752c393ed673938"; // keep in sync with ConProx.py
const TARGET = `ws://127.0.0.1:${PORT}/${TOKEN}`; // with the add-on's Origin, this tells the link that it is us
let ws;

function dial() {
  ws = new WebSocket(TARGET);
  ws.onmessage = async ev => {
    const reply = await handle(JSON.parse(ev.data));
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(reply));
  };
  // 1 s, not less: Firefox clamps background timers to 1 s, and a tighter loop gets throttled to ~25 s per dial.
  ws.onclose = () => setTimeout(dial, 1000);
}
dial();

async function handle(msg) {
  const reply = { id: msg.id };
  try {
    if (msg.cmd === "tabs") {
      reply.tabs = (await browser.tabs.query({})).map(t => ({ id: t.id, active: t.active, title: t.title, url: t.url }));
      return reply;
    }
    const tab = msg.tabId != null
      ? await browser.tabs.get(msg.tabId)
      : (await browser.tabs.query({ active: true, lastFocusedWindow: true }))[0];
    if (!tab) throw new Error("no active tab");
    // MAIN is the page's own JS context, like the Web Console. Firefox only ships func.toString(), so the
    // code is eval'd there, which a strict page CSP forbids; then fall back to the extension's sandbox.
    const worlds = { main: ["MAIN"], isolated: ["ISOLATED"] }[msg.world] ?? ["MAIN", "ISOLATED"];
    let result, world;
    for (world of worlds) {
      // Firefox injects nothing into privileged pages (about:, addons.mozilla.org) instead of failing.
      const injected = (await browser.scripting.executeScript({ target: { tabId: tab.id }, world, func: runInTab, args: [msg.code, msg.timeout] }))[0];
      if (!injected) throw new Error(`Firefox does not allow scripts in ${tab.url}; pick a normal tab`);
      result = injected.result;
      if (!(result && result.csp) || world === worlds.at(-1)) break;
    }
    return { ...reply, tab: { id: tab.id, url: tab.url, title: tab.title }, world,
             ...(result || { ok: false, error: "the script returned no result" }) };
  } catch (e) {
    return { ...reply, ok: false, error: String(e?.message || e) };
  }
}

// Runs inside the tab; must stay self-contained, Firefox only ships its source text.
async function runInTab(code, timeout = 60) {
  // --- console-style rendering ---
  // Only the user's stack frames. Ours are located directly in this file (`anything@<anonymous code>:line:col`);
  // the user's code always runs inside the wrapper below or in the page's own files, so it never is.
  const ours = /^.*@(?:<anonymous code>|sandbox eval code):\d+:\d+$|^anonymous@/;
  const userStack = stack => String(stack).split("\n").map(l => l.trim()).filter(l => l && !ours.test(l)).join("\n    ");
  let nodes = 5000; // bounds how much of a large object graph gets rendered
  const inspect = (v, d = 0, seen = new Set()) => {
    const t = typeof v;
    if (t === "string") return JSON.stringify(v.length > 2000 ? v.slice(0, 2000) + "…" : v);
    if (t === "function") return `[Function: ${v.name || "anonymous"}]` + (d ? "" : " " + String(v).replace(/\s+/g, " ").slice(0, 300));
    if (v === null || t !== "object") return typeof v === "bigint" ? `${v}n` : Object.is(v, -0) ? "-0" : String(v);
    const tag = Object.prototype.toString.call(v); // unlike instanceof, this works across realms
    try {
      if (tag === "[object Error]" || tag === "[object DOMException]") {
        const frames = userStack(v.stack);
        return d ? `${v.name} ${JSON.stringify(v.message)}` : [`${v.name}: ${v.message}`, frames && "    " + frames].filter(Boolean).join("\n");
      }
      if (tag === "[object Window]") return `Window {${v.location?.href}}`;
      if (v.nodeType === 1) return v.outerHTML.slice(0, 300);
      if (v.nodeType) return v.data == null ? v.nodeName : `${v.nodeName} ${JSON.stringify(String(v.data).slice(0, 100))}`;
      if (seen.has(v)) return "[Circular]";
      if (d > 5 || --nodes < 0) return "[…]";
      seen.add(v);
      const cls = tag.slice(8, -1), first = a => a.slice(0, 100), more = n => n > 100 ? `, … ${n - 100} more` : "";
      let name = ["Object", "Array"].includes(cls) ? "" : cls;
      if (cls === "Object") { try { if (v.constructor?.name && v.constructor.name !== "Object") name = v.constructor.name; } catch {} }
      let out;
      if (Array.isArray(v)) out = `[${first(v).map(x => inspect(x, d + 1, seen)).join(", ")}${more(v.length)}]`;
      else if (cls === "Map" || cls === "Set") {
        out = `${cls}(${v.size}) {${first([...v]).map(e => cls === "Map"
          ? `${inspect(e[0], d + 1, seen)} => ${inspect(e[1], d + 1, seen)}` : inspect(e, d + 1, seen)).join(", ")}${more(v.size)}}`;
      } else if (cls === "Date") out = v.toISOString();
      else if (cls === "RegExp") out = String(v);
      else if (ArrayBuffer.isView(v)) out = `${cls}(${v.length}) [${first(Array.from(v)).join(", ")}${more(v.length)}]`;
      else if (cls === "Promise") out = "Promise {…}"; // its state is not observable from outside
      else {
        const keys = Object.keys(v);
        out = `${name ? name + " " : ""}{${first(keys).map(k => {
          let x;
          try { x = inspect(v[k], d + 1, seen); } catch (e) { x = `<throws ${e.message}>`; }
          return `${/^[A-Za-z_$][\w$]*$/.test(k) ? k : JSON.stringify(k)}: ${x}`;
        }).join(", ")}${more(keys.length)}}`;
      }
      seen.delete(v);
      return out;
    } catch (e) { return tag; }
  };

  // In the extension's sandbox, page code may not touch our objects or callbacks. So names resolve to the
  // sandbox's own globals (Promise, fetch, …) first, and to the page's only when the sandbox lacks them.
  const page = window.wrappedJSObject || window;
  const helpers = {
    page,
    toPage: typeof cloneInto === "function" ? (v, o) => cloneInto(v, window, { cloneFunctions: true, wrapReflectors: true, ...o }) : (v => v),
    fnToPage: typeof exportFunction === "function" ? (f, as) => exportFunction(f, window, as ? { defineAs: as } : {}) : (f => f),
    $: (s, root = document) => root.querySelector(s),
    $$: (s, root = document) => [...root.querySelectorAll(s)],
    $x: (x, root = document) => { // 7 = XPathResult.ORDERED_NODE_SNAPSHOT_TYPE
      const r = root.evaluate(x, root, null, 7, null);
      return Array.from({ length: r.snapshotLength }, (_, i) => r.snapshotItem(i));
    },
  };
  // Empty target: a proxy may not hide a non-configurable property of its target, and window has many.
  const scope = page === window ? window : new Proxy(Object.create(null), {
    has: (t, k) => typeof k === "string" && (k in helpers || (!(k in globalThis) && k in page)),
    get: (t, k) => k in helpers ? helpers[k] : page[k],
  });
  const wrap = body => new Function("__ff", "__h", "__c",
    "const { $, $$, $x, page, toPage, fnToPage } = __h;\nwith (__ff) { with (__c) { return (async () => {\n" + body + "\n})() } }");
  // The value of the last statement: the last line, or on one line each `;`-separated tail from the right.
  // Each candidate is compile-checked below, so a wrong split is just skipped. A trailing `//` comment is
  // dropped first: it would swallow the `;return` appended to it. (A URL's `//` follows `:` and stays.)
  const src = code.replace(/\s\/\/.*$/, "");
  const line = (src.split("\n").filter(l => l.trim() && !l.trim().startsWith("//")).at(-1) ?? "").trim().replace(/;+$/, "");
  const tails = [line, ...[...line.matchAll(/;/g)].reverse().map(m => line.slice(m.index + 1).trim())].filter(Boolean);
  // Tried in order: an expression (so top-level await works); plain statements, where eval yields the
  // console's completion value; statements needing await, ending in their last statement's value; or just
  // the statements themselves.
  const attempts = [
    () => wrap("return (\n" + code + "\n)"),
    () => { new Function(code); return wrap("return eval(" + JSON.stringify(code) + ")"); },
    ...tails.map(t => () => wrap(src.slice(0, src.lastIndexOf(t)) + "\n;return (\n" + t + "\n)")),
    () => wrap(code),
  ];
  let f, err;
  for (const attempt of attempts) {
    try { f = attempt(); break; }
    catch (e) {
      // Anything but a syntax error means the page's CSP refused eval. Nothing has run yet.
      if (!(e instanceof SyntaxError)) return { ok: false, csp: true, error: inspect(e), logs: [] };
      err = e;
    }
  }
  if (!f) return { ok: false, error: inspect(err), logs: [] };

  // --- console output while the command runs: captured for the caller, and still passed on ---
  const logs = [];
  const arg = x => typeof x === "string" ? x : inspect(x, 1); // as in the console: top-level strings unquoted
  const join = a => a.map(arg).join(" ");
  const show = {
    log: join, info: join, warn: join, error: join, debug: join, dir: join,
    table: a => (Array.isArray(a[0]) ? a[0].slice(0, 100).map((r, i) => `${i}: ${inspect(r)}`) : [inspect(a[0])]).join("\n    "),
    trace: () => { const frames = userStack(new Error().stack); return "Trace" + (frames ? "\n    " + frames : ""); },
    assert: a => a[0] ? null : "Assertion failed: " + a.slice(1).map(arg).join(" "),
  };
  const own = {}, orig = {};
  for (const m in show) {
    orig[m] = console[m];
    own[m] = (...a) => { const text = show[m](a); if (text != null) logs.push([m === "dir" ? "log" : m, text]); orig[m].apply(console, a); };
    console[m] = own[m]; // catches what the page's own code logs meanwhile; ignored where not writable
  }
  // What the code we run sees as `console`: a stand-in, because the sandbox's console is not writable.
  // Empty target: a proxy may not stand in for a locked property.
  const standIn = new Proxy(Object.create(null), {
    get: (t, m) => m in own ? own[m] : typeof console[m] === "function" ? console[m].bind(console) : console[m],
  });

  // The console is patched only from here on, and restored whatever happens. A script that never settles
  // is given up on from in here once its timeout passes, so the patch cannot outlive the command.
  let timer, timedOut = false;
  try {
    const value = await Promise.race([f(scope, helpers, { console: standIn }), new Promise((_, reject) => {
      timer = setTimeout(() => { timedOut = true; reject(new Error("timeout")); }, Math.max(timeout - 1, 1) * 1000);
    })]);
    return { ok: true, value: inspect(value), logs };
  } catch (e) {
    return { ok: false, error: timedOut ? `the script did not finish within ${timeout} s; it is still running` : inspect(e), logs };
  } finally {
    clearTimeout(timer);
    for (const m in own) console[m] = orig[m];
  }
}
