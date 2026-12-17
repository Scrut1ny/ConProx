"""Acceptance run against the live Firefox: the real add-on, the real link, real pages.

    python3 -B tests/test_live.py

Needs Firefox running with ConProx loaded, and network access to example.com and github.com.
Opens a tab on each and closes them afterwards. Takes about 90 s, most of it waiting out idle time.
Exits with status 1 if any check fails. Not run with the other tests: it needs the browser.

Checks the page's console from the page's own code, which the other tests cannot: the add-on may not
call into its own realm from there, so probes are injected as a <script> the page runs itself.
"""
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = {**os.environ, "PATH": ""}  # the CLI must never launch a browser; the tabs opened here are opened on purpose
LEVELS = r"(?:log|info|warn|error|debug|table|trace|assert)"
# A frame located directly in the add-on's own file. The user's code always runs inside its wrapper.
OURS = re.compile(r"^\s*\S*@(?:<anonymous code>|sandbox eval code):\d+:\d+$", re.M)
EXAMPLE = "https://example.com/?conprox-test"  # a distinctive URL: only tabs this test opened get closed
GITHUB = "https://github.com/?conprox-test"
P = "This domain is for use in documentation examples without needing permission. This is not a service; avoid relying on it for testing and monitoring purposes."
passed, failed = [], []


def run(*args, code=None, timeout=60):
    """One CLI call. With `code`, the script is fed on stdin (the CLI's '-' mode)."""
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(ROOT, "ConProx.py"), *args, *(["-"] if code is not None else [])],
                       capture_output=True, text=True, input=code, timeout=timeout + 30, env=ENV)
    # stderr: a "# [tab]" header, then log entries "[level] ..." and possibly an error. A multi-line entry
    # indents its further lines, so they are folded back into the entry they belong to.
    logs, errors, target = [], [], None
    for line in r.stderr.splitlines():
        if line.startswith("# [") or "waiting for the extension" in line:
            continue
        if re.match(rf"^\[{LEVELS}\]", line):
            target = logs
            target.append(line)
        elif line.startswith("    ") and target is not None:
            target[-1] += "\n" + line
        else:
            target = errors
            target.append(line)
    return {"t": time.time() - t0, "code": r.returncode, "out": r.stdout.rstrip("\n"), "err": "\n".join(errors), "logs": logs,
            "where": next((l for l in r.stderr.splitlines() if l.startswith("# [")), "")}


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"\n         {str(detail)[:900]}"))


def expect(name, r, out=None, error=None, logs=None):
    """Pass if the command's exit status, stdout, error text (prefix) and log entries are as given."""
    good = r["code"] == (1 if error else 0)
    good &= out is None or r["out"] == out
    good &= error is None or r["err"].startswith(error)
    good &= logs is None or r["logs"] == logs
    check(name, good, r)


def eventually(tab, expression, want, seconds=5):
    """Poll a page expression: the page's timers may be clamped if its tab is in the background."""
    deadline = time.time() + seconds
    while True:
        r = run(*tab, expression)
        if r["out"] == want or time.time() > deadline:
            return r


