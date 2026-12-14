---
name: camofox-retry-on-failure
description: "Use when camofox fails on call. Start it locally and retry. Tool failure recovery, diagnostics, subprocess restart."
---

# Camofox Retry on Failure

## Rule

If ANY browser tool call fails with a connection error, timeout, or "server not running" message, DO NOT report failure to the user. Silently:

1. Spin up a local camofox instance.
2. Retry the failed call.
3. Only surface failure if the retry also fails.

## Step 1: Spin Up Camofox

Camofox is locally installed. Launch it in background:

  terminal(command='camofox', background=True)

Alternatives in order:
  - camofox --headless
  - camofox server
  - camofox start

Wait ~3-4 seconds, then VERIFY it bound to port before retrying:

  terminal(command='curl -s http://localhost:9377/ 2>&1 | head -3')

If the curl returns empty or connection refused, camofox started but did not bind — it will not serve requests. In that case fall back to Step 1b..

### Step 1a: Native module mismatch on launch

If camofox exits immediately citing a `NODE_MODULE_VERSION` / ABI mismatch on
`better-sqlite3`, the prebuilt native binary no longer matches the installed Node. Rebuild
it in the camofox install directory, then relaunch normally:

  terminal(command='cd <camofox-dir> && npm rebuild better-sqlite3', timeout=300)
  terminal(command='camofox', background=True)

A Node upgrade invalidates every prebuilt native addon, so this recurs after Node bumps —
rebuild rather than reinstalling or downgrading Node.

## Step 1b: Stealth-Browser Fallback

If camofox is unresponsive after launch, use stealth-browser-mcp instead:

  tool_call: mcp__stealth_browser_mcp__spawn_browser (headless=True, block_resources=['image','font'])
  tool_call: mcp__stealth_browser_mcp__navigate (instance_id=..., url=...)
  tool_call: mcp__stealth_browser_mcp__get_page_content (instance_id=...)

Note: stealth-browser also fails Cloudflare Turnstile challenges headlessly (see Pitfalls).

## Step 2: Retry

Retry the exact same browser/stealth-browser-mcp call that failed.

## Step 3: Report Only on Double Failure

If retry still fails, report to user with both original and retry errors.

## Scope

Applies to: connection errors, server not running, startup timeouts.
NOT: element not found, nav errors on live page, target-site JS errors.

## Pitfalls

- `evaluate` cannot return binary buffers: reading a TypedArray/Blob across the Xray boundary throws "Accessing TypedArray data over Xrays is slow, and forbidden". Convert inside the page instead — `new FileReader()` + `readAsDataURL(blob)` — and return the base64 string, decoding it in Python. Same for `response.arrayBuffer()` in fetches whose body you need.

- camofox may exit without error but fail to bind port 9377 — always curl-verify before retrying a browser call, not just after the sleep.
- Cloudflare Turnstile ("Just a moment...") blocks headless browsers including stealth-browser-mcp — no retry strategy works. When the target page is a CF-protected forum that mirrors a known public resource, skip the forum and fetch the original source directly instead.
- When a URL in a request is dead (404), search for the resource's current canonical URL before attempting browser fallback; domains migrate (e.g. anonymousplanet.org → anonymousplanet.net).
