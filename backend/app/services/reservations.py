import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, List, Optional

from sqlalchemy import text

from app.core.database_pool import db_pool

logger = logging.getLogger(__name__)

CENTS = Decimal("0.01")


class PropertyNotFound(Exception):
    """Raised when a property does not exist for the requesting tenant."""


def to_money(value: Any) -> Decimal:
    """Round a NUMERIC/Decimal amount to cents exactly once, using half-up (financial) rounding."""
    return Decimal(str(value if value is not None else 0)).quantize(CENTS, rounding=ROUND_HALF_UP)


def _build_result(property_id: str, tenant_id: str, row) -> Dict[str, Any]:
    currencies = row.currencies or []
    return {
        "property_id": property_id,
        "tenant_id": tenant_id,
        # Keep money as a string so it survives JSON/Redis without float conversion.
        "total": str(to_money(row.total_revenue)),
        "currency": currencies[0] if len(currencies) == 1 else ("USD" if not currencies else "MIXED"),
        "count": row.reservation_count,
    }


async def _fetch_revenue(property_id: str, tenant_id: str, month: Optional[int], year: Optional[int]) -> Dict[str, Any]:
    await db_pool.initialize()

    # Start from the tenant's own property row: this both scopes the query to the tenant and
    # gives us the property's timezone. Month boundaries are computed in the property's local
    # time (e.g. a check-in at 2024-02-29 23:30 UTC is 1 March 00:30 in Paris -> March revenue).
    date_filter = ""
    params: Dict[str, Any] = {"property_id": property_id, "tenant_id": tenant_id}
    if month is not None and year is not None:
        date_filter = """
            AND r.check_in_date >= (make_timestamp(:year, :month, 1, 0, 0, 0) AT TIME ZONE p.timezone)
            AND r.check_in_date <  ((make_timestamp(:year, :month, 1, 0, 0, 0) + INTERVAL '1 month') AT TIME ZONE p.timezone)
        """
        params.update({"month": month, "year": year})

    query = text(f"""
        SELECT
            p.id AS property_id,
            COALESCE(SUM(r.total_amount), 0) AS total_revenue,
            COUNT(r.id) AS reservation_count,
            ARRAY_REMOVE(ARRAY_AGG(DISTINCT r.currency), NULL) AS currencies
        FROM properties p
        LEFT JOIN reservations r
            ON r.property_id = p.id
           AND r.tenant_id = p.tenant_id
           {date_filter}
        WHERE p.id = :property_id
          AND p.tenant_id = :tenant_id
        GROUP BY p.id
    """)

    async with db_pool.get_session() as session:
        result = await session.execute(query, params)
        row = result.fetchone()

    if row is None:
        raise PropertyNotFound(property_id)

    return _build_result(property_id, tenant_id, row)


async def calculate_monthly_revenue(property_id: str, tenant_id: str, month: int, year: int) -> Dict[str, Any]:
    """
    Calculates revenue for a specific month, using the property's local timezone for the month boundaries.
    """
    if not 1 <= month <= 12:
        raise ValueError("month must be between 1 and 12")
    return await _fetch_revenue(property_id, tenant_id, month, year)


async def calculate_total_revenue(property_id: str, tenant_id: str) -> Dict[str, Any]:
    """
    Aggregates all-time revenue for a tenant's property.

    No mock-data fallback: if the database is unavailable the error propagates, rather than
    serving fabricated figures that are not scoped to the tenant.
    """
    return await _fetch_revenue(property_id, tenant_id, None, None)


async def list_tenant_properties(tenant_id: str) -> List[Dict[str, Any]]:
    """Returns the properties that belong to the given tenant."""
    await db_pool.initialize()
    query = text("""
        SELECT id, name, timezone
        FROM properties
        WHERE tenant_id = :tenant_id
        ORDER BY id
    """)
    async with db_pool.get_session() as session:
        result = await session.execute(query, {"tenant_id": tenant_id})
        return [{"id": r.id, "name": r.name, "timezone": r.timezone} for r in result.fetchall()]
