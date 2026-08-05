"""What the tenant tells the Front Door, for every way a User can change.

Run on a bench, against a TENANT site (not the Front Door):
    bench --site <tenant> run-tests --module iztechvalley_gateway.hooks_backup.test_user_hooks

These are deliberately integration tests. The bug they exist to prevent was not in
this module's logic at all — every function here did exactly what it said. The bug was
in which Frappe hook each one was wired to. A test that calls the handlers directly
would have passed happily while production deleted people. So the dispatch tests below
perform REAL document operations and mock only `requests.post`, which means Frappe's
own hook dispatch is the thing under test.

Hook dispatch, read out of frappe v16.22.0 rather than assumed:

    insert  before_insert -> before_validate -> validate -> before_save
            -> after_insert -> on_update -> on_change      (document.py:460-495, 1388)
    save    before_validate -> validate -> before_save -> on_update -> on_change
    delete  before_reload -> on_trash -> on_change -> after_delete   (delete_doc.py:165)
            -- NO validate. `before_delete` is not dispatched by Frappe anywhere.
    rename  before_rename -> after_rename                     (rename_doc.py:155,198)
            -- NO validate, NO on_update.

So `validate` fires on every save and every insert and never on a delete, which is why
wiring it to report a deletion was so destructive.
"""

import unittest
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from iztechvalley_gateway.hooks_backup import user_hooks

EMAIL_PREFIX = "zz-hooktest"


class FakeResponse:
    def __init__(self, status_code=200, text='{"message":{"status":"success"}}'):
        self.status_code = status_code
        self.text = text


class SyncRecorder:
    """Stands in for the Front Door and remembers what it was told."""

    def __init__(self, response=None, raises=None):
        self.payloads = []
        self._response = response or FakeResponse()
        self._raises = raises

    def __call__(self, url, **kwargs):
        self.payloads.append((kwargs.get("json") or {}).get("user_data", {}))
        if self._raises:
            raise self._raises
        return self._response

    @property
    def actions(self):
        return [p.get("action") for p in self.payloads]

    def actions_for(self, email):
        return [p.get("action") for p in self.payloads if p.get("email") == email]


@contextmanager
def recording(**kwargs):
    rec = SyncRecorder(**kwargs)
    with patch.object(user_hooks.requests, "post", rec):
        yield rec


def _email(tag):
    return f"{EMAIL_PREFIX}-{tag}@example.invalid"


def _purge(email):
    """Remove a probe user without letting its removal reach the Front Door."""
    previous = frappe.flags.get("in_tenant_user_sync")
    frappe.flags.in_tenant_user_sync = True
    try:
        if frappe.db.exists("User", email):
            frappe.delete_doc("User", email, force=True, ignore_permissions=True)
    finally:
        frappe.flags.in_tenant_user_sync = previous


class HookDispatchTestCase(IntegrationTestCase):
    """Real document operations. Only the network is faked."""

    def setUp(self):
        self.created = []

    def tearDown(self):
        # Explicit, because rename_doc commits and a rollback cannot undo it.
        for email in self.created:
            _purge(email)
        frappe.flags.in_tenant_user_sync = None

    def _make(self, tag, recorder=None, **overrides):
        email = _email(tag)
        _purge(email)
        self.created.append(email)
        values = {
            "doctype": "User",
            "email": email,
            "first_name": "Hook",
            "last_name": "Probe",
            "send_welcome_email": 0,
            "enabled": 1,
        }
        values.update(overrides)
        doc = frappe.get_doc(values)
        doc.insert(ignore_permissions=True)
        return doc


class TestSaveNeverReportsADelete(HookDispatchTestCase):
    """The regression. A save is not a deletion."""

    def test_privileged_save_reports_exactly_one_update(self):
        with recording() as rec:
            user = self._make("priv-save", rec)
            rec.payloads.clear()
            user.last_name = "Renamed"
            user.save(ignore_permissions=True)

        self.assertEqual(rec.actions, ["update"])
        self.assertNotIn("delete", rec.actions)

    def test_unprivileged_save_reports_exactly_one_update(self):
        with recording() as rec:
            user = self._make("plain-save", rec)
            rec.payloads.clear()
            user.last_name = "Renamed"
            user.save()

        self.assertEqual(rec.actions, ["update"])

    def test_repeated_saves_never_accumulate_a_delete(self):
        with recording() as rec:
            user = self._make("many-saves", rec)
            rec.payloads.clear()
            for i in range(5):
                user.last_name = f"Probe{i}"
                user.save(ignore_permissions=True)

        self.assertEqual(rec.actions, ["update"] * 5)
        self.assertNotIn("delete", rec.actions)

    def test_a_save_that_changes_nothing_still_never_deletes(self):
        with recording() as rec:
            user = self._make("noop-save", rec)
            rec.payloads.clear()
            user.save(ignore_permissions=True)

        self.assertNotIn("delete", rec.actions)

    def test_disabling_a_user_is_an_update_not_a_delete(self):
        """Disabling is how a shop retires someone. It must not erase them upstream."""
        with recording() as rec:
            user = self._make("disable", rec)
            rec.payloads.clear()
            user.enabled = 0
            user.save(ignore_permissions=True)

        self.assertEqual(rec.actions, ["update"])
        self.assertEqual(rec.payloads[0]["enabled"], 0)


