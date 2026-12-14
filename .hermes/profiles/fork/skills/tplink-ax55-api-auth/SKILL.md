---
name: tplink-ax55-api-auth
description: "Use when driving the TP-Link AX55 router API or firmware."
---

# TP-Link AX55 API Authentication

Covers login, arbitrary admin API calls, settings backup, and firmware/cloud updates on
the Archer AX55 (hardware v1 at 192.168.0.1).

## Problem
The AX55 web UI uses RSA+AES encrypted login — plaintext POST/GET won't work. The browser vault_fill also fails with hash URLs on camofox tabs.

## Quick Login (use this)

Run the login script — it handles camofox startup, SSL patch, module import, RSA+AES login, and vault password retrieval automatically:

```python
import subprocess, json, sys
sys.path.insert(0, '/var/home/rainbow/.hermes/hermes-fork')

r = subprocess.run(
    ['python3', '/var/home/rainbow/.hermes/profiles/fork/scripts/router-login.py'],
    capture_output=True, text=True
)
result = json.loads(r.stdout)   # {"stok": "...", "tab_id": "...", "serviceAdapter": true}
stok = result['stok']
tab_id = result['tab_id']
# serviceAdapter (window._sa) is now available in the tab for API calls
```

Then make API calls via camofox evaluate on the same tab_id. Vault handle: `vault_8f686f61c712`.

## Manual Approach (if script fails)

Use a camofox API tab with `ignoreHTTPSErrors: true` (required for self-signed cert), import the router's own JS modules, and call the login function directly.

### Step 1: Patch camofox for SSL bypass
```
# Add ignoreHTTPSErrors: true to contextOptions in server.js (~line 1392)
# Restart camofox after patch
```

### Step 2: Create camofox API tab
```python
r = subprocess.run(['curl', '-s', '-X', 'POST', 'http://localhost:9377/tabs',
     '-H', 'Content-Type: application/json',
     '-d', json.dumps({"userId": "hermes", "sessionKey": "router-login", "url": "https://192.168.0.1/webpages/index.html"})], ...)
TAB = result['tabId']
```

### Step 3: Load the store modules
```javascript
// Wait ~5s after tab creation for page load
await import('/webpages/js/index-CsRkz4iz.js');  // main chunk
const m = await import('/webpages/js/update-store-BP3PGMSQ.js');
window._sa = m.s;   // serviceAdapter: {read, write, load, insert, remove, request}
window._EM = m.E;   // EncryptManager
window._RSA = m.R;  // RSA class
```

### Step 4: Login
```javascript
async function doLogin(password) {
  const authData = await window._sa.read('/login?form=auth');
  const keysData = await window._sa.read('/login?form=keys');
  const [authN, authE] = authData.key;
  window._EM.init('', authData.seq, authN, authE);
  const encPw = window._RSA.encrypt(password, ...keysData.password);
  return await window._sa.write('/login?form=login',
    {password: encPw, operation: 'login', confirm: true},
    {preventSuccess: true, preventError: true, withAesKey: true}
  );
  // Returns {stok: '...'} on success
}
```

### Step 5: Read vault password and call login
```python
from agent.vault_backends import backend_for_handle
pw = backend_for_handle('vault_HANDLE').resolve_password('vault_HANDLE')
# Pass pw to evaluate() as JSON string in JS expression
# Delete pw immediately after use
```

## Key Endpoints (via serviceAdapter after login)

- `/login?form=keys` — RSA public key (password encryption)
- `/login?form=auth` — RSA key + seq (session AES)
- `/admin/access_control?form=enable` — access control on/off
- `/admin/access_control?form=mode` — `{accessMode: 'black'|'white'}`
- `/admin/access_control?form=black_list` — load/insert/remove blocked devices
- `/admin/access_control?form=black_devices` — available devices to block
- `/admin/wireless?form=wireless_2g` — 2.4GHz settings
- `/admin/system?form=sysmode` — system mode

## Calling the API after login

Make API calls via `fetch()` inside the camofox tab, not direct curl. Example:

```javascript
// In a tab evaluate call after login:
const stok = "<stok>";
const r = await fetch(`/cgi-bin/luci/;stok=${stok}/admin/firmware?form=upgrade`, {
    method: 'POST',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: 'operation=read'
});
const data = await r.json(); // {success: true, data: {hardware_version, firmware_version, ...}}
```

