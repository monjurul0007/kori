"""fallback categories

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Mirrors kori.categories.defaults; a migration must not import app code that can change later.
FLAG_FALLBACKS = """
UPDATE categories SET is_fallback = true
WHERE id IN (
    SELECT DISTINCT ON (user_id, kind) id
    FROM categories
    WHERE archived_at IS NULL
      AND ((kind = 'expense' AND lower(name) = 'other')
        OR (kind = 'income' AND lower(name) = 'other income'))
    ORDER BY user_id, kind, created_at, id
)
"""

CREATE_MISSING_FALLBACKS = """
INSERT INTO categories (user_id, name, kind, icon, sort_order, is_fallback)
SELECT u.id, d.name, d.kind::category_kind, d.icon, d.sort_order, true
FROM users u
CROSS JOIN (VALUES
    ('Other', 'expense', 'ellipsis', 11),
    ('Other Income', 'income', 'circle-dollar-sign', 15)
) AS d(name, kind, icon, sort_order)
WHERE NOT EXISTS (
    SELECT 1 FROM categories c
    WHERE c.user_id = u.id AND c.kind = d.kind::category_kind AND c.is_fallback
)
"""


def upgrade() -> None:
    op.add_column(
        "categories",
        sa.Column("is_fallback", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.execute(FLAG_FALLBACKS)
    op.execute(CREATE_MISSING_FALLBACKS)
    op.create_index(
        "uq_categories_user_id_kind_fallback",
        "categories",
        ["user_id", "kind"],
        unique=True,
        postgresql_where=sa.text("is_fallback"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_categories_user_id_kind_fallback",
        table_name="categories",
        postgresql_where=sa.text("is_fallback"),
    )
    op.drop_column("categories", "is_fallback")
