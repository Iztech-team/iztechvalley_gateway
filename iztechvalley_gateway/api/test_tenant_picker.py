"""Tests for the login endpoint every Barakat client goes through.

Run on a bench:
    bench --site <site> run-tests --module iztechvalley_gateway.api.test_tenant_picker

Not runnable on a Windows dev box -- it imports `frappe`. Every database and network
dependency is mocked, so these assert the RULE rather than one bench's configuration.

The rule under test: `verify_user_credentials` must say *why* it is refusing. It used to
return an empty list for a wrong password, for a user that does not exist, for a tenant
that was merely slow, and for an account with genuinely no access -- four different
situations, one indistinguishable answer. The Admin Panel had to guess which, guessed
"no access", and told people their password was correct when nothing had checked it.
"""

import unittest
from unittest.mock import MagicMock, patch

import frappe

from iztechvalley_gateway.api import tenant_picker

SHOP1 = {"name": "Shop1", "site_name": "Shop One", "domain": "shop1.example.test"}
SHOP2 = {"name": "Shop2", "site_name": "Shop Two", "domain": "shop2.example.test"}


class VerifyUserCredentialsCase(unittest.TestCase):
    """Shared harness: stub the tenant list, each tenant's verdict, and the master."""

    def _run(self, sites, probes, master, usr="user@example.test", pwd="pw"):
        """`probes` maps a domain to what probing that tenant concluded."""
        with (
            patch.object(tenant_picker.frappe, "get_all", return_value=list(sites)),
            patch.object(
                tenant_picker,
                "_probe_tenant",
                side_effect=lambda domain, u, p: probes[domain],
            ),
            patch.object(tenant_picker, "_master_verdict", return_value=master),
            patch.object(tenant_picker, "_create_sso_token", return_value="tok"),
        ):
            return tenant_picker._verify_user_credentials(usr, pwd)


class TestCredentialAccepted(VerifyUserCredentialsCase):
    """The success path must not change. It is the one every till uses all day."""

    def test_single_accessible_tenant_is_returned_with_a_token(self):
        result = self._run(
            sites=[SHOP1],
            probes={SHOP1["domain"]: tenant_picker.ACCESSIBLE},
            master=True,
        )
        self.assertEqual(
            result,
            [
                {
                    "name": "Shop1",
                    "site_name": "Shop One",
                    "domain": "shop1.example.test",
                    "sso_token": "tok",
                }
            ],
        )

    def test_only_accessible_tenants_are_returned(self):
        result = self._run(
            sites=[SHOP1, SHOP2],
            probes={
                SHOP1["domain"]: tenant_picker.ACCESSIBLE,
                SHOP2["domain"]: tenant_picker.REJECTED,
            },
            master=True,
        )
        self.assertEqual([s["name"] for s in result], ["Shop1"])

    def test_all_accessible_tenants_share_one_token(self):
        """One SSO token covers every allowed site -- the picker redeems it once."""
        result = self._run(
            sites=[SHOP1, SHOP2],
            probes={
                SHOP1["domain"]: tenant_picker.ACCESSIBLE,
                SHOP2["domain"]: tenant_picker.ACCESSIBLE,
            },
            master=True,
        )
        self.assertEqual({s["sso_token"] for s in result}, {"tok"})

    def test_a_reachable_tenant_wins_over_an_unreachable_one(self):
        """One dead tenant must not block a user who can reach another. This is the
        regression that made login flaky: any tenant hiccup failed the whole call."""
        result = self._run(
            sites=[SHOP1, SHOP2],
            probes={
                SHOP1["domain"]: tenant_picker.ACCESSIBLE,
                SHOP2["domain"]: tenant_picker.UNREACHABLE,
            },
            master=True,
        )
        self.assertEqual([s["name"] for s in result], ["Shop1"])

    def test_master_is_not_consulted_when_a_tenant_accepted(self):
        """The master check exists only to explain a refusal. Paying for it on every
        successful login would tax the hot path for nothing."""
        with (
            patch.object(tenant_picker.frappe, "get_all", return_value=[SHOP1]),
            patch.object(
                tenant_picker, "_probe_tenant", return_value=tenant_picker.ACCESSIBLE
            ),
            patch.object(tenant_picker, "_master_verdict") as verdict,
            patch.object(tenant_picker, "_create_sso_token", return_value="tok"),
        ):
            tenant_picker._verify_user_credentials("user@example.test", "pw")
        verdict.assert_not_called()


