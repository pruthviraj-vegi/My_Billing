"""Views for handling customer statement, invoice, payment, and balance sending via Celery broker."""

import hashlib
import logging
import re

from django.db import transaction
from django.db.models import Prefetch
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from base.decorators import required_permission
from base.getDates import getDates
from base.utility import resolve_user
from cart.models import Cart, CartItem
from customer.models import Customer, Payment
from invoice.models import Invoice
from notification.models import MessageLog, MessageStatusChoices
from notification.tasks import send_customer_message_task
from report.views import _render_pdf_html

logger = logging.getLogger(__name__)


def _dispatch_message_task(log):
    """Enqueue Celery task for the MessageLog on transaction commit, handling broker errors."""
    def _enqueue():
        try:
            send_customer_message_task.delay(log.id)
        except Exception as exc:
            logger.error("Failed to enqueue Celery task for MessageLog %s: %s", log.id, exc)
            log.status = MessageStatusChoices.FAILED
            log.error_message = f"Broker unavailable: {str(exc)[:200]}"
            log.save(update_fields=["status", "error_message"])

    transaction.on_commit(_enqueue)


@required_permission("cart.view_cart")
@require_POST
def send_estimate(request, pk):
    """Freeze the open cart before checkout can change or delete it."""
    phone = re.sub(r"[ -]", "", request.POST.get("phone", "").strip())
    match = re.fullmatch(r"(?:[+]?91)?([6-9][0-9]{9})", phone)
    if not match:
        return JsonResponse({"success": False, "message": "Enter a valid Indian mobile number."}, status=400)
    phone = match[1]
    items = CartItem.objects.select_related(
        "product_variant__product__uom", "product_variant__size", "product_variant__color"
    )
    with transaction.atomic():
        cart = get_object_or_404(
            Cart.objects.select_for_update().prefetch_related(Prefetch("cart_items", queryset=items)),
            pk=pk, status=Cart.CartStatus.OPEN,
        )
        if not cart.cart_items.exists():
            return JsonResponse({"success": False, "message": "Add items to the cart first."}, status=400)
        html = _render_pdf_html(
            "estimate.html", {"details": cart, "values": cart.cart_items.all()}, "ESTIMATE"
        )
        digest = hashlib.sha256(html.encode()).hexdigest()
        if MessageLog.is_duplicate_in_flight(
            None, "estimate", phone_number=phone, payload_data__cart_id=pk,
            content_hash=digest,
        ):
            return JsonResponse({"success": False, "message": "Estimate already queued or recently sent."}, status=409)

        log = MessageLog.objects.create(
            user=request.user, message_type="estimate", phone_number=phone,
            payload_data={"cart_id": pk, "html": html, "content_hash": digest},
        )
        _dispatch_message_task(log)

    if log.status == MessageStatusChoices.FAILED:
        return JsonResponse({"success": False, "message": "Could not queue estimate."}, status=503)
    return JsonResponse({"success": True, "message": "Estimate queued for WhatsApp.", "log_id": log.pk})


@required_permission("invoice.view_invoice")
def send_invoice(request, pk):
    """Queue an invoice PDF sending task asynchronously via Celery broker."""
    try:
        invoice = Invoice.objects.select_related("customer").get(pk=pk)
        customer = invoice.customer

        with transaction.atomic():
            Customer.objects.select_for_update().get(pk=customer.pk)

            if MessageLog.is_duplicate_in_flight(customer, "invoice"):
                return JsonResponse(
                    {
                        "success": False,
                        "message": "An invoice message for this customer is already in progress or was sent recently.",
                    },
                    status=200,
                )

            log = MessageLog.objects.create(
                user=resolve_user(request),
                customer=customer,
                message_type="invoice",
                phone_number=customer.phone_number,
                payload_data={"invoice_id": invoice.id},
            )

            _dispatch_message_task(log)

        return JsonResponse(
            {
                "success": True,
                "message": "Invoice sending queued in background.",
                "log_id": log.id,
            },
            status=200,
        )

    except Exception as e:  # pylint: disable=broad-except
        logger.error("Error queueing invoice message: %s", e)
        return JsonResponse(
            {
                "success": False,
                "message": "Failed to queue invoice message",
            },
            status=500,
        )


