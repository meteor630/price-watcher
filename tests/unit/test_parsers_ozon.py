"""Адаптер Ozon на сохранённой странице: цена и цена по карте из виджета, город из настроек страницы.

Образец tests/fixtures/stores/ozon/product_page.html — настоящая карточка от 06.10.2026, сокращённая:
og-метаданные, h1, виджет цены как есть, кнопка корзины и начало объекта с городом.
"""

from pathlib import Path

import pytest

from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.pricing import Availability
import copy
import json

from pricewatch.parsers.browser import BrowserPage, JsonReply
from pricewatch.parsers.contract import ParsedProduct
from pricewatch.parsers.stores.ozon import BATCH_SIZE, JSON_PAUSE_S, OzonParser, canonical_url, price_pairs, selected_city
from pricewatch.parsers.urls import NormalizedUrl, normalize_url

SAMPLE = (Path(__file__).resolve().parents[1] / "fixtures" / "stores" / "ozon" / "product_page.html").read_text(encoding="utf-8")
URL = "https://www.ozon.ru/product/setevoe-zaryadnoe-ustroystvo-200vt-ugreen-nexode-x764-4-porta-fast-charger-s-tehnologiey-3220759448/"
WIDGET = 'data-widget="webPrice"'
THIN = "\u2009"  # Ozon разделяет разряды и «₽» тонким пробелом
CARD = f"6{THIN}466{THIN}₽"
REGULAR = f"7{THIN}185{THIN}₽"


class FakeBrowser:
    def __init__(self, html: str = SAMPLE, status: int = 200) -> None:
        self.html, self.status = html, status
        self.final_url: str | None = None
        self.calls: list[tuple[str, str]] = []

    def fetch(self, url: NormalizedUrl, store_key: str, ready, timeout_s: float = 25.0, probe_js=None) -> BrowserPage:  # type: ignore[no-untyped-def]
        self.calls.append((url.url, store_key))
        page = BrowserPage(url, self.final_url or url.url, self.status, self.html)
        ready(page)
        return page


def parse(browser: FakeBrowser, url: str = URL, region: str = "spb") -> ParsedProduct:
    return OzonParser(browser).parse(normalize_url(url), region)  # type: ignore[arg-type]


def error(browser: FakeBrowser, **kwargs: str) -> PriceWatcherError:
    with pytest.raises(PriceWatcherError) as caught:
        parse(browser, **kwargs)
    return caught.value


def test_regular_and_card_price_from_saved_page() -> None:
    assert parse(FakeBrowser()) == ParsedProduct(
        "Сетевое зарядное устройство 200Вт UGREEN Nexode X764, 4 порта Fast Charger с технологией GaN Infinity",
        718_500,
        646_600,
        Availability.IN_STOCK,
        "https://ir.ozone.ru/s3/multimedia-1-r/c600/11839110183.jpg",
        "spb",
        site_name="Ozon",
    )


def test_price_pairs_in_widget_order() -> None:
    assert price_pairs(SAMPLE) == [(646_600, "С банками"), (718_500, "С другими банками")]


CROSSED = (Path(__file__).resolve().parents[1] / "fixtures" / "stores" / "ozon" / "product_page_crossed_price.html").read_text(encoding="utf-8")


def test_crossed_out_price_is_not_taken_for_regular() -> None:
    # Карточка от 28.11.2026: «7 654 ₽ — С банками», «8 070 ₽ 20 092 ₽ — С другими банками», где 20 092 ₽ — зачёркнутая.
    # С 13.10.2026 подпись доставалась зачёркнутой цене, и она записывалась как обычная.
    assert price_pairs(CROSSED) == [(765_400, "С банками"), (807_000, "С другими банками")]
    product = parse(FakeBrowser(CROSSED), url="https://www.ozon.ru/product/koza-home-kover-160x230-sm-7-mm-geometricheskiy-seryy-kremovyy-1648832561/")
    assert (product.price_minor, product.card_price_minor, product.availability) == (807_000, 765_400, Availability.IN_STOCK)


def test_address_reduced_to_card() -> None:
    browser = FakeBrowser()

    parse(browser, url=URL + "?at=abc&sh=xyz&is_apparel_size_selected=true")

    assert browser.calls == [(URL, "ozon")]


def test_city_from_page_settings() -> None:
    assert selected_city(SAMPLE) == "Санкт-Петербург"


