"""CONNECT-only egress proxy for one agent session: exact host allowlist, port 443, own DNS resolution.

Runs in a sidecar container that is attached to the job's internal network and to the default bridge. The agent
container reaches the model provider only through it. Hosts that resolve to loopback, private, link-local, metadata
or otherwise non-global addresses are refused unless the host is the connection's configured endpoint.
"""

import argparse
import ipaddress
import re
import select
import socket
import threading

CONNECT_PORT = 443
HEADER_LIMIT = 8192
CONNECT_TIMEOUT = 15
IDLE_SECONDS = 600
MAX_CONNECTIONS = 64
HOST_NAME = re.compile(r"(?=.{1,253}\Z)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\Z")


class Refused(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def ip_literal(host):
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def parse_allowlist(entries):
    """Entries are "host" (port 443) or "host:port" and "host!private" to permit a private address (the endpoint)."""
    allowed = {}
    for entry in entries:
        private = entry.endswith("!private")
        entry = entry.removesuffix("!private").lower()
        bare = ip_literal(entry) is not None or not re.search(r":[0-9]+\Z", entry)
        host, _, port = (entry, "", str(CONNECT_PORT)) if bare else entry.rpartition(":")
        if not (HOST_NAME.fullmatch(host) or ip_literal(host)) or not 0 < int(port) < 65536:
            raise ValueError(f"Invalid egress host: {entry}")
        allowed[host.strip("[]")] = {"port": int(port), "private": private}
    return allowed


def parse_target(line):
    parts = line.split()
    if len(parts) != 3 or parts[0] != "CONNECT" or not parts[2].startswith("HTTP/1."):
        raise Refused(405, "Only CONNECT is supported.")
    host, separator, port = parts[1].rpartition(":")
    if not separator or not port.isdigit() or not host:
        raise Refused(400, "Malformed CONNECT target.")
    return host.strip("[]").lower().rstrip("."), int(port)


def resolve(host, port, private_ok):
    """Public addresses of host. Every address must qualify so a mixed answer cannot reach an internal service."""
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        # IPv4 first, then the resolver's order, so a name with an unreachable AAAA record still connects.
        found = list(dict.fromkeys(item[4][0] for item in sorted(records, key=lambda item: item[0] != socket.AF_INET)))
    except OSError:
        raise Refused(502, "The host does not resolve.") from None
    if not found:
        raise Refused(502, "The host does not resolve.")
    for address in found:
        parsed = ipaddress.ip_address(address.split("%")[0])
        if getattr(parsed, "ipv4_mapped", None):
            parsed = parsed.ipv4_mapped
        if not private_ok and not parsed.is_global:
            raise Refused(403, "The host resolves to a non-public address.")
    return found


def authorize(host, port, allowed, lookup=resolve):
    """The checked addresses to try in order, or Refused. IP literals pass only when the allowlist names that literal."""
    entry = allowed.get(host)
    if entry is None:
        raise Refused(403, "The host is not allowed.")
    if port != entry["port"]:
        raise Refused(403, "The port is not allowed.")
    literal = ip_literal(host)
    if literal is not None and not entry["private"] and not literal.is_global:
        raise Refused(403, "The address is not public.")
    return lookup(host, port, entry["private"])


def read_head(client):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = client.recv(1024)
        if not chunk:
            raise Refused(400, "Incomplete request.")
        data += chunk
        if len(data) > HEADER_LIMIT:
            raise Refused(431, "The request head is too large.")
    return data.split(b"\r\n", 1)[0].decode("latin-1")


def relay(left, right):
    sockets = [left, right]
    while True:
        ready, _, failed = select.select(sockets, [], sockets, IDLE_SECONDS)
        if failed or not ready:
            return
        for source in ready:
            data = source.recv(65536)
            if not data:
                return
            (right if source is left else left).sendall(data)


def serve_client(client, allowed, lookup=resolve, connect=socket.create_connection):
    with client:
        client.settimeout(CONNECT_TIMEOUT)
        try:
            host, port = parse_target(read_head(client))
            upstream = None
            for address in authorize(host, port, allowed, lookup):
                try:
                    upstream = connect((address, port), timeout=CONNECT_TIMEOUT)
                    break
                except OSError:
                    continue
            if upstream is None:
                raise Refused(502, "No address accepted the connection.")
        except Refused as refusal:
            client.sendall(f"HTTP/1.1 {refusal.status} Refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
            return
        except OSError:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        with upstream:
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            try:
                relay(client, upstream)
            except OSError:
                pass


def serve(bind, allowed):
    gate = threading.BoundedSemaphore(MAX_CONNECTIONS)
    with socket.create_server(bind, backlog=128) as listener:
        while True:
            client, _ = listener.accept()
            if not gate.acquire(blocking=False):
                client.close()
                continue

            def handle(client=client):
                try:
                    serve_client(client, allowed)
                except OSError:
                    pass
                finally:
                    gate.release()

            threading.Thread(target=handle, daemon=True).start()


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--port", type=int, default=3128)
    cli.add_argument("--allow", action="append", required=True)
    args = cli.parse_args()
    serve(("0.0.0.0", args.port), parse_allowlist(args.allow))


if __name__ == "__main__":
    main()
