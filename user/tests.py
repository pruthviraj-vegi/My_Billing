"""Unit tests for user app (CustomUser, CustomUserManager, Salary, Transaction, and User views)."""

from decimal import Decimal
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from Billing.tests.helpers import create_test_user
from Billing.settings import STRONG_PASSWORD_VALIDATORS
from user.models import CustomUser, Salary, Transaction


class CustomUserModelTestCase(TestCase):
    """Test CustomUser model methods, managers, and properties."""

    def test_create_user_and_superuser(self):
        """Test manager create_user and create_superuser methods."""
        user = CustomUser.objects.create_user(
            phone_number="9876543210",
            first_name="john",
            last_name="doe",
            email="JOHN@EXAMPLE.COM",
            password="password123",
        )
        self.assertEqual(user.first_name, "John")
        self.assertEqual(user.last_name, "Doe")
        self.assertEqual(user.email, "john@example.com")
        self.assertTrue(user.profile_id.startswith("SSC@"))
        self.assertEqual(user.full_name, "John Doe")
        self.assertEqual(user.username, "John")
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

        superuser = CustomUser.objects.create_superuser(
            phone_number="9999999999",
            first_name="admin",
            password="password123",
        )
        self.assertTrue(superuser.is_staff)
        self.assertTrue(superuser.is_superuser)

    def test_salary_and_commission_properties(self):
        """Test user.current_salary and commission eligibility properties."""
        user = create_test_user(first_name="SalaryUser")

        # Initial salary
        salary1 = Salary.objects.create(
            user=user,
            amount=Decimal("15000.00"),
            commission=True,
            effective_from=timezone.now(),
        )

        self.assertEqual(user.current_salary, salary1)
        self.assertTrue(user.is_commission_eligible)
        self.assertTrue(user.commission)

        # Inactive user with commission salary should have inactive commission
        user.is_active = False
        user.save()
        self.assertFalse(user.is_commission_eligible)
        self.assertFalse(user.commission)

        # Reactivating user restores commission eligibility
        user.is_active = True
        user.save()
        self.assertTrue(user.is_commission_eligible)
        self.assertTrue(user.commission)

        # Update salary history (supersede old salary)
        salary1.effective_to = timezone.now()
        salary1.save()

        salary2 = Salary.objects.create(
            user=user,
            amount=Decimal("20000.00"),
            commission=False,
            effective_from=timezone.now(),
        )

        self.assertEqual(user.current_salary, salary2)
        self.assertFalse(user.is_commission_eligible)


class TransactionModelTestCase(TestCase):
    """Test Transaction model auto ID generation, credit/debit properties, and amounts."""

    def setUp(self):
        self.user = create_test_user(first_name="TxnUser")

    def test_transaction_id_generation(self):
        """Test auto-generated unique transaction ID format."""
        txn = Transaction.objects.create(
            user=self.user,
            transaction_type=Transaction.TransactionType.SALE,
            amount=Decimal("500.00"),
            payment_method=Transaction.PaymentMethod.CASH,
            created_by=self.user,
        )
        self.assertTrue(txn.transaction_id.startswith("TXN-"))

    def test_credit_debit_classification(self):
        """Test is_credit and is_debit properties."""
        sale_txn = Transaction.objects.create(
            user=self.user,
            transaction_type=Transaction.TransactionType.SALE,
            amount=Decimal("1000.00"),
        )
        self.assertTrue(sale_txn.is_credit)
        self.assertFalse(sale_txn.is_debit)
        self.assertEqual(sale_txn.get_display_amount(), Decimal("1000.00"))

        expense_txn = Transaction.objects.create(
            user=self.user,
            transaction_type=Transaction.TransactionType.EXPENSE,
            amount=Decimal("250.00"),
        )
        self.assertFalse(expense_txn.is_credit)
        self.assertTrue(expense_txn.is_debit)
        self.assertEqual(expense_txn.get_display_amount(), Decimal("-250.00"))


