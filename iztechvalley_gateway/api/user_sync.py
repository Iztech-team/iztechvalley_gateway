import frappe

from iztechvalley_gateway.auth.tenant_auth import require_tenant_secret


@frappe.whitelist(allow_guest=True)
def sync_user_from_tenant(user_data, tenant_domain):
    """Receive user data from tenant and sync (add/update/delete/rename) on Front Door."""

    # FIRST, before anything else. Everything below runs as Administrator and the
    # delete branch destroys a user permanently, so this must not be reachable by
    # naming a tenant domain -- a public hostname is not a credential.
    require_tenant_secret()

    # Set user to Administrator to bypass permissions
    frappe.set_user("Administrator")

    # Everything below writes User / User Tenant Access rows on a tenant's behalf, and
    # those writes fire this app's own User hooks. Without this flag each one POSTs
    # straight back here — see sync_to_front_door in hooks_backup/user_hooks.py.
    frappe.flags.in_tenant_user_sync = True

    # Clean tenant_domain (remove port if exists)
    tenant_domain = tenant_domain.split(":")[0].strip().lower()
    action = user_data.get("action", "insert")
    email = user_data.get("email")
    first_name = user_data.get("first_name", "")
    last_name = user_data.get("last_name", "")
    enabled = user_data.get("enabled", 1)
    
    # Verify tenant is valid (check if domain exists in Tenant Site)
    tenant_site = frappe.db.get_value("Tenant Site", {"domain": tenant_domain}, "name")
    if not tenant_site:
        return {"status": "error", "message": f"Unknown tenant: {tenant_domain}"}
    
    if not email:
        return {"status": "error", "message": "Email is required"}
    
    # =================================================================
    # DELETE ACTION - Remove user access only, not the entire user
    # =================================================================
    if action == "delete":
        # Delete only the access record for this specific user and tenant site
        frappe.db.delete("User Tenant Access", {"user": email, "tenant_site": tenant_site})
        frappe.db.commit()
        
        # Check if user still has access to any other tenant sites
        remaining_access = frappe.db.count("User Tenant Access", {"user": email})
        
        if remaining_access == 0:
            # No remaining access - delete the user completely
            if frappe.db.exists("User", email):
                frappe.delete_doc("User", email, force=True)
                frappe.db.commit()
            return {"status": "success", "message": f"User {email} deleted from Front Door (no remaining access)"}
        else:
            # User still has access to other sites - keep the user
            return {"status": "success", "message": f"Access removed for {email} on {tenant_site}. User still has access to {remaining_access} other site(s)"}
    
    # =================================================================
    # RENAME ACTION - a login email was corrected on ONE tenant
    # =================================================================
    # Deliberately NOT a rename of the Front Door's own User record. Renaming here
    # would drag every access row with it, including rows for other sites that still
    # know this person by the old address and were never asked to change.
    if action == "rename":
        old_email = user_data.get("old_email")
        if not old_email:
            return {"status": "error", "message": "old_email is required for a rename"}
        if old_email == email:
            return {"status": "success", "message": f"No change for {email}"}

        # The new identity has to exist before anything can point at it.
        if not frappe.db.exists("User", email):
            frappe.get_doc({
                "doctype": "User",
                "email": email,
                "first_name": first_name,
                "last_name": last_name,
                "send_welcome_email": 0,
                "enabled": enabled
            }).insert(ignore_permissions=True)
            frappe.db.commit()

        # Move ONLY this tenant's access across.
        frappe.db.delete("User Tenant Access", {"user": old_email, "tenant_site": tenant_site})
        if not frappe.db.exists("User Tenant Access", {"user": email, "tenant_site": tenant_site}):
            from frappe.client import insert
            insert({
                "doctype": "User Tenant Access",
                "user": email,
                "tenant_site": tenant_site
            })
        frappe.db.commit()

        # Same rule the delete branch uses: an identity with access to nothing is not
        # an identity the Front Door needs to keep.
        remaining_access = frappe.db.count("User Tenant Access", {"user": old_email})
        if remaining_access == 0:
            if frappe.db.exists("User", old_email):
                frappe.delete_doc("User", old_email, force=True)
                frappe.db.commit()
            return {"status": "success", "message": f"Renamed {old_email} -> {email} on {tenant_site} (old identity removed)"}

        return {"status": "success", "message": f"Renamed {old_email} -> {email} on {tenant_site}. {old_email} still has access to {remaining_access} other site(s)"}

    # =================================================================
    # INSERT or UPDATE ACTION - Create or update user
    # =================================================================
    if not frappe.db.exists("User", email):
        # Create new user
        user = frappe.get_doc({
            "doctype": "User",
            "email": email,
            "first_name": first_name,
            "last_name": last_name,
            "send_welcome_email": 0,
            "enabled": enabled
        })
        user.insert(ignore_permissions=True)
        frappe.db.commit()
    else:
        # Update existing user
        user = frappe.get_doc("User", email)
        user.first_name = first_name
        user.last_name = last_name
        user.enabled = enabled
        user.save(ignore_permissions=True)
        frappe.db.commit()
    
    # Grant or update access - add User Tenant Access if not exists
    if not frappe.db.exists("User Tenant Access", {"user": email, "tenant_site": tenant_site}):
        from frappe.client import insert
        insert({
            "doctype": "User Tenant Access",
            "user": email,
            "tenant_site": tenant_site
        })
        frappe.db.commit()
    
    return {"status": "success", "message": f"User {email} synced (action: {action})"}