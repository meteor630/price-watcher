"""Репозитории списка покупок на PostgreSQL. Правила — в pricewatch.application.ports.

Операции, меняющие состав списка (создание, удаление, восстановление, перестановка,
смена группы), сначала поднимают версию родителя. Это блокирует строку родителя:
параллельные изменения одного списка идут по очереди, позиции не дублируются,
а клиент с устаревшим списком получает VERSION_CONFLICT.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, Row, Select, Table, Update, bindparam, delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError

from pricewatch.application.ports import UNCHANGED, ItemChanges, NewItem, PriceTarget, PurgedCounts
from pricewatch.domain.errors import ErrorCode, PriceWatcherError
from pricewatch.domain.names import (
    CATEGORY_NAME_MAX,
    GROUP_NAME_MAX,
    ITEM_FULL_NAME_MAX,
    ITEM_NAME_MAX,
    check_quantity,
    clean_name,
    name_key,
)
from pricewatch.domain.purchases import change_state
from pricewatch.domain.shopping import Category, Group, Item, ItemState, Purchase
from pricewatch.persistence.models import (
    CATEGORY_NAME_INDEX,
    GROUP_NAME_INDEX,
    CategoryRow,
    GroupRow,
    ItemLinkRow,
    ItemRow,
    UserRow,
)

users: Table = UserRow.__table__
categories: Table = CategoryRow.__table__
groups: Table = GroupRow.__table__
items: Table = ItemRow.__table__
item_links: Table = ItemLinkRow.__table__


@dataclass(frozen=True, slots=True)
class OrderState:
    """Актуальный порядок для ответа VERSION_CONFLICT при перестановке."""

    ids: list[int]
    version: int


def _not_found() -> PriceWatcherError:
    return PriceWatcherError(ErrorCode.NOT_FOUND)


def _conflict(current: object) -> PriceWatcherError:
    return PriceWatcherError(ErrorCode.VERSION_CONFLICT, {"current": current})


def _wrong_ids() -> PriceWatcherError:
    return PriceWatcherError(ErrorCode.VALIDATION_ERROR, {"fields": {"ids": "must_list_all_records_once"}})


@contextmanager
def _unique_name(connection: Connection, index_name: str) -> Iterator[None]:
    """Нарушение уникальности имени — NAME_TAKEN; транзакция остаётся рабочей благодаря точке сохранения."""
    try:
        with connection.begin_nested():
            yield
    except IntegrityError as error:
        diagnostics = getattr(error.orig, "diag", None)
        if getattr(diagnostics, "constraint_name", None) == index_name:
            raise PriceWatcherError(ErrorCode.NAME_TAKEN) from error
        raise


def _check_order(ids: Sequence[int], active_ids: list[int]) -> None:
    if len(ids) != len(set(ids)) or set(ids) != set(active_ids):
        raise _wrong_ids()


def _set_positions(connection: Connection, table: Table, ids: Sequence[int]) -> None:
    connection.execute(
        update(table)
        .where(table.c.id == bindparam("row_id"))
        .values(position=bindparam("new_position"), updated_at=func.now()),
        [{"row_id": row_id, "new_position": position} for position, row_id in enumerate(ids)],
    )


def _to_category(row: Row) -> Category:
    return Category(id=row.id, user_id=row.user_id, name=row.name, position=row.position, version=row.version)


def _to_group(row: Row) -> Group:
    return Group(
        id=row.id,
        user_id=row.user_id,
        category_id=row.category_id,
        name=row.name,
        position=row.position,
        version=row.version,
    )


def _to_item(row: Row) -> Item:
    return Item(
        id=row.id,
        user_id=row.user_id,
        category_id=row.category_id,
        group_id=row.group_id,
        name=row.name,
        full_name=row.full_name,
        quantity=row.quantity,
        in_total=row.in_total,
        position=row.position,
        version=row.version,
        state=ItemState(row.state),
        created_at=row.created_at,
        purchase=None if row.purchase_price_minor is None else Purchase(
            purchased_at=row.purchased_at, price_minor=row.purchase_price_minor, quantity=row.purchase_quantity, store_id=row.purchase_store_id
        ),
        archived_at=row.archived_at,
    )


class _Parents:
    """Блокировка родителя через подъём его версии."""

    def __init__(self, connection: Connection) -> None:
        self.connection = connection

    def bump_category_order(self, user_id: int, expected: int | None = None) -> int | None:
        query = update(users).where(users.c.id == user_id)
        if expected is not None:
            query = query.where(users.c.categories_order_version == expected)
        query = query.values(categories_order_version=users.c.categories_order_version + 1)
        return self.connection.execute(query.returning(users.c.categories_order_version)).scalar_one_or_none()

    def bump(self, table: Table, user_id: int, row_id: int, expected: int | None = None) -> int | None:
        query = update(table).where(table.c.id == row_id, table.c.user_id == user_id, table.c.deleted_at.is_(None))
        if expected is not None:
            query = query.where(table.c.version == expected)
        query = query.values(version=table.c.version + 1, updated_at=func.now())
        return self.connection.execute(query.returning(table.c.version)).scalar_one_or_none()

    def bump_item_parent(self, user_id: int, category_id: int, group_id: int | None) -> None:
        bumped = (
            self.bump(groups, user_id, group_id) if group_id is not None else self.bump(categories, user_id, category_id)
        )
        if bumped is None:
            raise _not_found()


class SqlCategoryRepository:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.parents = _Parents(connection)

    def _active(self, user_id: int) -> Select:
        return select(categories).where(categories.c.user_id == user_id, categories.c.deleted_at.is_(None))

    def list_active(self, user_id: int) -> list[Category]:
        rows = self.connection.execute(self._active(user_id).order_by(categories.c.position, categories.c.id))
        return [_to_category(row) for row in rows]

    def get(self, user_id: int, category_id: int) -> Category:
        row = self.connection.execute(self._active(user_id).where(categories.c.id == category_id)).one_or_none()
        if row is None:
            raise _not_found()
        return _to_category(row)

    def create(self, user_id: int, name: str) -> Category:
        clean = clean_name(name, field="name", max_length=CATEGORY_NAME_MAX)
        if self.parents.bump_category_order(user_id) is None:
            raise _not_found()
        with _unique_name(self.connection, CATEGORY_NAME_INDEX):
            row = self.connection.execute(
                categories.insert()
                .values(user_id=user_id, name=clean, name_normalized=name_key(clean), position=self._next_position(user_id))
                .returning(categories)
            ).one()
        return _to_category(row)

    def rename(self, user_id: int, category_id: int, name: str, version: int) -> Category:
        clean = clean_name(name, field="name", max_length=CATEGORY_NAME_MAX)
        with _unique_name(self.connection, CATEGORY_NAME_INDEX):
            row = self.connection.execute(
                self._versioned(user_id, category_id, version)
                .values(name=clean, name_normalized=name_key(clean), version=categories.c.version + 1, updated_at=func.now())
                .returning(categories)
            ).one_or_none()
        if row is None:
            raise _conflict(self.get(user_id, category_id))
        return _to_category(row)

    def delete(self, user_id: int, category_id: int, version: int) -> None:
        self.get(user_id, category_id)
        self.parents.bump_category_order(user_id)
        deleted = self.connection.execute(
            self._versioned(user_id, category_id, version)
            .values(deleted_at=func.now(), version=categories.c.version + 1, updated_at=func.now())
            .returning(categories.c.id)
        ).one_or_none()
        if deleted is None:
            raise _conflict(self.get(user_id, category_id))

    def restore(self, user_id: int, category_id: int) -> Category:
        if self.parents.bump_category_order(user_id) is None:
            raise _not_found()
        with _unique_name(self.connection, CATEGORY_NAME_INDEX):
            row = self.connection.execute(
                update(categories)
                .where(
                    categories.c.id == category_id,
                    categories.c.user_id == user_id,
                    categories.c.deleted_at.is_not(None),
                )
                .values(
                    deleted_at=None,
                    position=self._next_position(user_id),
                    version=categories.c.version + 1,
                    updated_at=func.now(),
                )
                .returning(categories)
            ).one_or_none()
        if row is None:
            raise _not_found()
        return _to_category(row)

    def order_version(self, user_id: int) -> int:
        version = self.connection.execute(
            select(users.c.categories_order_version).where(users.c.id == user_id)
        ).scalar_one_or_none()
        if version is None:
            raise _not_found()
        return int(version)

    def reorder(self, user_id: int, ids: Sequence[int], order_version: int) -> int:
        new_version = self.parents.bump_category_order(user_id, expected=order_version)
        if new_version is None:
            current = OrderState([c.id for c in self.list_active(user_id)], self.order_version(user_id))
            raise _conflict(current)
        _check_order(ids, [c.id for c in self.list_active(user_id)])
        _set_positions(self.connection, categories, ids)
        return new_version

    def _versioned(self, user_id: int, category_id: int, version: int) -> Update:
        return update(categories).where(
            categories.c.id == category_id,
            categories.c.user_id == user_id,
            categories.c.deleted_at.is_(None),
            categories.c.version == version,
        )

    def _next_position(self, user_id: int) -> object:
        return (
            select(func.coalesce(func.max(categories.c.position) + 1, 0))
            .where(categories.c.user_id == user_id, categories.c.deleted_at.is_(None))
            .scalar_subquery()
        )


class SqlGroupRepository:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.parents = _Parents(connection)

    def _active(self, user_id: int) -> Select:
        return select(groups).where(groups.c.user_id == user_id, groups.c.deleted_at.is_(None))

    def list_in_category(self, user_id: int, category_id: int) -> list[Group]:
        SqlCategoryRepository(self.connection).get(user_id, category_id)
        rows = self.connection.execute(
            self._active(user_id).where(groups.c.category_id == category_id).order_by(groups.c.position, groups.c.id)
        )
        return [_to_group(row) for row in rows]

    def get(self, user_id: int, group_id: int) -> Group:
        row = self.connection.execute(self._active(user_id).where(groups.c.id == group_id)).one_or_none()
        if row is None:
            raise _not_found()
        return _to_group(row)

    def create(self, user_id: int, category_id: int, name: str) -> Group:
        clean = clean_name(name, field="name", max_length=GROUP_NAME_MAX)
        if self.parents.bump(categories, user_id, category_id) is None:
            raise _not_found()
        with _unique_name(self.connection, GROUP_NAME_INDEX):
            row = self.connection.execute(
                groups.insert()
                .values(
                    user_id=user_id,
                    category_id=category_id,
                    name=clean,
                    name_normalized=name_key(clean),
                    position=self._next_position(category_id),
                )
                .returning(groups)
            ).one()
        return _to_group(row)

    def rename(self, user_id: int, group_id: int, name: str, version: int) -> Group:
        clean = clean_name(name, field="name", max_length=GROUP_NAME_MAX)
        with _unique_name(self.connection, GROUP_NAME_INDEX):
            row = self.connection.execute(
                self._versioned(user_id, group_id, version)
                .values(name=clean, name_normalized=name_key(clean), version=groups.c.version + 1, updated_at=func.now())
                .returning(groups)
            ).one_or_none()
        if row is None:
            raise _conflict(self.get(user_id, group_id))
        return _to_group(row)

    def delete(self, user_id: int, group_id: int, version: int) -> None:
        group = self.get(user_id, group_id)
        self.parents.bump(categories, user_id, group.category_id)
        deleted = self.connection.execute(
            self._versioned(user_id, group_id, version)
            .values(deleted_at=func.now(), version=groups.c.version + 1, updated_at=func.now())
            .returning(groups.c.id)
        ).one_or_none()
        if deleted is None:
            raise _conflict(self.get(user_id, group_id))

    def restore(self, user_id: int, group_id: int) -> Group:
        category_id = self.connection.execute(
            select(groups.c.category_id).where(
                groups.c.id == group_id, groups.c.user_id == user_id, groups.c.deleted_at.is_not(None)
            )
        ).scalar_one_or_none()
        if category_id is None or self.parents.bump(categories, user_id, category_id) is None:
            raise _not_found()
        with _unique_name(self.connection, GROUP_NAME_INDEX):
            row = self.connection.execute(
                update(groups)
                .where(groups.c.id == group_id, groups.c.user_id == user_id, groups.c.deleted_at.is_not(None))
                .values(
                    deleted_at=None,
                    position=self._next_position(category_id),
                    version=groups.c.version + 1,
                    updated_at=func.now(),
                )
                .returning(groups)
            ).one_or_none()
        if row is None:
            raise _not_found()
        return _to_group(row)

    def reorder(self, user_id: int, category_id: int, ids: Sequence[int], category_version: int) -> int:
        new_version = self.parents.bump(categories, user_id, category_id, expected=category_version)
        if new_version is None:
            raise _conflict(SqlCategoryRepository(self.connection).get(user_id, category_id))
        _check_order(ids, [g.id for g in self.list_in_category(user_id, category_id)])
        _set_positions(self.connection, groups, ids)
        return new_version

    def _versioned(self, user_id: int, group_id: int, version: int) -> Update:
        return update(groups).where(
            groups.c.id == group_id,
            groups.c.user_id == user_id,
            groups.c.deleted_at.is_(None),
            groups.c.version == version,
        )

    def _next_position(self, category_id: int) -> object:
        return (
            select(func.coalesce(func.max(groups.c.position) + 1, 0))
            .where(groups.c.category_id == category_id, groups.c.deleted_at.is_(None))
            .scalar_subquery()
        )


class SqlItemRepository:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.parents = _Parents(connection)

    def _active(self, user_id: int) -> Select:
        return select(items).where(items.c.user_id == user_id, items.c.deleted_at.is_(None))

    def list_in_category(self, user_id: int, category_id: int) -> list[Item]:
        SqlCategoryRepository(self.connection).get(user_id, category_id)
        rows = self.connection.execute(
            self._active(user_id)
            .where(items.c.category_id == category_id)
            .order_by(items.c.group_id.nulls_first(), items.c.position, items.c.id)
        )
        return [_to_item(row) for row in rows]

    def get(self, user_id: int, item_id: int) -> Item:
        row = self.connection.execute(self._active(user_id).where(items.c.id == item_id)).one_or_none()
        if row is None:
            raise _not_found()
        return _to_item(row)

    def create(self, user_id: int, new: NewItem) -> Item:
        name = clean_name(new.name, field="name", max_length=ITEM_NAME_MAX)
        full_name = self._full_name(new.full_name)
        quantity = check_quantity(new.quantity)
        SqlCategoryRepository(self.connection).get(user_id, new.category_id)
        if new.group_id is not None:
            self._check_group(user_id, new.category_id, new.group_id)
        self.parents.bump_item_parent(user_id, new.category_id, new.group_id)
        row = self.connection.execute(
            items.insert()
            .values(
                user_id=user_id,
                category_id=new.category_id,
                group_id=new.group_id,
                name=name,
                full_name=full_name,
                quantity=quantity,
                in_total=bool(new.in_total),
                position=self._next_position(new.category_id, new.group_id),
            )
            .returning(items)
        ).one()
        return _to_item(row)

    def update(self, user_id: int, item_id: int, version: int, changes: ItemChanges) -> Item:
        current = self.get(user_id, item_id)
        if current.version != version:
            raise _conflict(current)
        values: dict[str, object] = {}
        if changes.name is not UNCHANGED:
            values["name"] = clean_name(changes.name, field="name", max_length=ITEM_NAME_MAX)
        if changes.full_name is not UNCHANGED:
            values["full_name"] = self._full_name(changes.full_name)
        if changes.quantity is not UNCHANGED:
            values["quantity"] = check_quantity(changes.quantity)
        if changes.in_total is not UNCHANGED:
            values["in_total"] = bool(changes.in_total)
        if changes.include_stale is not UNCHANGED:
            values["include_stale"] = bool(changes.include_stale)
        if changes.category_id is not UNCHANGED and changes.category_id != current.category_id:
            target_group = None if changes.group_id is UNCHANGED else changes.group_id
            SqlCategoryRepository(self.connection).get(user_id, changes.category_id)
            if target_group is not None:
                self._check_group(user_id, changes.category_id, target_group)
            # Старый и новый родитель — в одном порядке: встречные переносы не ждут друг друга по кругу.
            parents = sorted({(current.category_id, current.group_id), (changes.category_id, target_group)},
                             key=lambda pair: (0, pair[1]) if pair[1] is not None else (1, pair[0]))
            for category_id, group_id in parents:
                self.parents.bump_item_parent(user_id, category_id, group_id)
            values["category_id"] = changes.category_id
            values["group_id"] = target_group
            values["position"] = self._next_position(changes.category_id, target_group)
        elif changes.group_id is not UNCHANGED and changes.group_id != current.group_id:
            if changes.group_id is not None:
                self._check_group(user_id, current.category_id, changes.group_id)
            self._bump_both_parents(user_id, current, changes.group_id)
            values["group_id"] = changes.group_id
            values["position"] = self._next_position(current.category_id, changes.group_id)
        row = self.connection.execute(
            update(items)
            .where(
                items.c.id == item_id,
                items.c.user_id == user_id,
                items.c.deleted_at.is_(None),
                items.c.version == version,
            )
            .values(**values, version=items.c.version + 1, updated_at=func.now())
            .returning(items)
        ).one_or_none()
        if row is None:
            raise _conflict(self.get(user_id, item_id))
        return _to_item(row)

    def move_category_items(self, user_id: int, category_id: int, target_category_id: int) -> int:
        SqlCategoryRepository(self.connection).get(user_id, target_category_id)
        self.parents.bump_item_parent(user_id, target_category_id, None)
        rows = self.connection.execute(
            select(items.c.id)
            .select_from(items.outerjoin(groups, groups.c.id == items.c.group_id))
            .where(items.c.user_id == user_id, items.c.category_id == category_id, items.c.deleted_at.is_(None))
            .order_by(groups.c.position.nulls_first(), items.c.position, items.c.id)
        ).scalars().all()
        return self._append(user_id, list(rows), target_category_id)

    def ungroup_items(self, user_id: int, group_id: int) -> int:
        group = SqlGroupRepository(self.connection).get(user_id, group_id)
        self.parents.bump_item_parent(user_id, group.category_id, None)
        rows = self.connection.execute(
            select(items.c.id)
            .where(items.c.user_id == user_id, items.c.group_id == group_id, items.c.deleted_at.is_(None))
            .order_by(items.c.position, items.c.id)
        ).scalars().all()
        return self._append(user_id, list(rows), group.category_id)

    def _append(self, user_id: int, ids: list[int], category_id: int) -> int:
        """Товары — в конец «без группы» категории, в прежнем порядке."""
        start = self.connection.execute(select(self._next_position(category_id, None))).scalar_one()
        for offset, item_id in enumerate(ids):
            self.connection.execute(
                update(items)
                .where(items.c.id == item_id, items.c.user_id == user_id)
                .values(category_id=category_id, group_id=None, position=start + offset, version=items.c.version + 1, updated_at=func.now())
            )
        return len(ids)

    def delete(self, user_id: int, item_id: int, version: int) -> None:
        current = self.get(user_id, item_id)
        self.parents.bump_item_parent(user_id, current.category_id, current.group_id)
        deleted = self.connection.execute(
            update(items)
            .where(
                items.c.id == item_id,
                items.c.user_id == user_id,
                items.c.deleted_at.is_(None),
                items.c.version == version,
            )
            .values(deleted_at=func.now(), version=items.c.version + 1, updated_at=func.now())
            .returning(items.c.id)
        ).one_or_none()
        if deleted is None:
            raise _conflict(self.get(user_id, item_id))

    def restore(self, user_id: int, item_id: int) -> Item:
        row = self.connection.execute(
            select(items.c.category_id, items.c.group_id).where(
                items.c.id == item_id, items.c.user_id == user_id, items.c.deleted_at.is_not(None)
            )
        ).one_or_none()
        if row is None:
            raise _not_found()
        SqlCategoryRepository(self.connection).get(user_id, row.category_id)
        self.parents.bump_item_parent(user_id, row.category_id, row.group_id)
        restored = self.connection.execute(
            update(items)
            .where(items.c.id == item_id, items.c.user_id == user_id, items.c.deleted_at.is_not(None))
            .values(
                deleted_at=None,
                position=self._next_position(row.category_id, row.group_id),
                version=items.c.version + 1,
                updated_at=func.now(),
            )
            .returning(items)
        ).one()
        return _to_item(restored)

    def purchase(self, user_id: int, item_id: int, version: int, purchase: Purchase, baseline_minor: int | None) -> Item:
        return self._change_state(user_id, item_id, version, ItemState.PURCHASED, {
            "purchased_at": purchase.purchased_at,
            "purchase_price_minor": purchase.price_minor,
            "purchase_quantity": purchase.quantity,
            "purchase_store_id": purchase.store_id,
            "purchase_baseline_minor": baseline_minor,
        })

    def archive(self, user_id: int, item_id: int, version: int, now: datetime) -> Item:
        return self._change_state(user_id, item_id, version, ItemState.ARCHIVED, {"archived_at": now})

    def return_to_list(self, user_id: int, item_id: int, version: int) -> Item:
        return self._change_state(user_id, item_id, version, ItemState.ACTIVE, {
            "purchased_at": None,
            "purchase_price_minor": None,
            "purchase_quantity": None,
            "purchase_store_id": None,
            "purchase_baseline_minor": None,
            "archived_at": None,
        })

    def price_target(self, user_id: int, item_id: int) -> PriceTarget:
        row = self.connection.execute(
            select(items.c.id, items.c.name, items.c.target_price_minor, items.c.target_alerted)
            .where(items.c.id == item_id, items.c.user_id == user_id, items.c.deleted_at.is_(None))
        ).one_or_none()
        if row is None:
            raise _not_found()
        return PriceTarget(row.id, row.name, row.target_price_minor, row.target_alerted)

    def set_price_target(self, user_id: int, item_id: int, target_minor: int | None) -> None:
        # Порог — не состав списка: версия товара не поднимается, чтобы открытые формы товара не получили конфликт.
        changed = self.connection.execute(
            update(items)
            .where(items.c.id == item_id, items.c.user_id == user_id, items.c.deleted_at.is_(None))
            .values(target_price_minor=target_minor, target_alerted=False, updated_at=func.now())
        ).rowcount
        if changed == 0:
            raise _not_found()

    def price_targets(self, user_id: int) -> list[PriceTarget]:
        rows = self.connection.execute(
            select(items.c.id, items.c.name, items.c.target_price_minor, items.c.target_alerted)
            .where(items.c.user_id == user_id, items.c.deleted_at.is_(None), items.c.state == ItemState.ACTIVE.value,
                   items.c.target_price_minor.is_not(None))
            .order_by(items.c.id)
        )
        return [PriceTarget(row.id, row.name, row.target_price_minor, row.target_alerted) for row in rows]

    def mark_target_alerted(self, item_id: int, alerted: bool) -> None:
        self.connection.execute(
            update(items).where(items.c.id == item_id, items.c.target_price_minor.is_not(None)).values(target_alerted=alerted)
        )

    def _change_state(self, user_id: int, item_id: int, version: int, target: ItemState, values: dict[str, object]) -> Item:
        """Переход по правилам domain.purchases; состав «в списке» родителя меняется — его версия поднимается."""
        current = self.get(user_id, item_id)
        if current.version != version:
            raise _conflict(current)
        change_state(current.state, target)
        self.parents.bump_item_parent(user_id, current.category_id, current.group_id)
        row = self.connection.execute(
            update(items)
            .where(items.c.id == item_id, items.c.user_id == user_id, items.c.deleted_at.is_(None), items.c.version == version)
            .values(**values, state=target.value, version=items.c.version + 1, updated_at=func.now())
            .returning(items)
        ).one_or_none()
        if row is None:
            raise _conflict(self.get(user_id, item_id))
        return _to_item(row)

    def reorder(
        self, user_id: int, category_id: int, group_id: int | None, ids: Sequence[int], parent_version: int
    ) -> int:
        if group_id is None:
            new_version = self.parents.bump(categories, user_id, category_id, expected=parent_version)
            if new_version is None:
                raise _conflict(SqlCategoryRepository(self.connection).get(user_id, category_id))
        else:
            self._check_group(user_id, category_id, group_id)
            new_version = self.parents.bump(groups, user_id, group_id, expected=parent_version)
            if new_version is None:
                raise _conflict(SqlGroupRepository(self.connection).get(user_id, group_id))
        # Порядок задаётся для товаров «в списке»: купленные и архивные в настройках не видны.
        members = [item.id for item in self.list_in_category(user_id, category_id) if item.group_id == group_id and item.state is ItemState.ACTIVE]
        _check_order(ids, members)
        _set_positions(self.connection, items, ids)
        return new_version

    def _check_group(self, user_id: int, category_id: int, group_id: int) -> None:
        group = SqlGroupRepository(self.connection).get(user_id, group_id)
        if group.category_id != category_id:
            raise PriceWatcherError(ErrorCode.VALIDATION_ERROR, {"fields": {"group_id": "other_category"}})

    def _bump_both_parents(self, user_id: int, current: Item, new_group_id: int | None) -> None:
        # Старый и новый родитель блокируются в одном порядке, чтобы два встречных переноса не взаимоблокировались.
        parents = sorted({current.group_id, new_group_id}, key=lambda g: -1 if g is None else g)
        for group_id in parents:
            self.parents.bump_item_parent(user_id, current.category_id, group_id)

    @staticmethod
    def _full_name(value: str | None) -> str | None:
        return None if value is None else clean_name(value, field="full_name", max_length=ITEM_FULL_NAME_MAX)

    def _next_position(self, category_id: int, group_id: int | None) -> object:
        return (
            select(func.coalesce(func.max(items.c.position) + 1, 0))
            .where(
                items.c.category_id == category_id,
                items.c.group_id.is_not_distinct_from(group_id),
                items.c.deleted_at.is_(None),
            )
            .scalar_subquery()
        )


class SqlPersonalDataRepository:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection

    def blocked_owners(self, blocked_before: datetime) -> list[int]:
        has_data = (
            exists().where(categories.c.user_id == users.c.id, categories.c.deleted_at.is_(None))
            | exists().where(groups.c.user_id == users.c.id, groups.c.deleted_at.is_(None))
            | exists().where(items.c.user_id == users.c.id, items.c.deleted_at.is_(None))
        )
        return list(
            self.connection.execute(
                select(users.c.id)
                .where(users.c.disabled_at.is_not(None), users.c.disabled_at <= blocked_before, has_data)
                .order_by(users.c.id)
                # Пока администратор меняет пользователя (например, разблокирует), его данные не трогаются.
                .with_for_update(skip_locked=True, of=users)
            ).scalars()
        )

    def soft_delete_all(self, user_id: int, now: datetime) -> None:
        for table in (items, groups, categories):
            self.connection.execute(
                update(table)
                .where(table.c.user_id == user_id, table.c.deleted_at.is_(None))
                .values(deleted_at=now, version=table.c.version + 1, updated_at=now)
            )
        self.connection.execute(
            update(users).where(users.c.id == user_id).values(categories_order_version=users.c.categories_order_version + 1)
        )

    def restore_deleted_at(self, user_id: int, deleted_at: datetime) -> int:
        restored = 0
        for table in (categories, groups, items):
            restored += self.connection.execute(
                update(table)
                .where(table.c.user_id == user_id, table.c.deleted_at == deleted_at)
                .values(deleted_at=None, version=table.c.version + 1, updated_at=func.now())
            ).rowcount
        if restored:
            self.connection.execute(
                update(users).where(users.c.id == user_id).values(categories_order_version=users.c.categories_order_version + 1)
            )
        return restored

    def purge_deleted(self, deleted_before: datetime) -> PurgedCounts:
        # Удалённая категория или группа прячет всё содержимое — стирается вместе с ним.
        doomed_categories = select(categories.c.id).where(categories.c.deleted_at <= deleted_before)
        doomed_groups = select(groups.c.id).where((groups.c.deleted_at <= deleted_before) | groups.c.category_id.in_(doomed_categories))
        doomed_items = select(items.c.id).where(
            (items.c.deleted_at <= deleted_before) | items.c.group_id.in_(doomed_groups) | items.c.category_id.in_(doomed_categories)
        )
        category_ids = list(self.connection.execute(doomed_categories.with_for_update()).scalars())
        group_ids = list(self.connection.execute(doomed_groups.with_for_update()).scalars())
        item_ids = list(self.connection.execute(doomed_items.with_for_update()).scalars())
        # Привязки ссылок к товарам уходят с товарами; сами ссылки каталога и их история цен — общие.
        if item_ids:
            self.connection.execute(delete(item_links).where(item_links.c.item_id.in_(item_ids)))
            self.connection.execute(delete(items).where(items.c.id.in_(item_ids)))
        if group_ids:
            self.connection.execute(delete(groups).where(groups.c.id.in_(group_ids)))
        if category_ids:
            self.connection.execute(delete(categories).where(categories.c.id.in_(category_ids)))
        return PurgedCounts(len(category_ids), len(group_ids), len(item_ids))
