"""Ozon (DEVELOPMENT_ARCHITECTURE.md, раздел 7).

Сайт закрыт защитой: только браузер. Данных для поисковиков (JSON-LD) на карточке нет (06.10.2026),
поэтому цены берутся из виджета цены `webPrice`, где они записаны парами «сумма — подпись»:
«6 466 ₽ — С банками» (картой Ozon Банка и банков-партнёров) и «7 185 ₽ — С другими банками».
Первая — цена по карте, вторая — обычная. Если подпись одна или её нет, сумма — обычная цена.
Город Ozon выбирает сам и кладёт в настройки страницы: `"location":{"current":{…"city":…}}`.
Название — из h1 или og:title, фото — og:image. Наличие: есть цена и кнопка «В корзину» — в наличии.
Закончившийся товар Ozon перенаправляет на страницу поиска с виджетом `webOutOfStock` (06.10.2026):
там миниатюра, последняя цена серым и название товара. Название и фото берутся из виджета,
а не из страницы поиска (её заголовок — поисковый запрос, фото — логотип Ozon); цена — пустая.
Ссылка из поиска или каталога с `product_id` ведёт на карточку этого товара. Короткая ссылка кнопки «Поделиться»
(`ozon.ru/t/<код>`) сохраняется как есть: сервер перейти по ней не может (Ozon отвечает адресам дата-центров 403,
29.11.2026), а браузер worker дома переходит по ней на карточку при каждой проверке; в пачку такая ссылка не входит.

Пачка (часть А, срез А6; подход «браузер — за cookies, дальше JSON» — у github.com/prog-time/grex, лицензии нет,
код не брался; похожий запрос к composer-api — github.com/Vladimir-Human/ru-marketplace-mcp, MIT): браузер открывает
одну карточку (проходит защиту, город подтверждается как обычно), а данные остальных товаров пачки приходят из
неё же запросами JSON страницы `/api/entrypoint-api.bx/page/json/v2?url=/product/…` — тем же, которым сайт
грузит карточки. Cookies из браузера не выходят. Между запросами — пауза JSON_PAUSE_S. В ответе: виджет `webPrice`
с теми же ценами (`price` — «С другими банками», `cardPrice` — «С банками»), `webProductHeading` — название,
`webAddToCart` — наличие, `location` — город; закончившийся товар — страница поиска с `webOutOfStock` и `product_id`.
Ответ не про этот товар или не в ожидаемом виде — обычная проверка через браузер (откат пишет в журнал Runner);
отказ защиты посреди пачки — оставшиеся товары тоже идут обычным путём. Фото — только при обычной проверке.
"""

import html as html_entities
import json
from dataclasses import replace
import re
import threading
from collections.abc import Callable
from typing import Any

from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.pricing import Availability
from pricewatch.parsers.browser import BrowserPage, OpenPage, StoreBrowser, looks_blocked
from pricewatch.parsers.contract import IMAGE_URL_MAX, TITLE_MAX, ParsedProduct
from pricewatch.parsers.prices import structured_price
from pricewatch.parsers.urls import NormalizedUrl, normalize_url

KEY = "ozon"
# Артикул — последнее число адреса карточки: в названии тоже бывают числа («krivizna-1800r», «kabel-2000»).
PRODUCT_PATH = re.compile(r"^/product/(?:[a-z0-9-]*-)?(\d{4,15})(?=/|\?|$)")
PRODUCT_ID_PARAM = re.compile(r"[?&]product_id=(\d{4,15})(?:&|$)")
SHORT_PATH = re.compile(r"^/t/([A-Za-z0-9_-]{4,32})/?(?:\?|$)")
OUT_OF_STOCK_WIDGET = 'data-widget="webOutOfStock"'
IMG_SRC = re.compile(r'<img[^>]+src="(https://[^"]+)"')
REGION_CITIES = {"spb": "Санкт-Петербург"}
PRICE_WIDGET = 'data-widget="webPrice"'
CART_WIDGET = 'data-widget="webAddToCart"'
OUT_OF_STOCK_TEXTS = ("товар закончился", "этот товар закончился", "нет в наличии")
LOCATION_CITY = re.compile(r'"location":\{"current":\{[^{}]*?"city":"([^"]{1,100})"')
TAG = re.compile(r"<[^>]+>")
AMOUNT = re.compile(r"^(\d{1,3}(?:[    ]\d{3})*|\d+)(?:[.,]\d{1,2})?\s*₽$")
OTHER_BANKS = "другими банками"
H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S)
META = re.compile(r'<meta[^>]+property="(og:[a-z_]+)"[^>]+content="([^"]*)"')
BATCH_SIZE = 12
JSON_PAUSE_S = 2.0
PAGE_JSON = "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2?url="
REFUSED = frozenset({401, 403, 429, 498, 503})


