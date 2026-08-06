import frappe

PICKER_PAGE = "/site-picker"


def _front_door_site():
    """Read the front-door domain per request, not once per process.

    This used to be a module-level constant built from frappe.get_site_config().
    Python imports a module once per worker, so in this multi-site bench the value was
    frozen to whichever site happened to touch the module first and then applied to
    every other site's requests.
    """
    return frappe.get_site_config().get("front_door_domain", "login.iztechvalley.local")


def on_session_creation(login_manager=None):
    """Land every front-door login on the picker; it decides where to go from there.

    The routing itself (one site -> straight through, several -> grid, none -> empty
    state) lives in www/site_picker.py so that the standard /login form and the custom
    /sso_login_page share one implementation instead of two that drift apart.

    Tenant logins fall through untouched.
    """
    if frappe.local.site != _front_door_site():
        return

    # verify_user_credentials logs the user in from inside a whitelisted method and
    # replies with JSON. Writing a redirect into frappe.local.response there would
    # replace that reply, so the API path opts out and navigates on its own.
    if frappe.local.flags.get("izv_api_login"):
        return

    frappe.local.response["home_page"] = PICKER_PAGE
