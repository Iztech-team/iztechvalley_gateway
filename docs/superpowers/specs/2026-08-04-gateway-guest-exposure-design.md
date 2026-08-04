# Closing the gateway's unauthenticated exposure — design

**Date:** 2026-08-04
**App:** `iztechvalley_gateway`
**Trigger:** the 2026-08-02 prod intrusion, and the audit that followed it.

---

## 1. The problem

The gateway exposes exactly three `allow_guest=True` methods. All three are reachable by
anyone on the internet who knows a public hostname.

| Method | Called by | Needs to stay open? |
|---|---|---|
| `api.user_sync.sync_user_from_tenant` | our own tenant-side `User` hooks, server-to-server | **no** |
| `api.tenant_picker.validate_sso_token` | our own tenant-side `/sso_login` page, server-to-server | **no** |
| `api.tenant_picker.verify_user_credentials` | **every POS till** and the proxy | **yes** |

`sync_user_from_tenant` is the serious one. It is CSRF-exempt, its first statement is
`frappe.set_user("Administrator")`, and its only gate is naming a valid tenant *domain* — a
public hostname, not a secret. An anonymous caller can therefore create, rename, disable and
**permanently delete** any `User` on the Front Door. This was filed as F-01 during the
staff-email-rename review and confirmed against the live endpoints.

`verify_user_credentials` tries one password against **every** shop in a single call and has no
rate limit. Frappe's own brute-force tracker keys on `frappe.local.request_ip`, so attempts
routed through this endpoint arrive at each shop wearing the *master's* IP — the attacker's own
address is never counted. It also writes every successful login's username into the Error Log.

`validate_sso_token` echoes the token's whole `allowed_sites` list back in its failure message.

Separately, `auth/sso.py` is dead code (its `before_app_request` hook is commented out, and its
`validate_sso_token()` reads `token` before assigning it) that still opens `/tmp/sso_debug.log`
at **import** time and writes SSO tokens and the site's `sso_secret` into it.

## 2. Scope

**In scope**

1. Authenticate the two server-to-server endpoints with a shared secret.
2. Rate-limit `verify_user_credentials` and stop the two information leaks.
3. Delete the dead code and two inert declarations.

**Explicitly out of scope**

- **Disabling password login on the master.** Proposed and rejected by the owner on
  2026-08-04: they need to keep signing into `barakat.iztech.net` as Administrator with a
  name and password. Everything in this spec therefore assumes the master's `/api/method/login`
  stays open to the internet.
- **Requiring a secret on `verify_user_credentials`.** It is compiled into every shipped POS
  binary; enforcing a secret there needs a coordinated POS build + release to every till before
  the master can turn it on. Rate limiting gets most of the benefit with none of that risk.
- **Signing SSO Tokens.** Master Administrator can still insert an `SSO Token` row and walk
  into any tenant without a password. That is a real weakness, it is why master access is an
  estate-wide compromise, and it is a separate piece of work.

## 3. Design

### 3.1 Tenant → master authentication

Both callers and both callees are the same app on the same bench, so a single bench-wide shared
secret is sufficient and needs no new transport.

**Config.** One key in `sites/common_site_config.json`:

```json
{ "gateway_shared_secret": "<48 bytes, url-safe base64>" }
```

`common_site_config.json` is merged into `frappe.conf` for every site on the bench, so the
master and every tenant read the same value with no per-site setup. Each bench (prod, test,
local QA docker) gets its **own independently generated** secret — they never talk to each
other.

**New module — `iztechvalley_gateway/auth/tenant_auth.py`.** Three functions, no state:

- `get_shared_secret()` → `frappe.conf.get("gateway_shared_secret")`
- `require_tenant_secret()` → reads the `X-Gateway-Secret` request header, compares it to the
  configured value with `hmac.compare_digest`, and raises `frappe.PermissionError` if the
  header is absent, the config is unset, or they differ.
- `tenant_auth_headers()` → `{"X-Gateway-Secret": <secret>}` for the calling side.

A header rather than a body field: it keeps the secret out of `frappe.form_dict`, which Frappe
serialises into Error Log tracebacks, and out of nginx access logs, which record the URL but
not request headers.

**Enforcement.** `require_tenant_secret()` becomes the first statement of both
`sync_user_from_tenant` and `validate_sso_token` — before `frappe.set_user("Administrator")`,
before any DB read. Both keep `allow_guest=True`: the tenant's server-side call carries no
Frappe session, so the secret replaces the session rather than supplementing it. The existing
`csrf_exempted_paths` entry stays and is now safe.

**Callers.** `hooks_backup/user_hooks.py::sync_to_front_door` and `www/sso_login.py::get_context`
add `**tenant_auth_headers()` to their existing `requests.post(...)` headers.

**Fail-closed.** If `gateway_shared_secret` is unset, `require_tenant_secret()` raises. A
misconfigured bench loses user-sync and SSO login loudly rather than staying silently open.
This makes config ordering load-bearing — see §5.

**Deliberate limitation.** One secret for the whole bench means any tenant can impersonate any
other tenant in a sync call. Per-tenant secrets would be stronger, but every tenant on a bench
already shares one filesystem, one MariaDB user and one Redis, so a per-tenant secret would not
be a real boundary. Documented rather than solved.

