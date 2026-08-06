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


def resolve_gateway_user(usr):
    """Map whatever the user typed (email OR username) to a gateway User id.

    The tenants accept either form at /api/method/login, but LoginManager and
    User Tenant Access are both keyed by the User id (email). Without this step a
    user who types their username authenticates fine and then has no session.
    Returns None when the account was never synced here by user_sync.
    """
    if frappe.db.exists("User", usr):
        return usr
    return frappe.db.get_value("User", {"username": usr}, "name")


@frappe.whitelist(allow_guest=True)
@rate_limit(key="usr", limit=10, seconds=60)
def verify_user_credentials(usr, pwd):
    """Prove the credentials against the tenants, then open a gateway session.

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

    Gateway User records carry no password -- user_sync.py creates them without one --
    so authentication happens on the FIRST tenant that accepts the credentials; the
    loop stops there. Replaying the password at every remaining site only widened the
    exposure without adding information.

    No token is minted here. Tokens are issued per pick by issue_token_for_site(),
    scoped to a single site. A shared token was consumed by whichever site the user
    opened first, which locked them out of the rest until they logged in again.

    Returns the user's accessible sites (possibly empty). The caller decides where
    to go: one site -> straight there, several -> /site-picker.
    """
    import requests
    from frappe.auth import LoginManager

    scheme = frappe.conf.get("gateway_scheme", "https")
    authenticated = False

    for site in frappe.get_all("Tenant Site", filters={"is_active": 1}, fields=["domain"]):
        try:
            response = requests.post(
                f"{scheme}://{site['domain']}/api/method/login",
                data={"usr": usr, "pwd": pwd},
                timeout=5,
                headers={"Accept": "application/json"},
            )
            if response.status_code == 200 and response.json().get("message") == "Logged In":
                authenticated = True
                break
        except Exception as e:
            # Reachability of the tenant, not who was trying to sign in.
            frappe.log_error(f"Failed to check tenant {site['domain']}: {str(e)}", "SSO Login")
            continue

    if not authenticated:
        return []

    user_id = resolve_gateway_user(usr)
    if not user_id:
        # Credentials are valid on a tenant but the account never reached the gateway.
        # Same empty reply as a bad password: the response must not reveal the difference.
        return []

    # on_session_creation is OUR front-door hook and it writes a redirect into
    # frappe.local.response, which would overwrite this method's JSON reply. The
    # caller navigates using the list returned below, so the hook stands down here.
    frappe.local.flags.izv_api_login = True
    LoginManager().login_as(user_id)

    # Read AFTER the session exists -- get_my_tenant_sites keys off frappe.session.user.
    return get_my_tenant_sites()


@frappe.whitelist()
def issue_token_for_site(tenant_site):
    """Mint a fresh one-time token for ONE site, off the caller's gateway session.

    Called on every pick, which is what lets a user with several sites enter each of
    them in turn without retyping anything. Access is re-checked here instead of
    being trusted from a list baked into an earlier token, so revoking access takes
    effect immediately rather than at the end of the token's five minutes.

    tenant_site: the Tenant Site name, not the domain.
    """
    user = frappe.session.user

    if user == "Guest":
        frappe.throw("Authentication required", frappe.AuthenticationError)

    site = frappe.db.get_value(
        "Tenant Site",
        {"name": tenant_site, "is_active": 1},
        ["name", "domain"],
        as_dict=True,
    )

    if not site:
        frappe.throw("Unknown or inactive site", frappe.DoesNotExistError)

    if user != "Administrator" and not frappe.db.exists(
        "User Tenant Access", {"user": user, "tenant_site": site.name}
    ):
        frappe.throw("No access to this site", frappe.PermissionError)

    return {"token": _create_sso_token(user, [site.name]), "domain": site.domain}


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
