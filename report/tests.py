from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from customer.models import Customer, CustomerCreditSummary
from notification.models import MessageLog, MessageStatusChoices, Notification
from notification.tasks import send_customer_message_task

User = get_user_model()


class ReportStatementsTests(TestCase):
    """
    Test cases for asynchronous report statements and messaging endpoints.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            first_name="Test",
            phone_number="1234567890",
            password="testpassword",
            email="test@example.com",
        )
        self.customer = Customer.objects.create(
            name="Test Customer", phone_number="9999999999", created_by=self.user
        )
        self.user.user_permissions.add(Permission.objects.get(
            content_type__app_label="customer", codename="view_customercreditsummary"))

    def test_balance_requires_login(self):
        response = self.client.get(
            reverse("report:send_balance", kwargs={"pk": self.customer.pk})
        )
        self.assertEqual(response.status_code, 302)

    @patch("report.statements.send_customer_message_task.delay")
    def test_balance_queues_task_and_creates_log(self, mock_delay):
        summary, _ = CustomerCreditSummary.objects.get_or_create(customer=self.customer)
        summary.balance_amount = 250.50
        summary.save()

        self.client.login(phone_number="1234567890", password="testpassword")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                reverse("report:send_balance", kwargs={"pk": self.customer.pk})
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertIn("queued in background", data["message"])

        mock_delay.assert_called_once()

        log = MessageLog.objects.get(id=data["log_id"])
        self.assertEqual(log.customer, self.customer)
        self.assertEqual(log.message_type, "balance")

    @patch("report.statements.send_customer_message_task.delay")
    def test_balance_prevents_duplicate_sending(self, mock_delay):
        self.client.login(phone_number="1234567890", password="testpassword")

        with self.captureOnCommitCallbacks(execute=True):
            res1 = self.client.get(
                reverse("report:send_balance", kwargs={"pk": self.customer.pk})
            )
        self.assertTrue(res1.json()["success"])
        self.assertEqual(mock_delay.call_count, 1)

        with self.captureOnCommitCallbacks(execute=True):
            res2 = self.client.get(
                reverse("report:send_balance", kwargs={"pk": self.customer.pk})
            )
        self.assertFalse(res2.json()["success"])
        self.assertIn("already in progress or was sent recently", res2.json()["message"])
        self.assertEqual(mock_delay.call_count, 1)

    @patch("notification.tasks.send_template")
    def test_send_customer_message_task_executes_successfully(self, mock_send_template):
        mock_send_template.return_value = {"success": True}

        log = MessageLog.objects.create(
            user=self.user,
            customer=self.customer,
            message_type="balance",
            phone_number=self.customer.phone_number,
        )

        send_customer_message_task(log.id)

        log.refresh_from_db()
        self.assertEqual(log.status, MessageStatusChoices.SENT)

        notif = Notification.objects.filter(user=self.user).first()
        self.assertIsNotNone(notif)
        self.assertIn("Balance Sent Successfully", notif.title)

    @patch("report.statements.send_customer_message_task.delay")
    def test_broker_down_marks_log_as_failed(self, mock_delay):
        mock_delay.side_effect = Exception("Connection to Redis refused")

        self.client.login(phone_number="1234567890", password="testpassword")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                reverse("report:send_balance", kwargs={"pk": self.customer.pk})
            )
        self.assertEqual(response.status_code, 200)

        data = response.json()
        log = MessageLog.objects.get(id=data["log_id"])
        self.assertEqual(log.status, MessageStatusChoices.FAILED)
        self.assertIn("Broker unavailable", log.error_message)

    @patch("notification.tasks.send_template")
    def test_task_failure_marks_log_failed_and_notifies(self, mock_send_template):
        mock_send_template.return_value = {"success": False, "detail": "Invalid phone number"}

        log = MessageLog.objects.create(
            user=self.user,
            customer=self.customer,
            message_type="balance",
            phone_number=self.customer.phone_number,
        )

        with patch.object(send_customer_message_task.request, "retries", 2):
            send_customer_message_task(log.id)

        log.refresh_from_db()
        self.assertEqual(log.status, MessageStatusChoices.FAILED)

        notif = Notification.objects.filter(user=self.user, notification_type="balance_failed").first()
        self.assertIsNotNone(notif)
        self.assertIn("Delivery Failed", notif.title)

    @patch("notification.tasks.send_template")
    @patch("notification.tasks.generate_statement_pdf")
    def test_statement_message_type_execution(self, mock_pdf, mock_send_template):
        mock_pdf.return_value = {"url": "http://example.com/stmt.pdf", "filename": "stmt.pdf"}
        mock_send_template.return_value = {"success": True}

        log = MessageLog.objects.create(
            user=self.user,
            customer=self.customer,
            message_type="statement",
            phone_number=self.customer.phone_number,
            payload_data={"start_date": "2026-01-01", "end_date": "2026-01-31"},
        )

        send_customer_message_task(log.id)

        log.refresh_from_db()
        self.assertEqual(log.status, MessageStatusChoices.SENT)
        mock_pdf.assert_called_once()
        mock_send_template.assert_called_once()


class PdfCleanupServiceTests(TestCase):
    """Tests for PdfCleanupService.cleanup_stale_jobs() and .cleanup_old()."""

    def setUp(self):
        from report.models import PdfJob, StatusChoices
        self.StatusChoices = StatusChoices
        self.PdfJob = PdfJob
        self.user = User.objects.create_user(
            first_name="Cleanup",
            phone_number="9999999991",
            password="testpass123",
        )

    def test_cleanup_stale_marks_old_pending_as_failed(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.PENDING,
        )
        self.PdfJob.objects.filter(id=job.id).update(
            created_at=timezone.now() - timedelta(minutes=20)
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_stale_jobs(minutes=10)
        self.assertEqual(count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, self.StatusChoices.FAILED)
        self.assertIn("timed out", job.error_message)

    def test_cleanup_stale_ignores_recent_jobs(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.PENDING,
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_stale_jobs(minutes=30)
        self.assertEqual(count, 0)
        job.refresh_from_db()
        self.assertEqual(job.status, self.StatusChoices.PENDING)

    def test_cleanup_stale_marks_processing_as_failed(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.PROCESSING,
        )
        self.PdfJob.objects.filter(id=job.id).update(
            created_at=timezone.now() - timedelta(minutes=15)
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_stale_jobs(minutes=5)
        self.assertEqual(count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, self.StatusChoices.FAILED)

    def test_cleanup_stale_ignores_done_jobs(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.DONE,
        )
        self.PdfJob.objects.filter(id=job.id).update(
            created_at=timezone.now() - timedelta(minutes=20)
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_stale_jobs(minutes=10)
        self.assertEqual(count, 0)

    def test_cleanup_old_deletes_completed_jobs(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.DONE,
        )
        self.PdfJob.objects.filter(id=job.id).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_old(days=30)
        self.assertEqual(count, 1)
        self.assertFalse(self.PdfJob.objects.filter(id=job.id).exists())

    def test_cleanup_old_ignores_recent_completed(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.DONE,
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_old(days=30)
        self.assertEqual(count, 0)
        self.assertTrue(self.PdfJob.objects.filter(id=job.id).exists())

    def test_cleanup_old_deletes_failed_jobs(self):
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.FAILED,
        )
        self.PdfJob.objects.filter(id=job.id).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        from report.services import PdfCleanupService
        count = PdfCleanupService.cleanup_old(days=30)
        self.assertEqual(count, 1)


class PdfJobViewsTests(TestCase):
    """Tests for PdfJob views including delete_pdf_job."""

    def setUp(self):
        from report.models import PdfJob, StatusChoices
        self.PdfJob = PdfJob
        self.StatusChoices = StatusChoices
        self.user = User.objects.create_user(
            first_name="JobUser",
            phone_number="9999999992",
            password="testpass123",
        )
        self.other_user = User.objects.create_user(
            first_name="OtherUser",
            phone_number="9999999993",
            password="testpass123",
        )

    def test_delete_pdf_job_requires_post(self):
        self.client.login(phone_number="9999999992", password="testpass123")
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.DONE,
        )
        response = self.client.get(
            reverse("report:delete_pdf_job", kwargs={"job_id": job.id})
        )
        self.assertEqual(response.status_code, 405)

    def test_delete_pdf_job_success(self):
        self.client.login(phone_number="9999999992", password="testpass123")
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.DONE,
        )
        response = self.client.post(
            reverse("report:delete_pdf_job", kwargs={"job_id": job.id})
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertFalse(self.PdfJob.objects.filter(id=job.id).exists())

    def test_delete_pdf_job_other_user_forbidden(self):
        self.client.login(phone_number="9999999993", password="testpass123")
        job = self.PdfJob.objects.create(
            created_by=self.user,
            job_type="test_job",
            status=self.StatusChoices.DONE,
        )
        response = self.client.post(
            reverse("report:delete_pdf_job", kwargs={"job_id": job.id})
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(self.PdfJob.objects.filter(id=job.id).exists())

    @patch("report.tasks.generate_variants_pdf_task.delay")
    def test_request_variants_pdf_captures_all_filter_parameters(self, mock_task):
        """Ensure request_variants_pdf captures price, discount, and attribute filters."""
        from report.views import build_variants_context

        self.user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="inventory",
            codename__in=["view_productvariant", "export_reports"],
        ))
        self.client.login(phone_number="9999999992", password="testpass123")
        payload = {
            "search": "cotton",
            "category": "1",
            "color": "2",
            "size": "3",
            "status": "available",
            "stock": "in_stock",
            "sort": "-mrp",
            "min_price": "100.00",
            "max_price": "500.00",
            "discount_only": "1",
            "discount_type": "percent",
            "min_discount": "10",
            "max_discount": "50",
        }
        response = self.client.post(reverse("report:request_variants_pdf"), data=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("job_id", data)

        job = self.PdfJob.objects.get(id=data["job_id"])
        self.assertEqual(job.job_type, "variants_report")
        for key, val in payload.items():
            self.assertEqual(job.parameters.get(key), val)

        mock_task.assert_called_once_with(str(job.id))

        # Also verify build_variants_context accepts these parameters cleanly
        context = build_variants_context(job.parameters)
        self.assertIn("variants", context)
        self.assertIn("total_outstanding", context)
        self.assertIn("total_count", context)




class ReportPermissionTests(TestCase):
    """Role checks must guard direct URLs, job dispatch, and owned download URLs."""

    endpoints = {
        "invoice_pdf": ("invoice.view_invoice",),
        "direct_print_invoice": ("invoice.view_invoice",),
        "estimate_pdf": ("cart.view_cart",),
        "direct_print_estimate": ("cart.view_cart",),
        "barcode": ("inventory.view_productvariant",),
        "customers_pdf": ("customer.view_customer", "customer.export_customers"),
        "credit_customers_pdf": ("customer.view_customercreditsummary", "customer.export_customers"),
        "credit_ind_pdf": ("customer.view_customercreditsummary", "customer.export_customers"),
        "suppliers_pdf": ("supplier.view_supplier", "supplier.download_report"),
        "purchase_orders_pdf": ("supplier.view_supplierinvoice", "supplier.download_report"),
        "supplier_ind_pdf": ("supplier.view_supplier", "supplier.view_supplierinvoice",
                             "supplier.view_supplierpayment", "supplier.download_report"),
        "variants_pdf": ("inventory.view_productvariant", "inventory.export_reports"),
        "damaged_stock_pdf": ("inventory.view_productvariant", "inventory.export_reports"),
        "invoice_report_pdf": ("invoice.view_invoice",),
        "request_variants_pdf": ("inventory.view_productvariant", "inventory.export_reports"),
        "request_invoice_report_pdf": ("invoice.view_invoice",),
        "send_estimate": ("cart.view_cart",),
        "send_invoice": ("invoice.view_invoice",),
        "send_pdf_statement": ("customer.view_customercreditsummary", "customer.export_customers"),
        "send_text": ("customer.view_payment",),
        "send_balance": ("customer.view_customercreditsummary",),
    }
    object_routes = {"invoice_pdf", "direct_print_invoice", "estimate_pdf", "direct_print_estimate",
                     "barcode", "credit_ind_pdf", "supplier_ind_pdf", "send_invoice", "send_estimate",
                     "send_pdf_statement", "send_text", "send_balance"}

    def setUp(self):
        from Billing.tests.helpers import create_test_user
        self.user = create_test_user()
        self.other_user = create_test_user()
        self.client.force_login(self.user)

    def grant(self, permissions):
        selected = []
        for permission in permissions:
            app, code = permission.split(".")
            selected.append(Permission.objects.get(content_type__app_label=app, codename=code))
        self.user.user_permissions.set(selected)

    def url(self, name):
        return reverse("report:" + name, kwargs={"pk": 999999} if name in self.object_routes else {})

    @patch("report.tasks.generate_variants_pdf_task.delay")
    @patch("report.tasks.generate_invoice_report_pdf_task.delay")
    @patch("report.statements.send_customer_message_task.delay")
    def test_direct_urls_deny_unprivileged_users_before_work(self, message, invoices, variants):
        from report.models import PdfJob
        for name in self.endpoints:
            with self.subTest(endpoint=name):
                method = self.client.post if name.startswith("request_") else self.client.get
                self.assertEqual(method(self.url(name)).status_code, 403)
        self.assertFalse(PdfJob.objects.exists())
        self.assertFalse(MessageLog.objects.exists())
        message.assert_not_called()
        invoices.assert_not_called()
        variants.assert_not_called()

    def test_each_required_permission_is_enforced(self):
        for name, required in self.endpoints.items():
            for missing in required:
                with self.subTest(endpoint=name, missing=missing):
                    self.grant([permission for permission in required if permission != missing])
                    method = self.client.post if name.startswith("request_") else self.client.get
                    self.assertEqual(method(self.url(name)).status_code, 403)

    @patch("report.views.generate_pdf")
    @patch("report.views.build_invoice_report_context", return_value={})
    def test_invoice_view_permission_allows_report_generation(self, context, pdf):
        from django.http import HttpResponse
        pdf.return_value = HttpResponse(b"test PDF", content_type="application/pdf")
        self.grant(["invoice.view_invoice"])
        response = self.client.get(self.url("invoice_report_pdf"))
        self.assertEqual(response.status_code, 200)
        pdf.assert_called_once()

    @patch("report.tasks.generate_invoice_report_pdf_task.delay")
    def test_authorized_invoice_job_is_queued(self, task):
        self.grant(["invoice.view_invoice"])
        response = self.client.post(self.url("request_invoice_report_pdf"))
        self.assertEqual(response.status_code, 200)
        task.assert_called_once_with(response.json()["job_id"])

    def test_job_status_requires_ownership_and_current_export_permissions(self):
        from report.models import PdfJob, StatusChoices
        job = PdfJob.objects.create(created_by=self.user, job_type="variants_report",
            status=StatusChoices.DONE, file="pdf_jobs/test.pdf")
        url = reverse("report:pdf_job_status", args=[job.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.grant(["inventory.view_productvariant", "inventory.export_reports"])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["download_url"], job.download_url)
        self.grant(["inventory.view_productvariant"])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(job.download_url).status_code, 403)
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(job.download_url).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    @patch("report.views.upload_pdf_to_r2")
    @patch("report.views.HTML")
    @patch("report.views._render_pdf_html", return_value="")
    def test_uploaded_pdfs_receive_distinct_keys(self, render, html, upload):
        from report.views import generate_pdf
        html.return_value.write_pdf.return_value = b"pdf"
        for _ in range(2):
            generate_pdf("template", "invoice", {}, upload_to_r2=True)
        keys = [call.kwargs["filename"] for call in upload.call_args_list]
        self.assertEqual(len(set(keys)), 2)

    def test_cart_and_supplier_permissions_precede_record_lookup(self):
        route = reverse("cart:manage_cart_item", args=[999999])
        for method in (self.client.put, self.client.delete):
            self.assertEqual(method(route).status_code, 403)
        for name in ("report", "report_fetch"):
            self.assertEqual(self.client.get(reverse("supplier:" + name, args=[999999])).status_code, 403)
        route = reverse("supplier:auto_reallocate", args=[999999])
        self.assertEqual(self.client.post(route).status_code, 403)
        self.grant(["supplier.change_supplierpayment"])
        self.assertEqual(self.client.get(route).status_code, 405)

    def test_download_list_filters_revoked_and_unknown_report_types(self):
        from django.http import HttpResponse
        from report.models import PdfJob
        invoice = PdfJob.objects.create(created_by=self.user, job_type="invoice_report")
        PdfJob.objects.create(created_by=self.user, job_type="variants_report")
        PdfJob.objects.create(created_by=self.user, job_type="unknown")
        PdfJob.objects.create(created_by=self.other_user, job_type="invoice_report")
        self.grant(["invoice.view_invoice"])
        with patch("report.views_jobs.render_paginated_response", return_value=HttpResponse()) as render:
            self.assertEqual(self.client.get(reverse("report:downloads_fetch")).status_code, 200)
            self.assertEqual(list(render.call_args.args[1].values_list("pk", flat=True)), [invoice.pk])

    def test_anonymous_requests_still_redirect_to_login(self):
        self.client.logout()
        for name in self.endpoints:
            with self.subTest(endpoint=name):
                method = self.client.post if name.startswith("request_") else self.client.get
                self.assertEqual(method(self.url(name)).status_code, 302)


    @patch("report.tasks.generate_variants_pdf_task.delay")
    def test_group_role_grants_and_revokes_async_export(self, task):
        from django.contrib.auth.models import Group
        role = Group.objects.create(name="Inventory report exporters")
        permissions = Permission.objects.filter(content_type__app_label="inventory",
            codename__in=["view_productvariant", "export_reports"])
        self.assertEqual(permissions.count(), 2)
        role.permissions.set(permissions)
        self.user.groups.add(role)
        response = self.client.post(self.url("request_variants_pdf"))
        self.assertEqual(response.status_code, 200)
        task.assert_called_once()
        role.permissions.remove(Permission.objects.get(content_type__app_label="inventory",
            codename="export_reports"))
        self.assertEqual(self.client.post(self.url("request_variants_pdf")).status_code, 403)
        self.assertEqual(task.call_count, 1)

    @patch("notification.tasks.send_template", return_value={"success": True})
    @patch("report.views.upload_pdf_to_r2", return_value="https://example.com/estimate.pdf")
    @patch("report.statements.send_customer_message_task.delay")
    def test_walk_in_estimate_survives_checkout(self, delay, upload, send):
        from Billing.tests.helpers import create_test_cart, create_test_variant
        from cart.models import CartItem

        self.grant(["cart.view_cart"])
        cart = create_test_cart(user=self.user)
        url = reverse("report:send_estimate", args=[cart.pk])
        self.assertContains(self.client.get(reverse("cart:get_cart_data", args=[cart.pk])), url)
        phone = {"phone": "+91 98765 43210"}
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, phone).status_code, 400)
        CartItem.objects.create(cart=cart, product_variant=create_test_variant(), quantity=2, price=125)
        self.assertEqual(self.client.post(url, {"phone": "invalid"}).status_code, 400)
        self.assertFalse(MessageLog.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, phone)
        self.assertEqual(response.status_code, 200)
        log = MessageLog.objects.get()
        delay.assert_called_once_with(log.pk)
        self.assertIsNone(log.customer_id)
        self.assertIn("250", log.payload_data["html"])
        self.assertIn("computer-generated estimate", log.payload_data["html"])
        digest = log.payload_data["content_hash"]
        self.assertEqual(self.client.post(url, phone).status_code, 409)
        filename = f"Estimate-{cart.pk}.pdf"
        cart.delete()
        send_customer_message_task.run(log.pk)
        log.refresh_from_db()
        self.assertEqual(log.status, MessageStatusChoices.SENT)
        self.assertEqual(log.payload_data["content_hash"], digest)
        self.assertNotIn("html", log.payload_data)
        self.assertTrue(upload.call_args.kwargs["file_obj"].getvalue().startswith(b"%PDF"))
        self.assertEqual(send.call_args.args[1], "9876543210")
        self.assertEqual(send.call_args.args[-2:], (upload.return_value, filename))

    def test_estimate_cooldown_tracks_recipient_and_content(self):
        from Billing.tests.helpers import create_test_cart, create_test_variant
        from cart.models import CartItem

        self.grant(["cart.view_cart"])
        cart = create_test_cart(user=self.user)
        item = CartItem.objects.create(cart=cart, product_variant=create_test_variant(), quantity=1, price=125)
        url = reverse("report:send_estimate", args=[cart.pk])
        phone = {"phone": "9876543210"}
        self.assertEqual(self.client.post(url, phone).status_code, 200)
        first = MessageLog.objects.get()
        item.quantity = 2
        item.save()
        self.assertEqual(self.client.post(url, phone).status_code, 409)
        self.assertEqual(self.client.post(url, {"phone": "9876543211"}).status_code, 200)
        first.status = MessageStatusChoices.SENT
        first.save()
        self.assertEqual(self.client.post(url, phone).status_code, 200)
        revised = MessageLog.objects.first()
        revised.status = MessageStatusChoices.SENT
        revised.save()
        self.assertEqual(self.client.post(url, phone).status_code, 409)
        MessageLog.objects.filter(pk=revised.pk).update(updated_at=timezone.now() - timedelta(seconds=61))
        self.assertEqual(self.client.post(url, phone).status_code, 200)

    def test_estimate_assets_resolve_from_source_and_collected_files(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from weasyprint.urls import fetch
        from report.views import EstimateAssetFetcher

        with fetch(EstimateAssetFetcher(), "file:///static/styles/A5.css") as response:
            self.assertIn(b"@page", response.read())
        with TemporaryDirectory() as root, self.settings(
            STATIC_ROOT=root, STATIC_URL="https://cdn.example.com/assets/"
        ):
            Path(root, "collected.css").write_bytes(b"body {}")
            with fetch(EstimateAssetFetcher(), "https://cdn.example.com/assets/collected.css?v=1") as response:
                self.assertEqual(response.read(), b"body {}")