class OzonParser:
    key = KEY
    hosts = frozenset({"ozon.ru"})

    batch_size = BATCH_SIZE

    def __init__(self, browser: StoreBrowser, wait: Callable[[float], object] | None = None) -> None:
        self._browser = browser
        # Пауза между запросами JSON пачки; worker передаёт ожидание, которое прерывается его остановкой.
        self._wait = wait or threading.Event().wait

    def parse(self, url: NormalizedUrl, region_code: str) -> ParsedProduct:
        city = REGION_CITIES.get(region_code)
        if city is None:
            raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"region": region_code})
        page = self._browser.fetch(canonical_url(url), KEY, _loaded)
        if not _loaded(page):
            raise PriceWatcherError(ErrorCode.BLOCKED if looks_blocked(page) else ErrorCode.LAYOUT_CHANGED)
        page_city = selected_city(page.html)
        if page_city != city:
            raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"city": page_city})
        on_card = "/product/" in page.final_url.split("?", 1)[0]
        product = product_from_page(page.html, region_code, on_card=on_card)
        if on_card and is_short(canonical_url(url)):
            # Браузер перешёл по короткой ссылке на карточку: её адрес сервер поставит вместо короткой ссылки.
            return replace(product, card_url=canonical_url(normalize_url(page.final_url)).url)
        return product

    def parse_batch(self, urls: list[NormalizedUrl], region_code: str) -> list[ParsedProduct | PriceWatcherError | None]:
        """Пачка: одна карточка в браузере, остальные — JSON страницы. None — проверить обычным путём.
        Ошибка всей пачки (защита, город, вид страницы) поднимается PriceWatcherError."""
        if len(urls) > BATCH_SIZE:
            raise ValueError("пачка Ozon — не больше BATCH_SIZE товаров")
        city = REGION_CITIES.get(region_code)
        if city is None:
            raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"region": region_code})
        pages = [canonical_url(url) for url in urls]
        results: list[ParsedProduct | PriceWatcherError | None] = [None] * len(urls)
        with self._browser.open(pages[0], KEY, _loaded) as opened:
            if not _loaded(opened.page):
                raise PriceWatcherError(ErrorCode.BLOCKED if looks_blocked(opened.page) else ErrorCode.LAYOUT_CHANGED)
            page_city = selected_city(opened.page.html)
            if page_city != city:
                raise PriceWatcherError(ErrorCode.REGION_MISMATCH, {"city": page_city})
            asked = False
            for index, page in enumerate(pages):
                if is_short(page):
                    continue  # артикула в короткой ссылке нет: её проверит браузер по одной
                if asked:
                    self._wait(JSON_PAUSE_S)
                asked = True
                reply = _page_json(opened, page)
                if reply is REFUSED_REPLY:
                    break  # защита заметила: остальные — обычным путём, Runner остановит пачку при отказе
                results[index] = product_from_json(reply, sku_of(page), city, region_code)
        return results


def canonical_url(url: NormalizedUrl) -> NormalizedUrl:
    """Адрес карточки без параметров: /product/<название>-<артикул>/ или /product/<артикул>/ из product_id."""
    path = url.url.split(url.host, 1)[1]
    match = PRODUCT_PATH.match(path)
    if match is not None:
        return normalize_url(f"https://www.ozon.ru{match.group(0).rstrip('/')}/")
    by_id = PRODUCT_ID_PARAM.search(path)
    if by_id is not None:
        return normalize_url(f"https://www.ozon.ru/product/{by_id.group(1)}/")
    short = SHORT_PATH.match(path)
    if short is not None:
        return normalize_url(f"https://ozon.ru/t/{short.group(1)}")
    raise PriceWatcherError(ErrorCode.INVALID_URL)


