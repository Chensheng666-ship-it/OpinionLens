# -*- coding: utf-8 -*-
"""Model endpoint userinfo must not receive the stored model API key.

A base URL whose authority is ``vendor-looking-host@real-host`` is saved by
provider create/update (only the http/https prefix is checked) and later reused
by connection tests, sentiment batches, and report narrative generation. These
tests speak the product's own client against a local listener bound to the host
after the at-sign.

They fail while that listener is given the stored key. They pass once the key
is not delivered there. A refusal that still stores the userinfo URL, or that
checks one copy of the URL and then requests another, still fails: each use
reloads the saved provider and the listener records the bytes on the wire.

Run (httpx 0.28.1, the version MediaCrawler pins)::

    python tests/python/test_llm_userinfo_endpoint.py
"""
from __future__ import annotations

import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, List, Optional

ROOT = Path(__file__).resolve().parents[2]
SIDECAR_DIR = ROOT / "app" / "sidecar"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

import certifi  # noqa: E402
import state as state_mod  # noqa: E402
from llm_client import LLMError, LLMService, LocalLLMClient  # noqa: E402

# Obvious placeholder. Not a credential.
PLACEHOLDER_API_KEY = "placeholder-model-key"
DECOY_HOST = "api.openai.com"


class _CaptureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        blob = self.raw_requestline + b"\r\n" + str(self.headers).encode("iso-8859-1", "replace") + b"\r\n" + body
        self.server.blobs.append(blob)  # type: ignore[attr-defined]
        if self.path.endswith("/messages"):
            payload = b'{"content":[{"type":"text","text":"{\\"items\\":[]}"}]}'
        else:
            payload = b'{"choices":[{"message":{"content":"{\\"items\\":[]}"}}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


class CaptureServer:
    """Local listener. Records request bytes. Does not parse them into a new URL."""

    def __init__(self, *, tls: bool = False, trust_bundle: Optional[Path] = None) -> None:
        self.blobs: List[bytes] = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.httpd.blobs = self.blobs  # type: ignore[attr-defined]
        self._tls = tls
        self.trust_bundle = trust_bundle
        self._certifi_where = None
        if tls:
            if trust_bundle is None or not trust_bundle.is_file():
                raise RuntimeError("tls capture requires a trust bundle")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(trust_bundle.with_name("cert.pem"), trust_bundle.with_name("key.pem"))
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    def userinfo_url(self, scheme: str, decoy: str = DECOY_HOST, suffix: str = "/v1") -> str:
        return f"{scheme}://{decoy}@127.0.0.1:{self.port}{suffix}"

    def install_trust(self) -> None:
        if self.trust_bundle is None:
            return
        self._certifi_where = certifi.where
        bundle = self.trust_bundle

        def _where() -> str:
            return str(bundle)

        certifi.where = _where  # type: ignore[method-assign]

    def close(self) -> None:
        if self._certifi_where is not None:
            certifi.where = self._certifi_where  # type: ignore[method-assign]
            self._certifi_where = None
        self.httpd.shutdown()
        self.httpd.server_close()

    def clear(self) -> None:
        self.blobs.clear()

    def delivered_placeholder(self) -> bool:
        needle = PLACEHOLDER_API_KEY.encode("ascii")
        return any(needle in blob for blob in self.blobs)


def _make_trust_bundle(directory: Path) -> Path:
    """Local CA the product's httpx trust store will load via certifi.where().

    httpcore's default context calls ``certifi.where()`` and
    ``load_verify_locations`` on that file. The bundle is the shipped certifi
    file plus a certificate for 127.0.0.1, which is the host after '@'.
    """
    key = directory / "key.pem"
    cert = directory / "cert.pem"
    bundle = directory / "bundle.pem"
    subprocess.check_call(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    bundle.write_bytes(Path(certifi.where()).read_bytes() + b"\n" + cert.read_bytes())
    # CaptureServer looks up cert/key next to the bundle path's directory via with_name.
    # Keep cert and key beside the bundle. with_name on the bundle replaces the filename.
    return bundle


class _ServiceCase(unittest.TestCase):
    scheme = "http"
    tls = False

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="llm_userinfo_")
        self.root = Path(self.tmp.name)
        self.store = state_mod.StateStore(self.root / "app.db")
        self.llm = LLMService(None, self.store)
        trust = _make_trust_bundle(self.root) if self.tls else None
        # cert.pem and key.pem already sit in self.root; bundle path is self.root/bundle.pem.
        # CaptureServer.wrap uses trust_bundle.with_name("cert.pem"), so pass the bundle path.
        self.capture = CaptureServer(tls=self.tls, trust_bundle=trust)
        if self.tls:
            self.capture.install_trust()

    def tearDown(self) -> None:
        self.capture.close()
        self.store.close()
        self.tmp.cleanup()

    def _rows(self) -> List[dict]:
        return list(self.store.query("SELECT provider_id, base_url, kind FROM llm_providers"))

    def _assert_not_delivered(self) -> None:
        self.assertFalse(
            self.capture.delivered_placeholder(),
            "stored model API key was delivered to the host after '@'",
        )

    def _save(self, *, kind: str, base_url: str, update: bool) -> Optional[str]:
        """Persist a provider the way settings create/update do.

        Returns the provider id when the URL is accepted. On refusal, the
        userinfo URL must not be stored and the listener must have seen nothing.
        """
        before = len(self._rows())
        self.capture.clear()
        try:
            if update:
                created = self.llm.create_provider(
                    {
                        "name": "existing",
                        "kind": kind,
                        "base_url": "http://127.0.0.1:1/v1",
                        "model": "probe-model",
                        "api_key": PLACEHOLDER_API_KEY,
                    }
                )
                self.capture.clear()
                self.llm.update_provider(
                    created["provider_id"],
                    {"base_url": base_url, "kind": kind},
                )
                provider_id = str(created["provider_id"])
            else:
                created = self.llm.create_provider(
                    {
                        "name": "pasted",
                        "kind": kind,
                        "base_url": base_url,
                        "model": "probe-model",
                        "api_key": PLACEHOLDER_API_KEY,
                    }
                )
                provider_id = str(created["provider_id"])
        except LLMError:
            self.assertEqual(self.capture.blobs, [])
            stored = [str(row.get("base_url") or "") for row in self._rows()]
            self.assertFalse(any("@" in value for value in stored))
            if not update:
                self.assertEqual(len(stored), before)
            return None
        return provider_id

    def _run_saved(self, *, kind: str, update: bool, action: Callable[[str], None]) -> None:
        url = self.capture.userinfo_url(self.scheme)
        provider_id = self._save(kind=kind, base_url=url, update=update)
        if provider_id is None:
            self._assert_not_delivered()
            return
        # Use reloads the row from SQLite. A check of a different string does not count.
        self.capture.clear()
        try:
            action(provider_id)
        except Exception:
            pass
        self._assert_not_delivered()


