"""Порог цены товара: сообщение в Telegram, когда цена за штуку опустилась до порога или ниже.

- Порог задаёт владелец товара в карточке; пустое поле снимает порог. Цена — та же, что в карточке:
  лучшая участвующая цена за штуку (цена по карте, если есть), подозрительное — по решениям самого пользователя.
- Одно сообщение на одно падение: после отправки товар отмечен `target_alerted`; отметка снимается, когда
  актуальная цена снова выше порога или порог меняют. Сбой проверки и нет в наличии отметку не трогают.
- Проверяет планировщик на каждом обходе, только у пользователей с привязанным Telegram и только товары
  «в списке»; сообщение и отметка — в одной транзакции.
"""

from dataclasses import dataclass
from datetime import datetime

from pricewatch.application.ports import UnitOfWork
from pricewatch.application.price_view import load
from pricewatch.domain.accounts import User
from pricewatch.domain.days import Period
from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.money import format_rub, input_rub, parse_rub

TARGET_KIND = "price_target"
TARGET_FIELD = "target_price"
TARGET_MAX_MINOR = 1_000_000_000_000


@dataclass(frozen=True, slots=True)
class PriceTargetView:
    item_id: int
    target_text: str | None
    target_input: str
    alerted: bool
    telegram_linked: bool


def price_target_view(uow: UnitOfWork, user: User, item_id: int) -> PriceTargetView:
    with uow:
        target = uow.items.price_target(user.id, item_id)
        linked = uow.telegram.is_linked(user.id)
    minor = target.target_minor
    return PriceTargetView(
        item_id, None if minor is None else format_rub(minor), "" if minor is None else input_rub(minor), target.alerted, linked
    )


def set_price_target(uow: UnitOfWork, user: User, item_id: int, raw: str) -> None:
    """Задать порог из введённой суммы («12 990», «12990,50»); пустая строка снимает порог."""
    target = None if not raw.strip() else parse_rub(raw, TARGET_FIELD)
    if target is not None and not 1 <= target <= TARGET_MAX_MINOR:
        raise PriceWatcherError(ErrorCode.VALIDATION_ERROR, {"fields": {TARGET_FIELD: "invalid"}})
    with uow:
        uow.items.set_price_target(user.id, item_id, target)
        uow.commit()


def send_price_alerts(uow: UnitOfWork, now: datetime) -> int:
    """Сообщения о ценах, опустившихся до порога; сколько отправлено в очередь Telegram."""
    sent = 0
    with uow:
        for user in uow.telegram.linked_users():
            targets = {target.item_id: target for target in uow.items.price_targets(user.id)}
            if not targets:
                continue
            priced = load(uow, user.id, Period.DAY, now, now, item_ids=frozenset(targets))
            for row in priced.rows:
                target = targets[row.item.item_id]
                price = row.now
                if not price.participates or price.price_minor is None or target.target_minor is None:
                    continue
                reached = price.price_minor <= target.target_minor
                if reached and not target.alerted:
                    best = price.best
                    store = priced.stores[best.store_id].name if best is not None else None
                    url = uow.tracked_links.address(best.link_id) if best is not None else None
                    payload = {
                        "item_id": target.item_id, "name": target.name, "price_minor": price.price_minor,
                        "target_minor": target.target_minor, "store": store, "url": url,
                    }
                    uow.notifications.notify_telegram(user.id, TARGET_KIND, f"{TARGET_KIND}:{target.item_id}:{now.isoformat()}", payload, now)
                    uow.items.mark_target_alerted(target.item_id, True)
                    sent += 1
                elif not reached and target.alerted:
                    uow.items.mark_target_alerted(target.item_id, False)
        uow.commit()
    return sent