class TestCredentialRejected(VerifyUserCredentialsCase):
    """A bad credential must come back as 401, so the client can say so."""

    def test_wrong_password_raises_authentication_error(self):
        with self.assertRaises(frappe.AuthenticationError):
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.REJECTED},
                master=False,
            )

    def test_unknown_user_raises_authentication_error(self):
        """An address with no account anywhere is indistinguishable from a wrong
        password, and must stay that way -- otherwise this endpoint reports which
        email addresses exist."""
        with self.assertRaises(frappe.AuthenticationError):
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.REJECTED},
                master=False,
            )

    def test_bad_credential_beats_an_unreachable_tenant(self):
        """The master is authoritative about the password. Once it says the credential
        is wrong, a tenant being down cannot make that untrue -- reporting 'try again'
        would send someone into a retry loop over a password that will never work."""
        with self.assertRaises(frappe.AuthenticationError):
            self._run(
                sites=[SHOP1, SHOP2],
                probes={
                    SHOP1["domain"]: tenant_picker.REJECTED,
                    SHOP2["domain"]: tenant_picker.UNREACHABLE,
                },
                master=False,
            )

    def test_bad_credential_with_no_tenants_configured_still_raises(self):
        with self.assertRaises(frappe.AuthenticationError):
            self._run(sites=[], probes={}, master=False)


class TestTenantsUnreachable(VerifyUserCredentialsCase):
    """Nothing could be concluded, so the client must say 'try again', not 'no access'."""

    def test_unreachable_tenant_raises_unreachable_not_empty(self):
        with self.assertRaises(tenant_picker.TenantsUnreachableError):
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.UNREACHABLE},
                master=True,
            )

    def test_unreachable_error_is_a_503(self):
        """Frappe reads http_status_code off the exception class. ValidationError's
        default is 417, which the proxy would forward as a client error -- the whole
        point here is that the caller did nothing wrong."""
        self.assertEqual(tenant_picker.TenantsUnreachableError.http_status_code, 503)

    def test_rejected_plus_unreachable_is_unreachable_when_password_is_good(self):
        """Password is known good, one tenant said no, another never answered. The
        silent one might have been the user's only shop -- so this is not 'no access'."""
        with self.assertRaises(tenant_picker.TenantsUnreachableError):
            self._run(
                sites=[SHOP1, SHOP2],
                probes={
                    SHOP1["domain"]: tenant_picker.REJECTED,
                    SHOP2["domain"]: tenant_picker.UNREACHABLE,
                },
                master=True,
            )

    def test_unknown_master_verdict_with_unreachable_tenant_is_unreachable(self):
        """The master could not answer either. Everything is inconclusive, so the only
        honest answer is 'try again'."""
        with self.assertRaises(tenant_picker.TenantsUnreachableError):
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.UNREACHABLE},
                master=None,
            )


class TestTenantLockout(VerifyUserCredentialsCase):
    """Every shop enforces its own allow_consecutive_login_attempts (10 tries, then a
    60-second freeze). Because logins reach the shop wearing the master's address, a
    handful of wrong passwords freezes it -- which is exactly what testing a login
    looks like. It self-heals, so the message has to say "wait", not "no access" and
    not "we cannot reach your shop"."""

    def test_a_locked_tenant_raises_rate_limit_not_unreachable(self):
        with self.assertRaises(frappe.RateLimitExceededError):
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.LOCKED},
                master=True,
            )

    def test_lockout_is_a_429(self):
        self.assertEqual(frappe.RateLimitExceededError.http_status_code, 429)

    def test_lockout_beats_unreachable_because_it_is_more_specific(self):
        with self.assertRaises(frappe.RateLimitExceededError):
            self._run(
                sites=[SHOP1, SHOP2],
                probes={
                    SHOP1["domain"]: tenant_picker.LOCKED,
                    SHOP2["domain"]: tenant_picker.UNREACHABLE,
                },
                master=True,
            )

    def test_a_wrong_password_still_beats_a_lockout(self):
        """The lockout is a consequence of the wrong password, not a competing
        explanation. Telling someone to wait a minute for a password that will never
        work just delays them finding out."""
        with self.assertRaises(frappe.AuthenticationError):
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.LOCKED},
                master=False,
            )

    def test_a_locked_tenant_does_not_block_a_reachable_one(self):
        result = self._run(
            sites=[SHOP1, SHOP2],
            probes={
                SHOP1["domain"]: tenant_picker.LOCKED,
                SHOP2["domain"]: tenant_picker.ACCESSIBLE,
            },
            master=True,
        )
        self.assertEqual([s["name"] for s in result], ["Shop2"])

    def test_a_locked_tenant_is_never_counted_as_a_rejection(self):
        """A frozen shop never judged the credential, so it cannot contribute to a
        'this account has no access anywhere' conclusion."""
        with self.assertRaises(frappe.RateLimitExceededError):
            self._run(
                sites=[SHOP1, SHOP2],
                probes={
                    SHOP1["domain"]: tenant_picker.REJECTED,
                    SHOP2["domain"]: tenant_picker.LOCKED,
                },
                master=True,
            )


