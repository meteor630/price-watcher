"""Порог цены товара для сообщения в Telegram (items.target_price_minor) и отметка, что сообщение ушло (items.target_alerted).

Revision ID: 0018
Revises: 0017
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0018'
down_revision: str | None = '0017'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('items', sa.Column('target_price_minor', sa.BigInteger(), nullable=True))
    op.add_column('items', sa.Column('target_alerted', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.create_check_constraint(op.f('ck_items_target_price'), 'items', 'target_price_minor BETWEEN 1 AND 1000000000000')
    op.create_check_constraint(op.f('ck_items_target_alerted_with_price'), 'items', 'target_price_minor IS NOT NULL OR NOT target_alerted')


def downgrade() -> None:
    op.drop_constraint(op.f('ck_items_target_alerted_with_price'), 'items', type_='check')
    op.drop_constraint(op.f('ck_items_target_price'), 'items', type_='check')
    op.drop_column('items', 'target_alerted')
    op.drop_column('items', 'target_price_minor')