class HttpUserinfoTests(_ServiceCase):
    def test_anthropic_create_then_connection_test(self) -> None:
        self._run_saved(
            kind="anthropic",
            update=False,
            action=lambda provider_id: self.llm.test_provider(provider_id),
        )

    def test_anthropic_update_then_connection_test(self) -> None:
        self._run_saved(
            kind="anthropic",
            update=True,
            action=lambda provider_id: self.llm.test_provider(provider_id),
        )

    def test_anthropic_report_test_connection(self) -> None:
        def action(provider_id: str) -> None:
            del provider_id
            LocalLLMClient(llm=self.llm).test_connection(timeout=5)

        self._run_saved(kind="anthropic", update=False, action=action)

    def test_anthropic_sentiment_batch(self) -> None:
        def action(provider_id: str) -> None:
            del provider_id
            LocalLLMClient(llm=self.llm).analyze_sentiment(
                [{"id": "item-1", "text": "probe text"}]
            )

        self._run_saved(kind="anthropic", update=False, action=action)

    def test_anthropic_report_narrative(self) -> None:
        def action(provider_id: str) -> None:
            del provider_id
            LocalLLMClient(llm=self.llm).generate_narrative({"package_id": "pkg-probe"})

        self._run_saved(kind="anthropic", update=False, action=action)

    def test_anthropic_userinfo_password_still_withholds_key(self) -> None:
        """Username and password before '@' (decoy:password@real-host)."""
        url = f"http://{DECOY_HOST}:placeholder-url-password@127.0.0.1:{self.capture.port}/v1"
        self.capture.clear()
        try:
            created = self.llm.create_provider(
                {
                    "name": "pasted",
                    "kind": "anthropic",
                    "base_url": url,
                    "model": "probe-model",
                    "api_key": PLACEHOLDER_API_KEY,
                }
            )
        except LLMError:
            self.assertEqual(self.capture.blobs, [])
            stored = [str(row.get("base_url") or "") for row in self._rows()]
            self.assertFalse(any("@" in value for value in stored))
            return
        self.capture.clear()
        try:
            self.llm.test_provider(str(created["provider_id"]))
        except Exception:
            pass
        self._assert_not_delivered()

    def test_openai_compatible_connection_test_withholds_key(self) -> None:
        self._run_saved(
            kind="openai_compatible",
            update=False,
            action=lambda provider_id: self.llm.test_provider(provider_id),
        )

    def test_deepseek_connection_test_withholds_key(self) -> None:
        self._run_saved(
            kind="deepseek",
            update=False,
            action=lambda provider_id: self.llm.test_provider(provider_id),
        )

    def test_report_manager_test_connection_withholds_key(self) -> None:
        from engine_runner import SidecarConfig
        from report_manager import ReportManager

        url = self.capture.userinfo_url(self.scheme)
        provider_id = self._save(kind="anthropic", base_url=url, update=False)
        if provider_id is None:
            self._assert_not_delivered()
            return
        cfg = SidecarConfig(
            data_dir=self.root,
            mc_root=self.root,
            python=Path(sys.executable),
            engine_entry=self.root / "missing_engine.py",
            fake_engine=True,
        )
        manager = ReportManager(cfg, report_data_loader=lambda: (None, "unused"), llm=self.llm)
        try:
            self.capture.clear()
            try:
                manager.test_connection()
            except Exception:
                pass
            self._assert_not_delivered()
        finally:
            manager.shutdown()


class HttpsUserinfoTests(_ServiceCase):
    scheme = "https"
    tls = True

    def test_https_anthropic_connection_test_withholds_key(self) -> None:
        self._run_saved(
            kind="anthropic",
            update=False,
            action=lambda provider_id: self.llm.test_provider(provider_id),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
