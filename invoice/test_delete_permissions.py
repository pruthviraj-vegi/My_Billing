"""Regression checks for the invoice deletion request boundary."""

from unittest.mock import Mock, patch

from django.http import HttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.test import RequestFactory, SimpleTestCase

from invoice.views import InvoiceDelete


class InvoiceDeleteProtectionTests(SimpleTestCase):
    """Check deletion guards without touching real invoices."""

    def setUp(self):
        self.factory = RequestFactory()
        self.view = InvoiceDelete.as_view()

    def request(self, method, data=None, allowed=True):
        request = getattr(self.factory, method)("/invoice/delete/1/", data or {})
        request.user = Mock()
        request.user.has_perm.return_value = allowed
        return request

    @patch("invoice.views.render", return_value=HttpResponse())
    @patch("invoice.views.get_object_or_404")
    def test_get_shows_confirmation_without_deletion(self, lookup, render):
        response = self.view(self.request("get"), pk=1)
        self.assertEqual(response.status_code, 200)
        lookup.return_value.delete.assert_not_called()
        self.assertEqual(render.call_args.args[1], "invoice/delete.html")

    @patch("base.decorators._log_unauthorized_access")
    @patch("base.decorators.render", return_value=HttpResponse(status=403))
    @patch("invoice.views.get_object_or_404")
    def test_permission_denied_before_lookup(self, lookup, render, audit):
        for method in ("get", "post"):
            with self.subTest(method=method):
                request = self.request(method, {"confirm_delete": "yes"}, allowed=False)
                self.assertEqual(self.view(request, pk=1).status_code, 403)
                request.user.has_perm.assert_called_once_with("invoice.delete_invoice")
        lookup.assert_not_called()

    @patch("invoice.views.render", return_value=HttpResponse(status=400))
    @patch("invoice.views.get_object_or_404")
    def test_post_requires_explicit_acknowledgement(self, lookup, render):
        for data in ({}, {"confirm_delete": "no"}):
            with self.subTest(data=data):
                self.assertEqual(self.view(self.request("post", data), pk=1).status_code, 400)
        lookup.return_value.delete.assert_not_called()

    @patch("invoice.views.messages.success")
    @patch("invoice.views.get_object_or_404")
    def test_confirmed_authorized_post_deletes(self, lookup, success):
        response = self.view(self.request("post", {"confirm_delete": "yes"}), pk=1)
        self.assertEqual(response.status_code, 302)
        lookup.return_value.delete.assert_called_once_with()

    @patch("invoice.views.get_object_or_404")
    def test_csrf_middleware_rejects_post_without_token(self, lookup):
        request = self.request("post", {"confirm_delete": "yes"})
        middleware = CsrfViewMiddleware(lambda request: HttpResponse())
        response = middleware.process_view(request, self.view, (), {"pk": 1})
        self.assertEqual(response.status_code, 403)
        lookup.assert_not_called()
