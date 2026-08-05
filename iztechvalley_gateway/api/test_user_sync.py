"""Every branch of sync_user_from_tenant, the endpoint that writes the Front Door.

Run on a bench, against the MASTER site (the one holding Tenant Site rows):
    bench --site <master> run-tests --module iztechvalley_gateway.api.test_user_sync

Everything here is skipped automatically on a site with no Tenant Site rows, because
on a tenant the function can only ever answer "Unknown tenant".

⚠️ `sync_user_from_tenant` calls `frappe.db.commit()` in every branch. A test rollback
cannot undo it, so every probe record is removed explicitly in tearDown. A previous
session learned this the hard way and left a real user sitting on a shared master.
"""

import unittest
from unittest.mock import patch

import frappe

from iztechvalley_gateway.api import user_sync

PREFIX = "zz-synctest"


def _email(tag):
    return f"{PREFIX}-{tag}@example.invalid"


def _tenants():
    return frappe.get_all("Tenant Site", fields=["name", "domain"], order_by="name")


class SyncTestCase(unittest.TestCase):
    """Base: skips off-master, keeps the Front Door clean, and stubs the secret.

    The shared secret is checked from an HTTP header, and a test has no HTTP request.
    The guard is proven separately in TestTheGuardRunsFirst; here it is stubbed so the
    branch logic underneath can be reached at all.
    """

    @classmethod
    def setUpClass(cls):
        cls.tenants = _tenants()
        if not cls.tenants:
            raise unittest.SkipTest("not the Front Door: no Tenant Site rows on this site")
        cls.tenant = cls.tenants[0]
        cls.other = cls.tenants[1] if len(cls.tenants) > 1 else None

    def setUp(self):
        self._session_user = frappe.session.user
        self._patcher = patch.object(user_sync, "require_tenant_secret", lambda: None)
        self._patcher.start()
        self.probes = []

    def tearDown(self):
        self._patcher.stop()
        previous = frappe.flags.get("in_tenant_user_sync")
        frappe.flags.in_tenant_user_sync = True
        try:
            for email in self.probes:
                frappe.db.delete("User Tenant Access", {"user": email})
                if frappe.db.exists("User", email):
                    frappe.delete_doc("User", email, force=True, ignore_permissions=True)
            frappe.db.commit()
        finally:
            frappe.flags.in_tenant_user_sync = previous
            frappe.set_user(self._session_user)

    def probe(self, tag):
        email = _email(tag)
        self.probes.append(email)
        return email

    def call(self, email, action="insert", domain=None, **extra):
        payload = {"email": email, "first_name": "Probe", "last_name": "User", "action": action}
        payload.update(extra)
        return user_sync.sync_user_from_tenant(payload, domain or self.tenant.domain)

    def access_count(self, email, tenant_name=None):
        filters = {"user": email}
        if tenant_name:
            filters["tenant_site"] = tenant_name
        return frappe.db.count("User Tenant Access", filters)


class TestTheGuardRunsFirst(SyncTestCase):
    """The secret check has to happen before anything observable, because this
    function runs as Administrator and its delete branch is irreversible."""

    # NOTE: the base class stubs require_tenant_secret so fixtures can be built.
    # Each test below patches OVER that stub with a refusing one, scoped to the call
    # under test. Do not stop the base patcher here -- setUp fixtures need it, and
    # tearDown would then stop an already-stopped patcher.

    @staticmethod
    def _refuse():
        raise frappe.PermissionError("Not permitted")

    def test_a_refused_call_raises(self):
        with patch.object(user_sync, "require_tenant_secret", self._refuse):
            with self.assertRaises(frappe.PermissionError):
                self.call(self.probe("refused"))

    def test_a_refused_call_writes_nothing(self):
        email = self.probe("refused-write")
        with patch.object(user_sync, "require_tenant_secret", self._refuse):
            with self.assertRaises(frappe.PermissionError):
                self.call(email)
        self.assertFalse(frappe.db.exists("User", email))
        self.assertEqual(self.access_count(email), 0)

    def test_a_refused_call_never_becomes_administrator(self):
        seen = []
        with patch.object(user_sync, "require_tenant_secret", self._refuse):
            with patch.object(frappe, "set_user", lambda u: seen.append(u)):
                with self.assertRaises(frappe.PermissionError):
                    self.call(self.probe("refused-setuser"))
        self.assertEqual(seen, [], "set_user('Administrator') ran before the secret check")

    def test_a_refused_delete_destroys_nothing(self):
        """The branch that matters most: delete is permanent."""
        email = self.probe("refused-delete")
        self.call(email, "insert")
        self.assertTrue(frappe.db.exists("User", email))

        with patch.object(user_sync, "require_tenant_secret", self._refuse):
            with self.assertRaises(frappe.PermissionError):
                self.call(email, "delete")

        self.assertTrue(frappe.db.exists("User", email), "a refused call still deleted the user")


