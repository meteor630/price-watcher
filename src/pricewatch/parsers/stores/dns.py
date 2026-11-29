"""DNS (DEVELOPMENT_ARCHITECTURE.md, раздел 7).

Сайт закрыт защитой Qrator: только браузер (patchright, профиль магазина). Город DNS выбирает
по IP и хранит в подписанной cookie, подделать её нельзя; выбранный город страница кладёт в свои
настройки как `cityGuid` — по нему город и подтверждается. Все данные — из JSON, который страница
запрашивает сама:
- название и фото — `/product/microdata/<id>/`, запись schema.org Product (её разбирает та же логика, что JSON-LD);
- цена — блок кнопки «Купить» `/ajax-state/product-buy/` (`price.current`): её видит покупатель. В microdata цена
  бывает другой (13.10.2026: 33 799 ₽ против 31 799 ₽ на кнопке);
- наличие — товар можно положить в корзину: в блоке способов получения `/ajax-state/avails-container/` есть
  `data-cart-available` (магазин, пункт выдачи или доставка), а кнопка не говорит `notAvail`. Отметка OutOfStock
  в microdata означает только «нет в магазинах города» и для наличия не годится: товар с доставкой она помечала
  отсутствующим (ошибка 13.10.2026).

Пачка (часть А, срез А3; подход — github.com/SZhukovWork/dns-shop-mcp, MIT, код свой): блоки «Купить» и способов
получения сайт отдаёт сразу для многих товаров — одним POST `/ajax-state/<тип>/` с несколькими «контейнерами».
Браузер открывает одну карточку (проходит Qrator, город подтверждается как обычно), и изнутри неё уходят два POST
на тот же сайт с hash состояния и CSRF-токеном из этой страницы: цены и наличие до BATCH_SIZE товаров. Cookies
из браузера не выходят. Сайт принимает только GUID товара, а в ссылке — короткий код; GUID запоминается
при обычной проверке (ProductIds, файл рядом с профилями) и сверяется с кодом. Товар без известного GUID, без ответа
в пачке или вся пачка с ошибкой — обычная проверка через браузер; откат пишет в журнал Runner. Название в пачке —
из блока «Купить» (то же, что в microdata), фото — только при обычной проверке.
"""

import json
import logging
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.pricing import Availability
from pricewatch.parsers.browser import BrowserPage, CapturedJson, OpenPage, StoreBrowser, looks_blocked
from pricewatch.parsers.contract import TITLE_MAX, ParsedProduct
from pricewatch.parsers.generic import product_from_json_ld
from pricewatch.parsers.prices import structured_price
from pricewatch.parsers.urls import NormalizedUrl, normalize_url

KEY = "dns"
PRODUCT_PATH = re.compile(r"^/product/[0-9a-f]{12,32}/[^?#]*")
MICRODATA_PATH = "/product/microdata/"
BUY_PATH = "/ajax-state/product-buy/"
AVAILS_PATH = "/ajax-state/avails-container/"
RESPONSES = (MICRODATA_PATH, BUY_PATH, AVAILS_PATH)
CART_AVAILABLE = "data-cart-available"
CITY_GUID = re.compile(r'"cityGuid":"([0-9a-f-]{36})"')
# Город DNS по региону проекта (guid из настроек страницы, 06.10.2026).
REGION_CITIES = {"spb": "566ca284-5bea-11e2-aee1-00155d030b1f"}
BATCH_SIZE = 24
PRODUCT_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PRODUCT_CODE = re.compile(r"^/product/([0-9a-f]{12,32})/")
STATE_HASH = re.compile(r'\{"type":"(product-buy|avails-container)","hash":"([0-9a-f]{16,256})"')
CSRF = re.compile(r'<meta name="csrf-token" content="([A-Za-z0-9+/=_-]{8,256})"')
REFUSED = frozenset({401, 403, 429, 498, 503})

logger = logging.getLogger(__name__)


