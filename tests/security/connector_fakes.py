"""Подменный коннектор SafeFetcher для тестов без сети: записывает, на какой адрес, с каким именем для TLS и с какими
заголовками ушёл бы запрос. Запрос и ответ описываются httpx2 только для удобства проверок; ошибки httpx2 переводятся
в ошибки коннектора так же, как CurlConnector переводит ошибки curl_cffi."""

from collections.abc import Callable, Iterator

import httpx2

from pricewatch.parsers.fetch import BadEncoding, ConnectFailed, ConnectTimedOut, IpAddress, RawResponse
from pricewatch.parsers.urls import NormalizedUrl


class Recorder:
    """Подменный коннектор: запрос «уходит» на закреплённый адрес с именем магазина в Host и в TLS (SNI)."""

    def __init__(self, respond: Callable[[httpx2.Request], httpx2.Response]) -> None:
        self.requests: list[httpx2.Request] = []
        self._respond = respond

    def open(self, url: NormalizedUrl, address: IpAddress, headers: dict[str, str]) -> RawResponse:
        target = httpx2.URL(url.url).copy_with(host=str(address))
        request = httpx2.Request("GET", target, headers={**headers, "Host": url.host}, extensions={"sni_hostname": url.host})
        self.requests.append(request)
        try:
            response = self._respond(request)
        except httpx2.DecodingError as error:
            # httpx2 распаковывает готовое тело сразу; у curl ошибка распаковки приходит при чтении тела.
            return RawResponse(200, {}, BrokenBody(error), lambda: None)
        except (httpx2.ConnectTimeout, httpx2.ReadTimeout) as error:
            raise ConnectTimedOut(type(error).__name__) from error
        except httpx2.TransportError as error:
            raise ConnectFailed(type(error).__name__) from error
        return RawResponse(response.status_code, {k.lower(): v for k, v in response.headers.items()}, _decoded(response), response.close)

    def close(self) -> None:
        return None


class BrokenBody:
    """Тело, которое не распаковывается: ошибка — при чтении, как у curl."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def __iter__(self) -> "BrokenBody":
        return self

    def __next__(self) -> bytes:
        raise BadEncoding(type(self.error).__name__) from self.error


def _decoded(response: httpx2.Response) -> Iterator[bytes]:
    try:
        yield from response.iter_bytes()
    except httpx2.DecodingError as error:
        raise BadEncoding(type(error).__name__) from error
