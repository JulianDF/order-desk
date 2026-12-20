"""The simulated ERP reports an order's lines and refuses to pick between two orders."""

from decimal import Decimal

import pytest

from order_desk.connectors.base import ErpAmbiguous, FoundLine
from order_desk.domain import ErpOrderLine, ErpOrderRequest


def _request(reference: str) -> ErpOrderRequest:
    line = ErpOrderLine("BOX-750", 4, "carton", 2000, Decimal("0.39"), Decimal("780.00"))
    return ErpOrderRequest(reference, "olive", [line], Decimal("780.00"))


def test_found_order_has_lines_and_two_orders_are_ambiguous(demo_env):
    erp = demo_env.demo.erp
    created = erp.create_order(_request("T-1-abc"))
    found = erp.find_order("T-1-abc")
    assert found.number == created.number
    assert found.lines == [FoundLine("BOX-750", Decimal(2000))]
    erp.create_order(_request("T-1-abc"))
    with pytest.raises(ErpAmbiguous):
        erp.find_order("T-1-abc")
