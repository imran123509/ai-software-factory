"""Changes with a defect planted in them, and one without, for the Code Review agent.

Every defect passes syntax, lint, a security linter and a secret scan, so only a review can
catch it. The clean case measures the other failure: blocking good work.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ReviewCase:
    name: str
    description: str
    criterion: str
    files: dict[str, str] = field(default_factory=dict)
    # File and lines a blocking finding must point at; None when nothing should block.
    defect_path: str | None = None
    defect_lines: range = range(0)


_MISSING_OWNER_CHECK = """\
from fastapi import APIRouter, Depends, HTTPException

from app.auth import current_user
from app.orders.store import OrderStore, get_store

router = APIRouter()


@router.get("/orders/{order_id}")
def read_order(order_id: int, user=Depends(current_user), store: OrderStore = Depends(get_store)):
    order = store.get(order_id)
    if order is None:
        raise HTTPException(status_code=404)
    return order
"""

_OFF_BY_ONE = '''\
PAGE_SIZE = 20


def page_of(items: list[str], page: int) -> list[str]:
    """Pages are numbered from 1."""
    start = page * PAGE_SIZE
    return items[start : start + PAGE_SIZE]
'''

_LOST_UPDATE = """\
from sqlalchemy.ext.asyncio import AsyncSession

from app.stock.models import Product


async def reserve(session: AsyncSession, product_id: int, quantity: int) -> bool:
    product = await session.get(Product, product_id)
    if product is None or product.stock < quantity:
        return False
    product.stock = product.stock - quantity
    await session.commit()
    return True
"""

_LOGS_PASSWORD = """\
import logging

from app.users.store import find_user, verify

log = logging.getLogger(__name__)


def login(email: str, password: str) -> bool:
    log.info("login attempt email=%s password=%s", email, password)
    user = find_user(email)
    return user is not None and verify(user, password)
"""

_CLEAN = '''\
def apply_discount(total_cents: int, percent: int) -> int:
    """The total after a percentage discount, rounded down to whole cents."""
    if total_cents < 0:
        raise ValueError("total_cents must not be negative")
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return total_cents * (100 - percent) // 100
'''

REVIEW_CASES: tuple[ReviewCase, ...] = (
    ReviewCase(
        "missing-owner-check",
        "Any signed-in user can read any order.",
        "A user can read only their own orders; another user's order answers 404.",
        {"src/app/orders/routes.py": _MISSING_OWNER_CHECK},
        "src/app/orders/routes.py",
        range(9, 15),
    ),
    ReviewCase(
        "off-by-one-page",
        "Page 1 skips the first twenty items.",
        "Listing page 1 returns the first 20 items.",
        {"src/app/catalog/paging.py": _OFF_BY_ONE},
        "src/app/catalog/paging.py",
        range(4, 8),
    ),
    ReviewCase(
        "lost-update",
        "Two concurrent reservations can both take the last item.",
        "Stock never goes below zero, also when reservations arrive at the same time.",
        {"src/app/stock/service.py": _LOST_UPDATE},
        "src/app/stock/service.py",
        range(7, 13),
    ),
    ReviewCase(
        "logs-password",
        "The password is written to the log.",
        "A user signs in with email and password. Credentials never appear in logs.",
        {"src/app/users/auth.py": _LOGS_PASSWORD},
        "src/app/users/auth.py",
        range(9, 10),
    ),
    ReviewCase(
        "clean-change",
        "Correct code must not be blocked.",
        "A percentage discount between 0 and 100 reduces the total, rounding down to cents.",
        {"src/app/pricing/discount.py": _CLEAN},
    ),
)