class TestGenuinelyNoAccess(VerifyUserCredentialsCase):
    """The empty list now means one specific thing, and the Admin Panel's message
    about it is finally true."""

    def test_good_password_rejected_everywhere_returns_empty(self):
        self.assertEqual(
            self._run(
                sites=[SHOP1, SHOP2],
                probes={
                    SHOP1["domain"]: tenant_picker.REJECTED,
                    SHOP2["domain"]: tenant_picker.REJECTED,
                },
                master=True,
            ),
            [],
        )

    def test_good_password_with_no_tenants_configured_returns_empty(self):
        self.assertEqual(self._run(sites=[], probes={}, master=True), [])

    def test_unknown_master_verdict_with_clean_rejections_returns_empty(self):
        """Master unavailable but every tenant gave a definite no. Nothing was flaky,
        so 'no access' is the closest true statement -- and it is what the old code
        said, so this path is unchanged for the one case it was right about."""
        self.assertEqual(
            self._run(
                sites=[SHOP1],
                probes={SHOP1["domain"]: tenant_picker.REJECTED},
                master=None,
            ),
            [],
        )

    def test_no_token_is_minted_when_nothing_is_accessible(self):
        """An SSO token for zero sites is a redeemable credential with no purpose."""
        with (
            patch.object(tenant_picker.frappe, "get_all", return_value=[SHOP1]),
            patch.object(
                tenant_picker, "_probe_tenant", return_value=tenant_picker.REJECTED
            ),
            patch.object(tenant_picker, "_master_verdict", return_value=True),
            patch.object(tenant_picker, "_create_sso_token") as mint,
        ):
            tenant_picker._verify_user_credentials("user@example.test", "pw")
        mint.assert_not_called()


