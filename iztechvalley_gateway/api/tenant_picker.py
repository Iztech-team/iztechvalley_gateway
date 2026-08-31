import frappe
import requests
import secrets
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import now_datetime, add_to_date
from frappe.utils.password import check_password

from iztechvalley_gateway.auth.tenant_auth import require_tenant_secret


class TenantsUnreachableError(frappe.ValidationError):
    """No tenant could be asked, so nothing is known about the credential.

    Its own status code on purpose: ValidationError defaults to 417, which every
    client reads as "you sent something wrong". This is the opposite -- the caller
    did nothing wrong and should try again.
    """

    http_status_code = 503


# What probing one tenant concluded about a credential.
ACCESSIBLE = "accessible"  # the tenant let this user in
REJECTED = "rejected"  # the tenant said no, definitively
LOCKED = "locked"  # the tenant is refusing everyone for a cooling-off period
UNREACHABLE = "unreachable"  # the tenant never gave an answer

TENANT_PROBE_TIMEOUT = 5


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

    Refusals are explained, not merged. Returning an empty list for every possible
    failure is what made the Admin Panel tell people "your email and password are
    correct" when nothing had checked them -- and made a tenant that was merely slow
    to wake up look like a permissions problem. Four distinct outcomes now:

        401  the credential is wrong (or the account does not exist)
        429  a shop is in its own post-brute-force cool-down -- wait a minute
        503  no shop could be asked, so nothing is known -- try again
        []   the credential is good and really does reach no shop  (proxy -> 403)
    """
    return _verify_user_credentials(usr, pwd)


def _verify_user_credentials(usr, pwd):
    """The logic, undecorated, so it is reachable from tests."""
    all_sites = frappe.get_all(
        "Tenant Site", filters={"is_active": 1}, fields=["name", "site_name", "domain"]
    )

    accessible_site_names = []
    any_unreachable = False
    any_locked = False

    for site in all_sites:
        verdict = _probe_tenant(site["domain"], usr, pwd)
        if verdict == ACCESSIBLE:
            accessible_site_names.append(site["name"])
        elif verdict == LOCKED:
            any_locked = True
        elif verdict == UNREACHABLE:
            any_unreachable = True

    if accessible_site_names:
        # The hot path, unchanged: one token covers every site the user may enter.
        token = _create_sso_token(usr, accessible_site_names)
        return [
            {
                "name": site["name"],
                "site_name": site["site_name"],
                "domain": site["domain"],
                "sso_token": token,
            }
            for site in all_sites
            if site["name"] in accessible_site_names
        ]

    # Nothing was accessible. Work out which of the three refusals this actually is,
    # rather than reporting the most flattering one.
    #
    # The master is asked only here, and only about the password. It is authoritative:
    # once it says the credential is wrong, no tenant being down can make that untrue,
    # and telling someone to "try again" would send them retrying a password that can
    # never work. This is also why the tenant loop above runs first and is untouched --
    # a user who exists on a tenant but not on the master keeps working exactly as
    # before, because a successful tenant login never reaches this branch at all.
    if _master_verdict(usr, pwd) is False:
        frappe.throw(_("Invalid login credentials"), frappe.AuthenticationError)

    if any_locked:
        # The shop stopped answering after too many wrong attempts (its own
        # allow_consecutive_login_attempts) and will resume by itself. Checked before
        # UNREACHABLE because it is the more specific and more actionable of the two,
        # and it is what QA hits every time they test a handful of bad passwords.
        frappe.throw(
            _("Too many sign-in attempts. Please wait a minute and try again."),
            frappe.RateLimitExceededError,
        )

    if any_unreachable:
        # A silent tenant might have been this user's only shop.
        frappe.throw(
            _("Could not reach any shop right now. Please try again."),
            TenantsUnreachableError,
        )

    return []


def _redact(e, pwd):
    """Exception text for the Error Log, with the password taken back out.

    The text comes from whatever library raised, so it is not ours to trust, and the
    Error Log is readable by far more people than the password is. Cheap insurance.
    """
    text = f"{type(e).__name__}: {e!s}"
    return text.replace(pwd, "***") if pwd else text


def _probe_tenant(domain, usr, pwd):
    """Ask one tenant whether it accepts this credential.

    Returns ACCESSIBLE, REJECTED, LOCKED, or UNREACHABLE. Only an explicit "Logged In"
    and an explicit 401 are conclusive about the credential; a SecurityException is the
    shop's own lockout; everything else -- a timeout, a 502 from a tenant that is still
    booting, a body that will not parse -- is UNREACHABLE. Guessing here is precisely
    what produced the wrong message, so the ambiguous cases are named ambiguous and the
    caller decides what to say.
    """
    scheme = frappe.conf.get("gateway_scheme", "https")
    login_url = f"{scheme}://{domain}/api/method/login"

    try:
        response = requests.post(
            login_url,
            data={"usr": usr, "pwd": pwd},
            timeout=TENANT_PROBE_TIMEOUT,
            headers={"Accept": "application/json"},
        )
    except Exception as e:
        # Reachability of the tenant, not who was trying to sign in. The arguments used
        # to be the wrong way round -- frappe.log_error takes (title, message) -- so the
        # traceback went in the title and was cut at 140 characters while the body just
        # said "SSO Login", which is why searching the Error Log by title found nothing.
        frappe.log_error(
            title=f"SSO Login: tenant {domain} unreachable"[:140],
            message=f"Probing {domain} failed: {_redact(e, pwd)}",
        )
        return UNREACHABLE

    if response.status_code == 401:
        # A wrong password is an ordinary event, not a fault. Logging it wrote a row per
        # attempt and buried the real tenant failures among thousands of them.
        return REJECTED

    if response.status_code != 200:
        if _is_lockout(response):
            return LOCKED
        frappe.log_error(
            title=f"SSO Login: tenant {domain} returned {response.status_code}"[:140],
            message=f"Probing {domain} returned HTTP {response.status_code}, which says nothing about the credential.",
        )
        return UNREACHABLE

    try:
        body = response.json()
    except Exception:
        return UNREACHABLE

    return ACCESSIBLE if body.get("message") == "Logged In" else UNREACHABLE


def _is_lockout(response):
    """Frappe's own brute-force lockout, which answers 500 rather than 401.

    Every shop enforces allow_consecutive_login_attempts, and because logins arrive
    here wearing the master's address, a burst of wrong passwords locks the endpoint
    for a cooling-off period. Reporting that as "could not reach your shop" sends
    someone hunting a network fault that does not exist; it clears itself in a minute.
    """
    try:
        body = response.json()
    except Exception:
        return False

    return isinstance(body, dict) and body.get("exc_type") == "SecurityException"


def _master_verdict(usr, pwd):
    """Is this credential real, according to the master's own user table?

    True / False / None, where None means the master itself could not answer -- a
    database blip must never be reported to someone as a wrong password.

    Only ever called to explain a refusal, never on the success path.
    """
    if not usr or not pwd:
        return False

    try:
        # delete_tracker_cache=False: check_password otherwise clears Frappe's
        # brute-force tracker. This runs on the *failure* path, so leaving the default
        # in place would let a wrong password reset the master's own lockout counter.
        check_password(usr, pwd, delete_tracker_cache=False)
    except frappe.AuthenticationError:
        return False
    except Exception as e:
        frappe.log_error(
            title="SSO Login: master could not verify a credential"[:140],
            message=f"check_password failed for reasons unrelated to the password: {_redact(e, pwd)}",
        )
        return None

    # A disabled account with the right password is NOT a bad credential. Saying so
    # would send someone off to reset a password that already works; "no access, ask
    # your manager" is the true statement, and that is what an empty list produces.
    return True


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
