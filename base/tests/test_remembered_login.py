"""Tests for remembered account (password-only) login functionality in base app."""

from django.test import TestCase, Client, override_settings
from django.core.cache import cache
from unittest.mock import patch
from django.urls import reverse
from user.models import CustomUser


class RememberedAccountLoginTests(TestCase):
    """Test suite for trusted device remembered account login."""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.user = CustomUser.objects.create_user(
            phone_number="9876543210",
            first_name="Raju",
            last_name="Varma",
            password="securepassword123",
        )

    def test_login_with_remember_sets_signed_cookie(self):
        """Successful login with remember=True sets a signed remembered_account cookie."""
        response = self.client.post(
            reverse("base:login"),
            {
                "username": "9876543210",
                "password": "securepassword123",
                "remember": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("remembered_account", response.cookies)
        cookie_val = response.cookies["remembered_account"].value
        self.assertTrue(len(cookie_val) > 0)

    def test_login_without_remember_clears_cookie(self):
        """Successful login with remember unchecked deletes any existing cookie."""
        # Pre-set cookie
        self.client.cookies["remembered_account"] = "dummy-cookie"
        response = self.client.post(
            reverse("base:login"),
            {
                "username": "9876543210",
                "password": "securepassword123",
                # remember omitted/unchecked
            },
        )
        self.assertEqual(response.status_code, 302)
        # Check that cookie is deleted / expired
        self.assertEqual(response.cookies["remembered_account"].value, "")

    def test_get_login_page_with_remembered_cookie_shows_welcome_back(self):
        """GET /login/ with valid cookie renders password-only remembered view."""
        # First log in with remember=True
        self.client.post(
            reverse("base:login"),
            {
                "username": "9876543210",
                "password": "securepassword123",
                "remember": "on",
            },
        )
        # Log out (session cleared, cookie preserved)
        self.client.get(reverse("base:logout"))

        # Visit login page again
        response = self.client.get(reverse("base:login"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["remembered_user"])
        self.assertEqual(response.context["remembered_user"]["full_name"], "Raju Varma")
        self.assertEqual(response.context["remembered_user"]["masked_phone"], "•••••• 3210")
        self.assertContains(response, "Welcome Back")
        self.assertContains(response, "Raju Varma")
        self.assertContains(response, "•••••• 3210")
        self.assertContains(response, "Sign In as Raju")

    def test_get_login_with_switch_param(self):
        """GET /login/?switch=1 sets switch_account in context."""
        self.client.post(
            reverse("base:login"),
            {
                "username": "9876543210",
                "password": "securepassword123",
                "remember": "on",
            },
        )
        self.client.get(reverse("base:logout"))

        response = self.client.get(reverse("base:login") + "?switch=1")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["switch_account"])

    def test_forget_account_view(self):
        """Calling forget_account deletes the cookie and redirects to login."""
        self.client.post(
            reverse("base:login"),
            {
                "username": "9876543210",
                "password": "securepassword123",
                "remember": "on",
            },
        )
        self.client.get(reverse("base:logout"))

        response = self.client.get(reverse("base:forget_account"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("base:login"))
        self.assertEqual(response.cookies["remembered_account"].value, "")

    def test_deactivated_user_cookie_ignored(self):
        """If user is deactivated, remembered cookie is ignored."""
        self.client.post(
            reverse("base:login"),
            {
                "username": "9876543210",
                "password": "securepassword123",
                "remember": "on",
            },
        )
        self.client.get(reverse("base:logout"))

        # Deactivate user
        self.user.is_active = False
        self.user.save()

        response = self.client.get(reverse("base:login"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["remembered_user"])


@override_settings(LOGIN_THROTTLE_PAIR_LIMIT=2, LOGIN_THROTTLE_IP_LIMIT=5, LOGIN_THROTTLE_WINDOW=900)
class LoginProtectionTests(TestCase):
    """Exercise throttling at the routed login boundary, including cache failures."""

    def setUp(self):
        cache.clear()
        self.user = CustomUser.objects.create_user(phone_number="9876543210", first_name="Raju",
            password="Cedar-river-moonlight!57")
        self.url = reverse("base:login")

    def tearDown(self):
        cache.clear()

    def attempt(self, password="wrong", phone="9876543210", **headers):
        return self.client.post(self.url, {"username": phone, "password": password}, **headers)

    @patch("base.forms.authenticate", return_value=None)
    def test_pair_limit_blocks_before_authentication_and_returns_retry_after(self, authenticate):
        self.assertEqual(self.attempt().status_code, 200)
        self.assertEqual(self.attempt().status_code, 200)
        blocked = self.attempt()
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked["Retry-After"], "900")
        self.assertEqual(authenticate.call_count, 2)

    def test_success_clears_pair_counter_but_retains_ip_budget(self):
        self.attempt()
        response = self.attempt(password="Cedar-river-moonlight!57")
        self.assertEqual(response.status_code, 302)
        self.client.logout()
        self.assertEqual(self.attempt().status_code, 200)
        self.assertEqual(self.attempt().status_code, 200)
        self.assertEqual(self.attempt().status_code, 429)

    @patch("base.forms.authenticate", return_value=None)
    def test_rotating_phone_numbers_still_hits_ip_limit(self, authenticate):
        for index in range(5):
            self.assertEqual(self.attempt(phone=f"800000000{index}").status_code, 200)
        self.assertEqual(self.attempt(phone="8999999999").status_code, 429)
        self.assertEqual(authenticate.call_count, 5)
        from base.middleware import LoginThrottleMiddleware
        key = LoginThrottleMiddleware._key("pair", "127.0.0.1|8999999999")
        self.assertIsNone(cache.get(key))

    def test_forwarded_header_cannot_bypass_pair_limit(self):
        self.attempt(HTTP_X_FORWARDED_FOR="1.2.3.4")
        self.attempt(HTTP_X_FORWARDED_FOR="2.3.4.5")
        self.assertEqual(self.attempt(HTTP_X_FORWARDED_FOR="3.4.5.6").status_code, 429)

    def test_different_connection_ip_has_separate_pair_budget(self):
        self.attempt()
        self.attempt()
        self.assertEqual(self.attempt(REMOTE_ADDR="192.0.2.10").status_code, 200)

    def test_expired_counter_allows_a_fresh_attempt(self):
        import time
        self.attempt()
        self.attempt()
        future = time.time() + 901
        with patch("django.core.cache.backends.locmem.time.time", return_value=future):
            self.assertEqual(self.attempt().status_code, 200)

    @patch("base.forms.authenticate")
    @patch("base.middleware.cache.add", side_effect=ConnectionError("cache down"))
    def test_cache_failure_does_not_bypass_throttle(self, add, authenticate):
        self.assertEqual(self.attempt().status_code, 503)
        authenticate.assert_not_called()

    def test_counter_increments_are_atomic_for_parallel_requests(self):
        from concurrent.futures import ThreadPoolExecutor
        from base.middleware import LoginThrottleMiddleware
        with ThreadPoolExecutor(max_workers=8) as pool:
            counts = list(pool.map(lambda _: LoginThrottleMiddleware._increment("test-counter", 900), range(20)))
        self.assertEqual(sorted(counts), list(range(1, 21)))

    def test_admin_login_uses_same_throttle(self):
        from types import SimpleNamespace
        from django.test import RequestFactory
        from base.middleware import LoginThrottleMiddleware
        middleware = LoginThrottleMiddleware(lambda request: None)
        for expected in (None, None, 429):
            request = RequestFactory().post("/admin/login/", {"username": "9876543210"})
            request.resolver_match = SimpleNamespace(view_name="admin:login")
            response = middleware.process_view(request, None, (), {})
            self.assertEqual(response.status_code if response else None, expected)

    def test_inactive_account_cannot_login(self):
        self.user.is_active = False
        self.user.save()
        response = self.attempt(password="Cedar-river-moonlight!57")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_password_whitespace_is_not_silently_removed(self):
        self.user.set_password("  Cedar-river-moonlight!57  ")
        self.user.save()
        self.assertEqual(self.attempt(password="  Cedar-river-moonlight!57  ").status_code, 302)


    def test_authenticated_redirect_cannot_reset_another_accounts_budget(self):
        self.attempt()
        other = CustomUser.objects.create_user(phone_number="8000000000", first_name="Other",
            password="Another cedar moonlight 58!")
        self.client.force_login(other)
        self.assertEqual(self.attempt().status_code, 302)
        self.client.logout()
        self.assertEqual(self.attempt().status_code, 429)