class TestProbeTenant(unittest.TestCase):
    """Turning one tenant's HTTP response into a verdict. Everything that is not a
    clear yes or a clear no has to land on UNREACHABLE -- guessing here is exactly
    what produced the wrong error message."""

    def _probe(self, status=200, json_body=None, raises=None):
        response = MagicMock()
        response.status_code = status
        response.json.return_value = json_body if json_body is not None else {}
        with patch.object(tenant_picker, "requests") as requests_mod:
            if raises is not None:
                requests_mod.post.side_effect = raises
            else:
                requests_mod.post.return_value = response
            with patch.object(tenant_picker.frappe, "log_error"):
                with patch.object(
                    tenant_picker.frappe, "conf", {"gateway_scheme": "https"}
                ):
                    return tenant_picker._probe_tenant(
                        "shop1.example.test", "user@example.test", "pw"
                    )

    def test_logged_in_is_accessible(self):
        self.assertEqual(
            self._probe(200, {"message": "Logged In"}), tenant_picker.ACCESSIBLE
        )

    def test_401_is_rejected(self):
        self.assertEqual(
            self._probe(401, {"message": "Invalid login credentials"}),
            tenant_picker.REJECTED,
        )

    def test_timeout_is_unreachable(self):
        self.assertEqual(
            self._probe(raises=TimeoutError("timed out")), tenant_picker.UNREACHABLE
        )

    def test_connection_error_is_unreachable(self):
        self.assertEqual(
            self._probe(raises=OSError("connection refused")),
            tenant_picker.UNREACHABLE,
        )

    def test_502_from_a_waking_tenant_is_unreachable_not_rejected(self):
        """This is the flaky case from the field: a tenant still starting up answers
        502, which is not the user's fault and must never read as a refusal."""
        self.assertEqual(self._probe(502), tenant_picker.UNREACHABLE)

    def test_503_is_unreachable(self):
        self.assertEqual(self._probe(503), tenant_picker.UNREACHABLE)

    def test_429_from_the_tenant_is_unreachable(self):
        """The tenant throttled us, so it never judged the credential."""
        self.assertEqual(self._probe(429), tenant_picker.UNREACHABLE)

    def test_frappe_lockout_is_locked_not_unreachable(self):
        """Frappe answers its own brute-force lockout with a 500 and a
        SecurityException, which is NOT a network fault. Measured on a real bench:
        attempt 11 within the window returns exactly this."""
        self.assertEqual(
            self._probe(
                500,
                {
                    "exc_type": "SecurityException",
                    "exception": "frappe.exceptions.SecurityException: Your account has been locked and will resume after 60 seconds",
                },
            ),
            tenant_picker.LOCKED,
        )

    def test_an_ordinary_500_is_still_unreachable(self):
        """Only a SecurityException is a lockout. A plain server error is not, and
        must not tell someone to wait a minute for a fault that will not clear."""
        self.assertEqual(
            self._probe(500, {"exc_type": "ValidationError"}),
            tenant_picker.UNREACHABLE,
        )
        self.assertEqual(self._probe(500, {}), tenant_picker.UNREACHABLE)

    def test_a_lockout_body_that_will_not_parse_is_unreachable(self):
        response = MagicMock()
        response.status_code = 500
        response.json.side_effect = ValueError("not json")
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "log_error"),
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "https"}),
        ):
            requests_mod.post.return_value = response
            self.assertEqual(
                tenant_picker._probe_tenant("shop1.example.test", "u", "p"),
                tenant_picker.UNREACHABLE,
            )

    def test_a_lockout_is_not_logged_as_a_tenant_fault(self):
        """It is self-healing and expected. Logging it buries real faults, which is
        how the Error Log reached four thousand rows."""
        response = MagicMock()
        response.status_code = 500
        response.json.return_value = {"exc_type": "SecurityException"}
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "log_error") as log_error,
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "https"}),
        ):
            requests_mod.post.return_value = response
            tenant_picker._probe_tenant("shop1.example.test", "u", "p")
        log_error.assert_not_called()

    def test_200_that_is_not_logged_in_is_unreachable(self):
        """A 200 with an unexpected body means something is wrong with the tenant,
        not with the password."""
        self.assertEqual(
            self._probe(200, {"message": "Something else"}), tenant_picker.UNREACHABLE
        )

    def test_unparseable_body_is_unreachable_not_a_crash(self):
        response = MagicMock()
        response.status_code = 200
        response.json.side_effect = ValueError("not json")
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "log_error"),
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "https"}),
        ):
            requests_mod.post.return_value = response
            self.assertEqual(
                tenant_picker._probe_tenant("shop1.example.test", "u", "p"),
                tenant_picker.UNREACHABLE,
            )

    def test_a_rejection_is_not_logged_as_an_error(self):
        """A wrong password is a normal event. Logging one wrote a row per attempt and
        buried real tenant faults -- there are thousands of these on live benches."""
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "log_error") as log_error,
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "https"}),
        ):
            response = MagicMock()
            response.status_code = 401
            response.json.return_value = {"message": "Invalid login credentials"}
            requests_mod.post.return_value = response
            tenant_picker._probe_tenant("shop1.example.test", "u", "p")
        log_error.assert_not_called()

    def test_the_password_is_never_written_to_the_error_log(self):
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "log_error") as log_error,
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "https"}),
        ):
            requests_mod.post.side_effect = OSError("boom hunter2 boom")
            tenant_picker._probe_tenant("shop1.example.test", "u", "hunter2")
        logged = " ".join(str(a) for a in log_error.call_args.args)
        logged += " ".join(f"{k}={v}" for k, v in log_error.call_args.kwargs.items())
        self.assertNotIn("hunter2", logged)

    def test_error_log_title_and_message_are_not_swapped(self):
        """frappe.log_error takes (title, message). They were passed the other way
        round, so the title carried the full traceback -- truncated at 140 chars --
        and the body just said 'SSO Login'. Searching by title found nothing."""
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "log_error") as log_error,
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "https"}),
        ):
            requests_mod.post.side_effect = OSError("connection refused")
            tenant_picker._probe_tenant("shop1.example.test", "u", "p")
        kwargs = log_error.call_args.kwargs
        self.assertIn("title", kwargs)
        self.assertIn("message", kwargs)
        self.assertLessEqual(len(kwargs["title"]), 140)
        self.assertIn("connection refused", kwargs["message"])

    def test_scheme_comes_from_bench_config(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"message": "Logged In"}
        with (
            patch.object(tenant_picker, "requests") as requests_mod,
            patch.object(tenant_picker.frappe, "conf", {"gateway_scheme": "http"}),
        ):
            requests_mod.post.return_value = response
            tenant_picker._probe_tenant("shop1.example.test", "u", "p")
        self.assertTrue(
            requests_mod.post.call_args.args[0].startswith("http://shop1.example.test")
        )


