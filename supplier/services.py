"""
Service layer for supplier payment allocation and supplier analytics.

Extracts business logic from signals into reusable services.
"""

import logging
from decimal import Decimal

import requests
from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import Signal

from .models import Supplier, SupplierInvoice, SupplierPayment, SupplierPaymentAllocation

logger = logging.getLogger(__name__)

reallocation_complete = Signal()


class SupplierPaymentService:
    """
    Handles FIFO payment allocation for supplier invoices.

    Originally embedded in supplier/signals.py (~223 lines), now extracted
    for testability and separation of concerns.
    """

    @staticmethod
    @transaction.atomic
    def reallocate(supplier: Supplier) -> None:
        """
        Reallocate all supplier payments to outstanding invoices using FIFO.

        Args:
            supplier: The Supplier whose payments to reallocate.
        """
        invoices = list(
            supplier.invoices.filter(is_deleted=False)
            .select_for_update()
            .order_by("invoice_date", "id")
        )

        payments = list(
            supplier.payments_made.filter(is_deleted=False)
            .select_for_update()
            .order_by("payment_date", "id")
        )

        if not invoices or not payments:
            return

        # Temporarily disconnect allocation-delete signal to prevent recursion
        from supplier.signals import (  # pylint: disable=import-outside-toplevel,cyclic-import
            reallocate_on_allocation_delete,
        )

        post_delete.disconnect(
            reallocate_on_allocation_delete, sender=SupplierPaymentAllocation
        )
        try:
            SupplierPaymentService._perform_reallocation(
                supplier=supplier,
                invoices=invoices,
                payments=payments,
            )
        finally:
            post_delete.connect(
                reallocate_on_allocation_delete, sender=SupplierPaymentAllocation
            )

        reallocation_complete.send(
            sender=SupplierPaymentService, supplier=supplier
        )

    @staticmethod
    def _perform_reallocation(
        supplier: Supplier,
        invoices: list[SupplierInvoice],
        payments: list[SupplierPayment],
    ) -> None:
        """Internal: execute the FIFO allocation after signal disconnection."""

        # Delete existing allocations for this supplier
        SupplierPaymentAllocation.objects.filter(
            payment__supplier=supplier, payment__is_deleted=False
        ).delete()

        # Reset invoice states
        for inv in invoices:
            inv.paid_amount = Decimal("0")
            inv.status = "UNPAID"

        # Reset payment states
        for payment in payments:
            payment.unallocated_amount = payment.amount

        allocations_to_create: list[SupplierPaymentAllocation] = []
        invoice_idx = 0

        for payment in payments:
            remaining = payment.unallocated_amount

            while invoice_idx < len(invoices) and remaining > 0:
                inv = invoices[invoice_idx]
                amount_owed = inv.total_amount - inv.paid_amount

                if amount_owed <= 0:
                    invoice_idx += 1
                    continue

                allocation_amount = min(remaining, amount_owed)

                allocations_to_create.append(
                    SupplierPaymentAllocation(
                        payment=payment,
                        invoice=inv,
                        amount_allocated=allocation_amount,
                        created_by_id=payment.created_by_id,
                    )
                )

                inv.paid_amount += allocation_amount
                if inv.paid_amount >= inv.total_amount:
                    inv.status = "PAID"
                    invoice_idx += 1
                else:
                    inv.status = "PARTIALLY_PAID"

                remaining -= allocation_amount
                payment.unallocated_amount = remaining

        # Bulk persist
        if allocations_to_create:
            SupplierPaymentAllocation.objects.bulk_create(allocations_to_create)

        if invoices:
            SupplierInvoice.objects.bulk_update(
                invoices, ["paid_amount", "status"], batch_size=100
            )

        if payments:
            SupplierPayment.objects.bulk_update(
                payments, ["unallocated_amount"], batch_size=100
            )


class PostalPincodeService:
    """
    Service for looking up Indian postal PIN codes and Post Office branches
    via https://api.postalpincode.in.
    """

    BASE_URL = "https://api.postalpincode.in"
    REQUEST_TIMEOUT = (3, 5)
    REQUEST_HEADERS = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    _session = requests.Session()

    @classmethod
    def _parse_response(cls, response_data, fallback_pincode: str = "") -> dict:
        """Normalize the external postalpincode.in response payload."""
        payload = response_data[0] if isinstance(response_data, list) and response_data else response_data
        if not isinstance(payload, dict):
            return {
                "success": False,
                "message": "Unexpected response from postal lookup service.",
                "post_offices": [],
            }

        status = str(payload.get("Status", "")).strip().lower()
        message = str(payload.get("Message", "")).strip()
        raw_offices = payload.get("PostOffice") or []

        if status != "success" or not isinstance(raw_offices, list) or not raw_offices:
            return {
                "success": False,
                "message": message or "No post office details found.",
                "post_offices": [],
            }

        post_offices = [
            {
                "name": (po.get("Name") or "").strip(),
                "branch_type": (po.get("BranchType") or "").strip(),
                "district": (po.get("District") or "").strip(),
                "state": (po.get("State") or "").strip(),
                "country": (po.get("Country") or "").strip(),
                "pincode": str(po.get("Pincode") or fallback_pincode).strip(),
            }
            for po in raw_offices
            if isinstance(po, dict)
        ]

        if not post_offices:
            return {
                "success": False,
                "message": "No valid post office records returned.",
                "post_offices": [],
            }

        return {
            "success": True,
            "message": message or f"Found {len(post_offices)} post office(s).",
            "post_offices": post_offices,
        }

    @classmethod
    def _fetch(cls, endpoint: str, fallback_pincode: str = "") -> dict:
        """Execute GET request against the postalpincode.in API."""
        url = f"{cls.BASE_URL}/{endpoint}"
        try:
            response = cls._session.get(
                url, headers=cls.REQUEST_HEADERS, timeout=cls.REQUEST_TIMEOUT
            )
            response.raise_for_status()
            return cls._parse_response(response.json(), fallback_pincode=fallback_pincode)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Postal lookup failed for %s: %s", url, exc)
            return {
                "success": False,
                "message": "Unable to fetch postal details right now. Please enter them manually.",
                "post_offices": [],
            }

    @classmethod
    def lookup_by_pincode(cls, pincode: str) -> dict:
        """Look up post office, district, state, and country by 6-digit PIN code."""
        cleaned = (pincode or "").strip()
        if not cleaned.isdigit() or len(cleaned) != 6:
            return {
                "success": False,
                "message": "PIN code must be exactly 6 digits.",
                "post_offices": [],
            }
        return cls._fetch(f"pincode/{cleaned}", fallback_pincode=cleaned)
