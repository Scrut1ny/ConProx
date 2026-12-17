// Self-checks for the in-tab evaluator — run: node tests/test_runInTab.js
// Loads the real runInTab/handle out of background.js and drives them with window = globalThis (page world).
const assert = require("node:assert/strict");
const fs = require("node:fs");

const src = fs.readFileSync(__dirname + "/../extension/background.js", "utf8");
const fnSrc = src.slice(src.indexOf("async function runInTab"), src.lastIndexOf("\n}") + 2);
const runInTab = new Function(fnSrc + "\nreturn runInTab;")();
globalThis.window = globalThis;
const node = html => ({ nodeType: 1, outerHTML: html });  // stand-in for a DOM element
globalThis.document = {
  querySelector: s => node(`<${s}>`), querySelectorAll: s => [s, s + "2"].map(x => node(`<${x}>`)),
  evaluate: () => ({ snapshotLength: 2, snapshotItem: i => node(`<x${i}>`) }),  // stand-in for document.evaluate
};
const run = async (code, timeout) => { const r = await runInTab(code, timeout); assert.ok(Array.isArray(r.logs)); return r; };

(async () => {
  // --- tiers: expression (with top-level await), statements via eval (completion value), await statements ---
  assert.deepEqual(await run("1 + 1"), { ok: true, value: "2", logs: [] });
  assert.equal((await run("await Promise.resolve([1, 2])")).value, "[1, 2]");
  assert.equal((await run("const a = 1; const b = 41;\n a + b")).value, "42");
  assert.equal((await run("let x = 5; x++")).value, "5");                        // two statements on one line
  assert.equal((await run("let y = 1; y++; y")).value, "2");
  assert.equal((await run("let n = 0; for (const v of [1, 2, 3]) {\n  n += v;\n}\n'n=' + n")).value, '"n=6"');
  assert.equal((await run("const r = await Promise.resolve(7); // trailing comment\n r * 2")).value, "14");
  assert.equal((await run("const r = await Promise.resolve(7); r * 2")).value, "14");               // the common one-liner
  assert.equal((await run("const a = await Promise.resolve(2); const b = await Promise.resolve(3); a * b")).value, "6");
  assert.equal((await run('const u = "https://x.test/a"; const n = await Promise.resolve(u.length); n')).value, "16");  // `//` in a string, `;` splitting
  // `;` inside a string is not split: the tail is log("a;b"), which runs and fails on `log`.
  // A wrong split would not compile, and plain statements would then give ok: true.
  assert.equal((await run('const x = await Promise.resolve(1); log("a;b")')).error.startsWith("ReferenceError: log is not defined"), true);
  assert.equal((await run("const a = await Promise.resolve(2);\nconst b = a * 3; b + 1")).value, "7");
  assert.equal((await run("let y = 0; for (const v of [1, 2, 3]) {\n  y += v;\n}")).value, "6");   // the completion value, as the Web Console reports it
  assert.equal((await run("")).value, "undefined");
  assert.equal((await run("x = 5")).value, "5");                                 // assignment without declaration…
  assert.equal((await run("x")).value, "5");                                     // …persists for the next command

  // --- rendering, console style ---
  assert.equal((await run("'a\\n\"b\"'")).value, '"a\\n\\"b\\""', "strings are JSON-quoted");
  assert.equal((await run("1.5")).value, "1.5");
  assert.equal((await run("NaN")).value, "NaN");
  assert.equal((await run("10n")).value, "10n");                        // as the console shows a BigInt
  assert.equal((await run("({ big: 1n })")).value, "{big: 1n}");
  assert.equal((await run("() => 1")).value, "[Function: anonymous] () => 1");
  assert.equal((await run("[() => 1]")).value, "[[Function: anonymous]]", "no source inside containers");
  assert.equal((await run("new Map([['a', 1], [{}, 2]])")).value, 'Map(2) {"a" => 1, {} => 2}');
  assert.equal((await run("new Set([1, 'x'])")).value, 'Set(2) {1, "x"}');
  assert.equal((await run("new Date(0)")).value, "1970-01-01T00:00:00.000Z");
  assert.equal((await run("/a+b/gi")).value, "/a+b/gi");
  assert.equal((await run("new Uint8Array([1, 2, 3])")).value, "Uint8Array(3) [1, 2, 3]");
  assert.equal((await run("Promise.resolve(1)")).value, "1", "a top-level promise is awaited");
  assert.equal((await run("[Promise.resolve(1)]")).value, "[Promise {…}]", "a nested one is not");
  assert.equal((await run("class Foo { constructor() { this.a = 1; this.b = [1, { c: 2, d: { e: 3, f: { g: 4 } } }] } }; new Foo()")).value,
    "Foo {a: 1, b: [1, {c: 2, d: {e: 3, f: {g: 4}}}]}", "class name, 4 levels deep");
  assert.equal((await run("const o = { a: 1 }; o.self = o; o")).value, "{a: 1, self: [Circular]}");
  assert.equal((await run("({ 'odd key': 1, [Symbol.iterator]: 2 })")).value, '{"odd key": 1}');
  assert.equal((await run("Array.from({ length: 150 }, (_, i) => i)")).value.match(/… 50 more\]/) !== null, true);
  assert.equal((await run("({ get x() { throw new TypeError('boom') } })")).value, "{x: <throws boom>}");
  assert.equal((await run("document.querySelector('p')")).value, "<p>");
  assert.equal((await run("document.querySelectorAll('p')")).value, "[<p>, <p2>]");
  assert.equal((await run("({ nodeType: 3, nodeName: '#text', data: 'hi' })")).value, '#text "hi"');

  // --- errors: reported as the console shows them, never thrown across the boundary ---
  const err = await run("boom()");
  assert.equal(err.ok, false);
  assert.equal(err.error.split("\n")[0], "ReferenceError: boom is not defined");
  assert.equal(err.error.includes("\n    at "), true, "a stack follows, indented");
  assert.equal((await run("null.x")).error.split("\n")[0], 'TypeError: Cannot read properties of null (reading \'x\')');
  assert.equal((await run("let = ;")).ok, false);

  // --- console output: captured while the command runs, passed on to the real console, then restored ---
  const methods = ["log", "info", "warn", "error", "debug", "dir", "table", "trace", "assert"];
  const realLog = console.log, realWarn = console.warn;
  // runInTab hands captured calls on to the real console; here that would just be noise.
  const quiet = async (code, timeout) => {
    const real = methods.map(m => console[m]);
    methods.forEach(m => console[m] = () => {});
    try { return await run(code, timeout); } finally { methods.forEach((m, i) => console[m] = real[i]); }
  };
  const logged = await quiet("console.log('a', { b: 1 }, [1, 2]); console.warn('w'); console.table([{ id: 1 }, { id: 2 }]); console.assert(false, 'nope', 42); 7");
  assert.equal(logged.value, "7");
  assert.deepEqual(logged.logs, [
    ["log", 'a {b: 1} [1, 2]'],
    ["warn", "w"],
    ["table", '0: {id: 1}\n    1: {id: 2}'],  // further lines are indented, like a trace's
    ["assert", "Assertion failed: nope 42"],
  ]);
  assert.equal((await quiet("console.assert(true, 'hidden'); 1")).logs.length, 0);
  const failed = await quiet("console.log('before'); null.x");
  assert.deepEqual(failed.logs, [["log", "before"]], "output before an exception is kept");
  assert.equal(console.log === realLog && console.warn === realWarn, true, "the console is restored");
  assert.deepEqual((await quiet("console.log('again'); 1")).logs, [["log", "again"]], "patching works again on the next command");

  // --- a script that never settles: given up on after its timeout, output so far kept, console restored ---
  const t0 = Date.now();
  const stuck = await quiet("console.log('before'); new Promise(() => {})", 0.3);
  assert.equal(stuck.ok, false);
  assert.equal(stuck.error, "the script did not finish within 0.3 s; it is still running");
  assert.deepEqual(stuck.logs, [["log", "before"]]);
  assert.equal(Date.now() - t0 < 2500, true, "it does not wait for the default timeout");
  assert.equal(console.log === realLog && console.warn === realWarn, true, "the console is restored after a timeout");
  assert.deepEqual((await quiet("console.log('next'); 1")).logs, [["log", "next"]], "and the next command sees the real console as the original");

  // --- helpers, as in the Web Console ---
  assert.equal((await run("[$$('li').length, $('li').outerHTML, $x('//li').map(n => n.outerHTML)]")).value, '[2, "<li>", ["<x0>", "<x1>"]]');

  // --- sandbox mode (window.wrappedJSObject present): sandbox globals win, page globals are the fallback ---
  const fakePage = { appGlobal: 41 };
  Object.defineProperty(fakePage, "JSON", { value: "the page's", writable: true, enumerable: true }); // non-configurable, like window's own properties
  globalThis.window = { wrappedJSObject: fakePage };
  assert.equal((await run("appGlobal + 1")).value, "42");                 // a page global is reachable
  assert.equal((await run("JSON.stringify([1])")).value, '"[1]"');        // the sandbox's JSON wins
  assert.equal((await run("page.appGlobal")).value, "41");                // the page window is exposed as `page`

  // --- a console that cannot be written to (the real sandbox's): capture still works, via the stand-in ---
  const locked = {};
  for (const m of methods) Object.defineProperty(locked, m, { value: () => {}, writable: false, configurable: false });
  const realConsole = globalThis.console, lockedLog = locked.log;
  globalThis.console = locked;
  const l = await run("console.log('locked', {a: 1}); console.warn('w'); 3");
  assert.deepEqual([l.value, l.logs, locked.log === lockedLog], ["3", [["log", "locked {a: 1}"], ["warn", "w"]], true]);
  const trace = (await run("function inner() { console.trace('t') }\ninner(); 1")).logs[0][1];
  assert.equal(trace.split("\n")[0], "Trace", trace);
  // Which frames are ours is Firefox-specific: checked against real frame lines further down.
  assert.equal(/^\s*(?:at )?inner\b/m.test(trace), true, "a trace shows the user's frames:\n" + trace);
  assert.equal(trace.split("\n")[1].startsWith("    "), true, "frames are indented under the heading");
  assert.equal(trace.endsWith("\n"), false, "no blank trailing frame");
  globalThis.console = realConsole;
  globalThis.window = globalThis;

  // --- stack filtering against lines a real Firefox produced (V8 cannot generate these) ---
  const real = ["TypeError: x", "inner@<anonymous code> line 105 > Function line 5 > eval:2:20", "@<anonymous code> line 105 > Function line 5 > eval:3:1",
    "anonymous/<@<anonymous code> line 105 > Function:5:8", "@<anonymous code>:140:3", "trace@<anonymous code>:67:32", "own[m]@<anonymous code>:70:46",
    "anonymous@<anonymous code> line 92 > Function:7:3", "runInTab@<anonymous code>:130:45", "runInTab@sandbox eval code:121:45",
    "runInTab/own[m]@sandbox eval code:63:46", "attempts<@<anonymous code>:102:15", "onClick@https://example.com/app.js:10:5"];
  const kept = await run("Object.assign(new TypeError('x'), { stack: " + JSON.stringify(real.slice(1).join("\n")) + " })");  // a stack is frames only
  // kept: the user's functions, eval'd top level and arrow frame, and the page's file. dropped: this file's frames.
  assert.equal(kept.value, [real[0], real[1], real[2], real[3], real[12]].join("\n    "));

  // --- a CSP that forbids eval is flagged before any code runs, so a fallback world can retry ---
  const realFunction = globalThis.Function;
  globalThis.Function = function () { throw new EvalError("call to Function() blocked by CSP"); };
  globalThis.__ran = false;
  const csp = await run("__ran = true");
  globalThis.Function = realFunction;
  assert.deepEqual([csp.ok, csp.csp, globalThis.__ran], [false, true, false]);
  assert.equal(csp.error.split("\n")[0], "EvalError: call to Function() blocked by CSP");
  assert.equal(console.log === realLog, true, "a command that cannot even compile never touches the console");
  await run("let = ;");
  assert.equal(console.log === realLog, true, "nor does one with a syntax error");

  // --- handle(): a privileged page reports clearly instead of crashing on the empty injection list ---
  const { handle } = new Function("browser", src.slice(src.indexOf("async function handle")) + "\nreturn { handle };")({
    tabs: { query: async () => [{ id: 5, url: "about:debugging" }], get: async () => ({ id: 5, url: "about:debugging" }) },
    scripting: { executeScript: async () => [] },  // what Firefox returns for about: pages
  });
  const privileged = await handle({ id: "x", cmd: "eval", code: "1" });
  assert.deepEqual([privileged.ok, /about:debugging.*normal tab/.test(privileged.error)], [false, true], privileged);

  console.log("test_runInTab: ok");
})().catch(e => { process.stderr.write(String((e && e.stack) || e) + "\n"); process.exit(1); });  // not console.error: a test swaps the console
