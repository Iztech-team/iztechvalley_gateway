import frappe
import requests

from iztechvalley_gateway.auth.tenant_auth import tenant_auth_headers


def sync_to_front_door(doc, action, old_email=None):
    """Helper function to sync user changes to Front Door"""
    print(f"=== sync_to_front_door called with action: {action} for {doc.name} ===", flush=True)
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


def before_delete_user(doc, method):
    """Called before a User is deleted"""
    sync_to_front_door(doc, "delete")

def on_trash_user(doc, method):
    """Called when a User is deleted (trashed)"""
    print(f"=== on_trash_user called for {doc.name} on {frappe.local.site} ===", flush=True)
    sync_to_front_door(doc, "delete")

def validate_user(doc, method):
    """Called when a user is being validated (including before delete)"""
    # Check if the user is being deleted
    if doc.flags.ignore_permissions:
        # User is being deleted
        sync_to_front_door(doc, "delete")