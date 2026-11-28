"""Tests for the supplier app."""

from decimal import Decimal
import tempfile
from unittest.mock import Mock, patch
import requests
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from .models import Supplier, SupplierInvoice, SupplierPayment, MediaFile
from .services import PostalPincodeService

User = get_user_model()


class SupplierMediaTests(TestCase):
    """Test suite for media file attachments during SupplierInvoice and SupplierPayment creation."""

    def setUp(self):
        """Set up test user, permissions, and initial objects."""
        self.user = User.objects.create_user(
            password="testpassword",
            email="testuser@example.com",
            first_name="Test",
            phone_number="9999999999"
        )
        self.user.is_superuser = True
        self.user.is_staff = True
        self.user.save()
        self.client.login(username="9999999999", password="testpassword")

        # Create test supplier
        self.supplier = Supplier.objects.create(
            name="Test Supplier",
            contact_person="Contact Person",
            email="supplier@example.com",
            phone="9876543210",
            created_by=self.user
        )

    def test_supplier_invoice_form_and_creation_without_attachments(self):
        """Test creating a supplier invoice without attachments."""
        url = reverse("supplier:create_invoice", kwargs={"supplier_pk": self.supplier.pk})
        data = {
            "invoice_number": "INV-001",
            "invoice_date": "2026-06-29T12:00",
            "invoice_type": "LOCAL_PURCHASE",
            "sub_total": "1000.00",
            "cgst_amount": "0.00",
            "igst_amount": "0.00",
            "adjustment_amount": "0.00",
            "notes": "No attachments",
        }
        response = self.client.post(url, data)
        if response.status_code != 302:
            print("INVOICE CREATE WITHOUT ATTACHMENTS ERRORS:", response.context['form'].errors)
        self.assertEqual(response.status_code, 302)
        
        # Verify invoice created
        invoice = SupplierInvoice.objects.get(invoice_number="INV-001")
        self.assertEqual(invoice.total_amount, Decimal("1000.00"))
        self.assertEqual(invoice.media_files.count(), 0)

    @override_settings(MEDIA_ROOT=tempfile.gettempdir())
    def test_supplier_invoice_creation_with_attachments(self):
        """Test creating a supplier invoice with file attachments."""
        url = reverse("supplier:create_invoice", kwargs={"supplier_pk": self.supplier.pk})
        
        pdf_file = SimpleUploadedFile("invoice.pdf", b"test pdf content", content_type="application/pdf")
        jpg_file = SimpleUploadedFile("receipt.jpg", b"test jpg content", content_type="image/jpeg")

        data = {
            "invoice_number": "INV-002",
            "invoice_date": "2026-06-29T12:00",
            "invoice_type": "LOCAL_PURCHASE",
            "sub_total": "1500.00",
            "cgst_amount": "0.00",
            "igst_amount": "0.00",
            "adjustment_amount": "0.00",
            "notes": "With attachments",
            "attachments": [pdf_file, jpg_file]
        }
        
        response = self.client.post(url, data)
        if response.status_code != 302:
            print("INVOICE CREATE WITH ATTACHMENTS ERRORS:", response.context['form'].errors)
        self.assertEqual(response.status_code, 302)
        
        invoice = SupplierInvoice.objects.get(invoice_number="INV-002")
        self.assertEqual(invoice.media_files.count(), 2)
        
        media_names = [m.original_filename for m in invoice.media_files.all()]
        self.assertIn("invoice.pdf", media_names)
        self.assertIn("receipt.jpg", media_names)

    def test_supplier_payment_creation_without_attachments(self):
        """Test creating a supplier payment without attachments."""
        url = reverse("supplier:create_payment", kwargs={"supplier_pk": self.supplier.pk})
        data = {
            "amount": "500.00",
            "method": "CASH",
            "payment_date": "2026-06-29T12:00",
            "transaction_id": "",
            "notes": "No attachments",
        }
        response = self.client.post(url, data)
        if response.status_code != 302:
            print("PAYMENT CREATE WITHOUT ATTACHMENTS ERRORS:", response.context['form'].errors)
        self.assertEqual(response.status_code, 302)

        payment = SupplierPayment.objects.get(amount=Decimal("500.00"))
        self.assertEqual(payment.media_files.count(), 0)

    @override_settings(MEDIA_ROOT=tempfile.gettempdir())
    def test_supplier_payment_creation_with_attachments(self):
        """Test creating a supplier payment with file attachments."""
        url = reverse("supplier:create_payment", kwargs={"supplier_pk": self.supplier.pk})
        
        pdf_file = SimpleUploadedFile("payment.pdf", b"payment pdf content", content_type="application/pdf")

        data = {
            "amount": "800.00",
            "method": "BANK_TRANSFER",
            "payment_date": "2026-06-29T12:00",
            "transaction_id": "TXN123456",
            "notes": "With payment receipt",
            "attachments": [pdf_file]
        }
        
        response = self.client.post(url, data)
        if response.status_code != 302:
            print("PAYMENT CREATE WITH ATTACHMENTS ERRORS:", response.context['form'].errors)
        self.assertEqual(response.status_code, 302)
        
        payment = SupplierPayment.objects.get(amount=Decimal("800.00"))
        self.assertEqual(payment.media_files.count(), 1)
        self.assertEqual(payment.media_files.first().original_filename, "payment.pdf")