def test_single_price_is_regular_without_card() -> None:
    html = SAMPLE.replace("С другими банками", "").replace("С банками", "")
    product = parse(FakeBrowser(html))

    assert (product.price_minor, product.card_price_minor) == (646_600, None)


def test_card_price_not_lower_is_dropped() -> None:
    html = SAMPLE.replace(CARD, f"7{THIN}500{THIN}₽")

    assert parse(FakeBrowser(html)).card_price_minor is None


def test_no_cart_button_means_unknown_stock_with_price() -> None:
    html = SAMPLE.replace('data-widget="webAddToCart"', 'data-widget="webOther"')

    assert parse(FakeBrowser(html)).availability is Availability.UNKNOWN


def test_out_of_stock_page() -> None:
    html = SAMPLE.replace(WIDGET, 'data-widget="webOutOfStock"').replace("Добавить в корзину", "Этот товар закончился")

    product = parse(FakeBrowser(html))

    assert (product.availability, product.price_minor) == (Availability.OUT_OF_STOCK, None)


def test_other_city_is_region_mismatch() -> None:
    caught = error(FakeBrowser(SAMPLE.replace('"city":"Санкт-Петербург"', '"city":"Москва"')))

    assert (caught.code, caught.details["city"]) == (ErrorCode.REGION_MISMATCH, "Москва")


def test_unknown_region_code() -> None:
    assert error(FakeBrowser(), region="nsk").code is ErrorCode.REGION_MISMATCH


def test_protection_page_is_blocked() -> None:
    assert error(FakeBrowser("<html>Доступ ограничен. qrator</html>", status=403)).code is ErrorCode.BLOCKED


def test_page_without_widget_and_city_is_layout_change() -> None:
    assert error(FakeBrowser("<html><h1>Товар</h1></html>")).code is ErrorCode.LAYOUT_CHANGED


def test_page_without_city_settings_is_layout_change() -> None:
    html = SAMPLE.replace('"location":{"current"', '"place":{"current"')

    assert error(FakeBrowser(html)).code is ErrorCode.LAYOUT_CHANGED


def test_widget_without_amounts_is_layout_change() -> None:
    html = SAMPLE.replace(CARD, "скоро").replace(REGULAR, "скоро")

    assert error(FakeBrowser(html)).code is ErrorCode.LAYOUT_CHANGED


def test_short_share_link_is_kept_and_browser_follows_it_to_the_card() -> None:
    short = "https://ozon.ru/t/AYSPuP6?utm=x"
    browser = FakeBrowser()
    browser.final_url = URL + "?from=share_ios&short=AYSPuP6"

    product = parse(browser, url=short)

    assert canonical_url(normalize_url(short)).url == "https://ozon.ru/t/AYSPuP6"
    assert browser.calls == [("https://ozon.ru/t/AYSPuP6", "ozon")]
    assert product.price_minor == 718_500  # браузер перешёл по короткой ссылке на карточку
    assert product.card_url == URL  # адрес карточки — серверу, чтобы заменить короткую ссылку
    assert parse(FakeBrowser()).card_url is None  # обычная ссылка адрес не сообщает


def test_short_link_in_batch_goes_one_by_one_without_json_request() -> None:
    browser = BatchBrowser([page_json("json_card_price")])

    results = batch(browser, ["https://ozon.ru/t/AYSPuP6", CARPET])

    assert results[0] is None and results[1] is not None
    assert len(browser.requested) == 1 and "AYSPuP6" not in browser.requested[0]


@pytest.mark.parametrize("raw", ["https://www.ozon.ru/", "https://www.ozon.ru/category/zaryadnye-ustroystva-15791/", "https://www.ozon.ru/product/abc/", "https://ozon.ru/t/"])
def test_address_without_product_is_invalid(raw: str) -> None:
    with pytest.raises(PriceWatcherError) as caught:
        canonical_url(normalize_url(raw))

    assert caught.value.code is ErrorCode.INVALID_URL


# --- товар закончился: Ozon перенаправляет на поиск (настоящая страница от 06.10.2026) ---

OUT_OF_STOCK = (Path(__file__).resolve().parents[1] / "fixtures" / "stores" / "ozon" / "out_of_stock_redirect.html").read_text(encoding="utf-8")
SEARCH_URL = "https://www.ozon.ru/search/?text=%D0%98%D0%BD%D1%81%D1%82%D1%80%D1%83%D0%BC%D0%B5%D0%BD%D1%82&product_id=3208684872"


