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


class TestAdversarialSecrets(unittest.TestCase):
    """Near-misses. Every one of these must be refused."""

    def _refused(self, presented, configured=SECRET):
        with (
            patch.object(tenant_auth, "get_shared_secret", return_value=configured),
            patch.object(frappe, "request", object()),
            patch.object(frappe, "get_request_header", return_value=presented),
        ):
            with self.assertRaises(frappe.PermissionError):
                tenant_auth.require_tenant_secret()

    def test_trailing_whitespace_is_refused(self):
        self._refused(SECRET + " ")

    def test_leading_whitespace_is_refused(self):
        self._refused(" " + SECRET)

    def test_newline_appended_is_refused(self):
        """A secret read from a file with `cat` picks one of these up."""
        self._refused(SECRET + "\n")

    def test_wrong_case_is_refused(self):
        self._refused(SECRET.upper())

    def test_the_secret_with_one_extra_character_is_refused(self):
        self._refused(SECRET + "x")

    def test_a_superstring_containing_the_secret_is_refused(self):
        self._refused("prefix-" + SECRET + "-suffix")

    def test_an_empty_configured_secret_never_matches_an_empty_header(self):
        """The dangerous degenerate case: unset config plus no header must not read
        as 'both empty, therefore equal'."""
        self._refused("", configured="")
        self._refused("", configured=None)

    def test_a_megabyte_of_junk_is_refused_without_blowing_up(self):
        self._refused("A" * 1_000_000)

    def test_null_bytes_are_refused(self):
        self._refused(SECRET + "\x00")

    def test_the_comparison_is_constant_time(self):
        """A plain == leaks the secret one character at a time to anyone who can
        measure the response. Assert the timing-safe primitive is the one used."""
        with (
            patch.object(tenant_auth, "get_shared_secret", return_value=SECRET),
            patch.object(frappe, "request", object()),
            patch.object(frappe, "get_request_header", return_value=SECRET),
            patch.object(tenant_auth.hmac, "compare_digest", wraps=tenant_auth.hmac.compare_digest) as spy,
        ):
            tenant_auth.require_tenant_secret()
        spy.assert_called_once()

    def test_the_comparison_receives_bytes_not_str(self):
        """compare_digest raises TypeError on a non-ASCII str, and the value is
        attacker-controlled."""
        with (
            patch.object(tenant_auth, "get_shared_secret", return_value=SECRET),
            patch.object(frappe, "request", object()),
            patch.object(frappe, "get_request_header", return_value=SECRET),
            patch.object(tenant_auth.hmac, "compare_digest", return_value=True) as spy,
        ):
            tenant_auth.require_tenant_secret()
        for arg in spy.call_args[0]:
            self.assertIsInstance(arg, bytes)


class TestWireContract(unittest.TestCase):
    """The header and config names are a contract with the deployed benches.
    Renaming either without a coordinated config change breaks user-sync estate-wide."""

    def test_header_name(self):
        self.assertEqual(tenant_auth.SECRET_HEADER, "X-Gateway-Secret")

    def test_config_key_name(self):
        self.assertEqual(tenant_auth.SECRET_CONFIG_KEY, "gateway_shared_secret")

    def test_the_header_the_caller_sends_is_the_one_the_callee_reads(self):
        with patch.object(tenant_auth, "get_shared_secret", return_value=SECRET):
            sent = tenant_auth.tenant_auth_headers()
        self.assertIn(tenant_auth.SECRET_HEADER, sent)

        with (
            patch.object(tenant_auth, "get_shared_secret", return_value=SECRET),
            patch.object(frappe, "request", object()),
            patch.object(frappe, "get_request_header",
                         side_effect=lambda name, default=None: sent.get(name, default)),
        ):
            tenant_auth.require_tenant_secret()


class TestRefusalLeaksNothing(unittest.TestCase):
    def test_the_message_is_the_same_however_it_failed(self):
        """Different messages would tell a caller whether the door is even locked."""
        messages = []
        for configured, presented in ((SECRET, "wrong"), (SECRET, None), (None, SECRET), (None, None)):
            with (
                patch.object(tenant_auth, "get_shared_secret", return_value=configured),
                patch.object(frappe, "request", object()),
                patch.object(frappe, "get_request_header", return_value=presented),
            ):
                try:
                    tenant_auth.require_tenant_secret()
                except frappe.PermissionError as exc:
                    messages.append(str(exc))
        self.assertEqual(len(messages), 4)
        self.assertEqual(len(set(messages)), 1, f"refusals are distinguishable: {set(messages)}")

    def test_the_refusal_never_contains_the_secret(self):
        with (
            patch.object(tenant_auth, "get_shared_secret", return_value=SECRET),
            patch.object(frappe, "request", object()),
            patch.object(frappe, "get_request_header", return_value="wrong"),
        ):
            with self.assertRaises(frappe.PermissionError) as ctx:
                tenant_auth.require_tenant_secret()
        self.assertNotIn(SECRET, str(ctx.exception))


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
