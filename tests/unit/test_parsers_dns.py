"""Адаптер DNS на сохранённых ответах: город из настроек страницы, название и фото из JSON microdata, цена и наличие —
из блока покупки, который страница догружает сама.

Образцы tests/fixtures/stores/dns от 13.10.2026, ответы как есть (Санкт-Петербург, гость):
- in_stock — корпус Lian Li: в магазине, пункты выдачи, доставка;
- delivery_only — материнская плата GIGABYTE: в магазинах нет (в microdata OutOfStock), но пункты выдачи и доставка
  есть, цена на кнопке «Купить» (31 799 ₽) ниже цены в microdata (33 799 ₽);
- unavailable — память ADATA: «Нет в наличии», notAvail, «последняя цена продажи».
Страница товара product_page.html сокращена до настроек шапки с выбранным городом.
"""

import copy
import json
from pathlib import Path

import pytest

from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.pricing import Availability
from pricewatch.parsers.browser import BrowserPage, CapturedJson, JsonReply
from pricewatch.parsers.contract import ParsedProduct
from pricewatch.parsers.stores.dns import (
    AVAILS_PATH, BATCH_SIZE, BUY_PATH, MICRODATA_PATH, DnsParser, ProductIds, canonical_url, code_of, selected_city,
)
from pricewatch.parsers.urls import NormalizedUrl, normalize_url

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "stores" / "dns"
PAGE_HTML = (FIXTURES / "product_page.html").read_text(encoding="utf-8")
URL = "https://www.dns-shop.ru/product/941bee591c43d582/korpus-lian-li-o11-vision-m-g99o11vmwr0-belyj/"
SPB = "566ca284-5bea-11e2-aee1-00155d030b1f"
ORIGIN = "https://www.dns-shop.ru"


def sample(case: str, part: str) -> dict:
    return json.loads((FIXTURES / f"{case}_{part}.json").read_text(encoding="utf-8"))


def responses(case: str = "in_stock", **override: object) -> dict[str, object]:
    """Три ответа страницы товара; None — ответ не пришёл; строка — тело как есть."""
    found: dict[str, object] = {
        MICRODATA_PATH: sample(case, "microdata"), BUY_PATH: sample(case, "product_buy"), AVAILS_PATH: sample(case, "avails"),
    }
    found.update({{"microdata": MICRODATA_PATH, "buy": BUY_PATH, "avails": AVAILS_PATH}[key]: value for key, value in override.items()})
    return found


class FakeBrowser:
    def __init__(self, html: str = PAGE_HTML, found: dict[str, object] | None = None, status: int = 200) -> None:
        captured = []
        for path, body in (responses() if found is None else found).items():
            if body is not None:
                text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                captured.append(CapturedJson(ORIGIN + path + ("x/" if path == MICRODATA_PATH else ""), text, {}))
        self.page_args = (html, status, captured)
        self.ready_seen: list[bool] = []
        self.calls: list[tuple[str, str]] = []

    def fetch(self, url: NormalizedUrl, store_key: str, ready, timeout_s: float = 25.0, probe_js=None) -> BrowserPage:  # type: ignore[no-untyped-def]
        self.calls.append((url.url, store_key))
        html, status, captured = self.page_args
        page = BrowserPage(url, url.url, status, html, list(captured))
        self.ready_seen.append(ready(page))
        return page


def parse(browser: FakeBrowser, url: str = URL, region: str = "spb") -> ParsedProduct:
    return DnsParser(browser).parse(normalize_url(url), region)  # type: ignore[arg-type]


def error(browser: FakeBrowser, **kwargs: str) -> PriceWatcherError:
    with pytest.raises(PriceWatcherError) as caught:
        parse(browser, **kwargs)
    return caught.value


def buy_with(case: str, **data: object) -> dict:
    body = copy.deepcopy(sample(case, "product_buy"))
    body["data"]["states"][0]["data"].update(data)
    return body


# --- обычный путь ---


