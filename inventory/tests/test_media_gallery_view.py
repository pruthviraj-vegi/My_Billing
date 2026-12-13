from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase

from inventory.views import media_gallery_fetch


class MediaGalleryPaginationTests(SimpleTestCase):
    @patch('inventory.views.render_paginated_response')
    @patch('inventory.views.get_media_gallery_data')
    def test_photo_wall_loads_more_items(self, get_data, render_page):
        factory = RequestFactory()
        for view, expected in [('photos', 84), ('compact', 28), ('', 28)]:
            with self.subTest(view=view):
                request = factory.get('/inventory/media/fetch/', {'view': view, 'search': 'silk'})
                media_gallery_fetch.__wrapped__(request)
                get_data.assert_called_with(request)
                self.assertEqual(render_page.call_args.kwargs['per_page'], expected)
