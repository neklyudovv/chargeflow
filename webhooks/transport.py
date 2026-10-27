import http.client
import ipaddress
import socket
import ssl
import threading
import time
from queue import Empty, Queue
from urllib.parse import urlsplit

from django.conf import settings

DNS_SLOTS = threading.BoundedSemaphore(settings.WEBHOOK_DNS_CONCURRENCY)


def resolve_destination(url, deadline=None):
    maximum_deadline = time.monotonic() + settings.WEBHOOK_TOTAL_TIMEOUT_SECONDS
    deadline = maximum_deadline if deadline is None else min(deadline, maximum_deadline)
    if not isinstance(url, str) or url != url.strip() or "\\" in url:
        raise ValueError("Invalid webhook URL")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.password is not None or parsed.fragment or parsed.query and not parsed.path
    ):
        raise ValueError("Webhook URL must be an unambiguous public HTTPS URL")
    try:
        port = parsed.port or 443
        hostname = parsed.hostname.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        raise ValueError("Invalid webhook URL") from None
    timeout = min(settings.WEBHOOK_TOTAL_TIMEOUT_SECONDS, max(0, deadline - time.monotonic()))
    dns_slots = DNS_SLOTS
    if not dns_slots.acquire(timeout=timeout):
        raise TimeoutError("Webhook DNS resolution timed out")
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        dns_slots.release()
        raise TimeoutError("Webhook DNS resolution timed out")
    result = Queue(maxsize=1)

    def resolve():
        try:
            result.put(socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except Exception as exc:
            result.put(exc)
        finally:
            dns_slots.release()

    threading.Thread(target=resolve, daemon=True).start()
    try:
        answers = result.get(timeout=max(0, deadline - time.monotonic()))
    except Empty:
        raise TimeoutError("Webhook DNS resolution timed out") from None
    if isinstance(answers, Exception):
        raise answers
    addresses = []
    for family, socktype, proto, _, sockaddr in answers:
        address = ipaddress.ip_address(sockaddr[0])
        if not address.is_global or address.is_multicast or address.is_unspecified or getattr(address, "is_site_local", False):
            raise ValueError("Webhook destination must resolve only to public addresses")
        addresses.append((family, socktype, proto, str(address)))
    if not addresses:
        raise ValueError("Webhook destination did not resolve")
    return parsed, hostname, port, addresses


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, hostname, address, port, family, socktype, proto, timeout, deadline=None):
        super().__init__(hostname, port=port, timeout=timeout, context=ssl.create_default_context())
        self.address = address
        self.family = family
        self.socktype = socktype
        self.proto = proto
        self.deadline = deadline
        self.expired = threading.Event()
        self.socket_lock = threading.Lock()

    def phase_timeout(self):
        if self.expired.is_set():
            raise TimeoutError("Webhook delivery timed out")
        if self.deadline is None:
            return self.timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Webhook delivery timed out")
        return min(self.timeout, remaining)

    def expire(self):
        self.expired.set()
        with self.socket_lock:
            sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def connect(self):
        raw_socket = socket.socket(self.family, self.socktype, self.proto)
        with self.socket_lock:
            if self.expired.is_set():
                raw_socket.close()
                raise TimeoutError("Webhook delivery timed out")
            self.sock = raw_socket
        raw_socket.settimeout(self.phase_timeout())
        raw_socket.connect((self.address, self.port))
        raw_socket.settimeout(self.phase_timeout())
        tls_socket = self._context.wrap_socket(
            raw_socket, server_hostname=self.host, do_handshake_on_connect=False,
        )
        with self.socket_lock:
            self.sock = tls_socket
            if self.expired.is_set():
                tls_socket.close()
                raise TimeoutError("Webhook delivery timed out")
        tls_socket.settimeout(self.phase_timeout())
        tls_socket.do_handshake()
        tls_socket.settimeout(self.phase_timeout())


def send(url, body_bytes, headers):
    started = time.monotonic()
    deadline = started + settings.WEBHOOK_TOTAL_TIMEOUT_SECONDS
    parsed, hostname, port, addresses = resolve_destination(url, deadline=deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Webhook delivery timed out")
    timeout = min(settings.WEBHOOK_IO_TIMEOUT_SECONDS, remaining)
    family, socktype, proto, address = addresses[0]
    connection = PinnedHTTPSConnection(
        hostname, address, port, family, socktype, proto, timeout, deadline=deadline,
    )

    timer = threading.Timer(remaining, connection.expire)
    timer.start()
    try:
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        connection.request("POST", target, body=body_bytes, headers=headers)
        connection.sock.settimeout(connection.phase_timeout())
        response = connection.getresponse()
        connection.phase_timeout()
        return response.status
    finally:
        timer.cancel()
        connection.close()