### 3.2 Rate limit and information leaks

**Rate limit.** `verify_user_credentials` gets:

```python
@frappe.whitelist(allow_guest=True)
@rate_limit(key="usr", limit=10, seconds=60)
def verify_user_credentials(usr, pwd): ...
```

`frappe.rate_limiter.rate_limit` builds its identity as `f"{request_ip}:{form_dict[key]}"`, so
the bucket is per **(source IP, username)** pair and per endpoint.

Chosen numbers, and why they do not break shops:

- A POS login costs at most **2** calls (`auth-service.ts` mints a fresh token and retries once).
- Tills in one shop sit behind one NAT address but log in as *different* cashiers, so they land
  in different buckets. Two tills sharing one cashier account cost 4 calls a minute.
- All AP logins arrive from the proxy's address, again split per username.
- 10 per minute mirrors the shops' own `allow_consecutive_login_attempts=10` /
  `allow_login_after_fail=60`, so the master can no longer push a shop past its own threshold
  and lock the master's IP out of it.

**Leak 1.** Delete `frappe.log_error(f"Login successful for {usr} on {site['domain']}", ...)`.
It writes a username into the Error Log on every single successful login. The failure log is
about tenant reachability, carries no user data, and stays.

**Leak 2.** `validate_sso_token`'s wrong-site message becomes a flat
`"Token not valid for this site."` — no `allowed_sites`, no resolved site name.

### 3.3 Dead code

- **Delete `iztechvalley_gateway/auth/sso.py`.** Nothing imports it (`auth/__init__.py` is
  empty and its hook is commented out), and it writes tokens and the site secret to
  `/tmp/sso_debug.log` on import.
- **Delete `system_settings = {"allow_guest_to_access_user_api": 1}` from `hooks.py`.** No such
  field exists in Frappe v16 — a grep across `apps/` finds it only in this file, and no row for
  it exists in `tabSingles` on any site. It is inert, and it reads as a deliberate loosening of
  guest access that was never actually applied.
- **Fix `auth/session.py`'s single-site redirect.** It calls
  `tenant_picker.generate_sso_token`, which does not exist (the real function is
  `_create_sso_token`), and builds `/sso_login?sso_token=…` while `www/sso_login.py` reads
  `token`. Both are wrong, so a master user with exactly one accessible tenant site currently
  gets an `AttributeError` at login. Today no such user exists — Administrator and
  `osama.tbaileh` both see all four tenants — so this is a latent crash, fixed here because
  §3.3 is already editing this module.

## 4. What this does not fix

Stated plainly so nobody reads this spec as "the gateway is now safe":

- Master Administrator can still mint an `SSO Token` and log into any tenant with no password.
- The master's `/api/method/login` stays open to the internet, at the owner's instruction. It is
  how the 2026-08-02 intrusion happened.
- `verify_user_credentials` is still an unauthenticated oracle. It is rate-limited, not closed.
- Session expiry stays at `8760:00` (365 days) on four of five prod sites, at the owner's
  instruction, so a stolen `sid` remains usable for a year.

## 5. Rollout

Order matters because §3.1 is fail-closed. On **each** bench, config first, code second.

1. Generate a secret: `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
2. `bench set-config -g gateway_shared_secret '<value>'` (writes `common_site_config.json`).
3. `bench restart` — `frappe.conf` is cached per worker process.
4. Confirm every site reads it back before shipping any code.
5. Deploy the app, `bench restart` again.

**Test EC2 auto-deploys via CodeDeploy on a push to `test`**, so its config must be in place
*before* the push, not after. Prod is a manual pull and can be sequenced directly.

The **local QA docker environment** runs the same app and will break the moment this ships. It
needs the same two commands inside its container; this is called out in the handoff so QA is not
left debugging a dead sync.

## 6. Testing

- Unit tests for `tenant_auth`: correct secret passes; wrong, absent and unset-config all raise
  `PermissionError`; the comparison uses `hmac.compare_digest`.
- Against a live bench, unauthenticated `sync_user_from_tenant` and `validate_sso_token` must
  return `403` where they previously returned `200`.
- With the header, a real staff-email change on a tenant must still reach the master (the same
  end-to-end check that proved the rename work: tenant `Employee.user_id` moves, master
  `User Tenant Access` follows, no duplicate identity left behind).
- A real `/sso_login` redemption must still produce a session.
- `verify_user_credentials` must still return sites and a token for good credentials, and must
  return `RateLimitExceededError` on the 11th call in a minute for one (IP, username).

## 7. Risks

| Risk | Mitigation |
|---|---|
| Config lands after code → user-sync and SSO login break estate-wide | Config is step 1 of the runbook on every bench; verified read-back before any push |
| CodeDeploy ships to test the instant `test` is pushed | Test's config is written before the push, not after |
| Local QA environment breaks silently | Explicitly handed off with the two commands |
| Rate limit too tight for a busy shop | Buckets are per (IP, username); a login costs ≤2 of 10 per minute |
| `bench setup nginx` wipes the change | Not applicable — nothing here touches nginx, which is exactly why the WAF tripwire approach was rejected |