def is_short(url: NormalizedUrl) -> bool:
    """Короткая ссылка «Поделиться»: ozon.ru/t/<код>."""
    return SHORT_PATH.match(url.url.split(url.host, 1)[1]) is not None


def sku_of(page_url: NormalizedUrl) -> str:
    match = PRODUCT_PATH.match(page_url.url.split(page_url.host, 1)[1])
    if match is None:
        raise PriceWatcherError(ErrorCode.INVALID_URL)
    return match.group(1)


REFUSED_REPLY: Any = object()


def _page_json(opened: OpenPage, page_url: NormalizedUrl) -> Any:
    """JSON страницы товара изнутри открытой карточки; REFUSED_REPLY — защита отказала, None — ответ негодный."""
    reply = opened.fetch_json([normalize_url(PAGE_JSON + page_url.url.split(page_url.host, 1)[1])])[0]
    if reply.status in REFUSED:
        return REFUSED_REPLY
    if reply.status != 200 or reply.body is None:
        return None
    try:
        return json.loads(reply.body, parse_float=lambda text: text)
    except ValueError:
        return None


def product_from_json(data: Any, sku: str, city: str, region_code: str) -> ParsedProduct | PriceWatcherError | None:
    """Товар из JSON страницы; None — ответ не про этот товар или не в ожидаемом виде (тогда — обычная проверка)."""
    if not isinstance(data, dict) or not isinstance(data.get("widgetStates"), dict) or not isinstance(data.get("pageInfo"), dict):
        return None
    current = (data.get("location") or {}).get("current") if isinstance(data.get("location"), dict) else None
    page_city = current.get("city") if isinstance(current, dict) else None
    if page_city != city:
        return PriceWatcherError(ErrorCode.REGION_MISMATCH, {"city": page_city})
    states = data["widgetStates"]
    page_url = data["pageInfo"].get("url")
    page_type = data["pageInfo"].get("pageType")
    if not isinstance(page_url, str):
        return None
    if page_type == "search":
        widget = _widget(states, "webOutOfStock")
        asked = PRODUCT_ID_PARAM.search(page_url)
        if widget is None or asked is None or asked.group(1) != sku:
            return None
        text = widget.get("text")
        title = _clean_title(text.get("text") if isinstance(text, dict) else None)
        return ParsedProduct(title, None, None, Availability.OUT_OF_STOCK, None, region_code, site_name="Ozon")
    match = PRODUCT_PATH.match(page_url)
    if page_type != "pdp" or match is None or match.group(1) != sku:
        return None
    price = _widget(states, "webPrice")
    if price is None or price.get("isAvailable") is not True:
        return None
    try:
        regular = _amount(price.get("price"))
        card = _amount(price.get("cardPrice")) if price.get("cardPrice") is not None else None
    except PriceWatcherError as error:
        return error
    if card is not None and card >= regular:
        card = None
    heading = _widget(states, "webProductHeading")
    title = _clean_title(heading.get("title") if heading is not None else None)
    availability = Availability.IN_STOCK if _widget(states, "webAddToCart") is not None else Availability.UNKNOWN
    return ParsedProduct(title, regular, card, availability, None, region_code, site_name="Ozon")


def _widget(states: dict[str, Any], name: str) -> dict[str, Any] | None:
    """Состояние виджета по имени: ключи вида «webPrice-3121879-default-1», значение — JSON строкой."""
    for key, value in states.items():
        if key.split("-", 1)[0] == name and isinstance(value, str):
            try:
                state = json.loads(value, parse_float=lambda text: text)
            except ValueError:
                return None
            return state if isinstance(state, dict) else None
    return None


def _clean_title(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    return " ".join(raw.split())[:TITLE_MAX] or None


def _amount(text: Any) -> int:
    token = " ".join(text.split()) if isinstance(text, str) else ""
    if AMOUNT.match(token) is None:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "price_format"})
    return structured_price(token.removesuffix("₽").strip())


def selected_city(html: str) -> str:
    match = LOCATION_CITY.search(html)
    if match is None:
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "no_location"})
    return match.group(1)