def test_in_stock_price_from_buy_button() -> None:
    product = parse(FakeBrowser())

    assert (product.title, product.price_minor, product.availability, product.region_code, product.site_name) == (
        "Корпус LIAN LI O11 Vision-M [G99.O11VMW.R0] белый", 679_900, Availability.IN_STOCK, "spb", "DNS"
    )
    assert product.image_url is not None and product.image_url.startswith("https://")


def test_delivery_only_is_in_stock_at_buy_button_price() -> None:
    # Ошибка 13.10.2026: microdata говорит OutOfStock (нет в магазинах города), а купить можно с доставкой.
    product = parse(FakeBrowser(found=responses("delivery_only")), url="https://www.dns-shop.ru/product/d1e6f9e58f48d582/x/")

    assert (product.title, product.price_minor, product.availability) == (
        "Материнская плата GIGABYTE B650E AORUS STEALTH ICE", 3_179_900, Availability.IN_STOCK
    )


def test_unavailable_has_no_price() -> None:
    product = parse(FakeBrowser(found=responses("unavailable")), url="https://www.dns-shop.ru/product/0b6fcc08ca91d9cb/x/")

    assert (product.price_minor, product.availability) == (None, Availability.OUT_OF_STOCK)
    assert product.title == "Оперативная память ADATA Premier OEM [AD4U32008G22-BGN] 8 ГБ"


def test_waits_for_all_three_responses() -> None:
    complete = FakeBrowser()
    without_avails = FakeBrowser(found=responses(avails=None))
    parse(complete)
    with pytest.raises(PriceWatcherError):
        parse(without_avails)

    assert complete.ready_seen == [True] and without_avails.ready_seen == [False]


def test_address_is_reduced_to_product_card() -> None:
    browser = FakeBrowser()

    parse(browser, url=URL + "?utm_source=x&from=search#reviews")

    assert browser.calls == [(URL, "dns")]


def test_city_from_page_settings() -> None:
    assert selected_city(PAGE_HTML) == SPB


# --- граница ---


def test_buy_button_says_not_available_even_if_cart_widget_present() -> None:
    product = parse(FakeBrowser(found=responses(buy=buy_with("in_stock", notAvail=True))))

    assert (product.price_minor, product.availability) == (None, Availability.OUT_OF_STOCK)


def test_without_cart_mark_is_not_available() -> None:
    avails = sample("in_stock", "avails")
    for state in avails["data"]["states"]:
        state["data"]["html"] = state["data"]["html"].replace("data-cart-available", "")
    product = parse(FakeBrowser(found=responses(avails=avails)))

    assert product.availability is Availability.OUT_OF_STOCK


def test_fractional_price_without_float() -> None:
    body = json.dumps(buy_with("in_stock", price={"current": 7799.5}), ensure_ascii=False)

    assert parse(FakeBrowser(found=responses(buy=body))).price_minor == 779_950


# --- отказ ---


def test_other_city_is_region_mismatch() -> None:
    caught = error(FakeBrowser(html=PAGE_HTML.replace(SPB, "30b7c1f3-03fb-11dc-95ee-00151716f9f5")))

    assert caught.code is ErrorCode.REGION_MISMATCH


def test_unknown_region_code() -> None:
    assert error(FakeBrowser(), region="nsk").code is ErrorCode.REGION_MISMATCH


def test_qrator_page_is_blocked() -> None:
    blocked = FakeBrowser(html="<html>qrator</html>", found=responses(microdata=None, buy=None, avails=None), status=401)

    assert error(blocked).code is ErrorCode.BLOCKED


@pytest.mark.parametrize("missing", ["microdata", "buy", "avails"])
def test_missing_response_is_layout_change(missing: str) -> None:
    assert error(FakeBrowser(found=responses(**{missing: None}))).code is ErrorCode.LAYOUT_CHANGED


