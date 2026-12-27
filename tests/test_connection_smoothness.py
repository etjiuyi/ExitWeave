import socket
import struct
import threading
import unittest
from unittest.mock import patch

from exitweave import config, socks as socks_module
from exitweave.socks import Socks5Server, _dns_query, _parse_dns_a, _relay


def _pair():
    left, right = socket.socketpair()
    return left, right


class RelayTests(unittest.TestCase):
    def test_half_close_still_receives_response(self):
        client, relay_client = _pair()
        relay_server, server = _pair()
        thread = threading.Thread(target=_relay, args=(relay_client, relay_server),
                                  kwargs={'idle_timeout': 10}, daemon=True)
        thread.start()
        client.sendall(b'request')
        client.shutdown(socket.SHUT_WR)
        self.assertEqual(server.recv(100), b'request')
        self.assertEqual(server.recv(100), b'')  # half-close propagated
        server.sendall(b'response-after-half-close')
        server.close()
        data = b''
        while True:
            chunk = client.recv(100)
            if not chunk:
                break
            data += chunk
        self.assertEqual(data, b'response-after-half-close')
        client.close()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_idle_timeout_closes_quiet_session(self):
        client, relay_client = _pair()
        relay_server, server = _pair()
        thread = threading.Thread(target=_relay, args=(relay_client, relay_server),
                                  kwargs={'idle_timeout': 0.3}, daemon=True)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        client.close(); server.close()

    def test_concurrency_limit_rejects_extra_connection(self):
        probe = socket.socket(); probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]; probe.close()
        server = Socks5Server(port, 'user', 'password', lambda: True,
                              max_connections=1)
        server.start()
        try:
            first = socket.create_connection(('127.0.0.1', port), timeout=2)
            first.sendall(b'\x05\x01\x02')
            self.assertEqual(first.recv(2), b'\x05\x02')
            with socket.create_connection(('127.0.0.1', port), timeout=2) as second:
                self.assertEqual(second.recv(2), b'')
            first.close()
        finally:
            server.stop()


class ExitDnsTests(unittest.TestCase):
    def test_dns_query_and_parse_roundtrip(self):
        query = _dns_query('example.com', 0x1234)
        self.assertEqual(query[12:], b'\x07example\x03com\x00\x00\x01\x00\x01')
        answer = (struct.pack('!HHHHHH', 0x1234, 0x8180, 1, 1, 0, 0)
                  + query[12:]
                  + b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 60, 4)
                  + socket.inet_aton('93.184.216.34'))
        self.assertEqual(_parse_dns_a(answer, 0x1234), ['93.184.216.34'])
        self.assertEqual(_parse_dns_a(answer, 0x9999), [])

    def test_interface_resolution_never_uses_local_getaddrinfo(self):
        with patch.object(socks_module.socket, 'getaddrinfo',
                          side_effect=AssertionError('local DNS leak')), \
             patch.object(socks_module, '_bind_device', lambda s, i: None), \
             patch.object(config, 'DNS_SERVERS', ['127.0.0.1']):
            # No DNS server listening: must fail, not fall back locally.
            with self.assertRaises(OSError):
                socks_module._resolve_via_interface('example.com', 'tun0')
        self.assertEqual(
            socks_module._resolve_via_interface('192.0.2.7', 'tun0'),
            ['192.0.2.7'])


if __name__ == '__main__':
    unittest.main()