class RedirectingBrowser(FakeBrowser):
    def fetch(self, url: NormalizedUrl, store_key: str, ready, timeout_s: float = 25.0, probe_js=None) -> BrowserPage:  # type: ignore[no-untyped-def]
        self.calls.append((url.url, store_key))
        page = BrowserPage(url, SEARCH_URL, self.status, self.html)
        ready(page)
        return page


def test_sold_out_product_redirected_to_search() -> None:
    product = parse(RedirectingBrowser(OUT_OF_STOCK), url="https://www.ozon.ru/product/3208684872/")

    assert (product.availability, product.price_minor) == (Availability.OUT_OF_STOCK, None)
    # Название и фото — из виджета закончившегося товара, а не страницы поиска (запрос и логотип Ozon).
    assert product.title == "Пластилин для чистки гаджетов, очиститель для телефона, наушников, динамиков и труднодоступных мест."
    assert product.image_url == "https://ir.ozone.ru/s3/multimedia-1-t/wc100/10563306365.jpg"


@pytest.mark.parametrize(
    "raw",
    [SEARCH_URL, "https://www.ozon.ru/category/zaryadnye-ustroystva-15791/?product_id=3208684872", "https://www.ozon.ru/search/?product_id=3208684872&text=x"],
)
def test_link_from_search_with_product_id_leads_to_card(raw: str) -> None:
    assert canonical_url(normalize_url(raw)).url == "https://www.ozon.ru/product/3208684872/"


@pytest.mark.parametrize(
    ("raw", "card"),
    [
        # Настоящая ссылка «Поделиться»: в названии есть «-1800r» и «-360-», артикул — только последнее число.
        (
            "https://www.ozon.ru/product/msi-34-monitor-izognutyy-mpg-341cqr-qd-oled-x36-krivizna-1800r-qd-oled-uwqhd-360-gts-0-03-4187696611/"
            "?from=share_ios&perehod=smm_share_button_productpage_link&short=1fMpFmB",
            "https://www.ozon.ru/product/msi-34-monitor-izognutyy-mpg-341cqr-qd-oled-x36-krivizna-1800r-qd-oled-uwqhd-360-gts-0-03-4187696611/",
        ),
        ("https://www.ozon.ru/product/kabel-2000-4187696611", "https://www.ozon.ru/product/kabel-2000-4187696611/"),
        ("https://www.ozon.ru/product/3208684872/?sh=x", "https://www.ozon.ru/product/3208684872/"),
    ],
)
def test_article_is_last_number_of_card_address(raw: str, card: str) -> None:
    assert canonical_url(normalize_url(raw)).url == card


# --- пачка (часть А, срез А6): одна карточка в браузере, остальные — JSON страницы ---
# Образцы json_*.json — настоящие ответы entrypoint-api от 28.11.2026, сокращённые до того, что читает адаптер.

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "stores" / "ozon"
CARPET = "https://www.ozon.ru/product/koza-home-kover-160x230-sm-7-mm-geometricheskiy-seryy-kremovyy-1648832561/"
FRAME = "https://www.ozon.ru/product/divoom-pixoo-max-chernyy-fotoramka-tsifrovaya-3337953902/"


