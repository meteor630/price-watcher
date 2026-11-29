"""Безопасная загрузка страниц магазинов (DEVELOPMENT_ARCHITECTURE.md, раздел 7, «Защита от SSRF»).

Worker стоит в домашней сети, поэтому каждый шаг загрузки проверяется:

- адрес приведён `normalize_url`: только https по имени, без логина и порта;
- имя разрешается один раз на шаг, и все полученные адреса должны быть публичными;
  соединение идёт на проверенный адрес, а сертификат проверяется по имени магазина
  (SNI): подмена DNS между проверкой и соединением (rebinding) ничего не даёт;
- перенаправления выполняются вручную, каждое проходит те же проверки, не больше пяти;
- ответ читается потоком: предел размера считается после распаковки, есть общий
  предел времени — медленная отдача по байту не держит worker бесконечно;
- переменные окружения с прокси игнорируются, соединения не переиспользуются.

Само соединение — CurlConnector на curl_cffi (MIT, github.com/lexiforest/curl_cffi; часть А, срез А5): TLS-отпечаток
Chrome, поэтому защита магазинов реже отправляет в браузер. Закрепление адреса — CURLOPT_RESOLVE «имя:порт:адрес»
(порт из адреса страницы; normalize_url пропускает только 443): libcurl не спрашивает DNS, а соединяется ровно
с проверенным адресом; URL остаётся с именем магазина — SNI и проверка сертификата по имени. Только https (CURLOPT_PROTOCOLS_STR), без перенаправлений внутри libcurl, без прокси
окружения (пустой CURLOPT_PROXY), новое соединение на каждый запрос (CURLOPT_FRESH_CONNECT, CURLOPT_FORBID_REUSE).

Подход к проверкам — по httpx-secure (github.com/Zaczero/pkgs, 0BSD), реализация своя.
"""

import ipaddress
import re
import socket
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from curl_cffi import CurlOpt
from curl_cffi import requests as curl_requests

from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.parsers.urls import NormalizedUrl, normalize_url

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
TOTAL_TIMEOUT_S = 20.0
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 10.0
CHUNK = 64 * 1024
IMPERSONATE = "chrome"
COOKIE_TOKEN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Хорошо известный префикс NAT64: внутри лежит IPv4, который и нужно проверять.
NAT64 = ipaddress.ip_network("64:ff9b::/96")

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Iterable[IpAddress]]


@dataclass(frozen=True, slots=True)
class FetchResponse:
    status: int
    url: NormalizedUrl
    content_type: str
    body: bytes

    def text(self) -> str:
        """Текст в кодировке из Content-Type, по умолчанию UTF-8; битые байты заменяются."""
        charset = "utf-8"
        for part in self.content_type.split(";")[1:]:
            name, _, value = part.strip().partition("=")
            if name.lower() == "charset" and value:
                charset = value.strip("\"'")
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class Fetcher(Protocol):
    """Загрузчик страниц для адаптеров; рабочая реализация — SafeFetcher."""

    def fetch(self, url: NormalizedUrl, *, accept: str = ..., cookies: Mapping[str, str] | None = ...) -> FetchResponse: ...