@pytest.mark.parametrize(
    "microdata",
    ["{broken", {"result": False, "data": None}, {"result": True, "data": {"@type": "Organization"}}, {"result": True}],
)
def test_changed_microdata_is_layout_change(microdata: object) -> None:
    assert error(FakeBrowser(found=responses(microdata=microdata))).code is ErrorCode.LAYOUT_CHANGED


@pytest.mark.parametrize(
    "buy",
    [
        "{broken", "[1, 2]", {"result": True, "data": {"states": []}}, {"result": True, "data": {"states": ["x"]}},
        buy_with("in_stock", price={"current": "по запросу"}), buy_with("in_stock", price=None),
    ],
    ids=["not-json", "list", "no-states", "state-not-object", "price-not-number", "no-price"],
)
def test_changed_buy_state_is_layout_change(buy: object) -> None:
    assert error(FakeBrowser(found=responses(buy=buy))).code is ErrorCode.LAYOUT_CHANGED


def test_changed_avails_is_layout_change() -> None:
    assert error(FakeBrowser(found=responses(avails={"result": True, "data": {"states": [{"data": {}}]}}))).code is ErrorCode.LAYOUT_CHANGED


def test_page_without_city_settings_is_layout_change() -> None:
    assert error(FakeBrowser(html="<html><h1>Корпус</h1></html>")).code is ErrorCode.LAYOUT_CHANGED


def test_foreign_currency() -> None:
    microdata = sample("in_stock", "microdata")
    microdata["data"]["offers"]["priceCurrency"] = "KZT"

    assert error(FakeBrowser(found=responses(microdata=microdata))).code is ErrorCode.UNSUPPORTED_CURRENCY


@pytest.mark.parametrize("raw", ["https://www.dns-shop.ru/", "https://www.dns-shop.ru/catalog/17a89aab16404e77/videokarty/", "https://www.dns-shop.ru/product/xyz/"])
def test_address_without_product_is_invalid(raw: str) -> None:
    with pytest.raises(PriceWatcherError) as caught:
        canonical_url(normalize_url(raw))

    assert caught.value.code is ErrorCode.INVALID_URL


# --- пачка (часть А, срез А3): GUID из обычной проверки, цены и наличие одним заходом ---

GUIDS = {
    "in_stock": "941bee59-1c43-11f1-9411-0050569d5825",
    "delivery_only": "d1e6f9e5-8f48-11ef-9288-0050569d5825",
    "unavailable": "0b6fcc08-ca91-11f0-93be-0050569d9cb8",
}
BATCH_HTML = PAGE_HTML.replace(
    "<head>", '<head><meta name="csrf-token" content="Q2SrF_token-1==">'
).replace(
    "</script>",
    'AjaxState.register([[{"type":"product-buy","hash":"' + "a1" * 20 + '","js":"x"},[]],'
    '[{"type":"avails-container","hash":"' + "b2" * 20 + '","js":"x"},[]]]);</script>',
)


def url_of(case: str) -> NormalizedUrl:
    return normalize_url(f"https://www.dns-shop.ru/product/{code_of(GUIDS[case])}/x/")


def batch_reply(part: str, prefix: str, cases: list[str | None]) -> str:
    """Ответ пачки, собранный из настоящих ответов по одному товару: контейнер as-<prefix><номер>."""
    states = []
    for index, case in enumerate(cases):
        if case is not None:
            state = copy.deepcopy(sample(case, part)["data"]["states"][0])
            state["id"] = f"as-{prefix}{index}"
            states.append(state)
    return json.dumps({"result": True, "data": {"states": states}}, ensure_ascii=False)


class FakeOpened:
    def __init__(self, browser: "BatchBrowser") -> None:
        self.browser = browser
        captured = [CapturedJson(ORIGIN + BUY_PATH, "{}", {})] if browser.buy_captured else []
        self.page = BrowserPage(browser.url, browser.url.url, 200, browser.html, captured)

    def __enter__(self) -> "FakeOpened":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def post_form(self, path: str, form: dict[str, str], headers: dict[str, str]) -> JsonReply:
        self.browser.posts.append((path, json.loads(form["data"]), headers))
        return self.browser.replies[path]