class UserViewsTestCase(TestCase):
    """Test user app views."""

    def setUp(self):
        self.admin = create_test_user(first_name="Admin", is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)
        self.test_user = create_test_user(first_name="RegularUser")

    def test_user_list_and_dashboard_views(self):
        """Test user list page and dashboard pages."""
        res_home = self.client.get(reverse("user:home"))
        self.assertEqual(res_home.status_code, 200)

        res_fetch = self.client.get(reverse("user:fetch"))
        self.assertEqual(res_fetch.status_code, 200)

        res_dash = self.client.get(reverse("user:dashboard"))
        self.assertEqual(res_dash.status_code, 200)

        res_dash_fetch = self.client.get(reverse("user:dashboard_fetch"))
        self.assertEqual(res_dash_fetch.status_code, 200)

    def test_user_detail_and_status_views(self):
        """Test user detail page and status change endpoint."""
        res_detail = self.client.get(reverse("user:detail", kwargs={"pk": self.test_user.pk}))
        self.assertEqual(res_detail.status_code, 200)

        res_status = self.client.post(
            reverse("user:change_status", kwargs={"user_id": self.test_user.pk}),
            {"is_active": "false"},
        )
        self.assertEqual(res_status.status_code, 302)
        self.test_user.refresh_from_db()
        self.assertFalse(self.test_user.is_active)

    def test_salary_and_transaction_creation_views(self):
        """Test salary and transaction create views."""
        res_salary = self.client.post(
            reverse("user:salary_create", kwargs={"user_id": self.test_user.pk}),
            {
                "amount": "12000.00",
                "commission": "on",
                "effective_from": "2026-08-03 12:00:00",
            },
        )
        self.assertEqual(res_salary.status_code, 302)
        self.assertTrue(self.test_user.salaries.exists())

        res_txn = self.client.post(
            reverse("user:transaction_create", kwargs={"user_id": self.test_user.pk}),
            {
                "transaction_type": "SALARY",
                "amount": "500.00",
                "payment_method": "CASH",
                "description": "Performance bonus",
                "date": "2026-08-03 12:00:00",
            },
        )
        self.assertEqual(res_txn.status_code, 302)

    def test_user_commission_page_active_and_inactive_status(self):
        """Test user commission page shows active commission when user is active and inactive when user is inactive."""
        # Create salary with commission for test user
        Salary.objects.create(
            user=self.test_user,
            amount=Decimal("15000.00"),
            commission=True,
            effective_from=timezone.now(),
        )

        # Active user - commission is active
        res_active = self.client.get(reverse("user:commission", kwargs={"user_id": self.test_user.pk}))
        self.assertEqual(res_active.status_code, 200)
        self.assertTrue(res_active.context["is_commission_active"])
        self.assertContains(res_active, "Commission Active")

        # Inactive user - commission should be inactive
        self.test_user.is_active = False
        self.test_user.save()

        res_inactive = self.client.get(reverse("user:commission", kwargs={"user_id": self.test_user.pk}))
        self.assertEqual(res_inactive.status_code, 200)
        self.assertFalse(res_inactive.context["is_commission_active"])
        self.assertContains(res_inactive, "Commission Inactive")
        self.assertContains(res_inactive, "User is Inactive:")

    def test_user_commission_filter_active_and_inactive(self):
        """Test user list commission filter respects user active/inactive status."""
        Salary.objects.create(
            user=self.test_user,
            amount=Decimal("15000.00"),
            commission=True,
            effective_from=timezone.now(),
        )

        # Active user with commission matches commission=yes
        res_yes = self.client.get(reverse("user:fetch"), {"commission": "yes"})
        self.assertEqual(res_yes.status_code, 200)
        self.assertContains(res_yes, self.test_user.first_name)

        # Inactivate user - should not match commission=yes
        self.test_user.is_active = False
        self.test_user.save()

        res_yes_inactive = self.client.get(reverse("user:fetch"), {"commission": "yes"})
        self.assertEqual(res_yes_inactive.status_code, 200)
        self.assertNotContains(res_yes_inactive, self.test_user.first_name)

        # Inactive user matches commission=no
        res_no = self.client.get(reverse("user:fetch"), {"commission": "no"})
        self.assertEqual(res_no.status_code, 200)
        self.assertContains(res_no, self.test_user.first_name)

    def test_user_filter_drawer_and_sorting(self):
        """Test home view context and fetch filters for status, group, staff_status, email, salary, and dates."""
        from django.contrib.auth.models import Group

        # 1. Home page context has groups and slider_max_salary
        res_home = self.client.get(reverse("user:home"))
        self.assertEqual(res_home.status_code, 200)
        self.assertIn("groups", res_home.context)
        self.assertIn("slider_max_salary", res_home.context)

        # 2. Setup users for filter verification
        managers_group = Group.objects.create(name="Managers")
        self.test_user.groups.add(managers_group)
        self.test_user.email = "regular@example.com"
        self.test_user.save()

        Salary.objects.create(
            user=self.test_user,
            amount=Decimal("25000.00"),
            effective_from=timezone.now(),
        )

        # Test group filter
        res_group = self.client.get(reverse("user:fetch"), {"group": str(managers_group.id)})
        self.assertEqual(res_group.status_code, 200)
        self.assertContains(res_group, self.test_user.first_name)

        # Test staff status filter
        res_staff = self.client.get(reverse("user:fetch"), {"staff_status": "superuser"})
        self.assertEqual(res_staff.status_code, 200)
        self.assertContains(res_staff, self.admin.first_name)
        self.assertNotContains(res_staff, self.test_user.first_name)

        res_regular = self.client.get(reverse("user:fetch"), {"staff_status": "regular"})
        self.assertEqual(res_regular.status_code, 200)
        self.assertContains(res_regular, self.test_user.first_name)
        self.assertNotContains(res_regular, self.admin.first_name)

        # Test salary range filter
        res_sal_match = self.client.get(reverse("user:fetch"), {"min_salary": "20000", "max_salary": "30000"})
        self.assertEqual(res_sal_match.status_code, 200)
        self.assertContains(res_sal_match, self.test_user.first_name)

        res_sal_nomatch = self.client.get(reverse("user:fetch"), {"min_salary": "30000"})
        self.assertEqual(res_sal_nomatch.status_code, 200)
        self.assertNotContains(res_sal_nomatch, self.test_user.first_name)

        # Test has_email and has_salary
        res_email = self.client.get(reverse("user:fetch"), {"has_email": "1"})
        self.assertEqual(res_email.status_code, 200)
        self.assertContains(res_email, self.test_user.first_name)

        res_salary = self.client.get(reverse("user:fetch"), {"has_salary": "1"})
        self.assertEqual(res_salary.status_code, 200)
        self.assertContains(res_salary, self.test_user.first_name)

        # Test sorting
        res_sort = self.client.get(reverse("user:fetch"), {"sort": "full_name"})
        self.assertEqual(res_sort.status_code, 200)



