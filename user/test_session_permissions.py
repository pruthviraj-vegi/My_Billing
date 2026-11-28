"""Access checks for session termination without deleting real sessions."""

from unittest.mock import Mock, patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from user.views import invalidate_all_sessions, invalidate_session


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.db")
class SessionInvalidationPermissionTests(SimpleTestCase):
    """Exercise authorization before the destructive session operations."""

    def request(self, method, allowed):
        request = getattr(RequestFactory(), method)("/user/sessions/invalidate/")
        request.user = Mock()
        request.user.has_perm.return_value = allowed
        return request

    @patch("base.decorators._log_unauthorized_access")
    @patch("base.decorators.render", return_value=HttpResponse(status=403))
    def test_denied_posts_do_not_touch_sessions(self, render, audit):
        for view, args in ((invalidate_all_sessions, ()), (invalidate_session, ("target",))):
            with self.subTest(view=view.__name__), patch("user.views.Session") as sessions, patch(
                "django.contrib.sessions.backends.db.SessionStore.delete"
            ) as delete:
                request = self.request("post", False)
                response = view(request, *args)
                self.assertEqual(response.status_code, 403)
                request.user.has_perm.assert_called_once_with("user.change_customuser")
                sessions.objects.filter.assert_not_called()
                delete.assert_not_called()
        self.assertEqual(audit.call_count, 2)

    def test_authorized_gets_cannot_delete_sessions(self):
        for view, args in ((invalidate_all_sessions, ()), (invalidate_session, ("target",))):
            with self.subTest(view=view.__name__), patch("user.views.Session") as sessions, patch(
                "django.contrib.sessions.backends.db.SessionStore.delete"
            ) as delete:
                response = view(self.request("get", True), *args)
                self.assertEqual(response.status_code, 405)
                sessions.objects.filter.assert_not_called()
                delete.assert_not_called()

    @patch("user.views.messages.success")
    @patch("user.views.Session")
    def test_authorized_post_invalidates_all_sessions(self, sessions, success):
        sessions.objects.filter.return_value.count.return_value = 2
        response = invalidate_all_sessions(self.request("post", True))
        self.assertEqual(response.status_code, 302)
        sessions.objects.filter.return_value.delete.assert_called_once_with()

    @patch("user.views.messages.success")
    @patch("user.views.Session")
    @patch("django.contrib.sessions.backends.db.SessionStore.delete")
    def test_authorized_post_invalidates_selected_session(self, delete, sessions, success):
        response = invalidate_session(self.request("post", True), "target")
        self.assertEqual(response.status_code, 302)
        delete.assert_called_once_with()
        sessions.objects.filter.assert_called_once_with(session_key="target")
        sessions.objects.filter.return_value.delete.assert_called_once_with()
