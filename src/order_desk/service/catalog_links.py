"""Approved accessories and substitutes kept by the order desk (CATALOG_LINKS_FILE).

Most ERPs have no field for "this lid fits this cup" or "this item may replace that one", so
the order desk can keep them itself, in a JSON file:

    {"fits": {"<sku>": ["<sku>", ...]}, "substitutes": {"<sku>": ["<sku>", ...]}}

The file is read and checked at startup. On every catalog sync its lists are merged onto
the products the ERP returned, for each product and list the ERP connector left empty.
"""

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from order_desk.domain import Product

KINDS = ("fits", "substitutes")


@dataclass(frozen=True)
class CatalogLinks:
    fits: dict[str, tuple[str, ...]] = field(default_factory=dict)
    substitutes: dict[str, tuple[str, ...]] = field(default_factory=dict)


def parse_catalog_links(data: object, where: str = "CATALOG_LINKS_FILE") -> CatalogLinks:
    """Raises ValueError with a message that names the problem."""
    if not isinstance(data, dict):
        raise ValueError(f"{where} must hold a JSON object with 'fits' and 'substitutes'")
    unknown = sorted(set(data) - set(KINDS))
    if unknown:
        raise ValueError(f"{where} has unknown keys: {', '.join(unknown)}")
    parsed: dict[str, dict[str, tuple[str, ...]]] = {}
    for kind in KINDS:
        mapping = data.get(kind, {})
        if not isinstance(mapping, dict):
            raise ValueError(f"{where}: '{kind}' must be an object of SKU to a list of SKUs")
        out: dict[str, tuple[str, ...]] = {}
        for sku, linked in mapping.items():
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError(f"{where}: '{kind}' has an empty SKU")
            ok = isinstance(linked, list) and all(isinstance(x, str) and x.strip() for x in linked)
            if not ok:
                raise ValueError(f"{where}: '{kind}' of {sku} must be a list of SKUs")
            clean = tuple(dict.fromkeys(x.strip() for x in linked if x.strip() != sku.strip()))
            out[sku.strip()] = clean
        parsed[kind] = out
    return CatalogLinks(fits=parsed["fits"], substitutes=parsed["substitutes"])


def load_catalog_links(path: str) -> CatalogLinks:
    """Read and check the file. Raises ValueError when it is missing or malformed."""
    file = Path(path)
    if not file.is_file():
        raise ValueError(f"CATALOG_LINKS_FILE {path} does not exist")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"CATALOG_LINKS_FILE {path} is not valid JSON: {exc}") from exc
    return parse_catalog_links(data, f"CATALOG_LINKS_FILE {path}")


def apply_catalog_links(products: list[Product], links: CatalogLinks | None) -> list[Product]:
    """The products with the configured lists filled in where the ERP supplied none."""
    if links is None:
        return products
    out = []
    for product in products:
        changes = {}
        if not product.fits and product.sku in links.fits:
            changes["fits"] = links.fits[product.sku]
        if not product.substitutes and product.sku in links.substitutes:
            changes["substitutes"] = links.substitutes[product.sku]
        out.append(replace(product, **changes) if changes else product)
    return out


def catalog_links_from_settings(settings) -> CatalogLinks | None:
    """The links of CATALOG_LINKS_FILE, or None when it is not set. Raises ConfigError, so
    a bad file stops the app at startup instead of silently blocking accessory lines."""
    from order_desk.auth import ConfigError

    path = settings.catalog_links_file.strip()
    if not path:
        return None
    try:
        return load_catalog_links(path)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
