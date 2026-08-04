"""Shared-secret authentication for the tenant -> Front Door calls.

Two of this app's three `allow_guest` endpoints -- `sync_user_from_tenant` and
`validate_sso_token` -- are never called by a browser, by the POS, or by the proxy.
They are called by this same app running on a *tenant* site, server to server, on the
same bench. Until 2026-08-04 their only gate was naming a valid tenant *domain*, which
is a public hostname rather than a secret, and `sync_user_from_tenant` then ran as
Administrator -- so anyone on the internet could create, rename, disable or permanently
delete any user on the Front Door.

The secret lives in `common_site_config.json`, which Frappe merges into `frappe.conf`
for every site on the bench, so the master and every tenant read one value with no
per-site setup. Each bench (prod, test, local QA docker) generates its own; they never
talk to each other.

Three decisions worth keeping:

- It travels as a **header**, not a form field. `frappe.form_dict` gets serialised into
  Error Log tracebacks, and nginx records the URL of every request; neither one records
  request headers.
- `require_tenant_secret` gives the *same* refusal whether the header was wrong, absent,
  or the bench was never configured at all. Distinguishing those would tell a caller
  whether the door is even locked.
- It deliberately logs nothing on rejection. This endpoint is unauthenticated, so an
  Error Log row per refused call would hand an attacker a log-flood primitive. To
  diagnose a legitimate failure, read the config -- it is one command.

One tenant can still impersonate another, because the whole bench shares one secret.
That is accepted: every site on a bench already shares a filesystem, a MariaDB user and
a Redis, so a per-tenant secret would not be a real boundary.
"""

import hmac

import frappe
from frappe import _

SECRET_CONFIG_KEY = "gateway_shared_secret"
SECRET_HEADER = "X-Gateway-Secret"


def get_shared_secret():
    """Return this bench's shared secret, or None when it is not configured."""
    return frappe.conf.get(SECRET_CONFIG_KEY) or None


def tenant_auth_headers():
    """Return the headers a tenant attaches to a call it makes to the Front Door.

    Returns an empty dict when the bench has no secret rather than raising. These
    callers sit inside `User` document hooks, so throwing here would stop a shop from
    creating a staff member because of a *master*-side misconfiguration. The Front Door
    refuses the call instead, and the caller's own error handling records it.
    """
    secret = get_shared_secret()
    return {SECRET_HEADER: secret} if secret else {}


def require_tenant_secret():
    """Reject the request unless it carries this bench's shared secret.

    Call this FIRST in a guest endpoint -- before `frappe.set_user`, before any database
    read, before the request body is trusted for anything.
    """
    expected = get_shared_secret()

    presented = ""
    if frappe.request:
        presented = frappe.get_request_header(SECRET_HEADER) or ""

    if not expected:
        frappe.throw(_("Not permitted"), frappe.PermissionError)

    # compare_digest refuses a non-ASCII str outright, and a caller controls this
    # value, so compare bytes rather than risking a TypeError on hostile input.
    if not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
        frappe.throw(_("Not permitted"), frappe.PermissionError)
