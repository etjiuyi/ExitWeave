import threading
import unittest
from unittest.mock import MagicMock
from urllib.request import urlopen

from exitweave.web import WEB_DIR, ExitWeaveHTTPServer, make_handler, write_all


class PartialWriter:
    """Raw socket writer that only accepts a few bytes per write."""

    def __init__(self, chunk=997):
        self.chunk = chunk
        self.data = bytearray()
        self.flushed = False

    def write(self, view):
        part = bytes(view[: self.chunk])
        self.data.extend(part)
        return len(part)

    def flush(self):
        self.flushed = True


class WriteAllTests(unittest.TestCase):
    def test_write_all_loops_until_every_byte_is_sent(self):
        payload = bytes(range(256)) * 400
        writer = PartialWriter()
        write_all(writer, payload)
        self.assertEqual(bytes(writer.data), payload)
        self.assertTrue(writer.flushed)

    def test_write_all_retries_tls_would_block(self):
        import ssl as _ssl
        payload = bytes(range(256)) * 400
        class WantWriteWriter(PartialWriter):
            def write(self, data):
                if not hasattr(self, "calls"):
                    self.calls = 0
                self.calls += 1
                if self.calls % 3 == 0:
                    raise _ssl.SSLWantWriteError("would block")
                return super().write(data)
        writer = WantWriteWriter()
        write_all(writer, payload)
        self.assertEqual(bytes(writer.data), payload)

    def test_static_assets_are_served_complete(self):
        server = ExitWeaveHTTPServer(
            ("127.0.0.1", 0), make_handler(MagicMock(), "test-token"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:" + str(server.server_address[1])
        for name in ("assets/light-side.webp", "assets/logo-light.webp",
                     "style.css", "app.js"):
            with urlopen(base + "/" + name, timeout=5) as response:
                body = response.read()
            self.assertEqual(body, (WEB_DIR / name).read_bytes(), name)


if __name__ == "__main__":
    unittest.main()
