"""Настоящий CurlConnector (curl_cffi) — защита от SSRF на уровне соединения, без подмен:

- соединение идёт ровно на проверенный адрес: имени pinned-shop.test нет в DNS, а запрос всё равно доходит до
  локального сервера на закреплённом адресе — libcurl DNS не спрашивал;
- в TLS уходит имя магазина (SNI), а не адрес; проверка сертификата включена — самоподписанный сертификат
  локального сервера не принят;
- прокси из переменных окружения не используются;
- закреплённый адрес не отвечает — ошибка, а не обход через DNS.

Сертификат одноразовый: openssl выпускает его во временную папку на время теста, ключ в репозиторий не попадает.
Адрес страницы строится с портом локального сервера напрямую: normalize_url порт, кроме 443, не пропустил бы.
"""

import ipaddress
import shutil
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from pricewatch.parsers.fetch import ConnectFailed, CurlConnector
from pricewatch.parsers.urls import NormalizedUrl

NAME = "pinned-shop.test"
LOOPBACK = ipaddress.ip_address("127.0.0.1")


def openssl() -> str:
    found = shutil.which("openssl")
    if found is None and (git := shutil.which("git")) is not None:
        # Git для Windows приносит свой openssl, но не кладёт его в PATH.
        candidate = Path(git).resolve().parents[1] / "usr" / "bin" / "openssl.exe"
        found = str(candidate) if candidate.exists() else None
    if found is None:
        pytest.fail("нужен openssl, чтобы выпустить одноразовый сертификат для теста")
    return found


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.crt", folder / "cert.key"
    subprocess.run(
        [openssl(), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", f"/CN={NAME}", "-addext", f"subjectAltName=DNS:{NAME}"],
        check=True, capture_output=True,
    )
    return cert, key


class TlsServer:
    """Локальный TLS-сервер: запоминает имя из SNI каждого рукопожатия."""

    def __init__(self, certificate: tuple[Path, Path]) -> None:
        self.names: list[str | None] = []
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*map(str, certificate))
        context.sni_callback = lambda sock, name, ctx: self.names.append(name)
        self._context = context
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._socket.accept()
            except OSError:
                return
            try:
                with self._context.wrap_socket(client, server_side=True) as tls:
                    tls.recv(4096)
                    tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            except (ssl.SSLError, OSError):
                continue  # клиент отверг сертификат — так и должно быть

    def close(self) -> None:
        self._socket.close()


class ProxyProbe:
    """«Прокси» из окружения: только считает, пытался ли кто-то к нему подключиться."""

    def __init__(self) -> None:
        self.connections = 0
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._socket.accept()
            except OSError:
                return
            self.connections += 1
            client.close()

    def close(self) -> None:
        self._socket.close()


@pytest.fixture
def server(certificate: tuple[Path, Path]) -> Iterator[TlsServer]:
    tls = TlsServer(certificate)
    yield tls
    tls.close()


def open_pinned(server: TlsServer, address: ipaddress.IPv4Address = LOOPBACK) -> ConnectFailed:
    connector = CurlConnector()
    page = NormalizedUrl(f"https://{NAME}:{server.port}/p", NAME, NAME)
    try:
        with pytest.raises(ConnectFailed) as caught:
            connector.open(page, address, {"Accept": "text/html"})
    finally:
        connector.close()
    return caught.value


def test_connection_goes_to_pinned_address_with_store_name_and_checked_certificate(server: TlsServer) -> None:
    failure = open_pinned(server)

    assert server.names == [NAME]  # дошли до закреплённого адреса, имя магазина — в SNI
    assert type(failure.__cause__).__name__ == "CertificateVerifyError"  # проверка сертификата включена


def test_proxy_from_environment_is_ignored(server: TlsServer, monkeypatch: pytest.MonkeyPatch) -> None:
    probe = ProxyProbe()
    for variable in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(variable, f"http://127.0.0.1:{probe.port}")
    try:
        open_pinned(server)
    finally:
        probe.close()

    assert probe.connections == 0
    assert server.names == [NAME]


def test_silent_pinned_address_fails_without_falling_back_to_dns(server: TlsServer) -> None:
    server.close()  # закреплённый адрес не отвечает

    failure = open_pinned(server)

    assert server.names == []
    assert type(failure.__cause__).__name__ != "CertificateVerifyError"
