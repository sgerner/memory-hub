import json
import os
import socket
import ssl
import tempfile
import threading
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import imap_actions
import ingest_emails as worker
import mail_drafts
import source_server
from test_backfill_thread_headers import FakeBackendSession, make_record


def _addrinfo_v4(ip, port):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]


def _addrinfo_v6(ip, port):
    return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port, 0, 0))]


class _LocalTCPListener:
    """Ephemeral 127.0.0.1 TCP listener that counts connections and speaks minimal IMAP/SMTP."""

    def __init__(self, banner=b"", imap_mode=False):
        self.banner = banner
        self.imap_mode = imap_mode
        self.connections = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, peer = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections.append(peer)
            try:
                conn.settimeout(0.5)
                if self.banner:
                    conn.sendall(self.banner)
                if self.imap_mode:
                    data = conn.recv(1024)
                    if data:
                        tag = data.split(b" ", 1)[0]
                        conn.sendall(
                            b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK CAPABILITY completed\r\n"
                        )
            except OSError:
                pass
            finally:
                conn.close()


class _FakeStreamSocket:
    """In-memory socket for exercising IMAPClient/SMTP TLS handshake and SNI."""

    def __init__(self, responses, imap_mode=False):
        self._responses = list(responses)
        self._imap_mode = imap_mode
        self.sent = []
        self.connected_to = None
        self.timeout = None
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def gettimeout(self):
        return self.timeout

    def connect(self, addr):
        self.connected_to = addr

    def sendall(self, data):
        chunk = bytes(data)
        self.sent.append(chunk)
        if self._imap_mode and b"CAPABILITY" in chunk:
            tag = chunk.split(b" ", 1)[0]
            self._responses.append(
                b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK CAPABILITY completed\r\n"
            )

    def send(self, data):
        self.sendall(data)
        return len(data)

    def recv(self, bufsize):
        if self._responses:
            return self._responses.pop(0)
        return b""

    def makefile(self, mode="rb", buffering=-1):
        import io

        class _LineReader(io.RawIOBase):
            def __init__(self, sock):
                self._sock = sock

            def readable(self):
                return True

            def readinto(self, b):
                chunk = self._sock.recv(len(b))
                n = len(chunk)
                b[:n] = chunk
                return n

        return io.BufferedReader(_LineReader(self))

    def shutdown(self, _how):
        pass

    def close(self):
        self.closed = True


