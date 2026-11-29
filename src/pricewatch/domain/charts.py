"""Точки графиков (DEVELOPMENT_ARCHITECTURE.md, разделы 6 и 9).

Одна точка на московский день: цена на конец дня, для сегодняшнего дня — на `now`.
Диапазоны неделя, месяц и год — 7, 30 и 365 точек, последняя — сегодня.

- График магазина — цена за одну штуку по ссылке этого магазина, привязанной
  к товару на конец дня; замена ссылки того же магазина продолжает линию.
  Это история самого магазина, поэтому его выключение точки не прячет.
  После первой цены линия не рвётся: день без новой цены (нет в наличии, цена
  устарела, проверки не было) держит последнюю известную, подпись говорит почему.
- График суммы — «сколько стоил бы нынешний список»: сегодняшние товары,
  количества и отметки (решение владельца 28.11.2026):
  * удалённый или убранный из итога товар не участвует ни в одном дне — его
    история уходит из графика целиком, провала в день удаления нет;
  * новый товар до своей первой цены в диапазоне считается по этой первой цене —
    вся прошлая линия поднимается на его стоимость, скачка в день добавления нет;
    дни до самой первой цены во всей корзине — «нет данных»: истории задним числом нет;
  * день, когда у товара нет новой цены (нет в наличии, цена устарела, worker
    не на связи), берёт его последнюю известную цену — линия идёт ровно;
  * подпись точки говорит, сколько цен в ней по ближайшей известной или что
    новых данных за день нет вовсе.

Если ни в одной точке нет значения, график пуст: истории ещё нет.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum

from pricewatch.domain.days import date_label, day_start, moscow_date
from pricewatch.domain.money import format_rub
from pricewatch.domain.pricing import LinkInput, PriceStatus, link_price
from pricewatch.domain.shopping import ItemState
from pricewatch.domain.totals import BEFORE, TotalItem, counted_unit_price, item_price_at


class ChartRange(StrEnum):
    WEEK = "week"
    MONTH = "month"
    YEAR = "year"


RANGE_DAYS = {ChartRange.WEEK: 7, ChartRange.MONTH: 30, ChartRange.YEAR: 365}


class PointStatus(StrEnum):
    OK = "ok"
    NO_DATA = "no_data"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class ChartPoint:
    day: date
    value_minor: int | None
    label: str
    status: PointStatus


def chart_days(chart_range: ChartRange, now: datetime) -> list[tuple[date, datetime]]:
    """Дни диапазона по возрастанию и момент, на который берётся цена каждого дня."""
    today = moscow_date(now)
    days = [today - timedelta(days=back) for back in range(RANGE_DAYS[chart_range] - 1, -1, -1)]
    return [(day, now if day == today else day_start(day + timedelta(days=1)) - BEFORE) for day in days]


def sum_chart(items: Sequence[TotalItem], chart_range: ChartRange, now: datetime) -> list[ChartPoint]:
    days = chart_days(chart_range, now)
    sums = [0] * len(days)
    real = [0] * len(days)
    filled = [0] * len(days)
    basket_size = 0
    start = len(days)
    for item in items:
        if item.state is not ItemState.ACTIVE or not item.in_total:
            continue
        fresh, known = zip(*(_prices_for_chart(item, moment) for _, moment in days), strict=True)
        values = _filled(list(known))
        if values is None:
            continue
        basket_size += 1
        start = min(start, next(index for index, value in enumerate(known) if value is not None))
        for index, value in enumerate(values):
            sums[index] += value * item.quantity
            if fresh[index]:
                real[index] += 1
            else:
                filled[index] += 1
    if not basket_size:
        return []
    # До самой первой цены в корзине истории нет: линия не рисуется задним числом.
    return [_sum_point(day, sums[index], real[index], filled[index]) if index >= start else _no_data(day) for index, (day, _) in enumerate(days)]


def _prices_for_chart(item: TotalItem, moment: datetime) -> tuple[bool, int | None]:
    """Есть ли у товара на момент свежая цена по правилам итога и какая цена идёт в график: свежая или,
    если цена устарела (проверок давно не было), последняя известная. Нет ни той ни другой — None."""
    price = item_price_at(item, moment)
    if price.status is PriceStatus.STALE:
        return False, price.price_minor
    unit = counted_unit_price(item, price)
    return unit is not None, unit


def _filled(units: list[int | None]) -> list[int] | None:
    """До первой цены — первая цена, после — последняя известная; цен в диапазоне нет вовсе — None."""
    first = next((unit for unit in units if unit is not None), None)
    if first is None:
        return None
    values = []
    last = first
    for unit in units:
        if unit is not None:
            last = unit
        values.append(last)
    return values


def _sum_point(day: date, value: int, real: int, filled: int) -> ChartPoint:
    label = f"{date_label(day)} · {format_rub(value)}"
    if filled and not real:
        label += " · новых данных нет, последняя известная сумма"
    elif filled:
        label += f" · {filled} из {real + filled} — по ближайшей известной цене"
    return ChartPoint(day, value, label, PointStatus.OK)


def store_chart(item: TotalItem, store_id: int, chart_range: ChartRange, now: datetime) -> list[ChartPoint]:
    points: list[ChartPoint] = []
    last: int | None = None
    for day, moment in chart_days(chart_range, now):
        link = next((b.link for b in item.bindings if b.link.store_id == store_id and b.active_at(moment)), None)
        point = _store_point(day, link, moment, item.stale_after, last)
        last = point.value_minor if link is not None else None
        points.append(point)
    return _or_empty(points)


def _store_point(day: date, link: LinkInput | None, moment: datetime, stale_after: timedelta, last: int | None) -> ChartPoint:
    """Точка магазина; `last` — значение прошлого дня этой линии: день без новой цены держит его с причиной в подписи."""
    if link is None:
        return _no_data(day)
    # История магазина видна и после его выключения: считаем цену как у включённого.
    price = link_price(LinkInput(link.link_id, link.store_id, True, link.observations), moment, stale_after)
    if price.participates and price.price_minor is not None:
        return ChartPoint(day, price.price_minor, f"{date_label(day)} · {format_rub(price.price_minor)}", PointStatus.OK)
    reason = {PriceStatus.STALE: "цена не актуальна", PriceStatus.OUT_OF_STOCK: "нет в наличии"}.get(price.status, "новых данных нет")
    if last is not None:
        return ChartPoint(day, last, f"{date_label(day)} · {reason}, последняя цена {format_rub(last)}", PointStatus.OK)
    if price.status is PriceStatus.STALE:
        return ChartPoint(day, None, f"{date_label(day)} · цена не актуальна", PointStatus.STALE)
    if price.status is PriceStatus.OUT_OF_STOCK:
        return ChartPoint(day, None, f"{date_label(day)} · нет в наличии", PointStatus.NO_DATA)
    return _no_data(day)


def _no_data(day: date) -> ChartPoint:
    return ChartPoint(day, None, f"{date_label(day)} · нет данных", PointStatus.NO_DATA)


def _or_empty(points: list[ChartPoint]) -> list[ChartPoint]:
    return points if any(point.value_minor is not None for point in points) else []