class TestRejectedInput(SyncTestCase):
    def test_unknown_tenant_is_rejected(self):
        result = self.call(self.probe("unknown"), domain="not-a-tenant.invalid")
        self.assertEqual(result["status"], "error")
        self.assertIn("Unknown tenant", result["message"])

    def test_unknown_tenant_writes_nothing(self):
        email = self.probe("unknown-write")
        self.call(email, domain="not-a-tenant.invalid")
        self.assertFalse(frappe.db.exists("User", email))

    def test_missing_email_is_rejected(self):
        result = user_sync.sync_user_from_tenant({"action": "insert"}, self.tenant.domain)
        self.assertEqual(result["status"], "error")
        self.assertIn("Email is required", result["message"])

    def test_empty_email_is_rejected(self):
        result = user_sync.sync_user_from_tenant({"email": "", "action": "insert"}, self.tenant.domain)
        self.assertEqual(result["status"], "error")

    def test_the_tenant_domain_is_normalised(self):
        """A tenant may present its domain with a port or odd casing."""
        email = self.probe("normalise")
        noisy = f"  {self.tenant.domain.upper()}:443  "
        result = self.call(email, domain=noisy)
        self.assertEqual(result["status"], "success")


class TestInsertAndUpdate(SyncTestCase):
    def test_insert_creates_the_user_and_the_access_row(self):
        email = self.probe("insert")
        result = self.call(email, "insert")
        self.assertEqual(result["status"], "success")
        self.assertTrue(frappe.db.exists("User", email))
        self.assertEqual(self.access_count(email, self.tenant.name), 1)

    def test_insert_twice_does_not_duplicate_access(self):
        email = self.probe("insert-twice")
        self.call(email, "insert")
        self.call(email, "insert")
        self.assertEqual(self.access_count(email, self.tenant.name), 1)

    def test_update_changes_the_stored_names(self):
        email = self.probe("update")
        self.call(email, "insert")
        self.call(email, "update", first_name="Layla", last_name="Haddad")
        doc = frappe.get_doc("User", email)
        self.assertEqual(doc.first_name, "Layla")
        self.assertEqual(doc.last_name, "Haddad")

    def test_update_can_disable_and_re_enable(self):
        email = self.probe("enabled")
        self.call(email, "insert")
        self.call(email, "update", enabled=0)
        self.assertEqual(frappe.db.get_value("User", email, "enabled"), 0)
        self.call(email, "update", enabled=1)
        self.assertEqual(frappe.db.get_value("User", email, "enabled"), 1)

    def test_update_of_an_unknown_user_creates_them(self):
        """The tenant is the source of truth; the master catches up."""
        email = self.probe("update-unknown")
        result = self.call(email, "update")
        self.assertEqual(result["status"], "success")
        self.assertTrue(frappe.db.exists("User", email))

    def test_a_synced_user_gets_no_password_and_no_roles(self):
        """Even a legitimate tenant cannot mint a usable login on the Front Door."""
        email = self.probe("no-power")
        self.call(email, "insert", new_password="hunter2", user_type="System User",
                  roles=[{"role": "System Manager"}])
        doc = frappe.get_doc("User", email)
        self.assertEqual(doc.user_type, "Website User")
        self.assertEqual(len(doc.roles), 0)


