import frappe
from urllib.parse import quote

no_cache = 1


def get_context(context):
    """The single funnel every front-door login lands on.

    - one accessible site  -> mint a token and redirect; the user picks nothing
    - several              -> render the grid, which mints a token per pick
    - none                 -> the empty state

    Keeping the decision here rather than in on_session_creation means the standard
    /login form and the custom /sso_login_page reach the same behaviour, and the
    single-site redirect is issued server-side where no CSRF token is involved.

    The site list used to arrive via sessionStorage, written by the login page next to
    the plaintext password. Reading it from the session removes both.
    """
    context.no_cache = 1
    context.show_sidebar = False
    context.title = "Choose a site"

    if frappe.session.user == "Guest":
        frappe.local.flags.redirect_location = "/sso_login_page"
        raise frappe.Redirect

    from iztechvalley_gateway.api.tenant_picker import _create_sso_token, get_my_tenant_sites

    sites = get_my_tenant_sites()

    if len(sites) == 1:
        site = sites[0]
        token = _create_sso_token(frappe.session.user, [site["name"]])
        frappe.local.flags.redirect_location = (
            f"//{site['domain']}/sso_login?token={quote(token)}"
        )
        raise frappe.Redirect

    context.sites = sites

    return context