class BatchBrowser:
    def __init__(self, replies: dict[str, JsonReply], html: str = BATCH_HTML, buy_captured: bool = True) -> None:
        self.replies = replies
        self.html = html
        self.buy_captured = buy_captured
        self.posts: list[tuple[str, dict, dict[str, str]]] = []
        self.opened: list[str] = []

    def open(self, url: NormalizedUrl, store_key: str, ready, timeout_s: float = 25.0, probe_js=None) -> FakeOpened:  # type: ignore[no-untyped-def]
        self.opened.append(url.url)
        self.url = url
        return FakeOpened(self)


def known_ids(*cases: str) -> ProductIds:
    ids = ProductIds(None)
    for case in cases:
        ids.remember(code_of(GUIDS[case]), GUIDS[case])
    return ids


def test_batch_prices_and_stock_for_known_products() -> None:
    cases = ["in_stock", "delivery_only", "unavailable"]
    browser = BatchBrowser({
        BUY_PATH: JsonReply(200, batch_reply("product_buy", "p", cases)),
        AVAILS_PATH: JsonReply(200, batch_reply("avails", "a", cases)),
    })

    results = DnsParser(browser, known_ids(*cases)).parse_batch([url_of(case) for case in cases], "spb")  # type: ignore[arg-type]

    assert [(r.price_minor, r.availability) for r in results] == [  # type: ignore[union-attr]
        (679_900, Availability.IN_STOCK), (3_179_900, Availability.IN_STOCK), (None, Availability.OUT_OF_STOCK),
    ]
    assert results[0].title == "Корпус LIAN LI O11 Vision-M [G99.O11VMW.R0] белый" and results[0].site_name == "DNS"  # type: ignore[union-attr]
    assert len(browser.opened) == 1  # одна страница на всю пачку
    (buy_path, buy, headers), (avails_path, avails, _) = browser.posts
    assert (buy_path, avails_path) == (BUY_PATH, AVAILS_PATH)
    assert buy["hash"] == "a1" * 20 and avails["hash"] == "b2" * 20 and headers["x-csrf-token"] == "Q2SrF_token-1=="
    assert [c["data"]["id"] for c in buy["containers"]] == [GUIDS[case] for case in cases]
    assert [c["data"]["id"] for c in avails["containers"]] == [GUIDS[case] for case in cases]


def test_batch_unknown_guid_or_missing_answer_goes_one_by_one() -> None:
    browser = BatchBrowser({
        BUY_PATH: JsonReply(200, batch_reply("product_buy", "p", ["in_stock", None])),
        AVAILS_PATH: JsonReply(200, batch_reply("avails", "a", ["in_stock", "delivery_only"])),
    })
    urls = [url_of("in_stock"), url_of("delivery_only"), url_of("unavailable")]

    results = DnsParser(browser, known_ids("in_stock", "delivery_only")).parse_batch(urls, "spb")  # type: ignore[arg-type]

    assert isinstance(results[0], ParsedProduct) and results[1:] == [None, None]
    assert [c["data"]["id"] for c in browser.posts[0][1]["containers"]] == [GUIDS["in_stock"], GUIDS["delivery_only"]]


def test_batch_without_known_guids_opens_nothing() -> None:
    browser = BatchBrowser({})

    assert DnsParser(browser).parse_batch([url_of("in_stock")], "spb") == [None]  # type: ignore[arg-type]
    assert browser.opened == []


def test_answer_for_another_product_is_not_trusted() -> None:
    browser = BatchBrowser({
        BUY_PATH: JsonReply(200, batch_reply("product_buy", "p", ["delivery_only"])),
        AVAILS_PATH: JsonReply(200, batch_reply("avails", "a", ["in_stock"])),
    })

    assert DnsParser(browser, known_ids("in_stock")).parse_batch([url_of("in_stock")], "spb") == [None]  # type: ignore[arg-type]