@override_settings(AUTH_PASSWORD_VALIDATORS=STRONG_PASSWORD_VALIDATORS)
class PasswordProtectionTests(TestCase):
    """Password policy must protect reset and admin-created accounts."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.admin = create_test_user(is_staff=True, is_superuser=True)
        self.user = create_test_user(first_name="HarborCedarRidge")
        self.client.force_login(self.admin)

    def test_password_rules_reject_short_common_and_numeric_values(self):
        from user.forms import PasswordResetForm
        for password, code in (("1234", "password_too_short"),
                               ("password", "password_too_common"),
                               ("1234567890123456", "password_entirely_numeric")):
            with self.subTest(password=password):
                form = PasswordResetForm({"new_password": password, "confirm_password": password}, user=self.user)
                self.assertFalse(form.is_valid())
                self.assertIn(code, [error.code for error in form.errors.as_data()["new_password"]])

    def test_password_similarity_uses_target_user(self):
        from user.forms import PasswordResetForm
        form = PasswordResetForm({"new_password": "HarborCedarRidge",
            "confirm_password": "HarborCedarRidge"}, user=self.user)
        self.assertFalse(form.is_valid())
        self.assertIn("password_too_similar", [e.code for e in form.errors.as_data()["new_password"]])

    def test_strong_phrase_and_matching_confirmation(self):
        from user.forms import PasswordResetForm
        password = "Cedar river moonlight 57!"
        form = PasswordResetForm({"new_password": password, "confirm_password": password}, user=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        mismatch = PasswordResetForm({"new_password": password, "confirm_password": password + "other"}, user=self.user)
        self.assertFalse(mismatch.is_valid())

    def test_weak_password_reset_leaves_hash_unchanged(self):
        before = self.user.password
        response = self.client.post(reverse("user:reset_password", args=[self.user.pk]),
            {"new_password": "1234", "confirm_password": "1234"})
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, before)
        self.assertContains(response, "12 characters")
        self.assertNotContains(response, 'Simple passwords like')

    def test_strong_password_reset_changes_hash_and_preserves_spaces(self):
        password = "  Cedar river moonlight 57!  "
        response = self.client.post(reverse("user:reset_password", args=[self.user.pk]),
            {"new_password": password, "confirm_password": password})
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(password))
        self.assertFalse(self.user.check_password(password.strip()))

    def test_reset_still_requires_permission(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("user:reset_password", args=[self.admin.pk]),
            {"new_password": "Cedar river moonlight 57!", "confirm_password": "Cedar river moonlight 57!"})
        self.assertEqual(response.status_code, 403)

    def test_admin_creation_rejects_weak_password(self):
        from user.forms import AdminCustomUserCreationForm
        form = AdminCustomUserCreationForm({"phone_number": "7777777777", "first_name": "NewStaff",
            "password1": "1234", "password2": "1234"})
        self.assertFalse(form.is_valid())
        self.assertIn("password2", form.errors)

    def test_admin_created_password_is_hashed_exactly_once(self):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from user.forms import AdminCustomUserCreationForm
        from user.admin import CustomUserAdmin
        password = "Cedar river moonlight 57!"
        form = AdminCustomUserCreationForm({"phone_number": "7777777777", "first_name": "NewStaff",
            "password1": password, "password2": password})
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save(commit=False)
        CustomUserAdmin(CustomUser, AdminSite()).save_model(RequestFactory().post("/"), user, form, change=False)
        user.refresh_from_db()
        self.assertTrue(user.check_password(password))


@override_settings(AUTH_PASSWORD_VALIDATORS=[])
class PersonalPasswordTests(TestCase):
    """Personal mode accepts simple passwords while retaining matching and hashing."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.admin = create_test_user(is_staff=True, is_superuser=True)
        self.user = create_test_user()

    def test_simple_password_accepted_and_confirmation_still_required(self):
        from user.forms import PasswordResetForm
        form = PasswordResetForm({"new_password": "1234", "confirm_password": "1234"}, user=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIn("1234", " ".join(form.password_requirements))
        mismatch = PasswordResetForm({"new_password": "1234", "confirm_password": "different"}, user=self.user)
        self.assertFalse(mismatch.is_valid())
        blank = PasswordResetForm({"new_password": "", "confirm_password": ""}, user=self.user)
        self.assertFalse(blank.is_valid())

    def test_reset_to_1234_and_login_works(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("user:reset_password", args=[self.user.pk]),
            {"new_password": "1234", "confirm_password": "1234"})
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("1234"))
        self.assertNotEqual(self.user.password, "1234")
        self.client.logout()
        response = self.client.post(reverse("base:login"),
            {"username": self.user.phone_number, "password": "1234"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_admin_creation_accepts_1234(self):
        from user.forms import AdminCustomUserCreationForm
        form = AdminCustomUserCreationForm({"phone_number": "7777777777", "first_name": "PersonalStaff",
            "password1": "1234", "password2": "1234"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.save().check_password("1234"))