def page_json(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class OpenedOzon:
    def __init__(self, browser: "BatchBrowser") -> None:
        self.browser = browser
        self.page = BrowserPage(browser.url, browser.url.url, 200, browser.html)

    def __enter__(self) -> "OpenedOzon":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def fetch_json(self, requests: list[NormalizedUrl], headers: dict[str, str] | None = None) -> list[JsonReply]:
        self.browser.requested.extend(request.url for request in requests)
        return [self.browser.replies.pop(0) for _ in requests]


class BatchBrowser:
    def __init__(self, replies: list[object], html: str = SAMPLE) -> None:
        self.replies = [reply if isinstance(reply, JsonReply) else JsonReply(200, json.dumps(reply, ensure_ascii=False)) for reply in replies]
        self.html = html
        self.requested: list[str] = []

    def open(self, url: NormalizedUrl, store_key: str, ready, timeout_s: float = 25.0, probe_js=None) -> OpenedOzon:  # type: ignore[no-untyped-def]
        self.url = url
        return OpenedOzon(self)


def batch(browser: BatchBrowser, urls: list[str], waits: list[float] | None = None) -> list:
    pauses = waits if waits is not None else []
    return OzonParser(browser, pauses.append).parse_batch([normalize_url(url) for url in urls], "spb")  # type: ignore[arg-type]


def test_batch_reads_prices_and_out_of_stock_from_page_json() -> None:
    browser = BatchBrowser([page_json("json_card_price"), page_json("json_out_of_stock")])
    waits: list[float] = []

    results = batch(browser, [CARPET, FRAME], waits)

    assert results == [
        ParsedProduct("Koza Home Ковер 160x230 см 7 мм геометрический серый, кремовый", 807_000, 765_400, Availability.IN_STOCK, None, "spb", site_name="Ozon"),
        ParsedProduct("Divoom Pixoo Max, черный, фоторамка цифровая", None, None, Availability.OUT_OF_STOCK, None, "spb", site_name="Ozon"),
    ]
    assert browser.requested == [
        "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2?url=%2Fproduct%2Fkoza-home-kover-160x230-sm-7-mm-geometricheskiy-seryy-kremovyy-1648832561%2F",
        "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2?url=%2Fproduct%2Fdivoom-pixoo-max-chernyy-fotoramka-tsifrovaya-3337953902%2F",
    ]
    assert waits == [JSON_PAUSE_S]  # пауза между запросами, не перед первым


def test_answer_about_another_product_goes_one_by_one() -> None:
    other = page_json("json_card_price")
    other["pageInfo"]["url"] = "/product/drugoy-tovar-1111111111/"
    gone_other = page_json("json_out_of_stock")
    gone_other["pageInfo"]["url"] = "/search/?product_id=2222222222"

    assert batch(BatchBrowser([other, gone_other]), [CARPET, FRAME]) == [None, None]


def test_unexpected_answers_go_one_by_one() -> None:
    unavailable = page_json("json_card_price")
    key = next(k for k in unavailable["widgetStates"] if k.startswith("webPrice-"))
    state = json.loads(unavailable["widgetStates"][key])
    unavailable["widgetStates"][key] = json.dumps({**state, "isAvailable": False}, ensure_ascii=False)
    replies = [unavailable, JsonReply(200, "<html>"), JsonReply(502, None), {"widgetStates": {}}]

    assert batch(BatchBrowser(replies), [CARPET] * 4) == [None] * 4


def test_single_price_without_card_and_broken_price() -> None:
    single = page_json("json_card_price")
    key = next(k for k in single["widgetStates"] if k.startswith("webPrice-"))
    state = json.loads(single["widgetStates"][key])
    single["widgetStates"][key] = json.dumps({"isAvailable": True, "price": state["price"]}, ensure_ascii=False)
    broken = copy.deepcopy(single)
    broken["widgetStates"][key] = json.dumps({"isAvailable": True, "price": "дорого"}, ensure_ascii=False)

    first, second = batch(BatchBrowser([single, broken]), [CARPET, CARPET])

    assert (first.price_minor, first.card_price_minor) == (807_000, None)
    assert isinstance(second, PriceWatcherError) and second.code is ErrorCode.LAYOUT_CHANGED


def test_other_city_in_json_is_region_mismatch() -> None:
    moscow = page_json("json_card_price")
    moscow["location"]["current"]["city"] = "Москва"

    (result,) = batch(BatchBrowser([moscow]), [CARPET])

    assert isinstance(result, PriceWatcherError) and result.code is ErrorCode.REGION_MISMATCH


def test_refusal_mid_batch_leaves_rest_for_regular_check() -> None:
    browser = BatchBrowser([page_json("json_card_price"), JsonReply(403, None), page_json("json_out_of_stock")])

    results = batch(browser, [CARPET, CARPET, FRAME])

    assert results[0] is not None and results[1:] == [None, None]
    assert len(browser.requested) == 2  # после отказа запросов больше нет


@pytest.mark.parametrize(
    ("html", "code"),
    [
        ("<html><title>Доступ ограничен</title></html>", ErrorCode.BLOCKED),
        ("<html><h1>Пусто</h1></html>", ErrorCode.LAYOUT_CHANGED),
        (SAMPLE.replace("Санкт-Петербург", "Москва"), ErrorCode.REGION_MISMATCH),
    ],
)
def test_whole_batch_failure_is_raised(html: str, code: ErrorCode) -> None:
    with pytest.raises(PriceWatcherError) as caught:
        batch(BatchBrowser([], html=html), [CARPET])
    assert caught.value.code is code


def test_batch_size_is_limited() -> None:
    with pytest.raises(ValueError):
        batch(BatchBrowser([]), [CARPET] * (BATCH_SIZE + 1))