class ProductIds:
    """Код товара из ссылки → GUID DNS. Хранится в JSON-файле: GUID товара не меняется, а без него пачка невозможна.

    Запись — только если GUID сходится с кодом (код — части GUID); испорченный файл пишется в журнал и не читается:
    товары просто пройдут обычную проверку и запомнятся заново."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._ids: dict[str, str] = self._load()

    def get(self, code: str) -> str | None:
        return self._ids.get(code)

    def remember(self, code: str, guid: str) -> None:
        if self._ids.get(code) == guid or code_of(guid) != code:
            return
        self._ids[code] = guid
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        partial = self._path.with_suffix(".partial")
        partial.write_text(json.dumps(self._ids, sort_keys=True), encoding="utf-8")
        os.replace(partial, self._path)

    def _load(self) -> dict[str, str]:
        if self._path is None:
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.error("Файл GUID товаров DNS не читается — пачка начнётся заново", extra={"path": str(self._path)}, exc_info=True)
            return {}
        if not isinstance(data, dict):
            logger.error("Файл GUID товаров DNS не по формату — пачка начнётся заново", extra={"path": str(self._path)})
            return {}
        return {code: guid for code, guid in data.items() if isinstance(guid, str) and PRODUCT_GUID.match(guid) and code_of(guid) == code}


def code_of(guid: str) -> str:
    """Код товара в ссылке DNS — части его GUID: 941bee59-1c43-11f1-9411-0050569d5825 → 941bee591c43d582."""
    return guid[:8] + guid[9:13] + guid[-5:-1]


class DnsParser:
    key = KEY
    hosts = frozenset({"dns-shop.ru"})

    batch_size = BATCH_SIZE

    def __init__(self, browser: StoreBrowser, ids: ProductIds | None = None) -> None:
        self._browser = browser
        self._ids = ids or ProductIds(None)

    def parse(self, url: NormalizedUrl, region_code: str) -> ParsedProduct:
        city = REGION_CITIES.get(region_code)
        if city is None:
            raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"region": region_code})
        page_url = canonical_url(url)
        page = self._browser.fetch(page_url, KEY, lambda page: all(_captured(page, path) is not None for path in RESPONSES))
        microdata, buy, avails = (_captured(page, path) for path in RESPONSES)
        if microdata is None:
            raise PriceWatcherError(ErrorCode.BLOCKED if looks_blocked(page) else ErrorCode.LAYOUT_CHANGED)
        page_city = selected_city(page.html)
        if page_city != city:
            raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"city": page_city})
        if buy is None or avails is None:
            raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "no_buy_block"})
        product = product_from_responses(microdata.body, buy.body, avails.body, page_url, region_code)
        guid = _first_state(buy.body, "buy_state").get("id")
        if isinstance(guid, str) and PRODUCT_GUID.match(guid):
            self._ids.remember(product_code(page_url), guid)
        return product

    def parse_batch(self, urls: list[NormalizedUrl], region_code: str) -> list[ParsedProduct | PriceWatcherError | None]:
        """Цены и наличие пачкой. None — товар нужно проверить обычным путём (GUID неизвестен, нет ответа в пачке).
        Ошибка всей пачки (защита, город, вид страницы) поднимается PriceWatcherError."""
        if len(urls) > BATCH_SIZE:
            raise ValueError("пачка DNS — не больше BATCH_SIZE товаров")
        city = REGION_CITIES.get(region_code)
        if city is None:
            raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"region": region_code})
        pages = [canonical_url(url) for url in urls]
        guids = [self._ids.get(product_code(page)) for page in pages]
        known = [index for index, guid in enumerate(guids) if guid is not None]
        results: list[ParsedProduct | PriceWatcherError | None] = [None] * len(urls)
        if not known:
            return results
        with self._browser.open(pages[known[0]], KEY, lambda page: _captured(page, BUY_PATH) is not None) as opened:
            page = opened.page
            if _captured(page, BUY_PATH) is None:
                raise PriceWatcherError(ErrorCode.BLOCKED if looks_blocked(page) else ErrorCode.LAYOUT_CHANGED)
            page_city = selected_city(page.html)
            if page_city != city:
                raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"city": page_city})
            hashes = dict(STATE_HASH.findall(page.html))
            csrf = CSRF.search(page.html)
            if csrf is None or set(hashes) != {"product-buy", "avails-container"}:
                raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "no_state_hash"})
            headers = {"x-csrf-token": csrf.group(1), "x-requested-with": "XMLHttpRequest", "accept": "application/json, text/javascript, */*; q=0.01"}
            buy = _post_states(opened, BUY_PATH, "product-buy", hashes["product-buy"], headers,
                               [{"id": f"as-p{index}", "data": {"id": guids[index], "params": []}} for index in known])
            avails = _post_states(opened, AVAILS_PATH, "avails-container", hashes["avails-container"], headers,
                                  [{"id": f"as-a{index}", "data": {"id": guids[index], "checkPrice": True, "checkNearestCity": True}} for index in known])
        for index in known:
            buy_state, avails_state = buy.get(f"as-p{index}"), avails.get(f"as-a{index}")
            if buy_state is None or avails_state is None or buy_state.get("id") != guids[index]:
                continue
            try:
                results[index] = _batched_product(buy_state, avails_state, region_code)
            except PriceWatcherError as error:
                results[index] = error
        return results


def canonical_url(url: NormalizedUrl) -> NormalizedUrl:
    """Адрес карточки без параметров: /product/<id>/<название>/."""
    match = PRODUCT_PATH.match(url.url.split(url.host, 1)[1])
    if match is None:
        raise PriceWatcherError(ErrorCode.INVALID_URL)
    return normalize_url(f"https://www.dns-shop.ru{match.group(0)}")


def product_code(page_url: NormalizedUrl) -> str:
    match = PRODUCT_CODE.match(page_url.url.split(page_url.host, 1)[1])
    if match is None:
        raise PriceWatcherError(ErrorCode.INVALID_URL)
    return match.group(1)


def selected_city(html: str) -> str:
    match = CITY_GUID.search(html)
    if match is None:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "no_city"})
    return match.group(1)


def product_from_microdata(body: str, page_url: NormalizedUrl, region_code: str) -> ParsedProduct:
    try:
        data = json.loads(body, parse_float=lambda text: text)  # дроби — строкой, разбираются без float
    except ValueError as error:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "not_json"}) from error
    if not isinstance(data, dict) or data.get("result") is not True or not isinstance(data.get("data"), dict):
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "microdata_format"})
    return product_from_json_ld(data["data"], page_url, region_code, site_name="DNS")


def product_from_responses(microdata: str, buy: str, avails: str, page_url: NormalizedUrl, region_code: str) -> ParsedProduct:
    card = product_from_microdata(microdata, page_url, region_code)
    price, not_available = _buy_state(buy)
    if not_available or not _cart_available(avails):
        return replace(card, price_minor=None, card_price_minor=None, availability=Availability.OUT_OF_STOCK)
    return replace(card, price_minor=price, card_price_minor=None, availability=Availability.IN_STOCK)


def _buy_state(body: str) -> tuple[int, bool]:
    return _price_and_flag(_first_state(body, "buy_state"))


def _price_and_flag(state: dict[str, Any]) -> tuple[int, bool]:
    """Цена на кнопке «Купить» в копейках и отметка «нет в наличии» (тогда это последняя цена продажи)."""
    price = state.get("price")
    try:
        minor = structured_price(price.get("current") if isinstance(price, dict) else None)
    except ValueError as error:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "buy_price"}) from error
    return minor, state.get("notAvail") is True


def _cart_available(body: str) -> bool:
    return _can_buy(_first_state(body, "avails"))


def _can_buy(state: dict[str, Any]) -> bool:
    html = state.get("html")
    if not isinstance(html, str):
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "avails"})
    return CART_AVAILABLE in html


def _first_state(body: str, reason: str) -> dict[str, Any]:
    """Данные первого блока ответа ajax-state: {"result": true, "data": {"states": [{"data": {…}}]}}."""
    states = _states(body, reason)
    if not states:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": reason})
    return next(iter(states.values()))


def _states(body: str, reason: str) -> dict[str, dict[str, Any]]:
    """Блоки ответа ajax-state по номеру контейнера: {"result": true, "data": {"states": [{"id": …, "data": {…}}]}}."""
    try:
        data = json.loads(body, parse_float=lambda text: text)  # дроби — строкой, разбираются без float
    except ValueError as error:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": reason}) from error
    if not isinstance(data, dict) or data.get("result") is not True or not isinstance(data.get("data"), dict):
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": reason})
    states = data["data"].get("states")
    if not isinstance(states, list) or not all(isinstance(state, dict) and isinstance(state.get("data"), dict) for state in states):
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": reason})
    return {str(state.get("id")): state["data"] for state in states}


def _post_states(opened: OpenPage, path: str, kind: str, state_hash: str, headers: dict[str, str], containers: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """POST пачки контейнеров изнутри открытой страницы DNS — так сайт сам запрашивает свои блоки."""
    reply = opened.post_form(path, {"data": json.dumps({"type": kind, "hash": state_hash, "containers": containers}, ensure_ascii=False)}, headers)
    if reply.status in REFUSED:
        raise PriceWatcherError(ErrorCode.BLOCKED, {"status": reply.status})
    if reply.status != 200 or reply.body is None:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": kind, "status": reply.status})
    return _states(reply.body, kind)


def _batched_product(buy: dict[str, Any], avails: dict[str, Any], region_code: str) -> ParsedProduct:
    name = buy.get("name")
    title = name.strip() if isinstance(name, str) and 0 < len(name.strip()) <= TITLE_MAX else None
    price, not_available = _price_and_flag(buy)
    if not_available or not _can_buy(avails):
        return ParsedProduct(title, None, None, Availability.OUT_OF_STOCK, None, region_code, site_name="DNS")
    return ParsedProduct(title, price, None, Availability.IN_STOCK, None, region_code, site_name="DNS")


def _captured(page: BrowserPage, path: str) -> CapturedJson | None:
    return next((captured for captured in page.json if path in captured.url), None)