class TestInsert(HookDispatchTestCase):
    def test_creating_a_user_never_reports_a_delete(self):
        with recording() as rec:
            self._make("insert", rec)

        self.assertNotIn("delete", rec.actions)

    def test_creating_a_user_reports_insert_then_update(self):
        """Frappe runs after_insert AND on_update for one insert. Both are idempotent
        on the Front Door, so this is accepted rather than fixed -- but it is asserted
        so a future change to either hook is a deliberate decision, not a surprise."""
        with recording() as rec:
            self._make("insert-order", rec)

        self.assertEqual(rec.actions, ["insert", "update"])


class TestDelete(HookDispatchTestCase):
    def test_deleting_a_user_reports_exactly_one_delete(self):
        with recording() as rec:
            user = self._make("delete", rec)
            rec.payloads.clear()
            frappe.delete_doc("User", user.name, force=True, ignore_permissions=True)

        self.assertEqual(rec.actions, ["delete"])

    def test_delete_carries_the_right_address(self):
        with recording() as rec:
            user = self._make("delete-addr", rec)
            rec.payloads.clear()
            frappe.delete_doc("User", user.name, force=True, ignore_permissions=True)

        self.assertEqual(rec.payloads[0]["email"], _email("delete-addr"))


class TestRename(HookDispatchTestCase):
    def test_rename_reports_rename_carrying_the_old_address(self):
        old, new = _email("rename-old"), _email("rename-new")
        _purge(new)
        self.created.append(new)
        with recording() as rec:
            self._make("rename-old", rec)
            rec.payloads.clear()
            # frappe.rename_doc is a thin wrapper with no ignore_permissions kwarg;
            # only frappe.model.rename_doc.rename_doc takes one. Tests run as
            # Administrator, so force alone is enough.
            frappe.rename_doc("User", old, new, force=True)

        self.assertEqual(rec.actions, ["rename"])
        self.assertEqual(rec.payloads[0]["email"], new)
        self.assertEqual(rec.payloads[0]["old_email"], old)

    def test_rename_reports_no_delete_and_no_update(self):
        """A rename must not look like a deletion followed by a new person."""
        old, new = _email("rename2-old"), _email("rename2-new")
        _purge(new)
        self.created.append(new)
        with recording() as rec:
            self._make("rename2-old", rec)
            rec.payloads.clear()
            # frappe.rename_doc is a thin wrapper with no ignore_permissions kwarg;
            # only frappe.model.rename_doc.rename_doc takes one. Tests run as
            # Administrator, so force alone is enough.
            frappe.rename_doc("User", old, new, force=True)

        self.assertNotIn("delete", rec.actions)
        self.assertNotIn("update", rec.actions)


class TestPayload(HookDispatchTestCase):
    def test_payload_carries_the_fields_the_front_door_needs(self):
        with recording() as rec:
            self._make("payload", rec, first_name="Aya", last_name="Nasser")

        body = rec.payloads[0]
        self.assertEqual(body["email"], _email("payload"))
        self.assertEqual(body["first_name"], "Aya")
        self.assertEqual(body["last_name"], "Nasser")
        self.assertEqual(body["enabled"], 1)
        self.assertEqual(body["action"], "insert")

    def test_only_a_rename_carries_old_email(self):
        with recording() as rec:
            user = self._make("no-old-email", rec)
            rec.payloads.clear()
            user.save(ignore_permissions=True)

        self.assertNotIn("old_email", rec.payloads[0])


