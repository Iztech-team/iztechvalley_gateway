import frappe
import requests

from iztechvalley_gateway.auth.tenant_auth import tenant_auth_headers


def sync_to_front_door(doc, action, old_email=None):
    """Helper function to sync user changes to Front Door"""
    # (A debug print used to sit here. It ran BEFORE the guards below, so it announced
    # a "delete" even for calls that were then suppressed -- which is exactly how the
    # spurious-delete bug stayed invisible for months. The frappe.log_error at the end
    # records what actually happened.)

    # Never bounce back a write the Front Door itself just made on a tenant's behalf.
    # sync_user_from_tenant writes User and User Tenant Access rows, which fire these
    # same hooks; without this the master POSTs every one of them straight back to
    # itself, where it is rejected as an unknown tenant and logged as an error for a
    # write that was already correct.
    if frappe.flags.get("in_tenant_user_sync"):
        return

    # Only sync from tenant sites, not from Front Door itself
    if frappe.local.site == "login.iztechvalley.local":
        return

    # Don't sync system users
    if doc.name in ["Administrator", "Guest"]:
        return

    user_data = {
        "email": doc.name,
        "first_name": doc.first_name,
        "last_name": doc.last_name,
        "enabled": doc.enabled,
        "action": action  # "insert", "delete", "update", "rename"
    }
    # On a rename `doc.name` is already the NEW address, so the old one has to travel
    # with it — it is the only way the Front Door can find the row to move.
    if old_email:
        user_data["old_email"] = old_email

    tenant_domain = frappe.local.site
    
    try:
        front_door_domain = frappe.get_site_config().get("front_door_domain", "login.iztechvalley.local")
        scheme = frappe.conf.get("gateway_scheme", "https")
        front_door_url = f"{scheme}://{front_door_domain}/api/method/iztechvalley_gateway.api.user_sync.sync_user_from_tenant"
        response = requests.post(
            front_door_url,
            json={"user_data": user_data, "tenant_domain": tenant_domain},
            timeout=5,
            headers={"Content-Type": "application/json", **tenant_auth_headers()}
        )
        frappe.log_error(f"User sync ({action}) to Front Door: {response.status_code} - {response.text[:200]}", "User Sync")
    except Exception as e:
        frappe.log_error(f"Failed to sync user {doc.name} ({action}): {str(e)}", "User Sync")


def after_insert_user(doc, method):
    """Called after a User is inserted"""
    sync_to_front_door(doc, "insert")


def on_update_user(doc, method):
    """Called when a User is updated"""
    sync_to_front_door(doc, "update")


def after_rename_user(doc, method, old_name, new_name, merge=False):
    """Called after a User is renamed — i.e. a login email was corrected.

    This hook is REQUIRED for a rename to reach the Front Door at all. rename_doc
    runs `after_rename` and nothing else — it never fires `on_update`
    (frappe/model/rename_doc.py) — so without this the master would keep listing the
    old address forever while the tenant had already moved on.

    `method` is NOT optional and must stay second, even though nothing here uses it.
    Frappe dispatches every doc_events handler through Document.hook as
    `f(self, method, *args)`, so an `after_rename` handler is called with five
    positional arguments: (doc, method, old, new, merge). Declaring it without
    `method` raised `TypeError: takes from 3 to 4 positional arguments but 5 were
    given` INSIDE rename_doc, which failed the whole rename — so correcting a login
    email was refused outright until this was fixed. The other handlers in this file
    take `(doc, method)` for the same reason.

    A merge is not a rename: it folds two accounts into one, the proxy never asks
    for it, and reporting it as a rename would tell the Front Door to move access
    that belongs to somebody else.
    """
    if merge:
        return
    sync_to_front_door(doc, "rename", old_email=old_name)


def on_trash_user(doc, method):
    """Called when a User is deleted. The ONLY delete hook — see the note below."""
    sync_to_front_door(doc, "delete")


# ── Two handlers used to live here, and both were wrong. Do not bring them back. ──
#
# `before_delete_user` never ran. `before_delete` is not a hook Frappe fires:
# `grep -rn 'run_method(.before_delete' apps/frappe/frappe/` finds nothing, while
# `on_trash` is dispatched at frappe/model/delete_doc.py:165. It was inert from the
# day it was written.
#
# `validate_user` was worse. It read "if doc.flags.ignore_permissions: sync
# delete", on the theory that a privileged save meant a deletion. Both halves are
# false. Frappe's delete path runs before_reload, on_trash, on_change, after_delete
# and NEVER validate, so it could not catch the case it was written for. And
# `validate` runs on every save AND every insert (document.py run_before_save_methods),
# while `ignore_permissions` is set by virtually all server-side saves — the proxy
# uses save(ignore_permissions=True) throughout. So every staff edit told the Front
# Door to DELETE that person, and the on_update sync a moment later re-created them;
# every staff *creation* sent delete → insert → update. It self-healed only while the
# follow-up call succeeded. When it didn't, the person silently vanished from the
# site picker, and meanwhile the master's Deleted Document table filled with phantom
# deletions that obstructed the 2026-08-02 breach investigation.
#
# Both arrived in d11edfa (2026-05-17) as debugging attempts; that commit's own
# message registers only "after_insert, on_update, on_trash".
#
# test_user_hooks.py asserts the resulting contract directly.