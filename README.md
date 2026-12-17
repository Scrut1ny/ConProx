# ConProx

A console proxy: run JavaScript in a tab of an already-running Firefox and get the result back,
from a shell or an agent. No marionette, no restart.

Tested on Firefox 161 (release channel) on Linux. Python 3 standard library only.

## Setup

`about:debugging` → *This Firefox* → **Load Temporary Add-on…** → `extension/manifest.json`.

That is all. Temporary add-ons vanish when Firefox restarts, so repeat the step then. If the add-on
is missing, a command opens `about:debugging` for you.

## Usage

```bash
python3 ConProx.py 'document.title'            # active tab
python3 ConProx.py --tab 2 '...'               # a specific tab
python3 ConProx.py --tabs                      # list tabs
python3 ConProx.py - <<'EOF'                   # multi-line code, via stdin
console.log('hi', {a: 1});
const r = await fetch(location.href);
({status: r.status})
EOF
```

What that prints: the last value on stdout; on stderr, where it ran and what the code logged.

```
# [2] Example Domain - https://example.com/ (MAIN)
[log] hi {a: 1}
{status: 200}
```

| Option | |
|---|---|
| `--tab ID` | run in this tab (default: the active tab) |
| `--world auto\|main\|isolated` | see *Where the code runs* |
| `--timeout SECONDS` | default 60. A script still running after it is left running and reported |

- **stdout** is the value of the last expression, console-style. **stderr** says where it ran
  (`# [2] title - url (MAIN)`) and shows each `console.log/info/warn/error/debug/table/trace/assert`
  call made during the command as `[level] …`.
- Expressions, statements and top-level `await` work. A returned promise is awaited.
- `$`, `$$` and `$x` as in the Web Console. The page's own `$` wins if it defines one.
- A value survives to the next command only through assignment (`x = 1`).
- Does not run in privileged pages (`about:…`, addons.mozilla.org).

## Where the code runs

`--world auto` (default) runs in the **page's own JS context**, as the Web Console does. Firefox
only ships a function's source text to the page, so the code is `eval`'d there, which a strict CSP
forbids. On such pages it falls back to the **extension's sandbox**: that works everywhere but sees
the page from outside, and page code cannot touch the extension's objects. Hand it `toPage(obj)`
and `fnToPage(fn)`; `page` is the page's window. `--world main` or `isolated` forces one.

## How it works

```
shell/agent → ConProx.py ⇄ resident link ⇄ one WebSocket ⇄ extension → JS in the tab
```

- **Link** (`ConProx.py --serve`). The first command starts it. It keeps one WebSocket to the
  extension, outlives the browser, and retires a day after the add-on is gone.
- **Why a link.** Firefox throttles every timer in an add-on whose browser is not in front. A
  command that waits for a fresh dial takes 2–25 s; one sent over an established connection takes
  50 ms.
- **Add-on.** Dials the link once a second while not connected. Not faster: Firefox clamps
  background timers to one second, and a tighter loop is throttled to ~25 s per dial.
- The first command after the link starts can take a few seconds while the add-on notices it. The
  CLI says so.

## Limits

- Console output is captured only while a command runs.
- Results are summarised: 100 items per container, 6 levels deep, 5000 values per result.
- `let`/`const` do not persist. `copy()`, `inspect()`, `getEventListeners()` do not exist. A stock
  release build gives no add-on access to Firefox's own console engine.

## Security and footprint

- The extension can inject into every site. It is an unsigned temporary add-on: remove it when you
  do not need it.
- The link takes commands only over its socket and accepts the extension only by its add-on
  origin, so a web page cannot pose as either. Any process running as you can: the same trust
  level as your user account.
- Nothing is written outside this directory. While in use there is one extra process and one
  socket, `/tmp/ConProx-<uid>.sock` (mode 0600).

## Files

| File | |
|---|---|
| `extension/manifest.json`, `extension/background.js` | the add-on |
| `ConProx.py` | the CLI, and the link (`--serve`) |
| `tests/test_ConProx.py` | `python3 -B tests/test_ConProx.py` — the link, with a fake extension |
| `tests/test_runInTab.js` | `node tests/test_runInTab.js` — the evaluator |
| `tests/test_live.py` | `python3 -B tests/test_live.py` — acceptance run against the live Firefox; opens and closes two tabs, takes 90 s |

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
