"""Default categories, as (name, lucide icon). Order becomes `sort_order`."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from kori.categories.models import Category
from kori.common.enums import CategoryKind
from kori.users.models import User

DEFAULT_CATEGORIES: list[tuple[CategoryKind, str, str]] = [
    (CategoryKind.EXPENSE, "Food & Dining", "utensils"),
    (CategoryKind.EXPENSE, "Groceries & Bazar", "shopping-basket"),
    (CategoryKind.EXPENSE, "Transport", "bus"),
    (CategoryKind.EXPENSE, "Rent", "house"),
    (CategoryKind.EXPENSE, "Utilities", "zap"),
    (CategoryKind.EXPENSE, "Mobile & Internet", "smartphone"),
    (CategoryKind.EXPENSE, "Health & Medicine", "heart-pulse"),
    (CategoryKind.EXPENSE, "Shopping", "shopping-bag"),
    (CategoryKind.EXPENSE, "Family & Gifts", "gift"),
    (CategoryKind.EXPENSE, "Education", "graduation-cap"),
    (CategoryKind.EXPENSE, "Entertainment", "clapperboard"),
    (CategoryKind.EXPENSE, "Other", "ellipsis"),
    (CategoryKind.INCOME, "Salary", "banknote"),
    (CategoryKind.INCOME, "Freelance", "laptop"),
    (CategoryKind.INCOME, "Gifts Received", "hand-heart"),
    (CategoryKind.INCOME, "Other Income", "circle-dollar-sign"),
]


# Where a line goes when the user leaves its category to Kori (M3-08).
FALLBACK_NAMES: dict[CategoryKind, str] = {
    CategoryKind.EXPENSE: "Other",
    CategoryKind.INCOME: "Other Income",
}


def _ensure_fallback(db: Session, user: User, kind: CategoryKind) -> bool:
    """Flag the user's fallback for `kind`, creating it if needed. True when a row was created."""
    has_fallback = db.scalar(
        select(Category.id).where(
            Category.user_id == user.id, Category.kind == kind, Category.is_fallback
        )
    )
    if has_fallback is not None:
        return False
    name = FALLBACK_NAMES[kind]
    named = db.scalar(
        select(Category).where(
            Category.user_id == user.id,
            Category.kind == kind,
            func.lower(Category.name) == name.lower(),
            Category.archived_at.is_(None),
        )
    )
    if named is not None:
        named.is_fallback = True
        return False
    order, icon = next(
        (i, icon) for i, (k, n, icon) in enumerate(DEFAULT_CATEGORIES) if (k, n) == (kind, name)
    )
    db.add(
        Category(
            user_id=user.id, name=name, kind=kind, icon=icon, sort_order=order, is_fallback=True
        )
    )
    return True


def seed_categories(db: Session, user: User) -> int:
    """Add the missing defaults and make sure each kind has a fallback.

    Anything the user already has (even archived) is left alone, except that an archived
    fallback name is replaced by a fresh active one, since entries need somewhere to go."""
    existing = {
        (kind, name)
        for kind, name in db.execute(
            select(Category.kind, func.lower(Category.name)).where(Category.user_id == user.id)
        )
    }
    added = 0
    for order, (kind, name, icon) in enumerate(DEFAULT_CATEGORIES):
        if (kind, name.lower()) not in existing:
            db.add(Category(user_id=user.id, name=name, kind=kind, icon=icon, sort_order=order))
            added += 1
    db.flush()
    for kind in FALLBACK_NAMES:
        added += _ensure_fallback(db, user, kind)
    db.flush()
    return added