class PostalLookupTests(TestCase):
    """Test suite for PostalPincodeService and supplier:postal_lookup endpoint."""

    def setUp(self):
        self.user = User.objects.create_user(
            password="testpassword",
            email="postal@example.com",
            first_name="Postal",
            phone_number="9888888888",
        )
        add_perm = Permission.objects.get(codename="add_supplier", content_type__app_label="supplier")
        self.user.user_permissions.add(add_perm)
        self.client.login(username="9888888888", password="testpassword")
        self.url = reverse("supplier:postal_lookup")

    @patch("supplier.services.PostalPincodeService._session.get")
    def test_lookup_by_pincode_success(self, mock_get):
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.json.return_value = [
            {
                "Message": "Number of Post office(s) found: 1",
                "Status": "Success",
                "PostOffice": [
                    {
                        "Name": "Baroda House",
                        "BranchType": "Sub Post Office",
                        "District": "Central Delhi",
                        "State": "Delhi",
                        "Country": "India",
                    }
                ],
            }
        ]
        mock_get.return_value = mock_response

        response = self.client.get(self.url, {"pincode": "110001"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(len(data["post_offices"]), 1)
        self.assertEqual(data["post_offices"][0]["district"], "Central Delhi")
        self.assertEqual(data["post_offices"][0]["state"], "Delhi")
        self.assertEqual(data["post_offices"][0]["country"], "India")
        self.assertEqual(data["post_offices"][0]["pincode"], "110001")
        mock_get.assert_called_once_with(
            "https://api.postalpincode.in/pincode/110001",
            headers=PostalPincodeService.REQUEST_HEADERS,
            timeout=PostalPincodeService.REQUEST_TIMEOUT,
        )

    def test_lookup_invalid_pincode_validation(self):
        response = self.client.get(self.url, {"pincode": "123"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["success"])
        self.assertEqual(data["post_offices"], [])

    @patch("supplier.services.PostalPincodeService._session.get")
    def test_lookup_api_error_status(self, mock_get):
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.json.return_value = [
            {"Message": "No records found", "Status": "Error", "PostOffice": None}
        ]
        mock_get.return_value = mock_response

        response = self.client.get(self.url, {"pincode": "999999"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["success"])
        self.assertEqual(data["message"], "No records found")

    @patch("supplier.services.PostalPincodeService._session.get", side_effect=requests.RequestException("timeout"))
    def test_lookup_network_failure_handled_gracefully(self, _mock_get):
        response = self.client.get(self.url, {"pincode": "110001"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["success"])
        self.assertEqual(data["post_offices"], [])

    def test_lookup_requires_supplier_permission(self):
        self.user.user_permissions.clear()
        response = self.client.get(self.url, {"pincode": "110001"})
        self.assertEqual(response.status_code, 403)

    def test_lookup_requires_authentication(self):
        self.client.logout()
        response = self.client.get(self.url, {"pincode": "110001"})
        self.assertEqual(response.status_code, 302)
