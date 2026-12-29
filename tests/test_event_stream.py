"""SSE framing, bounds and safe connection behavior without network I/O."""
import unittest
from unittest.mock import MagicMock

from tests.test_api_discovery import API


class EventStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_chunked_frames_and_ignored_events(self):
        class Stream:
            async def iter_chunked(self, size):
                raw = ('event: clientId\r\ndata: opaque\r\n\r\n: foo\n\n'
                       'event: other\ndata: ignored\n\n'
                       'event: metric\ndata: {"value":\ndata: 1}\n\n'
                       'event: device_update\ndata: {"name":"café"}\n\n'
                       'event: device_delete\ndata: {}').encode()
                for byte in raw:
                    yield bytes([byte])

        self.assertEqual([item async for item in API._event_frames(Stream())], [
            ("clientId", None), ("metric", {"value": 1}), ("device_update", {"name": "café"}),
        ])

    async def test_invalid_and_oversized_events_do_not_reach_devices(self):
        class Stream:
            async def iter_chunked(self, size):
                yield chunk

        for chunk in (b"event: metric\ndata: {oops}\n\n", b"x" * 1048577):
            with self.assertRaises(ValueError):
                await anext(API._event_frames(Stream()))

    async def test_redirect_and_non_stream_rejected(self):
        client = API.GritHubApiClient(object(), "https://hub.invalid", "fabricated")
        for status, mime in [(302, "text/event-stream"), (200, "text/html")]:
            client.session = MagicMock()
            response = client.session.request.return_value.__aenter__.return_value
            response.status, response.content_type = status, mime
            with self.assertRaises(API.GritHubApiError):
                await anext(client.events())
            args, options = client.session.request.call_args
            self.assertEqual(args, ("GET", "https://hub.invalid/api/sse/subscribe"))
            self.assertFalse(options["allow_redirects"])
            self.assertEqual(options["headers"]["Authorization"], "Bearer fabricated")
            self.assertEqual(options["headers"]["Accept"], "text/event-stream")
