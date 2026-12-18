"""White-label brand kit: storage, validation, SVG sanitising and a FastAPI router."""

from order_desk.brand.router import brand_router
from order_desk.brand.store import (
    COLOR_KEYS,
    MAX_LOGO_BYTES,
    BrandError,
    BrandStore,
    render_css,
)

__all__ = [
    "COLOR_KEYS",
    "MAX_LOGO_BYTES",
    "BrandError",
    "BrandStore",
    "brand_router",
    "render_css",
]
