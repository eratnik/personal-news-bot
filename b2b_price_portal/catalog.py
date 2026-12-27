"""Catalogue category assignment primitives, independent of the web layer."""
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional


@dataclass(frozen=True)
class CategoryResolution:
    category_id: Optional[int]
    origin: str


def resolve_category(manual_category_id: Optional[int], source_category: str,
                     mappings: Mapping[str, int]) -> CategoryResolution:
    """Explicit catalogue assignment wins over an imported category mapping.

    Unknown categories remain unassigned until a manager maps or assigns them.
    """
    if manual_category_id is not None:
        return CategoryResolution(manual_category_id, 'catalogue')
    key = source_category.strip().casefold()
    category_id = mappings.get(key) if key else None
    return CategoryResolution(category_id, 'mapping' if category_id is not None else 'unassigned')


def bulk_assign_categories(connection, product_ids: Iterable[int], category_id: int) -> int:
    """Assign a category atomically to existing products, or change nothing.

    Schema contract: category(id), product(id, category_id). The connection must
    not have an active transaction; the caller owns schema and authorization.
    """
    ids = list(dict.fromkeys(product_ids))
    if not ids:
        return 0
    if connection.in_transaction:
        raise ValueError('Операция требует отдельной транзакции')
    try:
        connection.execute('BEGIN')
        if connection.execute('SELECT 1 FROM category WHERE id = ?', (category_id,)).fetchone() is None:
            raise ValueError('Категория не найдена')
        # Individual queries avoid SQLite's limit on SQL parameters for large selections.
        for product_id in ids:
            if connection.execute('SELECT 1 FROM product WHERE id = ?', (product_id,)).fetchone() is None:
                raise ValueError('Один или несколько товаров не найдены')
        connection.executemany('UPDATE product SET category_id = ? WHERE id = ?',
                               ((category_id, product_id) for product_id in ids))
        connection.commit()
        return len(ids)
    except Exception:
        connection.rollback()
        raise