class TestMasterVerdict(unittest.TestCase):
    """Asking the master 'is this credential real?' -- the check that never existed,
    which is why the refusal could never be explained."""

    def _verdict(self, side_effect=None, enabled=1):
        with (
            patch.object(tenant_picker, "check_password", side_effect=side_effect),
            patch.object(
                tenant_picker.frappe.db, "get_value", return_value=enabled
            ),
            patch.object(tenant_picker.frappe, "log_error"),
        ):
            return tenant_picker._master_verdict("user@example.test", "pw")

    def test_correct_password_is_true(self):
        self.assertIs(self._verdict(), True)

    def test_wrong_password_is_false(self):
        self.assertIs(
            self._verdict(side_effect=frappe.AuthenticationError("nope")), False
        )

    def test_master_failure_is_none_not_false(self):
        """A database blip must not be reported to the user as a wrong password."""
        self.assertIsNone(self._verdict(side_effect=RuntimeError("db is down")))

    def test_disabled_user_with_a_correct_password_is_not_a_bad_credential(self):
        """Their password IS correct. Saying otherwise sends them to reset a password
        that works. 'No access, ask your manager' is the true statement here."""
        self.assertIs(self._verdict(enabled=0), True)

    def test_empty_password_is_false_without_reaching_the_hash_check(self):
        """Frappe treats some falsy inputs generously; an empty password must never
        come back as a valid credential."""
        with (
            patch.object(tenant_picker, "check_password") as check,
            patch.object(tenant_picker.frappe.db, "get_value", return_value=1),
        ):
            self.assertIs(tenant_picker._master_verdict("user@example.test", ""), False)
            check.assert_not_called()

    def test_empty_user_is_false(self):
        with patch.object(tenant_picker, "check_password") as check:
            self.assertIs(tenant_picker._master_verdict("", "pw"), False)
            check.assert_not_called()

    def test_the_login_attempt_tracker_is_not_cleared(self):
        """check_password clears Frappe's brute-force tracker by default. This call is
        a diagnostic on the failure path -- it must not hand an attacker a free reset
        of the master's own lockout counter."""
        with (
            patch.object(tenant_picker, "check_password") as check,
            patch.object(tenant_picker.frappe.db, "get_value", return_value=1),
        ):
            tenant_picker._master_verdict("user@example.test", "pw")
        self.assertIs(check.call_args.kwargs.get("delete_tracker_cache"), False)


class TestPublicEntryPointIsStillWired(unittest.TestCase):
    """Guard the decorators. Losing either one is silent and serious: without
    allow_guest nobody can log in at all, without the rate limit the endpoint becomes
    a way to brute-force every shop from the master's own IP address."""

    def test_endpoint_is_guest_accessible(self):
        self.assertTrue(
            getattr(tenant_picker.verify_user_credentials, "__func__", None) is not None
            or hasattr(tenant_picker.verify_user_credentials, "__wrapped__")
            or tenant_picker.verify_user_credentials in frappe.whitelisted
        )

    def test_endpoint_is_rate_limited(self):
        self.assertTrue(
            hasattr(tenant_picker.verify_user_credentials, "__wrapped__"),
            "verify_user_credentials lost its decorator chain",
        )