class TestDelete(SyncTestCase):
    def test_delete_removes_the_access_row(self):
        email = self.probe("delete")
        self.call(email, "insert")
        self.call(email, "delete")
        self.assertEqual(self.access_count(email, self.tenant.name), 0)

    def test_delete_removes_the_user_when_no_access_remains(self):
        email = self.probe("delete-last")
        self.call(email, "insert")
        result = self.call(email, "delete")
        self.assertEqual(result["status"], "success")
        self.assertFalse(frappe.db.exists("User", email))

    def test_delete_keeps_the_user_while_another_shop_still_has_them(self):
        """Leaving one shop must not remove someone from the shop next door."""
        if not self.other:
            self.skipTest("needs two Tenant Site rows")
        email = self.probe("delete-multi")
        self.call(email, "insert", domain=self.tenant.domain)
        self.call(email, "insert", domain=self.other.domain)

        self.call(email, "delete", domain=self.tenant.domain)

        self.assertTrue(frappe.db.exists("User", email))
        self.assertEqual(self.access_count(email, self.tenant.name), 0)
        self.assertEqual(self.access_count(email, self.other.name), 1)

    def test_deleting_an_unknown_user_is_harmless(self):
        result = self.call(self.probe("delete-ghost"), "delete")
        self.assertEqual(result["status"], "success")


class TestRename(SyncTestCase):
    def test_rename_moves_the_access_row(self):
        old, new = self.probe("ren-old"), self.probe("ren-new")
        self.call(old, "insert")
        result = self.call(new, "rename", old_email=old)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.access_count(new, self.tenant.name), 1)
        self.assertEqual(self.access_count(old, self.tenant.name), 0)

    def test_rename_drops_the_old_identity_when_nothing_points_at_it(self):
        old, new = self.probe("ren2-old"), self.probe("ren2-new")
        self.call(old, "insert")
        self.call(new, "rename", old_email=old)
        self.assertFalse(frappe.db.exists("User", old))
        self.assertTrue(frappe.db.exists("User", new))

    def test_rename_keeps_the_old_identity_while_another_shop_uses_it(self):
        """Someone working at two shops keeps the old address at the shop that did
        not ask for the change. Deleting it there would lock them out."""
        if not self.other:
            self.skipTest("needs two Tenant Site rows")
        old, new = self.probe("ren3-old"), self.probe("ren3-new")
        self.call(old, "insert", domain=self.tenant.domain)
        self.call(old, "insert", domain=self.other.domain)

        self.call(new, "rename", old_email=old, domain=self.tenant.domain)

        self.assertTrue(frappe.db.exists("User", old), "the other shop's identity was destroyed")
        self.assertEqual(self.access_count(old, self.other.name), 1)
        self.assertEqual(self.access_count(new, self.tenant.name), 1)

    def test_rename_creates_the_new_identity_if_it_does_not_exist(self):
        old, new = self.probe("ren4-old"), self.probe("ren4-new")
        self.call(old, "insert")
        self.assertFalse(frappe.db.exists("User", new))
        self.call(new, "rename", old_email=old)
        self.assertTrue(frappe.db.exists("User", new))

    def test_rename_without_old_email_is_rejected(self):
        result = self.call(self.probe("ren-no-old"), "rename")
        self.assertEqual(result["status"], "error")
        self.assertIn("old_email", result["message"])

    def test_rename_to_the_same_address_changes_nothing(self):
        email = self.probe("ren-same")
        self.call(email, "insert")
        result = self.call(email, "rename", old_email=email)
        self.assertEqual(result["status"], "success")
        self.assertTrue(frappe.db.exists("User", email))
        self.assertEqual(self.access_count(email, self.tenant.name), 1)

    def test_rename_does_not_touch_another_shops_access_row(self):
        if not self.other:
            self.skipTest("needs two Tenant Site rows")
        old, new = self.probe("ren5-old"), self.probe("ren5-new")
        self.call(old, "insert", domain=self.tenant.domain)
        self.call(old, "insert", domain=self.other.domain)

        self.call(new, "rename", old_email=old, domain=self.tenant.domain)

        self.assertEqual(self.access_count(new, self.other.name), 0,
                         "the rename leaked into a shop that never asked for it")


class TestReentrancy(SyncTestCase):
    def test_the_flag_is_set_so_the_master_does_not_post_to_itself(self):
        """Every write below fires the master's own User hooks. Without this flag each
        one POSTs straight back to this endpoint."""
        self.call(self.probe("reentrancy"), "insert")
        self.assertTrue(frappe.flags.get("in_tenant_user_sync"))