@required_permission("customer.view_customercreditsummary")
@required_permission("customer.export_customers")
def send_statement(request, pk):
    """Queue a statement PDF sending task asynchronously via Celery broker."""
    customer = get_object_or_404(Customer, id=pk)
    start_date, end_date = getDates(request)

    try:
        with transaction.atomic():
            Customer.objects.select_for_update().get(pk=customer.pk)

            if MessageLog.is_duplicate_in_flight(customer, "statement"):
                return JsonResponse(
                    {
                        "success": False,
                        "message": "A statement message for this customer is already in progress or was sent recently.",
                    },
                    status=200,
                )

            log = MessageLog.objects.create(
                user=resolve_user(request),
                customer=customer,
                message_type="statement",
                phone_number=customer.phone_number,
                payload_data={
                    "start_date": start_date.strftime("%Y-%m-%d"),
                    "end_date": end_date.strftime("%Y-%m-%d"),
                },
            )

            _dispatch_message_task(log)

        return JsonResponse(
            {
                "success": True,
                "message": "Statement sending queued in background.",
                "log_id": log.id,
            },
            status=200,
        )

    except Exception as e:  # pylint: disable=broad-except
        logger.error("Error queueing statement message: %s", e)
        return JsonResponse(
            {
                "success": False,
                "message": "Failed to queue statement message",
            },
            status=500,
        )


@required_permission("customer.view_payment")
def send_text(request, pk):
    """Queue a payment receipt message task asynchronously via Celery broker."""
    payment = get_object_or_404(Payment, id=pk)
    customer = payment.customer

    try:
        with transaction.atomic():
            Customer.objects.select_for_update().get(pk=customer.pk)

            if MessageLog.is_duplicate_in_flight(customer, "payment"):
                return JsonResponse(
                    {
                        "success": False,
                        "message": "A payment receipt for this customer is already in progress or was sent recently.",
                    },
                    status=200,
                )

            log = MessageLog.objects.create(
                user=resolve_user(request),
                customer=customer,
                message_type="payment",
                phone_number=customer.phone_number,
                payload_data={"payment_id": payment.id},
            )

            _dispatch_message_task(log)

        return JsonResponse(
            {
                "success": True,
                "message": "Payment receipt queued in background.",
                "log_id": log.id,
            },
            status=200,
        )

    except Exception as e:  # pylint: disable=broad-except
        logger.error("Error queueing payment message: %s", e)
        return JsonResponse(
            {
                "success": False,
                "message": "Failed to queue payment receipt message",
            },
            status=500,
        )


@required_permission("customer.view_customercreditsummary")
def balance(request, pk):
    """Queue a customer balance message task asynchronously via Celery broker."""
    customer = get_object_or_404(Customer, id=pk)

    try:
        with transaction.atomic():
            Customer.objects.select_for_update().get(pk=customer.pk)

            if MessageLog.is_duplicate_in_flight(customer, "balance"):
                return JsonResponse(
                    {
                        "success": False,
                        "message": "A balance update for this customer is already in progress or was sent recently.",
                    },
                    status=200,
                )

            log = MessageLog.objects.create(
                user=resolve_user(request),
                customer=customer,
                message_type="balance",
                phone_number=customer.phone_number,
                payload_data={},
            )

            _dispatch_message_task(log)

        return JsonResponse(
            {
                "success": True,
                "message": "Balance update queued in background.",
                "log_id": log.id,
            },
            status=200,
        )

    except Exception as e:  # pylint: disable=broad-except
        logger.error("Error queueing balance message: %s", e)
        return JsonResponse(
            {
                "success": False,
                "message": "Failed to queue balance message",
            },
            status=500,
        )