def _cookie_header(cookies: Mapping[str, str]) -> str:
    # Значения задаёт код адаптера, но разделители и переводы строк всё равно не пропускаются.
    for name, value in cookies.items():
        if not COOKIE_TOKEN.match(name) or not COOKIE_TOKEN.match(value):
            raise ValueError("недопустимая cookie")
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def is_public_address(ip: IpAddress) -> bool:
    """Адрес в интернете, а не в домашней, служебной или многоадресной сети."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_address(ip.ipv4_mapped)
        if ip in NAT64:
            return is_public_address(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return ip.is_global and not ip.is_multicast


def system_resolver(host: str) -> list[IpAddress]:
    return [
        ipaddress.ip_address(info[4][0])
        for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    ]


class ConnectFailed(Exception):
    """Соединение не удалось или оборвалось (сеть, TLS, отказ сервера)."""


class ConnectTimedOut(Exception):
    """Не уложились во время соединения или чтения."""


class BadEncoding(Exception):
    """Тело ответа не распаковалось (битое сжатие)."""


@dataclass
class RawResponse:
    """Ответ одного шага загрузки: код, заголовки в нижнем регистре, тело потоком (уже распакованное) и закрытие."""

    status: int
    headers: Mapping[str, str]
    chunks: Iterator[bytes]
    close: Callable[[], None]


class Connector(Protocol):
    """Один запрос GET ровно на проверенный адрес; проверки адреса, перенаправлений и пределов делает SafeFetcher."""

    def open(self, url: NormalizedUrl, address: IpAddress, headers: Mapping[str, str]) -> RawResponse: ...
    def close(self) -> None: ...


class CurlConnector:
    """curl_cffi с отпечатком Chrome; соединение закреплено за проверенным адресом через CURLOPT_RESOLVE.

    Своя сессия на каждый запрос: параметры закрепления задаются при создании сессии, а соединения между
    запросами всё равно не переиспользуются. Cookies, которые выдают сайты (например, защита отвечает
    перенаправлением на тот же адрес и ставит cookie — без неё запросы ходили бы по кругу), хранятся между
    запросами в общей банке, как у обычного браузера; libcurl отдаёт их только своему домену."""

    def __init__(self) -> None:
        self._cookies = curl_requests.Cookies()

    def close(self) -> None:
        self._cookies.clear()

    def open(self, url: NormalizedUrl, address: IpAddress, headers: Mapping[str, str]) -> RawResponse:
        pinned = f"[{address}]" if isinstance(address, ipaddress.IPv6Address) else str(address)
        options = {
            CurlOpt.RESOLVE: [f"{url.host}:{urlsplit(url.url).port or 443}:{pinned}"],
            CurlOpt.PROTOCOLS_STR: "https",
            CurlOpt.REDIR_PROTOCOLS_STR: "https",
            CurlOpt.FRESH_CONNECT: 1,
            CurlOpt.FORBID_REUSE: 1,
        }
        # trust_env=False ставит пустой CURLOPT_PROXY: прокси из окружения увели бы запрос мимо проверок.
        session = curl_requests.Session(impersonate=IMPERSONATE, trust_env=False, curl_options=options, cookies=self._cookies)
        try:
            response = session.request(
                "GET", url.url, headers=dict(headers), stream=True, allow_redirects=False, timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
            )
        except curl_requests.exceptions.Timeout as error:
            session.close()
            raise ConnectTimedOut(type(error).__name__) from error
        except curl_requests.exceptions.RequestException as error:
            session.close()
            raise ConnectFailed(type(error).__name__) from error

        def close() -> None:
            try:
                response.close()
                self._cookies = session.cookies
            finally:
                session.close()

        return RawResponse(response.status_code, {k.lower(): v for k, v in response.headers.items()}, _chunks(response), close)


def _chunks(response: "curl_requests.Response") -> Iterator[bytes]:
    try:
        yield from response.iter_content(chunk_size=CHUNK)
    except curl_requests.exceptions.ContentDecodingError as error:
        raise BadEncoding(type(error).__name__) from error
    except curl_requests.exceptions.Timeout as error:
        raise ConnectTimedOut(type(error).__name__) from error
    except curl_requests.exceptions.RequestException as error:
        raise ConnectFailed(type(error).__name__) from error


class SafeFetcher:
    def __init__(
        self,
        *,
        resolver: Resolver = system_resolver,
        connector: Connector | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_bytes: int = MAX_BYTES,
        total_timeout_s: float = TOTAL_TIMEOUT_S,
    ) -> None:
        self._resolver = resolver
        self._clock = clock
        self._max_bytes = max_bytes
        self._total_timeout_s = total_timeout_s
        self._connector = connector or CurlConnector()

    def close(self) -> None:
        self._connector.close()

    def fetch(
        self, url: NormalizedUrl, *, accept: str = "text/html,application/xhtml+xml", cookies: Mapping[str, str] | None = None
    ) -> FetchResponse:
        """`cookies` — настройки магазина (например, город); уходят только на сайт этого магазина."""
        deadline = self._clock() + self._total_timeout_s
        cookie_header = _cookie_header(cookies or {})
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            same_store = current.store_host == url.store_host or current.store_host.endswith("." + url.store_host)
            response = self._fetch_once(current, accept, cookie_header if same_store else None, deadline)
            location = response.headers.get("location") if response.status in REDIRECT_STATUSES else None
            if location is None:
                body = self._read_limited(response, deadline)
                return FetchResponse(response.status, current, response.headers.get("content-type", ""), body)
            response.close()
            # Каждое перенаправление — новый адрес со всеми проверками, включая разрешение имени.
            current = normalize_url(urljoin(current.url, location))
        raise PriceWatcherError(ErrorCode.BLOCKED, {"reason": "too_many_redirects"})

    def _fetch_once(self, url: NormalizedUrl, accept: str, cookie_header: str | None, deadline: float) -> RawResponse:
        address = self._pinned_address(url.host)
        # User-Agent и прочие заголовки браузера ставит отпечаток Chrome; свои — только то, что нужно странице.
        headers = {"Accept": accept, "Accept-Language": "ru-RU,ru;q=0.9"}
        if cookie_header:
            headers["Cookie"] = cookie_header
        if self._clock() > deadline:
            raise PriceWatcherError(ErrorCode.TIMEOUT)
        try:
            response = self._connector.open(url, address, headers)
        except ConnectTimedOut as error:
            raise PriceWatcherError(ErrorCode.TIMEOUT) from error
        except ConnectFailed as error:
            raise PriceWatcherError(ErrorCode.TIMEOUT, {"reason": "connection_failed"}) from error
        # Медленный ответ без тела тоже упирается в общий предел времени.
        if self._clock() > deadline:
            response.close()
            raise PriceWatcherError(ErrorCode.TIMEOUT)
        return response

    def _pinned_address(self, host: str) -> IpAddress:
        try:
            addresses = list(self._resolver(host))
        except OSError as error:
            raise PriceWatcherError(ErrorCode.TIMEOUT, {"reason": "dns_failed"}) from error
        # Все адреса имени должны быть публичными: иначе соединение могло бы уйти на любой из них.
        if not addresses or not all(is_public_address(address) for address in addresses):
            raise PriceWatcherError(ErrorCode.INVALID_URL)
        return addresses[0]

    def _read_limited(self, response: RawResponse, deadline: float) -> bytes:
        chunks = []
        size = 0
        try:
            for chunk in response.chunks:
                size += len(chunk)
                if size > self._max_bytes:
                    raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "response_too_large"})
                if self._clock() > deadline:
                    raise PriceWatcherError(ErrorCode.TIMEOUT)
                chunks.append(chunk)
        except ConnectTimedOut as error:
            raise PriceWatcherError(ErrorCode.TIMEOUT) from error
        except ConnectFailed as error:
            raise PriceWatcherError(ErrorCode.TIMEOUT, {"reason": "connection_failed"}) from error
        except BadEncoding as error:
            raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "bad_encoding"}) from error
        finally:
            response.close()
        return b"".join(chunks)
