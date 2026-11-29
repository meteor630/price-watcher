"""Порог цены товара: задание порога, одно сообщение в Telegram на одно падение до порога, сброс при росте цены."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import Engine, text
from test_dashboard import DAY, NOW, World
from test_run_summaries import linked

from pricewatch.application.price_targets import price_target_view, send_price_alerts, set_price_target
from pricewatch.application.telegram import claim_messages
from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.money import format_rub
from pricewatch.persistence.database import create_db_engine
from pricewatch.persistence.unit_of_work import SqlUnitOfWork


@pytest.fixture(scope="module")
def engine(module_database_url: str) -> Iterator[Engine]:
    db_engine = create_db_engine(module_database_url)
    yield db_engine
    db_engine.dispose()


@pytest.fixture(autouse=True)
def clean(engine: Engine) -> None:
    with engine.begin() as db:
        db.execute(text("TRUNCATE users, stores, workers, settings, notifications, parse_runs CASCADE"))


def lamp(world: World, state: str = "active") -> tuple[int, int]:
    item = world.item(world.category(f"Кат {state}"), "Лампа", state=state)
    return item, world.link(item, world.store("Озон"))


def alerts(engine: Engine, at=NOW) -> int:  # type: ignore[no-untyped-def]
    return send_price_alerts(SqlUnitOfWork(engine), at)


def target(engine: Engine, world: World, item: int, raw: str) -> None:
    set_price_target(SqlUnitOfWork(engine), world.user, item, raw)


def test_price_at_or_below_target_sends_one_message_until_price_rises(engine: Engine) -> None:
    world = linked(World(engine))
    item, link = lamp(world)
    world.seen(link, NOW - DAY, 150_000)
    target(engine, world, item, "1 300")

    assert alerts(engine) == 0  # 1 500 ₽ выше порога
    world.seen(link, NOW - timedelta(hours=2), 140_000, card=129_900)
    assert alerts(engine) == 1  # цена по карте 1 299 ₽ — не выше порога
    assert alerts(engine) == 0  # второй раз то же падение не сообщается
    (message,) = claim_messages(SqlUnitOfWork(engine), NOW, 10)
    assert message.chat_id == 700_000_000 + world.user.id
    assert message.text.startswith(f"Цена упала до вашего порога: «Лампа» — {format_rub(129_900)} в «Озон» (порог {format_rub(130_000)}). https://shop.example/")
    assert price_target_view(SqlUnitOfWork(engine), world.user, item).alerted

    world.seen(link, NOW - timedelta(hours=1), 160_000)
    assert alerts(engine) == 0 and not price_target_view(SqlUnitOfWork(engine), world.user, item).alerted
    world.seen(link, NOW - timedelta(minutes=5), 120_000)
    assert alerts(engine, NOW + timedelta(minutes=1)) == 1  # новое падение — новое сообщение


def test_failed_check_keeps_alert_mark_and_new_target_resets_it(engine: Engine) -> None:
    world = linked(World(engine))
    item, link = lamp(world)
    world.seen(link, NOW - DAY, 100_000)
    target(engine, world, item, "1000")
    assert alerts(engine) == 1

    world.seen(link, NOW - timedelta(hours=1), None, status="TIMEOUT")
    world.seen(link, NOW - timedelta(minutes=30), None, availability="out_of_stock")
    assert alerts(engine) == 0 and price_target_view(SqlUnitOfWork(engine), world.user, item).alerted

    target(engine, world, item, "1 200,50")
    view = price_target_view(SqlUnitOfWork(engine), world.user, item)
    assert (view.target_input, view.alerted, view.telegram_linked) == ("1200,50", False, True)


def test_only_linked_users_and_items_in_list(engine: Engine) -> None:
    silent, owner = World(engine), linked(World(engine))
    items = {}
    for world, state in ((silent, "active"), (owner, "archived"), (owner, "purchased")):
        item, link = lamp(world, state)
        world.seen(link, NOW - DAY, 100_000)
        world.one("UPDATE items SET target_price_minor = 200000 WHERE id = :i RETURNING id", i=item)
        items[state] = item

    assert alerts(engine) == 0
    assert not price_target_view(SqlUnitOfWork(engine), silent.user, items["active"]).telegram_linked


def test_clear_bad_and_foreign_targets(engine: Engine) -> None:
    world, stranger = linked(World(engine)), World(engine)
    item, _ = lamp(world)
    target(engine, world, item, "500")
    target(engine, world, item, "  ")
    assert price_target_view(SqlUnitOfWork(engine), world.user, item).target_text is None

    for raw in ("abc", "0", "-5", "10000000001"):
        with pytest.raises(PriceWatcherError) as bad:
            target(engine, world, item, raw)
        assert bad.value.code is ErrorCode.VALIDATION_ERROR
    with pytest.raises(PriceWatcherError) as foreign:
        target(engine, stranger, item, "500")
    assert foreign.value.code is ErrorCode.NOT_FOUND
