"""Local Resend HTTP server & IMAP4 test doubles for integration and SIGKILL chaos tests."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4


@dataclass
class EmailDoubleState:
    """Thread-safe shared state for the mock Resend HTTP + IMAP4 test doubles."""

    sent_by_idempotency_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    sent_emails: list[dict[str, Any]] = field(default_factory=list)
    inbox_replies: list[dict[str, str]] = field(default_factory=list)
    fail_next_n_requests: int = 0
    fail_status_code: int = 500
    response_delay_seconds: float = 0.0
    on_request_received: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reset(self) -> None:
        with self.lock:
            self.sent_by_idempotency_key.clear()
            self.sent_emails.clear()
            self.inbox_replies.clear()
            self.fail_next_n_requests = 0
            self.fail_status_code = 500
            self.response_delay_seconds = 0.0
            self.on_request_received.clear()


class MockResendServer:
    """Independent HTTP server mimicking Resend `POST /emails` with `Idempotency-Key` dedup."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.state = EmailDoubleState()
        state = self.state

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                if self.path != "/emails":
                    self.send_response(404)
                    self.end_headers()
                    return

                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                idem_key = self.headers.get("Idempotency-Key", "")

                with state.lock:
                    delay = state.response_delay_seconds
                    should_fail = state.fail_next_n_requests > 0
                    if should_fail:
                        state.fail_next_n_requests -= 1
                        fail_code = state.fail_status_code
                        record = None
                    else:
                        fail_code = 200
                        if idem_key and idem_key in state.sent_by_idempotency_key:
                            record = state.sent_by_idempotency_key[idem_key]
                        else:
                            email_id = f"re_mock_{uuid4().hex[:12]}"
                            headers = payload.get("headers") or {}
                            record = {
                                "id": email_id,
                                "from": payload.get("from"),
                                "to": payload.get("to"),
                                "subject": payload.get("subject"),
                                "message_id": headers.get("Message-ID", ""),
                                "idempotency_key": idem_key,
                            }
                            if idem_key:
                                state.sent_by_idempotency_key[idem_key] = record
                            state.sent_emails.append(record)
                    state.on_request_received.set()

                if delay > 0:
                    threading.Event().wait(delay)

                if should_fail:
                    body = json.dumps({"error": f"injected_{fail_code}"}).encode("utf-8")
                    self.send_response(fail_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                assert record is not None
                body = json.dumps({"id": record["id"]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        host_str = host.decode() if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}"

    def start(self) -> MockResendServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class MockImapServer:
    """Minimal async IMAP4 server double supporting `LOGIN`, `SELECT`, `SEARCH HEADER`, `LOGOUT`."""

    def __init__(self, state: EmailDoubleState, host: str = "127.0.0.1", port: int = 0) -> None:
        self._state = state
        self._host = host
        self._port = port
        self._server: asyncio.AbstractServer | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        sock = self._server.sockets[0]
        return int(sock.getsockname()[1])

    async def start(self) -> MockImapServer:
        self._server = await asyncio.start_server(self._handle_client, self._host, self._port)
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        selected_folder = "INBOX"
        writer.write(b"* OK MockImapServer ready\r\n")
        await writer.drain()

        try:
            while not reader.at_eof():
                line_bytes = await reader.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                parts = line.split(" ", 2)
                tag = parts[0]
                cmd = parts[1].upper() if len(parts) > 1 else ""
                args = parts[2] if len(parts) > 2 else ""

                if cmd == "CAPABILITY":
                    writer.write(b"* CAPABILITY IMAP4rev1\r\n")
                    writer.write(f"{tag} OK CAPABILITY completed\r\n".encode())
                elif cmd == "LOGIN":
                    writer.write(f"{tag} OK LOGIN completed\r\n".encode())
                elif cmd == "SELECT":
                    selected_folder = args.strip('"')
                    writer.write(b"* 0 EXISTS\r\n")
                    writer.write(f"{tag} OK [READ-WRITE] SELECT completed\r\n".encode())
                elif cmd == "SEARCH":
                    hits = self._search(selected_folder, args)
                    hits_str = " ".join(str(i) for i in hits)
                    if hits_str:
                        writer.write(f"* SEARCH {hits_str}\r\n".encode())
                    else:
                        writer.write(b"* SEARCH\r\n")
                    writer.write(f"{tag} OK SEARCH completed\r\n".encode())
                elif cmd == "LOGOUT":
                    writer.write(b"* BYE Logging out\r\n")
                    writer.write(f"{tag} OK LOGOUT completed\r\n".encode())
                    await writer.drain()
                    break
                else:
                    writer.write(f"{tag} OK {cmd} ignored\r\n".encode())
                await writer.drain()
        finally:
            writer.close()

    def _search(self, folder: str, args: str) -> list[int]:
        # Expected format: [CHARSET <enc>] HEADER Message-ID "<...>" or HEADER In-Reply-To "<...>"
        cleaned = args.strip()
        if cleaned.upper().startswith("CHARSET "):
            parts = cleaned.split(" ", 2)
            cleaned = parts[2].strip() if len(parts) > 2 else ""
        tokens = cleaned.split(" ", 2)
        if len(tokens) < 3 or tokens[0].upper() != "HEADER":
            return []
        header_name = tokens[1].lower()
        target_val = tokens[2].strip().strip('"')

        with self._state.lock:
            if folder.lower() == "sent" and header_name == "message-id":
                return [
                    idx + 1
                    for idx, rec in enumerate(self._state.sent_emails)
                    if rec.get("message_id") == target_val
                ]
            if folder.lower() == "inbox" and header_name == "in-reply-to":
                return [
                    idx + 1
                    for idx, rec in enumerate(self._state.inbox_replies)
                    if rec.get("in_reply_to") == target_val
                ]
        return []
