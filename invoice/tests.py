"""
Tests for the invoice app services: ReturnInvoiceService.approve/process
and InvoiceCancellationService.cancel.

Replaces the placeholder tests.py.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from invoice.services import ReturnInvoiceService, InvoiceCancellationService
from invoice.choices import RefundStatusChoices, PaymentTypeChoices, PaymentStatusChoices
from invoice.models import ReturnInvoice
from Billing.tests.helpers import (
    create_test_user,
    create_test_customer,
    create_test_invoice,
    create_test_variant,
)


class ReturnInvoiceServiceTests(TestCase):
    """Tests for ReturnInvoiceService.approve() and .process()."""

    def setUp(self):
        self.user = create_test_user(is_staff=True)
        self.customer = create_test_customer(created_by=self.user)
        self.invoice = create_test_invoice(
            customer=self.customer,
            sold_by=self.user,
            created_by=self.user,
            amount=Decimal("1000.00"),
            payment_type="CASH",
            payment_status="PAID",
        )
        self.return_inv = ReturnInvoice.objects.create(
            invoice=self.invoice,
            customer=self.customer,
            total_amount=Decimal("500.00"),
            status=RefundStatusChoices.PENDING,
            created_by=self.user,
        )

    def test_approve_changes_status(self):
        ReturnInvoiceService.approve(self.return_inv, self.user)
        self.return_inv.refresh_from_db()
        self.assertEqual(self.return_inv.status, RefundStatusChoices.APPROVED)
        self.assertEqual(self.return_inv.approved_by, self.user)
        self.assertIsNotNone(self.return_inv.approved_date)

    def test_approve_non_pending_raises(self):
        self.return_inv.status = RefundStatusChoices.APPROVED
        self.return_inv.save()
        with self.assertRaises(ValidationError) as ctx:
            ReturnInvoiceService.approve(self.return_inv, self.user)
        self.assertIn("Only pending returns", str(ctx.exception))

    def test_process_changes_status(self):
        self.return_inv.status = RefundStatusChoices.APPROVED
        self.return_inv.save()
        ReturnInvoiceService.process(self.return_inv, self.user)
        self.return_inv.refresh_from_db()
        self.assertEqual(self.return_inv.status, RefundStatusChoices.COMPLETED)
        self.assertEqual(self.return_inv.processed_by, self.user)

    def test_process_non_approved_raises(self):
        with self.assertRaises(ValidationError) as ctx:
            ReturnInvoiceService.process(self.return_inv, self.user)
        self.assertIn("approved", str(ctx.exception).lower())

    def test_process_completed_raises(self):
        self.return_inv.status = RefundStatusChoices.COMPLETED
        self.return_inv.save()
        with self.assertRaises(ValidationError):
            ReturnInvoiceService.process(self.return_inv, self.user)


class InvoiceCancellationServiceTests(TestCase):
    """Tests for InvoiceCancellationService.cancel()."""

    def setUp(self):
        self.user = create_test_user(is_staff=True)
        self.customer = create_test_customer(created_by=self.user)
        self.variant = create_test_variant(
            purchase_price=Decimal("100.00"),
            mrp=Decimal("180.00"),
            quantity=Decimal("50"),
            user=self.user,
        )
        from inventory.services import InventoryService
        InventoryService.create_initial_log(self.variant, user=self.user)

    def _make_cancellable_invoice(self, **extra):
        from invoice.models import InvoiceItem
        inv = create_test_invoice(
            customer=self.customer,
            sold_by=self.user,
            created_by=self.user,
            amount=Decimal("1800.00"),
            payment_type="CASH",
            payment_status="PAID",
        )
        InvoiceItem.objects.create(
            invoice=inv,
            product_variant=self.variant,
            quantity=Decimal("10"),
            unit_price=Decimal("180.00"),
            mrp=Decimal("180.00"),
            purchase_price=Decimal("100.00"),
        )
        return inv

    def test_cancel_marks_invoice_cancelled(self):
        inv = self._make_cancellable_invoice()
        success, msg = InvoiceCancellationService.cancel(inv, self.user, "Test cancel")
        self.assertTrue(success)
        inv.refresh_from_db()
        self.assertTrue(inv.is_cancelled)

    def test_cancel_restores_inventory(self):
        inv = self._make_cancellable_invoice()
        InvoiceCancellationService.cancel(inv, self.user, "Test cancel")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.quantity, Decimal("60"))

    def test_cancel_creates_audit_record(self):
        inv = self._make_cancellable_invoice()
        from invoice.models import InvoiceCancellation
        InvoiceCancellationService.cancel(inv, self.user, "Defective items")
        self.assertTrue(
            InvoiceCancellation.objects.filter(invoice=inv).exists()
        )

    def test_cancel_returns_false_for_uncancellable(self):
        inv = self._make_cancellable_invoice()
        InvoiceCancellationService.cancel(inv, self.user, "First cancel")
        inv.refresh_from_db()
        success, msg = InvoiceCancellationService.cancel(inv, self.user, "Second cancel")
        self.assertFalse(success)

    def _make_return(self, invoice, status, quantity):
        from invoice.models import ReturnInvoiceItem
        item = invoice.invoice_items.get()
        returned = ReturnInvoice.objects.create(
            invoice=invoice, customer=self.customer, status=status,
            total_amount=invoice.amount, refund_amount=Decimal("0"),
            created_by=self.user,
        )
        ReturnInvoiceItem.objects.create(
            return_invoice=returned, original_invoice_item=item,
            product_variant=self.variant, quantity_original=item.quantity,
            quantity_returned=Decimal(quantity), unit_price=item.unit_price,
        )
        return returned

    def test_pending_return_blocks_cancellation_without_side_effects(self):
        from invoice.models import InvoiceCancellation
        inv = self._make_cancellable_invoice()
        self._make_return(inv, RefundStatusChoices.PENDING, "4")
        success, message = InvoiceCancellationService.cancel(inv, self.user, "Cancel")
        self.assertFalse(success)
        self.assertIn("pending return", message)
        inv.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertFalse(inv.is_cancelled)
        self.assertEqual(self.variant.quantity, Decimal("50"))
        self.assertFalse(InvoiceCancellation.objects.filter(invoice=inv).exists())

    def test_rejected_and_cancelled_drafts_do_not_reduce_stock_restoration(self):
        inv = self._make_cancellable_invoice()
        self._make_return(inv, RefundStatusChoices.REJECTED, "2")
        self._make_return(inv, RefundStatusChoices.CANCELLED, "2")
        success, message = InvoiceCancellationService.cancel(inv, self.user, "Cancel")
        self.assertTrue(success, message)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.quantity, Decimal("60"))

    def test_submitted_return_quantities_are_not_restored_twice(self):
        inv = self._make_cancellable_invoice()
        self._make_return(inv, RefundStatusChoices.APPROVED, "2")
        self._make_return(inv, RefundStatusChoices.PROCESSING, "1")
        self._make_return(inv, RefundStatusChoices.COMPLETED, "1")
        success, message = InvoiceCancellationService.cancel(inv, self.user, "Cancel")
        self.assertTrue(success, message)
        self.variant.refresh_from_db()
        # These four units represent stock already restored by return submission.
        self.assertEqual(self.variant.quantity, Decimal("56"))


    def test_stale_invoice_cannot_cancel_twice(self):
        inv = self._make_cancellable_invoice()
        from invoice.models import Invoice
        stale = Invoice.objects.get(pk=inv.pk)
        self.assertTrue(InvoiceCancellationService.cancel(inv, self.user, "First")[0])
        self.assertFalse(InvoiceCancellationService.cancel(stale, self.user, "Again")[0])
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.quantity, Decimal("60"))

    def _return_request(self, data=None):
        from django.test import RequestFactory
        from unittest.mock import Mock
        request = RequestFactory().post("/return/submit/", data or {})
        self.user.has_perm = Mock(return_value=True)
        request.user = self.user
        return request

    def test_duplicate_return_submission_does_not_restore_twice(self):
        import json
        from invoice.views_return import submit_return_invoice
        inv = self._make_cancellable_invoice()
        returned = self._make_return(inv, RefundStatusChoices.PENDING, "4")
        first = submit_return_invoice(self._return_request(), returned.pk)
        second = submit_return_invoice(self._return_request(), returned.pk)
        self.assertTrue(json.loads(first.content)["success"])
        self.assertFalse(json.loads(second.content)["success"])
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.quantity, Decimal("54"))

    def test_approved_return_items_cannot_be_edited(self):
        import json
        from invoice.models import ReturnInvoiceItem
        from invoice.views_return import update_return_item
        inv = self._make_cancellable_invoice()
        returned = self._make_return(inv, RefundStatusChoices.APPROVED, "4")
        item = ReturnInvoiceItem.objects.get(return_invoice=returned)
        response = update_return_item(self._return_request({"quantity_returned": "8"}), item.pk)
        self.assertFalse(json.loads(response.content)["success"])
        item.refresh_from_db()
        self.assertEqual(item.quantity_returned, Decimal("4"))

    def test_failed_multi_item_return_rolls_back_all_stock_changes(self):
        import json
        from unittest.mock import patch
        from inventory.services import InventoryService
        from inventory.models import InventoryLog
        from invoice.models import InvoiceItem, ReturnInvoiceItem
        from invoice.views_return import submit_return_invoice
        inv = self._make_cancellable_invoice()
        returned = self._make_return(inv, RefundStatusChoices.PENDING, "4")
        other = create_test_variant(quantity=Decimal("10"), user=self.user)
        original = InvoiceItem.objects.create(invoice=inv, product_variant=other,
            quantity=Decimal("2"), unit_price=Decimal("100"), purchase_price=Decimal("50"))
        ReturnInvoiceItem.objects.create(return_invoice=returned, original_invoice_item=original,
            product_variant=other, quantity_original=Decimal("2"), quantity_returned=Decimal("2"),
            unit_price=Decimal("100"))
        real_restore = InventoryService.return_sale
        calls = []
        def fail_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError("Simulated second item failure")
            return real_restore(*args, **kwargs)
        count_before = InventoryLog.objects.count()
        with patch.object(InventoryService, "return_sale", side_effect=fail_second):
            response = submit_return_invoice(self._return_request(), returned.pk)
        self.assertFalse(json.loads(response.content)["success"])
        returned.refresh_from_db()
        self.variant.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(returned.status, RefundStatusChoices.PENDING)
        self.assertEqual(self.variant.quantity, Decimal("50"))
        self.assertEqual(other.quantity, Decimal("10"))
        self.assertEqual(InventoryLog.objects.count(), count_before)


class ReturnInvoiceFetchViewTests(TestCase):
    """Tests for fetch_return_invoices AJAX view with date search and filters."""

    def setUp(self):
        from django.contrib.auth.models import Permission
        from django.utils import timezone
        from datetime import timedelta

        self.user = create_test_user(is_staff=True)
        # Grant view_returninvoice permission
        perm = Permission.objects.get(codename="view_returninvoice")
        self.user.user_permissions.add(perm)
        self.client.force_login(self.user)

        self.customer = create_test_customer(created_by=self.user)
        self.invoice = create_test_invoice(
            customer=self.customer,
            sold_by=self.user,
            created_by=self.user,
            amount=Decimal("1000.00"),
            payment_type="CASH",
            payment_status="PAID",
        )

        now = timezone.now()
        # Create return invoice 1 (today)
        self.return_inv1 = ReturnInvoice.objects.create(
            invoice=self.invoice,
            customer=self.customer,
            return_number="RET-001",
            total_amount=Decimal("300.00"),
            status=RefundStatusChoices.PENDING,
            created_by=self.user,
            return_date=now,
            financial_year="26-27",
        )
        # Create return invoice 2 (30 days ago)
        self.return_inv2 = ReturnInvoice.objects.create(
            invoice=self.invoice,
            customer=self.customer,
            return_number="RET-002",
            total_amount=Decimal("200.00"),
            status=RefundStatusChoices.APPROVED,
            created_by=self.user,
            return_date=now - timedelta(days=30),
            financial_year="25-26",
        )

    def test_fetch_all_returns(self):
        from django.urls import reverse
        response = self.client.get(reverse("invoice:fetch_return_invoices"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get("success"))
        self.assertIn("RET-001", data.get("html"))
        self.assertIn("RET-002", data.get("html"))

    def test_fetch_with_date_preset_today(self):
        from django.urls import reverse
        response = self.client.get(
            reverse("invoice:fetch_return_invoices"),
            {"date_filter": "today"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get("success"))
        self.assertIn("RET-001", data.get("html"))
        self.assertNotIn("RET-002", data.get("html"))

    def test_fetch_with_custom_date_range(self):
        from django.urls import reverse
        from django.utils import timezone
        from datetime import timedelta
        
        d_from = (timezone.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        d_to = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        response = self.client.get(
            reverse("invoice:fetch_return_invoices"),
            {"date_filter": "custom", "date_from": d_from, "date_to": d_to},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get("success"))
        self.assertIn("RET-001", data.get("html"))
        self.assertNotIn("RET-002", data.get("html"))

    def test_fetch_with_financial_year(self):
        from django.urls import reverse
        response = self.client.get(
            reverse("invoice:fetch_return_invoices"),
            {"financial_year": "25-26"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get("success"))
        self.assertIn("RET-002", data.get("html"))
        self.assertNotIn("RET-001", data.get("html"))


class InvoiceDashboardFetchTests(TestCase):
    """Tests for invoice_dashboard_fetch view metrics."""

    def setUp(self):
        self.user = create_test_user(is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.customer = create_test_customer(created_by=self.user)

    def test_dashboard_fetch_closed_window_yesterday_and_today(self):
        from django.urls import reverse
        from django.utils import timezone
        from datetime import timedelta
        from invoice.models import Invoice

        yesterday = (timezone.now() - timedelta(days=1)).date()
        yesterday_str = yesterday.strftime("%Y-%m-%d")

        # 1. Invoice billed yesterday for 1000, paid in cash 1000
        inv_yesterday = create_test_invoice(
            customer=self.customer,
            sold_by=self.user,
            created_by=self.user,
            amount=Decimal("1000.00"),
            payment_type="CASH",
            payment_status="PAID",
        )
        Invoice.objects.filter(pk=inv_yesterday.pk).update(
            invoice_date=timezone.now() - timedelta(days=1),
        )

        # 2. Today, inv_yesterday was cancelled
        Invoice.objects.filter(pk=inv_yesterday.pk).update(
            is_cancelled=True,
            payment_status=PaymentStatusChoices.CANCELLED,
            cancelled_at=timezone.now(),
        )

        # 3. Invoice billed today for 2000, paid 2000
        inv_today = create_test_invoice(
            customer=self.customer,
            sold_by=self.user,
            created_by=self.user,
            amount=Decimal("2000.00"),
            payment_type="CASH",
            payment_status="PAID",
        )

        # 4. Return executed today for 300 against inv_today
        ReturnInvoice.objects.create(
            invoice=inv_today,
            customer=self.customer,
            total_amount=Decimal("2000.00"),
            refund_amount=Decimal("300.00"),
            status=RefundStatusChoices.APPROVED,
            created_by=self.user,
            return_date=timezone.now(),
        )

        # --- A: Check Yesterday's Dashboard (Window Closed) ---
        response_yesterday = self.client.get(
            reverse("invoice:dashboard_fetch"),
            {"date_filter": "yesterday"},
        )
        self.assertEqual(response_yesterday.status_code, 200)
        data_yesterday = response_yesterday.json()
        self.assertTrue(data_yesterday.get("success"))
        stats_y = data_yesterday.get("stats")

        # Yesterday's window is closed and untouched:
        # Billed: 1000, Net: 1000, Cancelled: 0, Returns: 0
        self.assertEqual(stats_y["total_amount"], 1000.0)
        self.assertEqual(stats_y["net_amount"], 1000.0)
        self.assertEqual(stats_y["total_cancelled_amount"], 0.0)
        self.assertEqual(stats_y["total_cancelled_invoices"], 0)
        self.assertEqual(stats_y["total_return_amount"], 0.0)

        # --- B: Check Today's Dashboard (Today captures today's events) ---
        response_today = self.client.get(
            reverse("invoice:dashboard_fetch"),
            {"date_filter": "today"},
        )
        self.assertEqual(response_today.status_code, 200)
        data_today = response_today.json()
        self.assertTrue(data_today.get("success"))
        stats_t = data_today.get("stats")

        # Today captures:
        # New billed today: 2000
        self.assertEqual(stats_t["total_amount"], 2000.0)
        # Cancelled today: 1000 (1 invoice)
        self.assertEqual(stats_t["total_cancelled_amount"], 1000.0)
        self.assertEqual(stats_t["total_cancelled_invoices"], 1)
        # Returned today: 300
        self.assertEqual(stats_t["total_return_amount"], 300.0)
        # Net realized today: 2000 - 300 - 1000 = 700.0
        self.assertEqual(stats_t["net_amount"], 700.0)




class RestockingFeeTests(TestCase):
    """The same net refund must reach draft UI, approval, and customer balances."""

    def setUp(self):
        from invoice.models import InvoiceItem, ReturnInvoiceItem
        self.user = create_test_user(is_superuser=True)
        self.customer = create_test_customer(created_by=self.user)
        self.invoice = create_test_invoice(customer=self.customer, sold_by=self.user,
            created_by=self.user, amount=Decimal("1000"), payment_type="CREDIT")
        self.variant = create_test_variant(quantity=Decimal("10"), user=self.user)
        self.original = InvoiceItem.objects.create(invoice=self.invoice, product_variant=self.variant,
            quantity=Decimal("10"), unit_price=Decimal("100"), purchase_price=Decimal("50"))
        self.returned = ReturnInvoice.objects.create(invoice=self.invoice, customer=self.customer,
            total_amount=Decimal("1000"), restocking_fee=Decimal("10"), created_by=self.user)
        self.item = ReturnInvoiceItem.objects.create(return_invoice=self.returned,
            product_variant=self.variant, original_invoice_item=self.original,
            quantity_original=Decimal("10"), quantity_returned=Decimal("1"), unit_price=Decimal("100"))

    def request(self, data=None):
        from django.test import RequestFactory
        request = RequestFactory().post("/return/", data or {})
        request.user = self.user
        return request

    def test_net_calculation_handles_zero_fee_and_equal_fee(self):
        for fee, expected in (("0", "100"), ("10", "90"), ("100", "0")):
            with self.subTest(fee=fee):
                self.returned.restocking_fee = Decimal(fee)
                self.assertEqual(self.returned.calculate_net_refund(Decimal("100")), Decimal(expected))
        self.returned.restocking_fee = Decimal("0.10")
        self.assertEqual(self.returned.calculate_net_refund(Decimal("0.30")), Decimal("0.20"))

    def test_submission_stores_net_and_credit_balance_deducts_net_once(self):
        import json
        from invoice.views_return import submit_return_invoice
        from customer.models import CustomerCreditSummary
        response = submit_return_invoice(self.request(), self.returned.pk)
        self.assertTrue(json.loads(response.content)["success"])
        self.returned.refresh_from_db()
        self.assertEqual(self.returned.refund_amount, Decimal("90"))
        self.assertEqual(self.returned.gross_return_amount, Decimal("100"))
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.net_amount_due, Decimal("910"))
        summary = CustomerCreditSummary.recalculate_for_customer(self.customer)
        self.assertEqual(summary.balance_amount, Decimal("910"))

    def test_draft_item_update_recalculates_net_without_stock_change(self):
        import json
        from invoice.views_return import update_return_item
        response = update_return_item(self.request({"quantity_returned": "2"}), self.item.pk)
        self.assertEqual(Decimal(json.loads(response.content)["refund_amount"]), Decimal("190"))
        self.returned.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.returned.refund_amount, Decimal("190"))
        self.assertEqual(self.variant.quantity, Decimal("10"))

    def test_fee_above_gross_rejected_before_restoring_stock(self):
        import json
        from invoice.views_return import submit_return_invoice, update_return_item
        from inventory.models import InventoryLog
        self.returned.restocking_fee = Decimal("150")
        self.returned.save()
        draft = update_return_item(self.request({"quantity_returned": "1"}), self.item.pk)
        self.assertEqual(Decimal(json.loads(draft.content)["refund_amount"]), Decimal("0"))
        count_before = InventoryLog.objects.count()
        response = submit_return_invoice(self.request(), self.returned.pk)
        data = json.loads(response.content)
        self.assertFalse(data["success"])
        self.assertIn("Restocking fee cannot exceed", data["error"])
        self.returned.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.returned.status, RefundStatusChoices.PENDING)
        self.assertEqual(self.variant.quantity, Decimal("10"))
        self.assertEqual(InventoryLog.objects.count(), count_before)

    def test_negative_and_nonfinite_fees_rejected(self):
        for fee in ("-1", "NaN", "Infinity"):
            with self.subTest(fee=fee), self.assertRaises(ValidationError):
                self.returned.restocking_fee = Decimal(fee)
                self.returned.calculate_net_refund(Decimal("100"))

    def test_creation_form_refund_is_calculated_net(self):
        from invoice.form import ReturnInvoiceForm
        field = ReturnInvoiceForm().fields["refund_amount"]
        self.assertEqual(field.label, "Net refund")
        self.assertTrue(field.widget.attrs["readonly"])


    def test_detail_shows_gross_fee_and_net_without_adding_fee(self):
        from django.urls import reverse
        from invoice.views_return import submit_return_invoice
        submit_return_invoice(self.request(), self.returned.pk)
        self.client.force_login(self.user)
        response = self.client.get(reverse("invoice:return_detail", args=[self.returned.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertRegex(html, r'Return Amount:</span>\s*<span[^>]*>100\.00</span>')
        self.assertRegex(html, r'Restocking Fee:</span>\s*<span[^>]*>- 10\.00</span>')
        self.assertRegex(html, r'Net Refund:</span>\s*<span[^>]*>90\.00</span>')


class ReturnNumberAllocatorTests(TestCase):
    """Return numbering continues per year without reusing deleted numbers."""

    def setUp(self):
        self.user = create_test_user()
        self.customer = create_test_customer(created_by=self.user)

    def make_return(self, year="2090-91", **kwargs):
        invoice = create_test_invoice(customer=self.customer, sold_by=self.user, created_by=self.user)
        return ReturnInvoice.objects.create(invoice=invoice, customer=self.customer,
            financial_year=year, created_by=self.user, **kwargs)

    def test_format_and_independent_yearly_counters(self):
        first = self.make_return()
        second = self.make_return()
        next_year = self.make_return("2091-92")
        self.assertEqual((first.sequence_no, first.return_number), (1, "RET/2090-91/001"))
        self.assertEqual((second.sequence_no, second.return_number), (2, "RET/2090-91/002"))
        self.assertEqual(next_year.return_number, "RET/2091-92/001")

    def test_deleting_last_return_does_not_reuse_number(self):
        returned = self.make_return()
        returned.delete()
        self.assertEqual(self.make_return().return_number, "RET/2090-91/002")

    def test_edit_does_not_allocate_another_number(self):
        from invoice.models import ReturnInvoiceSequence
        returned = self.make_return()
        returned.notes = "Changed"
        returned.save()
        self.assertEqual(ReturnInvoiceSequence.objects.get(financial_year="2090-91").last_number, 1)
        self.assertEqual(self.make_return().sequence_no, 2)

    def test_first_allocation_continues_from_historical_sequence_and_suffix(self):
        self.make_return(sequence_no=12, return_number="OLD-12")
        self.make_return(sequence_no=None, return_number="RET/2090-91/025")
        self.assertEqual(self.make_return().return_number, "RET/2090-91/026")

    def test_rollback_reverts_counter_and_return_together(self):
        from django.db import transaction
        from invoice.models import ReturnInvoiceSequence
        self.make_return()
        with self.assertRaises(ValueError):
            with transaction.atomic():
                self.make_return()
                raise ValueError("Rollback")
        self.assertEqual(ReturnInvoiceSequence.objects.get(financial_year="2090-91").last_number, 1)
        self.assertEqual(self.make_return().sequence_no, 2)

    def test_failed_insert_does_not_advance_counter(self):
        from django.db import IntegrityError
        from invoice.models import ReturnInvoiceSequence
        original = self.make_return()
        with self.assertRaises(IntegrityError):
            ReturnInvoice.objects.create(invoice=original.invoice, customer=self.customer,
                financial_year="2090-91", created_by=self.user)
        self.assertEqual(ReturnInvoiceSequence.objects.get(financial_year="2090-91").last_number, 1)
        self.assertEqual(self.make_return().sequence_no, 2)

    def test_large_sequence_keeps_existing_minimum_three_digit_format(self):
        from invoice.models import ReturnInvoiceSequence
        ReturnInvoiceSequence.objects.create(financial_year="2090-91", last_number=999)
        self.assertEqual(self.make_return().return_number, "RET/2090-91/1000")

    def test_seed_migration_preserves_existing_records_and_continues_maximum(self):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        from invoice.models import ReturnInvoiceSequence
        self.make_return(sequence_no=31, return_number="RET/2090-91/031")
        old = self.make_return("2091-92", sequence_no=None, return_number="RET/2091-92/045")
        migration = import_module("invoice.migrations.0008_return_invoice_sequence")
        migration.seed_return_sequences(apps, SimpleNamespace(connection=connection))
        self.assertEqual(ReturnInvoiceSequence.objects.get(financial_year="2090-91").last_number, 31)
        self.assertEqual(ReturnInvoiceSequence.objects.get(financial_year="2091-92").last_number, 45)
        old.refresh_from_db()
        self.assertEqual(old.return_number, "RET/2091-92/045")
        self.assertIsNone(old.sequence_no)
        self.assertEqual(self.make_return("2091-92").sequence_no, 46)


@skipUnlessDBFeature("has_select_for_update")
class ReturnNumberConcurrencyTests(TransactionTestCase):
    """Exercise first-row races and existing counters on PostgreSQL connections."""

    def setUp(self):
        self.user = create_test_user()
        self.customer = create_test_customer(created_by=self.user)
        self.invoices = [create_test_invoice(customer=self.customer, sold_by=self.user,
            created_by=self.user) for _ in range(4)]

    def allocate_in_parallel(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections
        barrier = Barrier(4)
        def allocate(invoice):
            try:
                barrier.wait(timeout=10)
                returned = ReturnInvoice.objects.create(invoice_id=invoice.pk,
                    customer_id=self.customer.pk, created_by_id=self.user.pk,
                    financial_year="2090-91")
                return returned.sequence_no, returned.return_number
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(allocate, self.invoices))

    def test_simultaneous_first_returns_create_one_counter_and_unique_numbers(self):
        from invoice.models import ReturnInvoiceSequence
        results = self.allocate_in_parallel()
        self.assertEqual(sorted(sequence for sequence, number in results), [1, 2, 3, 4])
        self.assertEqual(len({number for sequence, number in results}), 4)
        self.assertEqual(ReturnInvoiceSequence.objects.get(financial_year="2090-91").last_number, 4)

    def test_simultaneous_returns_continue_existing_counter(self):
        from invoice.models import ReturnInvoiceSequence
        ReturnInvoiceSequence.objects.create(financial_year="2090-91", last_number=41)
        results = self.allocate_in_parallel()
        self.assertEqual(sorted(sequence for sequence, number in results), [42, 43, 44, 45])
        self.assertEqual(len({number for sequence, number in results}), 4)
