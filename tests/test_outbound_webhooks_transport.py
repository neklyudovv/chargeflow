import socket
import ssl
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from webhooks.transport import PinnedHTTPSConnection, send


def test_https_transport_pins_address_preserves_sni_and_does_not_read_redirect_body(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=receiver.example", "-addext", "subjectAltName=DNS:receiver.example",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    client_socket, server_socket = socket.socketpair()
    observed = {}
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)

    def capture_sni(sock, name, context):
        observed["sni"] = name

    server_context.set_servername_callback(capture_sni)

    def serve():
        with server_context.wrap_socket(server_socket, server_side=True) as connection:
            observed["request"] = connection.recv(4096)
            connection.sendall(b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.example/\r\nContent-Length: 1000000\r\n\r\n")

    thread = threading.Thread(target=serve)
    thread.start()
    client_context = ssl.create_default_context(cafile=str(cert))

    def connect(connection):
        connection.sock = connection._context.wrap_socket(client_socket, server_hostname=connection.host)

    answer = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]
    with patch("socket.getaddrinfo", return_value=answer), patch.object(PinnedHTTPSConnection, "connect", connect), patch("ssl.create_default_context", return_value=client_context):
        assert send("https://receiver.example/hook", b"{}", {"Content-Type": "application/json"}) == 302
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert observed["sni"] == "receiver.example"
    assert b"Host: receiver.example" in observed["request"]


@pytest.mark.parametrize("answers", [
    [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0))],
    [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("224.0.0.1", 443))],
])
def test_transport_rejects_any_non_public_dns_answer(answers):
    with patch("socket.getaddrinfo", return_value=answers), patch("socket.create_connection") as connect:
        with pytest.raises(ValueError):
            send("https://receiver.example/hook", b"{}", {})
    connect.assert_not_called()


def test_pinned_connection_uses_numeric_address_without_resolving_again():
    context = ssl.create_default_context()
    with patch("ssl.create_default_context", return_value=context), patch("webhooks.transport.socket.socket") as create_socket:
        connection = PinnedHTTPSConnection(
            "receiver.example", "93.184.216.34", 443,
            socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, 5,
        )
        context.wrap_socket = lambda raw, server_hostname, do_handshake_on_connect: raw
        connection.connect()
    create_socket.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    create_socket.return_value.connect.assert_called_once_with(("93.184.216.34", 443))
    create_socket.return_value.do_handshake.assert_called_once_with()


def test_pinned_connection_assigns_tls_socket_before_handshake():
    raw_socket = MagicMock()
    tls_socket = MagicMock()
    observed = []
    with patch("webhooks.transport.socket.socket", return_value=raw_socket), patch("ssl.create_default_context") as context:
        context.return_value.wrap_socket.return_value = tls_socket
        connection = PinnedHTTPSConnection(
            "receiver.example", "93.184.216.34", 443,
            socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, 5,
        )
        tls_socket.do_handshake.side_effect = lambda: observed.append(connection.sock)
        connection.connect()
    assert observed == [tls_socket]


def test_dns_capacity_timeout_does_not_start_another_lookup():
    slot = type("Slot", (), {"acquire": lambda self, timeout: False})()
    with patch("webhooks.transport.DNS_SLOTS", slot), patch("socket.getaddrinfo") as resolve:
        with pytest.raises(TimeoutError):
            send("https://receiver.example/hook", b"{}", {})
    resolve.assert_not_called()


def test_total_deadline_interrupts_active_tls_handshake():
    raw_socket = MagicMock()
    tls_socket = MagicMock()
    interrupted = threading.Event()

    def handshake():
        assert interrupted.wait(1)
        raise TimeoutError

    tls_socket.do_handshake.side_effect = handshake
    tls_socket.shutdown.side_effect = lambda how: interrupted.set()
    answer = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]
    started = time.monotonic()
    with (
        override_settings(WEBHOOK_TOTAL_TIMEOUT_SECONDS=0.1, WEBHOOK_IO_TIMEOUT_SECONDS=0.1),
        patch("socket.getaddrinfo", return_value=answer),
        patch("webhooks.transport.socket.socket", return_value=raw_socket),
        patch("ssl.create_default_context") as context,
    ):
        context.return_value.wrap_socket.return_value = tls_socket
        with pytest.raises(TimeoutError):
            send("https://receiver.example/hook", b"{}", {})
    assert time.monotonic() - started < 0.5
