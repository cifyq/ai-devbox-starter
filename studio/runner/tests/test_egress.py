import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import egress

PUBLIC = "104.18.0.1"


class Allowlist(unittest.TestCase):
    def setUp(self):
        self.allowed = egress.parse_allowlist(["api.openai.com", "gateway.example:8443!private", "10.1.2.3!private"])

    def authorize(self, host, port, answers, allowed=None):
        records = [(socket.AF_INET6 if ":" in item else socket.AF_INET, socket.SOCK_STREAM, 6, "", (item, port)) for item in answers]
        with patch("egress.socket.getaddrinfo", return_value=records):
            return egress.authorize(host, port, allowed or self.allowed)

    def refused(self, host, port, answers, status, allowed=None):
        with self.assertRaises(egress.Refused) as caught:
            self.authorize(host, port, answers, allowed)
        self.assertEqual(status, caught.exception.status)

    def test_an_allowlisted_host_on_443_resolves_to_a_public_address(self):
        self.assertEqual([PUBLIC], self.authorize("api.openai.com", 443, [PUBLIC]))

    def test_other_hosts_ports_and_ip_literals_are_refused_before_any_lookup(self):
        for host, port in (("example.com", 443), ("api.openai.com.evil.test", 443), ("api.openai.com", 80),
                           ("api.openai.com", 8443), (PUBLIC, 443), ("169.254.169.254", 80), ("localhost", 443)):
            with self.subTest(host=host, port=port), patch("egress.socket.getaddrinfo", side_effect=AssertionError):
                with self.assertRaises(egress.Refused):
                    egress.authorize(host, port, self.allowed)

    def test_names_that_resolve_to_internal_addresses_are_refused_even_when_mixed_with_public_ones(self):
        for answers in (["127.0.0.1"], ["10.0.0.8"], ["172.16.0.1"], ["192.168.1.1"], ["169.254.169.254"], ["100.64.0.1"],
                        ["::1"], ["fe80::1"], ["fd00::1"], ["::ffff:10.0.0.1"], [PUBLIC, "10.0.0.8"]):
            with self.subTest(answers=answers):
                self.refused("api.openai.com", 443, answers, 403)

    def test_the_configured_endpoint_may_be_private_and_use_its_own_port(self):
        self.assertEqual(["10.9.9.9"], self.authorize("gateway.example", 8443, ["10.9.9.9"]))
        self.assertEqual(["10.1.2.3"], self.authorize("10.1.2.3", 443, ["10.1.2.3"]))
        self.refused("gateway.example", 443, ["10.9.9.9"], 403)

    def test_ipv4_addresses_come_first_and_ipv6_brackets_parse(self):
        self.assertEqual([PUBLIC, "2606:4700::1"], self.authorize("api.openai.com", 443, ["2606:4700::1", PUBLIC]))
        allowed = egress.parse_allowlist(["[fd00::5]:8443!private", "[fd00::6]!private"])
        self.assertEqual({"fd00::5": {"port": 8443, "private": True}, "fd00::6": {"port": 443, "private": True}}, allowed)
        self.assertEqual(("fd00::5", 8443), egress.parse_target("CONNECT [fd00::5]:8443 HTTP/1.1"))

    def test_registry_hosts_are_443_only_public_only_and_exact(self):
        registry = egress.parse_allowlist(["api.nuget.org", "globalcdn.nuget.org"])
        self.assertEqual([PUBLIC], self.authorize("api.nuget.org", 443, [PUBLIC], registry))
        self.refused("api.nuget.org", 443, ["10.0.0.8"], 403, registry)
        self.refused("api.nuget.org", 80, [PUBLIC], 403, registry)
        self.refused("registry.npmjs.org", 443, [PUBLIC], 403, registry)

    def test_an_unresolvable_host_is_a_bad_gateway(self):
        with patch("egress.socket.getaddrinfo", side_effect=socket.gaierror):
            with self.assertRaises(egress.Refused) as caught:
                egress.authorize("api.openai.com", 443, self.allowed)
        self.assertEqual(502, caught.exception.status)

    def test_invalid_allowlist_entries_are_rejected(self):
        for entry in ("", "bad host", "host:0", "host:70000", "*.openai.com"):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                egress.parse_allowlist([entry])


class Relay(unittest.TestCase):
    def exchange(self, request, allowed, upstream=None):
        client, proxy_side = socket.socketpair()
        connected = []

        def connect(address, timeout):
            connected.append(address)
            return upstream

        thread = threading.Thread(target=egress.serve_client, args=(proxy_side, allowed, lambda *_: [PUBLIC], connect))
        thread.start()
        client.sendall(request)
        return client, thread, connected

    def test_a_refused_target_gets_an_error_status_and_never_connects(self):
        allowed = egress.parse_allowlist(["api.openai.com"])
        for request, status in ((b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", b"403"), (b"GET http://api.openai.com/ HTTP/1.1\r\n\r\n", b"405"),
                                (b"CONNECT api.openai.com:80 HTTP/1.1\r\n\r\n", b"403")):
            with self.subTest(request=request):
                client, thread, connected = self.exchange(request, allowed)
                self.assertIn(status, client.recv(200))
                thread.join()
                client.close()
                self.assertEqual([], connected)

    def test_the_next_checked_address_is_tried_when_one_does_not_connect(self):
        allowed = egress.parse_allowlist(["api.openai.com"])
        near, far = socket.socketpair()
        tried = []

        def connect(address, timeout):
            tried.append(address[0])
            if address[0] == "2606:4700::1":
                raise OSError("unreachable")
            return near

        client, proxy_side = socket.socketpair()
        thread = threading.Thread(target=egress.serve_client,
                                  args=(proxy_side, allowed, lambda *_: ["2606:4700::1", PUBLIC], connect))
        thread.start()
        client.sendall(b"CONNECT api.openai.com:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(client.recv(200).startswith(b"HTTP/1.1 200"))
        far.close()
        thread.join()
        client.close()
        self.assertEqual(["2606:4700::1", PUBLIC], tried)

    def test_an_allowed_connect_pins_the_resolved_address_and_relays_bytes(self):
        allowed = egress.parse_allowlist(["api.openai.com"])
        near, far = socket.socketpair()
        client, thread, connected = self.exchange(b"CONNECT api.openai.com:443 HTTP/1.1\r\nHost: x\r\n\r\n", allowed, near)
        self.assertTrue(client.recv(200).startswith(b"HTTP/1.1 200"))
        client.sendall(b"ping")
        self.assertEqual(b"ping", far.recv(10))
        far.sendall(b"pong")
        self.assertEqual(b"pong", client.recv(10))
        far.close()
        thread.join()
        client.close()
        self.assertEqual([(PUBLIC, 443)], connected)


if __name__ == "__main__":
    unittest.main()
