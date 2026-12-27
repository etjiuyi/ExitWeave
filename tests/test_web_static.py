import gzip
import socket
import threading
import time
import unittest
from unittest.mock import MagicMock
from urllib.request import Request, urlopen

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

    def _serve(self):
        server = ExitWeaveHTTPServer(
            ("127.0.0.1", 0), make_handler(MagicMock(), "test-token"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_text_assets_are_gzipped_when_accepted(self):
        port = self._serve()
        request = Request(f"http://127.0.0.1:{port}/style.css",
                          headers={"Accept-Encoding": "gzip"})
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            body = gzip.decompress(response.read())
        self.assertEqual(body, (WEB_DIR / "style.css").read_bytes())

    def test_keepalive_serves_two_requests_on_one_connection(self):
        port = self._serve()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            stream = sock.makefile("rb")
            for name in ("assets/light-side.webp", "style.css"):
                sock.sendall(f"GET /{name} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                status = stream.readline()
                self.assertIn(b"200", status)
                length = None
                while True:
                    line = stream.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                self.assertEqual(stream.read(length),
                                 (WEB_DIR / name).read_bytes(), name)

    def test_unread_client_data_does_not_truncate_response(self):
        # Regression: closing with unread client bytes in the receive
        # queue makes the kernel RST the connection and the client
        # discards response data it has not read yet (online HTTPS
        # style.css arrived as 2-4 TLS records, artwork as 0).
        # Simulate a browser/proxy that sent extra bytes and reads
        # slowly; the full body must still arrive.
        port = self._serve()
        raw = socket.socket()
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        raw.settimeout(10)
        raw.connect(("127.0.0.1", port))
        with raw:
            raw.sendall(b"GET /style.css HTTP/1.1\r\nHost: x\r\n"
                        b"Connection: close\r\n\r\n" + b"X" * 262144)
            time.sleep(0.5)
            data = b""
            try:
                while True:
                    chunk = raw.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                    if b"\r\n\r\n" in data:
                        head, body = data.split(b"\r\n\r\n", 1)
                        if len(body) >= (WEB_DIR / "style.css").stat().st_size:
                            break
                    time.sleep(0.01)
            except (ConnectionResetError, socket.timeout):
                pass
        body = data.split(b"\r\n\r\n", 1)[1]
        self.assertEqual(body, (WEB_DIR / "style.css").read_bytes())


if __name__ == "__main__":
    unittest.main()
