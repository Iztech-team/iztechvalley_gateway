"""Tests for the tenant -> Front Door shared secret.

Run on a bench:
    bench --site <site> run-tests --module iztechvalley_gateway.auth.test_tenant_auth

Not runnable on a Windows dev box -- it imports `frappe`. Every database and request
dependency is mocked, so these assert the RULE rather than one bench's configuration.
"""

import unittest
from unittest.mock import patch

import frappe

from iztechvalley_gateway.auth import tenant_auth

SECRET = "correct-horse-battery-staple-48-bytes-worth"


class TestRequireTenantSecret(unittest.TestCase):
    """`require_tenant_secret` is the only thing standing in front of an endpoint
    that runs as Administrator and can delete any user on the Front Door."""

    def _call(self, configured, presented, has_request=True):
        with (
            patch.object(tenant_auth, "get_shared_secret", return_value=configured),
            patch.object(frappe, "request", object() if has_request else None),
            patch.object(frappe, "get_request_header", return_value=presented),
        ):
            tenant_auth.require_tenant_secret()

    def test_matching_secret_is_accepted(self):
        self._call(configured=SECRET, presented=SECRET)

    def test_wrong_secret_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=SECRET, presented="not-the-secret")

    def test_missing_header_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=SECRET, presented=None)

    def test_empty_header_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=SECRET, presented="")

    def test_unconfigured_bench_refuses_everything(self):
        """Fail closed. An unset secret must not mean 'let everyone in' -- that is
        exactly the state this change exists to end."""
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=None, presented=SECRET)
        with self.assertRaises(frappe.PermissionError):
            self._call(configured="", presented="")

    def test_non_ascii_header_is_refused_not_crashed(self):
        """hmac.compare_digest raises TypeError on a non-ASCII str. The caller controls
        this value, so a refusal has to survive hostile input."""
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=SECRET, presented="ﬂ‡secret‡ﬂ")

    def test_a_prefix_of_the_secret_is_refused(self):
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=SECRET, presented=SECRET[:-1])

    def test_no_request_context_is_refused(self):
        """Called outside an HTTP request there is no header to present, so the only
        safe answer is no."""
        with self.assertRaises(frappe.PermissionError):
            self._call(configured=SECRET, presented=SECRET, has_request=False)


class TestSharedSecretConfig(unittest.TestCase):
    def test_reads_the_bench_wide_key(self):
        with patch.object(frappe, "conf", frappe._dict({tenant_auth.SECRET_CONFIG_KEY: SECRET})):
            self.assertEqual(tenant_auth.get_shared_secret(), SECRET)

    def test_absent_and_empty_both_read_as_none(self):
        with patch.object(frappe, "conf", frappe._dict({})):
            self.assertIsNone(tenant_auth.get_shared_secret())
        with patch.object(frappe, "conf", frappe._dict({tenant_auth.SECRET_CONFIG_KEY: ""})):
            self.assertIsNone(tenant_auth.get_shared_secret())


class TestTenantAuthHeaders(unittest.TestCase):
    def test_carries_the_secret_when_configured(self):
        with patch.object(tenant_auth, "get_shared_secret", return_value=SECRET):
            self.assertEqual(
                tenant_auth.tenant_auth_headers(),
                {tenant_auth.SECRET_HEADER: SECRET},
            )

    def test_returns_empty_rather_than_raising_when_unconfigured(self):
        """These headers are built inside `User` document hooks. Raising here would
        stop a shop creating a staff member because the *master* was misconfigured."""
        with patch.object(tenant_auth, "get_shared_secret", return_value=None):
            self.assertEqual(tenant_auth.tenant_auth_headers(), {})