class TestGuards(unittest.TestCase):
    """The early exits in sync_to_front_door. No database needed."""

    def _doc(self, name="someone@example.invalid"):
        return frappe._dict(name=name, first_name="A", last_name="B", enabled=1)

    def test_reentrancy_flag_suppresses_the_call(self):
        """Without this the Front Door POSTs its own writes back to itself forever."""
        previous = frappe.flags.get("in_tenant_user_sync")
        frappe.flags.in_tenant_user_sync = True
        try:
            with recording() as rec:
                user_hooks.sync_to_front_door(self._doc(), "update")
            self.assertEqual(rec.payloads, [])
        finally:
            frappe.flags.in_tenant_user_sync = previous

    def test_administrator_is_never_synced(self):
        with recording() as rec:
            user_hooks.sync_to_front_door(self._doc("Administrator"), "update")
        self.assertEqual(rec.payloads, [])

    def test_guest_is_never_synced(self):
        with recording() as rec:
            user_hooks.sync_to_front_door(self._doc("Guest"), "delete")
        self.assertEqual(rec.payloads, [])

    def test_administrator_is_not_synced_on_any_action(self):
        for action in ("insert", "update", "delete", "rename"):
            with self.subTest(action=action), recording() as rec:
                user_hooks.sync_to_front_door(self._doc("Administrator"), action)
                self.assertEqual(rec.payloads, [], f"Administrator leaked on {action}")

    def test_the_front_door_does_not_sync_to_itself(self):
        with patch.object(frappe.local, "site", "login.iztechvalley.local"):
            with recording() as rec:
                user_hooks.sync_to_front_door(self._doc(), "update")
        self.assertEqual(rec.payloads, [])

    def test_merge_is_not_reported_as_a_rename(self):
        """A merge folds two accounts into one. Reporting it as a rename would tell
        the Front Door to move access belonging to somebody else."""
        with recording() as rec:
            user_hooks.after_rename_user(
                self._doc("b@example.invalid"), "after_rename",
                "a@example.invalid", "b@example.invalid", True,
            )
        self.assertEqual(rec.payloads, [])

    def test_a_real_rename_is_reported(self):
        with recording() as rec:
            user_hooks.after_rename_user(
                self._doc("b@example.invalid"), "after_rename",
                "a@example.invalid", "b@example.invalid", False,
            )
        self.assertEqual(rec.actions, ["rename"])

    def test_after_rename_accepts_frappes_five_positional_arguments(self):
        """Frappe dispatches doc_events as f(self, method, *args). Declaring this
        handler without `method` once raised TypeError inside rename_doc and rolled
        back every login-email correction on test and prod."""
        with recording():
            user_hooks.after_rename_user(
                self._doc("b@example.invalid"), "after_rename",
                "a@example.invalid", "b@example.invalid", False,
            )


class TestFailureIsolation(unittest.TestCase):
    """A Front Door problem must never stop a shop from editing its own staff."""

    def _doc(self):
        return frappe._dict(name="x@example.invalid", first_name="A", last_name="B", enabled=1)

    def test_network_error_does_not_propagate(self):
        with recording(raises=OSError("connection refused")):
            user_hooks.sync_to_front_door(self._doc(), "update")

    def test_timeout_does_not_propagate(self):
        with recording(raises=TimeoutError("timed out")):
            user_hooks.sync_to_front_door(self._doc(), "update")

    def test_a_403_from_the_front_door_does_not_propagate(self):
        """This is what a missing or wrong gateway_shared_secret looks like."""
        with recording(response=FakeResponse(403, "Not permitted")):
            user_hooks.sync_to_front_door(self._doc(), "update")

    def test_a_500_from_the_front_door_does_not_propagate(self):
        with recording(response=FakeResponse(500, "boom")):
            user_hooks.sync_to_front_door(self._doc(), "update")


class TestHookRegistration(unittest.TestCase):
    """Guards the wiring itself -- the layer the original bug lived in."""

    def _user_events(self):
        from iztechvalley_gateway import hooks
        return hooks.doc_events["User"]

    def test_validate_is_not_wired_to_anything(self):
        """`validate` runs on every save and insert and never on a delete."""
        self.assertNotIn("validate", self._user_events())

    def test_before_delete_is_not_wired_to_anything(self):
        """Frappe does not dispatch `before_delete` at all."""
        self.assertNotIn("before_delete", self._user_events())

    def test_on_trash_is_the_registered_delete_hook(self):
        self.assertIn("on_trash", self._user_events())

    def test_exactly_one_hook_reports_a_deletion(self):
        events = self._user_events()
        reporters = [name for name, path in events.items() if path.endswith("on_trash_user")]
        self.assertEqual(reporters, ["on_trash"])

    def test_the_removed_handlers_are_gone_from_the_module(self):
        self.assertFalse(hasattr(user_hooks, "validate_user"))
        self.assertFalse(hasattr(user_hooks, "before_delete_user"))

    def test_every_registered_handler_actually_exists(self):
        for event, dotted in self._user_events().items():
            with self.subTest(event=event):
                self.assertTrue(
                    hasattr(user_hooks, dotted.rsplit(".", 1)[1]),
                    f"{event} points at a function that does not exist",
                )