The browser session's sysauth cookies are sent automatically. See ## Batch query pattern to do all queries before navigation kills `_sa`.

## Batch query pattern (avoid navigation race)

After login the SPA navigates immediately, destroying `_sa`. Do all queries in one `evaluate` call using `fetch()` with the stok directly (not `_sa`):

```python
batch_js = f'''(async () => {{
    const stok = {json.dumps(stok)};
    const reqs = [
        ['/admin/firmware?form=upgrade', 'operation=read'],
        ['/admin/system?form=sysmode', 'operation=read'],
    ];
    const out = {{}};
    for (const [form, body] of reqs) {{
        const url = `/cgi-bin/luci/;stok=${{stok}}${{form}}`;
        try {{
            const r = await fetch(url, {{method:'POST',
                headers:{{'Content-Type':'application/x-www-form-urlencoded'}},body}});
            out[form] = await r.json();
        }} catch(e) {{ out[form] = {{err:String(e)}}; }}
    }}
    return JSON.stringify(out);
}})()'''
```

## Known working endpoints (via fetch in-tab)

- `/admin/firmware?form=upgrade` — `{hardware_version, firmware_version, model, ...}`
- `/admin/system?form=sysmode` — `{mode: 'router', support: 'yes'}`
- `/admin/wireless?form=wireless_2g` — 2.4GHz config
- `/login?form=get_deviceInfo` — `{model}` (no auth needed, GET or POST)

## Known NOT working from curl (errorcode: timeout = session mismatch)