def test_broken_price_of_one_product_is_its_own_error() -> None:
    reply = json.loads(batch_reply("product_buy", "p", ["in_stock", "delivery_only"]))
    reply["data"]["states"][1]["data"]["price"] = {"current": "много"}
    browser = BatchBrowser({
        BUY_PATH: JsonReply(200, json.dumps(reply, ensure_ascii=False)),
        AVAILS_PATH: JsonReply(200, batch_reply("avails", "a", ["in_stock", "delivery_only"])),
    })

    results = DnsParser(browser, known_ids("in_stock", "delivery_only")).parse_batch([url_of("in_stock"), url_of("delivery_only")], "spb")  # type: ignore[arg-type]

    assert isinstance(results[0], ParsedProduct)
    assert isinstance(results[1], PriceWatcherError) and results[1].code is ErrorCode.LAYOUT_CHANGED


@pytest.mark.parametrize(
    ("replies", "html", "captured", "code"),
    [
        ({BUY_PATH: JsonReply(403, "")}, BATCH_HTML, True, ErrorCode.BLOCKED),
        ({BUY_PATH: JsonReply(200, "<html>")}, BATCH_HTML, True, ErrorCode.LAYOUT_CHANGED),
        ({BUY_PATH: JsonReply(200, None)}, BATCH_HTML, True, ErrorCode.LAYOUT_CHANGED),  # ответ больше предела
        ({}, PAGE_HTML, True, ErrorCode.LAYOUT_CHANGED),  # на странице нет hash и CSRF
        ({}, BATCH_HTML.replace(SPB, "30b7c1f3-03fb-11dc-95ee-00151716f9f5"), True, ErrorCode.REGION_MISMATCH),
        ({}, "<html><title>Qrator</title></html>", False, ErrorCode.BLOCKED),  # заглушка защиты вместо карточки
        ({}, "<html><h1>Карточка</h1></html>", False, ErrorCode.LAYOUT_CHANGED),  # страница без блока «Купить»
    ],
)
def test_whole_batch_failure_is_raised(replies: dict[str, JsonReply], html: str, captured: bool, code: ErrorCode) -> None:
    browser = BatchBrowser(replies, html, captured)
    with pytest.raises(PriceWatcherError) as caught:
        DnsParser(browser, known_ids("in_stock")).parse_batch([url_of("in_stock")], "spb")  # type: ignore[arg-type]
    assert caught.value.code is code


def test_batch_size_is_limited() -> None:
    with pytest.raises(ValueError):
        DnsParser(BatchBrowser({})).parse_batch([url_of("in_stock")] * (BATCH_SIZE + 1), "spb")  # type: ignore[arg-type]


def test_regular_check_remembers_guid_in_file(tmp_path: Path) -> None:
    path = tmp_path / "dns-products.json"

    DnsParser(FakeBrowser(), ProductIds(path)).parse(normalize_url(URL), "spb")  # type: ignore[arg-type]

    assert ProductIds(path).get("941bee591c43d582") == GUIDS["in_stock"]  # переживает перезапуск worker


def test_guid_that_does_not_match_code_is_not_remembered(tmp_path: Path) -> None:
    ids = ProductIds(tmp_path / "ids.json")
    ids.remember("941bee591c43d582", GUIDS["delivery_only"])
    assert ids.get("941bee591c43d582") is None and not (tmp_path / "ids.json").exists()


def test_broken_guid_file_is_logged_and_ignored(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "ids.json"
    path.write_text("{oops", encoding="utf-8")
    forged = tmp_path / "forged.json"
    forged.write_text(json.dumps({"941bee591c43d582": GUIDS["delivery_only"]}), encoding="utf-8")

    assert ProductIds(path).get("941bee591c43d582") is None
    assert "Файл GUID товаров DNS не читается" in caplog.text
    assert ProductIds(forged).get("941bee591c43d582") is None  # запись не сходится с кодом — не читается