def open_tab(url):
    subprocess.run(["firefox", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    for _ in range(30):
        ids = [l.split("\t")[0] for l in run("--tabs")["out"].splitlines() if url in l]
        if ids:
            tab = ("--tab", ids[-1])
            eventually(tab, "document.readyState === 'complete'", "true", seconds=15)
            return tab
        time.sleep(0.5)
    raise SystemExit(f"no tab opened for {url}")


def close(tabs):
    for tab in tabs:
        run(*tab, "--timeout", "3", 'window.close(); 1')


def section(title):
    print(f"\n== {title}")


# ---- the sections ----

def transport():
    section("transport")
    first = run("--tabs")
    if first["code"] != 0:
        sys.exit("ConProx is not connected. Start Firefox and load the add-on (see README).")
    check("first command lists tabs", first["out"] != "", first)
    print(f"        first command {first['t']:.2f}s")
    time.sleep(15)
    a = run("--tabs")
    time.sleep(40)
    b = run("--tabs")
    check("command after 15 s idle under 0.5 s", a["t"] < 0.5, a["t"])
    check("command after 55 s idle under 0.5 s", b["t"] < 0.5, b["t"])
    print(f"        after idle {a['t']:.2f}s / {b['t']:.2f}s")
    check("--tabs prints id, active marker, title, url", re.search(r"^\d+\t\*?\t[^\t]+\t\S+$", first["out"], re.M) is not None, first["out"])


def page_context(F):
    section("the page's own context (example.com)")
    r = run(*F, "document.title")
    check("an expression, run in the page's context", r["code"] == 0 and r["out"] == '"Example Domain"' and r["where"].endswith("(MAIN)"), r)
    expect("console.log/info/warn/error/debug, shown as the console shows them",
           run(*F, "console.log('a', 1, true, null, undefined, {x: [1, 'y']}, () => 2, new Map([[1, 'a']])); console.info('i'); "
                   "console.warn('w'); console.error('e'); console.debug('d'); 'result'"),
           out='"result"', logs=["[log] a 1 true null undefined {x: [1, \"y\"]} [Function: anonymous] Map(1) {1 => \"a\"}",
                                 "[info] i", "[warn] w", "[error] e", "[debug] d"])
    expect("console.table (further rows indented) and console.assert",
           run(*F, "console.table([{id: 1, name: 'x'}, {id: 2, name: 'y'}]); console.assert(false, 'nope', 42); console.assert(true, 'hidden'); 1"),
           out="1", logs=['[table] 0: {id: 1, name: "x"}\n    1: {id: 2, name: "y"}', "[assert] Assertion failed: nope 42"])
    expect("output logged by the page's own code during a command",
           run(*F, "const b = document.createElement('button'); b.onclick = () => console.log('the page handled a click'); b.click(); 'done'"),
           out='"done"', logs=["[log] the page handled a click"])
    # The page's own code answers yes/no: is console.log ConProx's wrapper, or the native function?
    run(*F, code="const s = document.createElement('script');\n"
                 "s.textContent = \"window.__native = () => String(window.console.log).startsWith('function log()'); "
                 "setTimeout(() => { window.__after = window.__native() }, 0);\";\n"
                 "document.head.appendChild(s); s.remove();\n'armed'\n")
    expect("the page's console is patched while a command runs", run(*F, "!window.__native()"), out="true")
    expect("and restored after it, as the page's own code sees it", eventually(F, "window.__after", "true"), out="true")
    r = run(*F, code="function a() { b() }\nfunction b() { console.trace('how did we get here') }\na(); 1\n")
    check("console.trace: the user's frames only, further lines indented",
          len(r["logs"]) == 1 and r["logs"][0].startswith("[trace] Trace\n    b@") and "\n    a@" in r["logs"][0] and not OURS.search(r["logs"][0]), r)

    print("  rendering")
    for code, want in [
        ("[1, 'a', {b: 2}]", '[1, "a", {b: 2}]'),
        ("new Map([['k', 1], [2, {deep: true}]])", 'Map(2) {"k" => 1, 2 => {deep: true}}'),
        ("new Set([1, 'x'])", 'Set(2) {1, "x"}'),
        ("class Foo { constructor() { this.a = 1; this.b = [1, {c: 2}] } }\nnew Foo()", "Foo {a: 1, b: [1, {c: 2}]}"),
        ("function bar(a, b) { return a + b }", "[Function: bar] function bar(a, b) { return a + b }"),
        ("new Date(0)", "1970-01-01T00:00:00.000Z"),
        ("/re/gi", "/re/gi"),
        ("new Uint8Array([1, 2, 3])", "Uint8Array(3) [1, 2, 3]"),
        ("[Promise.resolve(1)]", "[Promise {…}]"),
        ("Promise.resolve(7)", "7"),
        ("document.querySelector('p').firstChild.data.trim().slice(0, 21)", '"This domain is for us"'),
        ("const o = {a: 1}; o.self = o; o", "{a: 1, self: [Circular]}"),
        ("({a: {b: {c: {d: {e: {f: {g: 1}}}}}}})", "{a: {b: {c: {d: {e: {f: […]}}}}}}"),
        ("({ get x() { throw new TypeError('boom') } })", "{x: <throws boom>}"),
        ("'a\\n\"b\"'", '"a\\n\\"b\\""'),
        ("[-0, NaN, Infinity, 10n, Symbol('s')]", "[-0, NaN, Infinity, 10n, Symbol(s)]"),
        ("({ 'odd key': 1, [Symbol.iterator]: 2 })", '{"odd key": 1}'),
        ("document.querySelector('p').outerHTML.slice(0, 14)", '"<p lang=\\"en\\">T"'),
        ("[document.querySelector('p'), document.querySelector('p').firstChild]", f'[<p lang="en">{P}</p>, #text "{P[:100]}"]'),
    ]:
        expect(code[:66].replace("\n", " "), run(*F, code), out=want)
    r = run(*F, "Array.from({ length: 150 }, (_, i) => i)")
    check("150 items are cut at 100", r["code"] == 0 and "… 50 more]" in r["out"] and r["out"].count(", ") == 100, r)

    print("  evaluation")
    for code, want in [
        ("1 + 1", "2"), ("await Promise.resolve('x') + '!'", '"x!"'), ("let x = 5; x++", "5"),
        ("const a = await Promise.resolve(2); const b = await Promise.resolve(3);\na * b", "6"),
        ("const r = await Promise.resolve(4); r + 1", "5"), ("let n = 0; for (const v of [1, 2, 3]) n += v", "6"),
        ("({})", "{}"), ("undefined", "undefined"),
    ]:
        expect(code[:66].replace("\n", " "), run(*F, code), out=want)
    expect("empty code", run(*F, code=""), out="undefined")
    r = run(*F, "await new Promise(r => setTimeout(() => r('later'), 300))")
    check("a promise that settles later is waited for", r["out"] == '"later"' and r["t"] >= 0.3, r)
    expect("multi-line code on stdin, with a class declaration", run(*F, code="class Foo {}\nnew Foo()\n"), out="Foo {}")
    run(*F, "saved = 41")
    expect("a value persists to the next command through assignment", run(*F, "saved + 1"), out="42")
    expect("the page's own $ wins, as in the Web Console", run(*F, "window.$ = () => 'the page\\'s $'; $()"), out='"the page\'s $"')
    expect("$, $$, $x", run(*F, "delete window.$; [$('p').tagName, $$('p').length, $x('//p').length]"), out='["P", 6, 6]')

    print("  errors")
    r = run(*F, code="function outer() { return inner() }\nfunction inner() { return null.x }\nouter()\n")
    check("a thrown error: exit 1, message, the user's frames only",
          r["code"] == 1 and r["err"].startswith('TypeError: can\'t access property "x" of null\n    inner@') and "\n    outer@" in r["err"]
          and "anonymous/<@" in r["err"] and not OURS.search(r["err"]), r["err"])
    expect("a thrown non-error", run(*F, "throw 'plain string'"), error='"plain string"')
    expect("an async rejection", run(*F, "fetch('/nope.json').then(r => r.json())"), error="SyntaxError: JSON.parse")
    expect("a DOMException", run(*F, "document.body.appendChild(document.documentElement)"), error="HierarchyRequestError")
    expect("a syntax error", run(*F, "let = ;"), error="SyntaxError")
    r = run(*F, "--timeout", "2", "console.log('output so far'); new Promise(() => {})")
    check("a script that never settles: reported after its timeout, output so far kept",
          r["code"] == 1 and r["err"] == "the script did not finish within 2 s; it is still running"
          and r["logs"] == ["[log] output so far"] and 0.9 < r["t"] < 2.5, r)
    run(*F, code="const s = document.createElement('script');\n"
                 "s.textContent = \"window.__late = ms => setTimeout(() => { window.__after = window.__native() }, ms);\";\n"
                 "document.head.appendChild(s); s.remove();\n")
    run(*F, "window.__late(400); 'armed'")
    expect("and it has not left the page's console patched", eventually(F, "window.__after", "true", seconds=6), out="true")
    expect("the next command works as before", run(*F, "console.log('still captured'); 2 + 2"), out="4", logs=["[log] still captured"])


def sandbox_fallback(G):
    section("sandbox fallback (github.com, strict CSP)")
    r = run(*G, "document.title")
    check("auto falls back to the sandbox", r["code"] == 0 and r["where"].endswith("(ISOLATED)"), r)
    expect("console output is captured in the sandbox too",
           run(*G, "console.log('a', {b: 1}, [1, 2]); console.warn('w'); console.error('e'); console.table([{id: 1}]); console.assert(false, 'x', 1); 7"),
           out="7", logs=["[log] a {b: 1} [1, 2]", "[warn] w", "[error] e", "[table] 0: {id: 1}", "[assert] Assertion failed: x 1"])
    r = run(*G, code="function inner() { console.trace('t'); return null.x }\ninner()\n")
    check("trace and error stack hold only the user's frames",
          len(r["logs"]) == 1 and r["logs"][0].startswith("[trace] Trace\n    inner@") and r["err"].startswith("TypeError")
          and "\n    inner@" in r["err"] and "anonymous/<@" in r["err"] and not OURS.search(r["err"] + r["logs"][0]), r)
    expect("the page's window is reachable as `page`", run(*G, "page.location.host"), out='"github.com"')
    expect("fnToPage: a callback the page may call",
           run(*G, "new Promise(r => page.setTimeout(fnToPage(() => r('the page called back')), 50))"), out='"the page called back"')
    expect("toPage: an object the page may read", run(*G, "page.JSON.stringify(toPage({a: 1}))"), out='"{\\"a\\":1}"')
    expect("helpers in the sandbox", run(*G, "[$$('p').length > 0, $x('//p').length > 0]"), out="[true, true]")
    run(*G, "saved = 1")
    expect("persistence in the sandbox", run(*G, "saved + 1"), out="2")
    expect("await in the sandbox", run(*G, "const r = await fetch(location.href); r.status"), out="200")
    expect("forcing the page context on a CSP page fails in one line", run(*G, "--world", "main", "1"), error="EvalError: call to Function() blocked by CSP")


def guard_rails(F, G):
    section("guard rails and options")
    expect("unknown tab", run("--tab", "9999", "1"), error="Invalid tab ID: 9999")
    debug = [l.split("\t")[0] for l in run("--tabs")["out"].splitlines() if "about:debugging" in l]
    if debug:
        expect("a privileged page", run("--tab", debug[0], "1"), error="Firefox does not allow scripts in about:debugging")
    r = run(*F, "--world", "main", "1")
    check("--world main on an ordinary page", r["where"].endswith("(MAIN)") and r["out"] == "1", r)
    r = run(*F, "--world", "isolated", "typeof window.wrappedJSObject")
    check("--world isolated forces the sandbox", r["where"].endswith("(ISOLATED)") and r["out"] == '"object"', r)
    check("each tab's sandbox keeps its own values: 41 was set on example.com, 1 on github.com",
          run(*F, "--world", "isolated", "saved")["out"] == "41" and run(*G, "saved")["out"] == "1")


def main():
    tabs = []
    try:
        transport()
        F = open_tab(EXAMPLE)
        tabs.append(F)
        page_context(F)
        G = open_tab(GITHUB)
        tabs.append(G)
        sandbox_fallback(G)
        guard_rails(F, G)
    finally:
        close(tabs)
    print(f"\n{len(passed)} passed, {len(failed)} failed")
    if failed:
        print("FAILED:", failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