- `/admin/status?form=device_info` — "no such callback"
- `/admin/status?form=wan` — "no such callback"
- Direct curl to /admin/* always returns timeout even with Cookie header

## Automated update workflow (use this first)

`~/.hermes/profiles/fork/scripts/router-firmware-update.py` runs the whole
update end to end and is the preferred entry point — do not hand-roll the
sequence. It starts camofox, unblocks TP-Link in Technitium, backs up the
config, flashes if a newer build exists, re-blocks TP-Link, then validates and
self-heals the DNS wiring. `--dry-run` does everything except flash and write
settings; `--json` emits `{updated, from, to, problems, healed, ok, log}`.
Exit 0 = healthy, 1 = needs attention. Cron `0933a4697ce0` runs it weekly.

Ordering rule the script encodes: **re-block TP-Link BEFORE running validation**,
because validation asserts the blocked steady state. Validating while the
temporary unblock is still active reports a false "TP-Link still resolving"
failure. Keep a re-block in a `finally` as the exception-path safety net: if the flash
throws midway, an un-reversed unblock silently leaves the router able to phone home to
TP-Link indefinitely. `allowed/delete` is idempotent, so running it twice is harmless.

**A green `--dry-run` does not validate the whole workflow — say so.** The dry run covers
login, both backups, version compare, the `finally` re-block, and DNS validation. It cannot
reach the flash branch (`cloud_upgrade` -> reboot -> re-login -> version confirm), which only
executes when a strictly newer build exists, nor the self-heal branch, which only executes when
the DNS wiring is actually broken. On a router already on the latest build with correct DNS,
both are dead code. Report them as untested rather than calling the automation end-to-end
verified; the cron run that first finds an update is the real test of the flash path. Do not
break working DNS to force the self-heal branch — the untested branch is the cheaper problem.

## Firmware upgrade, config backup, cloud-update endpoints

See `references/firmware-upgrade.md` for the full endpoint map, the binary config-backup
multipart recipe, and the upgrade sequence.

Always-on rules for this class of task:

- Read `firmware_version` AND `hardware_version` first — hardware revisions (e.g. v1 vs v4)
  sit on separate firmware tracks, so an unqualified "latest version" lookup returns the
  wrong track's build.
- `/admin/cloud_account?form=cloud_upgrade` with `operation=read` returns the release notes plus
  the irreversibility/compatibility notice. Read it and surface it before flashing: AX55
  1.5.x has no downgrade path. Capture a config backup first.
- `detect_upgrade_status` returning `percent:100` does NOT mean the firmware was written.
  Success means `firmware_version` changed and the router rebooted; percent-100 with an
  unchanged version and no reboot is a staged image only. Never report an upgrade done off
  the percent field.
- Probe liveness through the API, not ICMP — the AX55 can drop 100% of pings while serving
  HTTPS normally, so ping is useless for "did it reboot/upgrade" questions.
- Re-discover chunk hashes after any flash (`index-*.js`, `update-store-*.js` rotate per
  build); never carry a hardcoded hashed filename across firmware versions.

## Important Pitfalls

- **`_discover_chunks` fix**: `update-store-*.js` is a dynamic import — it never appears in `document.querySelectorAll('script[src]')`. The function now fetches the index chunk source via `fetch()` and extracts the store chunk name with `CHUNK_STORE_RE.search()`. The old DOM-polling approach always timed out.
- **Chunk regex must allow hyphens/underscores**: After firmware 1.5.14 the chunk name became `update-store-6UAD_S-m.js` — the regex `[A-Za-z0-9]+` missed it. Fixed to `[A-Za-z0-9_\-]+` in `router-login.py` line 40.
- **Retry `router-login.py` once before giving up**: camofox intermittently returns `HTTP 500: page.evaluate: undefined` on a first login against a freshly started browser; the immediate retry succeeds. A single-shot call turns a transient blip into a failed run.
- **`save_upgrade` is for local file upload only** — it is not the commit step for a cloud update. The cloud path is `/admin/cloud_account?form=cloud_upgrade` with `operation=upgrade`, which downloads *and* flashes on its own. There is no separate commit call to chase.
- **Technitium allow-list API**: add = `allowed/add`, delete = `allowed/delete` (NOT `allowed/remove` — that's a 404 in v15.6). The 404 returns an empty body with curl rc=0, so a wrong endpoint looks like success; verify removals by re-reading `allowed/list` rather than trusting the response.
- **Technitium custom blocks target subdomains, not apexes**: `microsoft.com`/`apple.com` resolving is expected — the block list holds entries like `telemetry.microsoft.com`. Do not treat an apex resolving as a broken blocklist.
- **API requires browser-origin fetch**: Direct curl calls to `/cgi-bin/luci/;stok=.../admin/*` return `{"errorcode":"timeout"}` even with the correct cookie. Calls must be made via `fetch()` inside the camofox tab (same origin). Use the batch JS pattern in ## Calling the API after login.
- **sysauth cookie**: After login, the router sets `sysauth` and `sysauth_http` cookies. These are required for all /admin/* API calls and are automatically included when using fetch() inside the tab.
- **Access control blacklist blocks ALL traffic** (LAN + internet), not just internet. Not suitable for printer isolation if LAN printing is needed.
- The `ignoreHTTPSErrors` patch must be reverted after use (security).
- Vault password must be injected via JSON in POST body (not subprocess argv).
- The camofox tab must load `index-CsRkz4iz.js` before importing `update-store-BP3PGMSQ.js` or the Pinia store won't initialize.
- Module imports take ~3-5 seconds to complete.
- camofox `evaluate` cannot return a TypedArray/Blob across the Xray boundary ("Accessing
  TypedArray data over Xrays is slow, and forbidden"). For binary downloads, convert inside
  the page — `FileReader` -> `readAsDataURL` -> return the base64 string — then decode in
  Python. Do not attempt array iteration on the buffer.

## Access Control Format

Blacklist entry format:
```json
{"name": "DeviceName", "deviceType": "Printer", "mac": "D4-4B-5E-FF-19-3B",
 "ipaddr": "192.168.0.99", "host": "NON_HOST", "conn_type": "wired", "key": ""}
```
MAC format: `XX-XX-XX-XX-XX-XX` (dashes, not colons).

## browser_vault_fill Bug (fixed in hermes-fork)

`browser_vault_fill` was failing with "Could not determine the current page origin" because `_eval_js()` in `browser_vault_tool.py` looked up the supervisor with the raw task_id instead of the resolved session key. Fix: use `SUPERVISOR_REGISTRY.get(_last_session_key(task_id))` in both `_eval_js` and `_ensure_supervisor`. Applied to `/var/home/rainbow/.hermes/hermes-fork/tools/browser_vault_tool.py` — takes effect next session.
