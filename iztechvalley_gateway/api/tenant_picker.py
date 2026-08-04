import frappe
import secrets
from frappe.rate_limiter import rate_limit
from frappe.utils import now_datetime, add_to_date

from iztechvalley_gateway.auth.tenant_auth import require_tenant_secret


@frappe.whitelist()
def get_my_tenant_sites():
    user = frappe.session.user

    if user == "Guest":
        frappe.throw("Authentication required", frappe.AuthenticationError)

    if user == "Administrator":
        return frappe.get_all(
            "Tenant Site",
            filters={"is_active": 1},
            fields=["name", "site_name", "domain"],
            order_by="site_name asc",
        )

    access_records = frappe.get_all(
        "User Tenant Access",
        filters={"user": user},
        fields=["tenant_site"],
    )

    if not access_records:
        return []

    site_names = [r.tenant_site for r in access_records]

    return frappe.get_all(
        "Tenant Site",
        filters={
            "name": ("in", site_names),
            "is_active": 1,
        },
        fields=["name", "site_name", "domain"],
        order_by="site_name asc",
    )


def _create_sso_token(usr, site_names):
    """Create a one-time SSO token valid for 5 minutes."""
    token = secrets.token_urlsafe(32)
    expires = add_to_date(now_datetime(), minutes=5)
    
    frappe.get_doc({
        "doctype": "SSO Token",
        "token": token,
        "user": usr,
        "allowed_sites": "\n".join(site_names),
        "expires_at": expires,
        "used": 0
    }).insert(ignore_permissions=True)
    frappe.db.commit()
    
    return token


@frappe.whitelist(allow_guest=True)
@rate_limit(key="usr", limit=10, seconds=60)
def verify_user_credentials(usr, pwd):
    """Verify user credentials against all tenants and return accessible sites with token.

    This has to stay reachable without a session -- it is the login endpoint, baked into
    every shipped POS binary and called by the proxy for the Admin Panel. So it is
    rate-limited instead of closed.

    The rate limit buckets on (source IP, username), which is why it does not hurt a
    busy shop: tills sit behind one NAT address but sign in as *different* cashiers, so
    they land in different buckets, and a single login costs at most two calls. Ten a
    minute mirrors each shop's own allow_consecutive_login_attempts, so this endpoint
    can no longer push a shop past its own lockout -- every attempt routed through here
    arrives at the shop wearing the *master's* IP, which is what made it a way to
    launder brute force in the first place.
    """
    import requests

    # Get all active tenant sites
    all_sites = frappe.get_all("Tenant Site", filters={"is_active": 1}, fields=["name", "site_name", "domain"])
    
    accessible_site_names = []
    
    for site in all_sites:
        try:
            # Try to login to this tenant
            scheme = frappe.conf.get("gateway_scheme", "https")
            login_url = f"{scheme}://{site['domain']}/api/method/login"
            response = requests.post(
                login_url, 
                data={"usr": usr, "pwd": pwd}, 
                timeout=5,
                headers={"Accept": "application/json"}
            )
            
            if response.status_code == 200:
                data = response.json()
                if data.get("message") == "Logged In":
                    accessible_site_names.append(site["name"])
        except Exception as e:
            # Reachability of the tenant, not who was trying to sign in. A success used
            # to be logged here too, which wrote a username into the Error Log on every
            # single login.
            frappe.log_error(f"Failed to check tenant {site['domain']}: {str(e)}", "SSO Login")
    
    if not accessible_site_names:
        return []
    
    # Create a single token for all accessible sites
    token = _create_sso_token(usr, accessible_site_names)
    
    # Return sites with token
    result = []
    for site in all_sites:
        if site["name"] in accessible_site_names:
            result.append({
                "name": site["name"],
                "site_name": site["site_name"],
                "domain": site["domain"],
                "sso_token": token
            })
    
    return result


@frappe.whitelist(allow_guest=True)
def validate_sso_token(token, tenant_site):
    """Called by a tenant's own /sso_login page to validate an SSO token.

    Server-to-server only -- the browser never reaches this, it reaches the tenant page
    that calls it -- so it carries the bench's shared secret. `allow_guest` stays
    because that call has no Frappe session; the secret replaces the session.
    """
    require_tenant_secret()

    record = frappe.db.get_value(
        "SSO Token",
        {"token": token, "used": 0},
        ["name", "user", "allowed_sites", "expires_at"],
        as_dict=True
    )
    
    if not record:
        return {"status": "error", "message": "Invalid or already-used token"}
    
    if now_datetime() > record.expires_at:
        frappe.db.set_value("SSO Token", record.name, "used", 1)
        frappe.db.commit()
        return {"status": "error", "message": "Token expired"}
    
    allowed = record.allowed_sites.split("\n")
    
    # Convert tenant_site (domain) to site_name
    tenant_site_name = frappe.db.get_value("Tenant Site", {"domain": tenant_site}, "name")
    
    if tenant_site_name not in allowed:
        # Deliberately does not name the sites the token IS good for.
        return {"status": "error", "message": "Token not valid for this site"}
    
    # One-time use - mark as used
    frappe.db.set_value("SSO Token", record.name, "used", 1)
    frappe.db.commit()
    
    return {"status": "success", "user": record.user}