class PinnedConnectionTests(unittest.TestCase):
    def _make_rebinding_getaddrinfo(self, port):
        calls = []

        def fake_getaddrinfo(host, req_port, *args, **kwargs):
            calls.append((host, req_port))
            if host == "rebind-test.example":
                if len(calls) == 1:
                    return _addrinfo_v4("93.184.216.34", port)
                return _addrinfo_v4("127.0.0.1", port)
            return _addrinfo_v4("127.0.0.1", port)

        return calls, fake_getaddrinfo

    def _make_connect_spy(self):
        real_connect = socket.socket.connect
        dialed = []

        def spy_connect(sock_self, addr):
            dialed.append(addr)
            if isinstance(addr, tuple) and addr and addr[0] == "93.184.216.34":
                raise ConnectionRefusedError("simulated public IP refusal")
            return real_connect(sock_self, addr)

        return dialed, spy_connect

    def test_source_server_fetch_original_blocks_dns_rebinding(self):
        with _LocalTCPListener(banner=b"* OK fake local imap\r\n") as listener:
            dns_calls, fake_getaddrinfo = self._make_rebinding_getaddrinfo(listener.port)
            dialed, spy_connect = self._make_connect_spy()
            account = {
                "name": "acct",
                "host": "rebind-test.example",
                "port": listener.port,
                "ssl": False,
                "user": "u",
                "password": "p",
            }
            metadata = {
                "account": "acct",
                "folder": "INBOX",
                "uid": "1",
                "uidvalidity": "10",
                "message_id": "m1@example.test",
            }
            with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                 patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                 patch.object(socket.socket, "connect", spy_connect), \
                 patch.object(worker, "load_accounts", return_value=[account]):
                with self.assertRaises(source_server.UpstreamError):
                    source_server.fetch_original(metadata)

        self.assertEqual(len(dns_calls), 1)
        self.assertEqual(listener.connections, [])
        self.assertEqual(dialed, [("93.184.216.34", listener.port)])

    def test_mail_drafts_smtp_starttls_and_ssl_block_dns_rebinding(self):
        for security in ("starttls", "ssl"):
            with self.subTest(security=security):
                with _LocalTCPListener(banner=b"220 local.smtp ESMTP\r\n") as listener:
                    dns_calls, fake_getaddrinfo = self._make_rebinding_getaddrinfo(listener.port)
                    dialed, spy_connect = self._make_connect_spy()
                    account = {
                        "name": "acct",
                        "host": "imap.example.test",
                        "port": 993,
                        "ssl": True,
                        "user": "alice@example.test",
                        "password": "p",
                        "smtp_host": "rebind-test.example",
                        "smtp_port": listener.port,
                        "smtp_security": security,
                        "smtp_user": "alice@example.test",
                        "smtp_password": "p",
                    }
                    drafts = mail_drafts.Drafts(account)
                    msg = EmailMessage()
                    msg["From"] = "alice@example.test"
                    msg["To"] = "bob@example.test"
                    msg["Subject"] = "hi"
                    msg.set_content("body")

                    with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                         patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                         patch.object(socket.socket, "connect", spy_connect):
                        with self.assertRaises(mail_drafts.SubmissionNotStarted):
                            drafts._send_via_smtp(msg, "alice@example.test", "bob@example.test")

                self.assertEqual(len(dns_calls), 1)
                self.assertEqual(listener.connections, [])
                self.assertEqual(dialed, [("93.184.216.34", listener.port)])

    def test_mail_drafts_imap_blocks_dns_rebinding(self):
        with _LocalTCPListener(banner=b"* OK fake local imap\r\n") as listener:
            dns_calls, fake_getaddrinfo = self._make_rebinding_getaddrinfo(listener.port)
            dialed, spy_connect = self._make_connect_spy()
            account = {
                "name": "acct",
                "host": "rebind-test.example",
                "port": listener.port,
                "ssl": False,
                "user": "alice@example.test",
                "password": "p",
            }
            drafts = mail_drafts.Drafts(account)
            with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                 patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                 patch.object(socket.socket, "connect", spy_connect):
                with self.assertRaises(mail_drafts.DraftUpstreamError):
                    with drafts._imap():
                        pass

        self.assertEqual(len(dns_calls), 1)
        self.assertEqual(listener.connections, [])
        self.assertEqual(dialed, [("93.184.216.34", listener.port)])

    def test_ingest_emails_process_account_and_backfill_block_dns_rebinding(self):
        with _LocalTCPListener(banner=b"* OK fake local imap\r\n") as listener:
            dns_calls, fake_getaddrinfo = self._make_rebinding_getaddrinfo(listener.port)
            dialed, spy_connect = self._make_connect_spy()
            account = {
                "name": "acct",
                "host": "rebind-test.example",
                "port": listener.port,
                "ssl": False,
                "user": "u",
                "password": "p",
            }
            with tempfile.TemporaryDirectory() as temp_dir:
                state_path = Path(temp_dir) / "state.json"
                dl_path = Path(temp_dir) / "dead-letter.json"
                with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                     patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                     patch.object(socket.socket, "connect", spy_connect), \
                     patch.object(worker, "STATE_PATH", str(state_path)), \
                     patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
                     patch.object(worker, "save_status"):
                    ok = worker.process_account(
                        account,
                        {"batch_size": 10, "attachment_text_limit": 1000},
                    )

            self.assertFalse(ok)
            self.assertEqual(len(dns_calls), 1)
            self.assertEqual(listener.connections, [])
            self.assertEqual(dialed, [("93.184.216.34", listener.port)])

        with _LocalTCPListener(banner=b"* OK fake local imap\r\n") as listener:
            dns_calls, fake_getaddrinfo = self._make_rebinding_getaddrinfo(listener.port)
            dialed, spy_connect = self._make_connect_spy()
            account = {
                "name": "acct",
                "host": "rebind-test.example",
                "port": listener.port,
                "ssl": False,
                "user": "u",
                "password": "p",
            }
            backend = FakeBackendSession([make_record()])
            with tempfile.TemporaryDirectory() as temp_dir:
                accounts_path = Path(temp_dir) / "accounts.json"
                accounts_path.write_text(json.dumps([account]), encoding="utf-8")
                with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                     patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                     patch.object(socket.socket, "connect", spy_connect), \
                     patch.object(worker, "session", backend), \
                     patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
                     patch.object(worker, "AGENTMEMORY_URL", "http://backend.test"), \
                     patch.object(worker, "AGENTMEMORY_TOKEN", "tok"):
                    stats = worker.backfill_thread_headers(apply_changes=False)

            self.assertEqual(stats["errors"], 1)
            self.assertEqual(len(dns_calls), 1)
            self.assertEqual(listener.connections, [])
            self.assertEqual(dialed, [("93.184.216.34", listener.port)])

    def test_imap_actions_provider_connect_blocks_dns_rebinding(self):
        with _LocalTCPListener(banner=b"* OK fake local imap\r\n") as listener:
            dns_calls, fake_getaddrinfo = self._make_rebinding_getaddrinfo(listener.port)
            dialed, spy_connect = self._make_connect_spy()
            provider = imap_actions.Provider({
                "name": "acct",
                "host": "rebind-test.example",
                "port": listener.port,
                "ssl": False,
                "user": "u",
                "password": "p",
            })
            with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                 patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
                 patch.object(socket.socket, "connect", spy_connect):
                with self.assertRaises(imap_actions.ProviderError):
                    with provider._connect():
                        pass

        self.assertEqual(len(dns_calls), 1)
        self.assertEqual(listener.connections, [])
        self.assertEqual(dialed, [("93.184.216.34", listener.port)])

    def test_imap_tls_preserves_original_hostname_for_sni_and_cert_verification(self):
        fake_sock = _FakeStreamSocket([b"* OK IMAP4rev1 ready\r\n"], imap_mode=True)
        wrap_calls = []

        def fake_wrap_socket(sock, ssl_context, host):
            ctx = ssl_context if ssl_context is not None else worker.imapclient_tls.create_default_context()
            wrap_calls.append({
                "sock": sock,
                "server_hostname": host,
                "check_hostname": ctx.check_hostname,
                "verify_mode": ctx.verify_mode,
            })
            return sock

        with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
             patch.object(socket, "getaddrinfo", return_value=_addrinfo_v4("93.184.216.34", 993)) as getaddrinfo_mock, \
             patch.object(worker, "_connect_pinned_addresses", return_value=fake_sock) as connect_mock, \
             patch.object(worker.imapclient_tls, "wrap_socket", side_effect=fake_wrap_socket):
            client = worker.open_imap_client("imap.example.com", 993, ssl=True, timeout=5.0)

        self.assertIsInstance(client, worker.PinnedIMAPClient)
        self.assertEqual(client.host, "imap.example.com")
        getaddrinfo_mock.assert_called_once()
        connect_mock.assert_called_once_with(
            ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("93.184.216.34", 993)),),
            timeout=5.0,
        )
        self.assertEqual(len(wrap_calls), 1)
        self.assertEqual(wrap_calls[0]["server_hostname"], "imap.example.com")
        self.assertTrue(wrap_calls[0]["check_hostname"])
        self.assertEqual(wrap_calls[0]["verify_mode"], ssl.CERT_REQUIRED)

    def test_smtp_ssl_and_starttls_preserve_original_hostname_for_sni_and_cert_verification(self):
        # 1) Implicit TLS (SMTP_SSL)
        ssl_sock = _FakeStreamSocket([b"220 smtp.example.com ESMTP\r\n"])
        ssl_wrap_calls = []
        ssl_ctx = ssl.create_default_context()
        self.assertTrue(ssl_ctx.check_hostname)
        self.assertEqual(ssl_ctx.verify_mode, ssl.CERT_REQUIRED)

        def fake_ssl_wrap(sock, server_hostname=None):
            ssl_wrap_calls.append((sock, server_hostname))
            return sock

        with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
             patch.object(socket, "getaddrinfo", return_value=_addrinfo_v4("93.184.216.34", 465)) as getaddrinfo_mock, \
             patch.object(worker, "_connect_pinned_addresses", return_value=ssl_sock) as connect_mock, \
             patch.object(ssl_ctx, "wrap_socket", side_effect=fake_ssl_wrap):
            server = worker.open_smtp_client(
                "smtp.example.com", 465, security="ssl", timeout=5.0, context=ssl_ctx
            )

        self.assertIsInstance(server, worker.PinnedSMTP_SSL)
        getaddrinfo_mock.assert_called_once()
        connect_mock.assert_called_once_with(
            ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("93.184.216.34", 465)),),
            timeout=5.0,
            source_address=None,
        )
        self.assertEqual(ssl_wrap_calls, [(ssl_sock, "smtp.example.com")])

        # 2) STARTTLS (SMTP)
        starttls_sock = _FakeStreamSocket([
            b"220 smtp.example.com ESMTP\r\n",
            b"250-smtp.example.com\r\n250 STARTTLS\r\n",
            b"220 Ready to start TLS\r\n",
        ])
        starttls_wrap_calls = []
        starttls_ctx = ssl.create_default_context()

        def fake_starttls_wrap(sock, server_hostname=None):
            starttls_wrap_calls.append((sock, server_hostname))
            return sock

        with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
             patch.object(socket, "getaddrinfo", return_value=_addrinfo_v4("93.184.216.34", 587)) as getaddrinfo_mock, \
             patch.object(worker, "_connect_pinned_addresses", return_value=starttls_sock) as connect_mock, \
             patch.object(starttls_ctx, "wrap_socket", side_effect=fake_starttls_wrap):
            server = worker.open_smtp_client(
                "smtp.example.com", 587, security="starttls", timeout=5.0
            )
            server.ehlo()
            server.starttls(context=starttls_ctx)

        self.assertIsInstance(server, worker.PinnedSMTP)
        getaddrinfo_mock.assert_called_once()
        connect_mock.assert_called_once_with(
            ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("93.184.216.34", 587)),),
            timeout=5.0,
            source_address=None,
        )
        self.assertEqual(starttls_wrap_calls, [(starttls_sock, "smtp.example.com")])

    def test_ipv6_and_ipv4_fallback_without_second_dns_lookup(self):
        v6_entry = _addrinfo_v6("2606:2800:220:1:248:1893:25c8:1946", 993)[0]
        v4_entry = _addrinfo_v4("93.184.216.34", 993)[0]

        with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
             patch.object(socket, "getaddrinfo", return_value=[v6_entry, v4_entry]) as getaddrinfo_mock:
            host, addrs = worker.resolve_validated_mail_host("dual.example.com", 993)

        self.assertEqual(host, "dual.example.com")
        self.assertEqual(len(addrs), 2)
        getaddrinfo_mock.assert_called_once()

        created_socks = []

        class _FallbackSocket:
            def __init__(self, family, socktype, proto):
                self.family = family
                self.socktype = socktype
                self.proto = proto
                self.timeout = None
                self.closed = False
                self.connected_to = None
                created_socks.append(self)

            def settimeout(self, timeout):
                self.timeout = timeout

            def connect(self, sockaddr):
                if self.family == socket.AF_INET6:
                    raise OSError("network unreachable")
                self.connected_to = sockaddr

            def close(self):
                self.closed = True

        with patch.object(socket, "socket", side_effect=_FallbackSocket), \
             patch.object(socket, "getaddrinfo", side_effect=AssertionError("unexpected second DNS lookup")):
            sock = worker._connect_pinned_addresses(addrs, timeout=3.5)

        self.assertEqual(len(created_socks), 2)
        self.assertTrue(created_socks[0].closed)
        self.assertFalse(created_socks[1].closed)
        self.assertIs(sock, created_socks[1])
        self.assertEqual(sock.connected_to, ("93.184.216.34", 993))
        self.assertEqual(sock.timeout, 3.5)

    def test_allowlisted_internal_host_connects_to_loopback_for_imap_and_smtp(self):
        # IMAP allowlisted host connects to 127.0.0.1
        with _LocalTCPListener(banner=b"* OK local bridge ready\r\n", imap_mode=True) as listener:
            with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": "127.0.0.1"}, clear=False):
                client = worker.open_imap_client("127.0.0.1", listener.port, ssl=False, timeout=2.0)
                client.shutdown()
            self.assertEqual(len(listener.connections), 1)

        # SMTP allowlisted host connects to 127.0.0.1
        with _LocalTCPListener(banner=b"220 local.bridge ESMTP\r\n") as listener:
            with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": "127.0.0.1"}, clear=False):
                server = worker.open_smtp_client("127.0.0.1", listener.port, security="starttls", timeout=2.0)
                server.close()
            self.assertEqual(len(listener.connections), 1)

    def test_mail_drafts_sanitizes_disallowed_host_errors(self):
        account = {
            "name": "acct",
            "host": "internal.example",
            "port": 993,
            "ssl": True,
            "user": "alice@example.test",
            "password": "p",
            "smtp_host": "internal-smtp.example",
            "smtp_port": 587,
            "smtp_security": "starttls",
            "smtp_user": "alice@example.test",
            "smtp_password": "p",
        }
        drafts = mail_drafts.Drafts(account)
        with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
             patch.object(socket, "getaddrinfo", return_value=_addrinfo_v4("172.18.0.5", 993)):
            with self.assertRaises(mail_drafts.DraftUpstreamError) as ctx:
                with drafts._imap():
                    pass
            self.assertIn("not allowed", ctx.exception.detail)
            self.assertNotIn("172.18.0.5", ctx.exception.detail)

        msg = EmailMessage()
        msg["From"] = "alice@example.test"
        msg["To"] = "bob@example.test"
        msg["Subject"] = "hi"
        msg.set_content("body")
        with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
             patch.object(socket, "getaddrinfo", return_value=_addrinfo_v4("172.18.0.5", 587)):
            with self.assertRaises(mail_drafts.SubmissionNotStarted) as ctx:
                drafts._send_via_smtp(msg, "alice@example.test", "bob@example.test")
            self.assertNotIn("172.18.0.5", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()