def price_pairs(html: str) -> list[tuple[int, str]]:
    """Цены виджета по порядку и подпись каждой (пустая, если подписи нет).

    Суммы идут группами «цена [зачёркнутая цена] — подпись»: подпись относится к первой сумме группы, остальные
    суммы группы — зачёркнутые и в результат не попадают (с 13.10.2026 Ozon ставит зачёркнутую цену перед подписью
    «С другими банками»)."""
    start = html.find(PRICE_WIDGET)
    if start < 0:
        return []
    end = html.find("data-widget=", start + len(PRICE_WIDGET))
    tokens = [" ".join(html_entities.unescape(piece).split()) for piece in TAG.split(html[start: end if end > 0 else None])]
    tokens = [token for token in tokens if token]
    pairs: list[tuple[int, str]] = []
    group: list[str] = []
    for token in [*tokens, ""]:
        if AMOUNT.match(token):
            group.append(token)
            continue
        if group:
            pairs.append((structured_price(group[0].removesuffix("₽").strip()), token))
            group = []
    return pairs


def product_from_page(html: str, region_code: str, *, on_card: bool = True) -> ParsedProduct:
    """`on_card=False` — Ozon перенаправил на поиск: заголовок и фото страницы чужие, берутся из виджета."""
    meta = {name: html_entities.unescape(value) for name, value in META.findall(html)} if on_card else {}
    title = _title(html, meta) if on_card else None
    image = meta.get("og:image") if meta.get("og:image", "").startswith("https://") and len(meta["og:image"]) <= IMAGE_URL_MAX else None
    pairs = price_pairs(html)
    if not pairs:
        if OUT_OF_STOCK_WIDGET in html:
            widget_title, widget_image = _out_of_stock_widget(html)
            title, image = title or widget_title, image or widget_image
        if OUT_OF_STOCK_WIDGET in html or any(text in html.lower() for text in OUT_OF_STOCK_TEXTS):
            return ParsedProduct(title, None, None, Availability.OUT_OF_STOCK, image, region_code, site_name="Ozon")
        raise PriceWatcherError(ErrorCode.LAYOUT_CHANGED, {"reason": "no_price_widget"})
    regular = next((price for price, label in pairs if OTHER_BANKS in label.lower()), None)
    card = next((price for price, label in pairs if label and OTHER_BANKS not in label.lower()), None)
    if regular is None:
        # Одна цена без «других банков» — она и есть обычная, цены по карте нет.
        regular, card = pairs[0][0], None
    if card is not None and card >= regular:
        card = None
    availability = Availability.IN_STOCK if CART_WIDGET in html else Availability.UNKNOWN
    return ParsedProduct(title, regular, card, availability, image, region_code, site_name="Ozon")


def _out_of_stock_widget(html: str) -> tuple[str | None, str | None]:
    """Название и миниатюра закончившегося товара из виджета `webOutOfStock`."""
    start = html.find(OUT_OF_STOCK_WIDGET)
    end = html.find("data-widget=", start + len(OUT_OF_STOCK_WIDGET))
    chunk = html[start: end if end > 0 else None]
    texts = [" ".join(html_entities.unescape(piece).split()) for piece in TAG.split(chunk)]
    names = [text for text in texts if text and not AMOUNT.match(text) and text.lower() not in OUT_OF_STOCK_TEXTS]
    image = IMG_SRC.search(chunk)
    url = image.group(1) if image and len(image.group(1)) <= IMAGE_URL_MAX else None
    return (max(names, key=len)[:TITLE_MAX] if names else None), url


def _loaded(page: BrowserPage) -> bool:
    lowered = page.html.lower()
    sold_out = OUT_OF_STOCK_WIDGET in page.html or any(text in lowered for text in OUT_OF_STOCK_TEXTS)
    return PRICE_WIDGET in page.html or ('"location":{"current"' in page.html and sold_out)


def _title(html: str, meta: dict[str, str]) -> str | None:
    match = H1.search(html)
    raw = html_entities.unescape(TAG.sub("", match.group(1))) if match else meta.get("og:title", "")
    text = " ".join(raw.split())
    return text[:TITLE_MAX] or None
