"""Парсеры worker: адаптер по ключу магазина из задания, для остальных сайтов — общий парсер.

Браузеры запускаются при первом обращении к профилю магазина и повторно используются. Способ, сработавший
для сайта (быстрый запрос или браузер), сервер помнит у магазина и присылает в задании; общий
парсер начинает с него и сообщает, какой сработал на этот раз.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pricewatch.parsers.browser import BrowserFetcher
from pricewatch.domain.errors import PriceWatcherError
from pricewatch.parsers.contract import ParsedProduct
from pricewatch.parsers.fetch import SafeFetcher
from pricewatch.parsers.stores.avito import AvitoParser
from pricewatch.parsers.stores.dns import DnsParser, ProductIds
from pricewatch.parsers.stores.ozon import OzonParser
from pricewatch.parsers.stores.regard import RegardParser
from pricewatch.parsers.stores.wildberries import WildberriesParser
from pricewatch.parsers.stores.yandex_market import YandexMarketParser
from pricewatch.parsers.universal import InMemoryMethods, UniversalParser
from pricewatch.parsers.urls import NormalizedUrl, normalize_url

DNS_IDS = "dns-products.json"


@dataclass(frozen=True, slots=True)
class Parsed:
    product: ParsedProduct
    # Способ, сработавший у общего парсера; у адаптеров магазинов он свой и не сообщается.
    fetch_method: str | None


class BatchAdapter(Protocol):
    """Адаптер, который проверяет пачку ссылок магазина за раз (часть А, срез А3). None в ответе — проверить обычным путём."""

    batch_size: int

    def parse_batch(self, urls: list[NormalizedUrl], region_code: str) -> list[ParsedProduct | PriceWatcherError | None]: ...


class Parsers:
    def __init__(self, profiles_dir: Path, tabs: threading.Semaphore | None = None, wait: Callable[[float], object] | None = None) -> None:
        self._fetcher = SafeFetcher()
        self._browser = BrowserFetcher(profiles_dir, tabs=tabs)
        dns = DnsParser(self._browser, ProductIds(profiles_dir / DNS_IDS))
        ozon = OzonParser(self._browser, wait)
        wildberries = WildberriesParser(self._browser)
        self._batches: dict[str, BatchAdapter] = {"dns": dns, "ozon": ozon, "wildberries": wildberries}
        self._adapters = {
            "wildberries": wildberries,
            "regard": RegardParser(self._fetcher),
            "dns": dns,
            "ozon": ozon,
            "yandex_market": YandexMarketParser(self._fetcher, self._browser),
            "avito": AvitoParser(self._browser),
        }

    def close(self) -> None:
        self._browser.close()
        self._fetcher.close()

    def batch_size(self, parser_key: str) -> int:
        """Сколько ссылок магазина адаптер проверяет за раз; 1 — пачки нет."""
        adapter = self._batches.get(parser_key)
        return 1 if adapter is None else adapter.batch_size

    def parse_batch(self, parser_key: str, urls: list[str], region_code: str) -> list[Parsed | PriceWatcherError | None]:
        """Пачка ссылок одного магазина; ошибка всей пачки поднимается PriceWatcherError."""
        results = self._batches[parser_key].parse_batch([normalize_url(url) for url in urls], region_code)
        return [Parsed(result, None) if isinstance(result, ParsedProduct) else result for result in results]

    def parse(self, url: str, region_code: str, parser_key: str, store_host: str, fetch_method: str | None) -> Parsed:
        normalized = normalize_url(url)
        adapter = self._adapters.get(parser_key)
        if adapter is not None:
            return Parsed(adapter.parse(normalized, region_code), None)
        methods = InMemoryMethods()
        if fetch_method is not None:
            methods.remember(store_host, fetch_method)
        product = UniversalParser(self._fetcher, self._browser, methods).parse(normalized, region_code)
        return Parsed(product, methods.get(store_host))
