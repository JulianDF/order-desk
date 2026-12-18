from decimal import Decimal

import httpx
import pytest

from order_desk.connectors.base import ErpRejected, ErpUnavailable
from order_desk.connectors.priority import PriorityClient, PriorityConnector
from order_desk.domain import BASE_UNIT, ErpOrderLine, ErpOrderRequest

from .fake_priority import FakePriority

BASE_URL = "https://erp.example.test/odata/Priority/tabula.ini/company"


@pytest.fixture
def erp() -> FakePriority:
    fake = FakePriority()
    tiers = [("Base", 10, 1), ("Wholesale", 8, 1), ("Wholesale", 7, 100)]
    fake.add_part("P-1", "Part one", unit="ea", sell_unit="box", conv=12, family="Group A",
                  base_price=10, lists=tiers)  # fmt: skip
    fake.add_part("P-2", "Part two", unit="ea", base_price=5, lists=[("Base", 5, 1)])
    fake.add_part("P-3", "Part three", unit="ea", base_price=0)
    fake.add_part("R-9", "Raw item", type_="R", base_price=1)
    fake.add_balance("P-1", 100, "Main")
    fake.add_balance("P-1", 20, "Overflow")
    fake.add_balance("P-2", -4, "Main")
    fake.add_customer(
        "C1", "Customer One", phone="03-555 0100", email="one@example.test",
        lists=[("Wholesale", 1)], address="1 Example Street",
        people=[{"NAME": "Dana", "CELLPHONE": "0501234567", "PHONE": 5456778917,
                 "EMAIL": "dana@example.test", "INACTIVE": None},
                {"NAME": "Gone", "CELLPHONE": "0509999999", "INACTIVE": "Y"}],
    )  # fmt: skip
    fake.add_customer("C2", "Customer Two")
    fake.add_customer("C3", "Closed", inactive="Y")
    return fake


def make(erp: FakePriority, **kwargs) -> PriorityConnector:
    client = PriorityClient(BASE_URL, "user", "secret", transport=erp.transport, page_size=2)
    return PriorityConnector(client, **kwargs)


def request(reference="REF-1", lines=None) -> ErpOrderRequest:
    lines = lines or [
        ErpOrderLine("P-1", 2, "box", 24, Decimal("8"), Decimal("192.00")),
        ErpOrderLine("P-2", 3, "ea", 3, Decimal("5"), Decimal("15.00")),
    ]
    return ErpOrderRequest(reference, "C1", lines, sum((li.amount for li in lines), Decimal("0")))


# -- reading ---------------------------------------------------------------------------


def test_products_map_units_price_stock_and_leave_config_fields_empty(erp):
    products = {p.sku: p for p in make(erp).list_products()}
    assert set(products) == {"P-1", "P-2", "P-3"}  # TYPE 'P' only, three pages of two
    p1 = products["P-1"]
    assert p1.name == "Part one" and p1.category == "Group A"
    assert p1.units == {BASE_UNIT: 1, "ea": 1, "box": 12}
    assert p1.list_price == Decimal("10")
    assert p1.stock == 120  # summed over warehouses
    assert products["P-2"].stock == 0  # negative balance counts as 0
    assert products["P-3"].stock == 0
    assert p1.fits == () and p1.substitutes == ()


def test_stock_can_be_limited_to_warehouses(erp):
    connector = make(erp, warehouses=("Main",))
    assert connector.get_stock(["P-1", "P-2", "NOPE"]) == {"P-1": 100, "P-2": 0, "NOPE": 0}
    assert {p.sku: p.stock for p in connector.list_products()}["P-1"] == 100


def test_get_stock_all_warehouses_and_chunking(erp):
    for i in range(45):
        erp.add_balance(f"X-{i}", i)
    skus = [f"X-{i}" for i in range(45)] + ["P-1"]
    stock = make(erp).get_stock(skus)
    assert stock["X-44"] == 44 and stock["P-1"] == 120 and len(stock) == 46


def test_customers_collect_phones_emails_and_skip_inactive(erp):
    customers = {c.id: c for c in make(erp).list_customers()}
    assert set(customers) == {"C1", "C2"}
    one = customers["C1"]
    assert one.name == "Customer One" and one.contact == "Dana"
    # the contact's numeric PHONE (an internal id in Priority) is not a phone number
    assert one.phones == ("03-555 0100", "0501234567")
    assert one.emails == ("one@example.test", "dana@example.test")
    assert one.delivery == "1 Example Street"
    assert customers["C2"].phones == () and customers["C2"].emails == ()


def test_prices_use_customer_list_then_base_list_then_base_price(erp):
    connector = make(erp)
    # C1 has the Wholesale list: lowest quantity tier of P-1 is 8; P-2 is not on that
    # list so the Base list applies; P-3 has no price anywhere and is left out.
    assert connector.get_prices("C1", ["P-1", "P-2", "P-3"]) == {
        "P-1": Decimal("8"),
        "P-2": Decimal("5"),
    }
    # C2 has no list: Base list for P-1, nothing else changes.
    assert connector.get_prices("C2", ["P-1"]) == {"P-1": Decimal("10")}


def test_prices_fall_back_to_part_base_price_without_list_entry(erp):
    erp.add_part("P-4", "Part four", base_price="2.50")
    assert make(erp).get_prices("C2", ["P-4"]) == {"P-4": Decimal("2.50")}


def test_prices_for_unknown_customer_are_rejected(erp):
    with pytest.raises(ErpRejected):
        make(erp).get_prices("NOPE", ["P-1"])


def test_paging_reads_every_page_until_an_empty_one(erp):
    for i in range(7):
        erp.add_part(f"Z-{i}", f"Z {i}")
    skus = {p.sku for p in make(erp).list_products()}
    assert {f"Z-{i}" for i in range(7)} <= skus
    tops = {r.url.params.get("$top") for r in erp.requests if "LOGPART" in r.url.path}
    assert tops == {"2"}


def test_paging_survives_a_server_cap_below_the_page_size(erp):
    erp.page_cap = 1
    client = PriorityClient(BASE_URL, "u", "p", transport=erp.transport, page_size=500)
    skus = {p.sku for p in PriorityConnector(client).list_products()}
    assert skus == {"P-1", "P-2", "P-3"}


def test_basic_auth_and_pat_headers(erp):
    erp.require_auth = ("user", "secret")
    assert make(erp).get_stock(["P-1"]) == {"P-1": 120}
    pat = PriorityClient(BASE_URL, token="abc", app_id="A", app_key="K", transport=erp.transport)
    with pytest.raises(ErpRejected):  # the fake only knows user:secret
        PriorityConnector(pat).get_stock(["P-1"])
    last = erp.requests[-1]
    assert last.headers["x-app-id"] == "A" and last.headers["x-app-key"] == "K"
    import base64

    assert base64.b64decode(last.headers["authorization"].split()[1]) == b"abc:PAT"


# -- errors ----------------------------------------------------------------------------


def test_error_mapping_client_errors_server_errors_and_network(erp):
    connector = make(erp)
    erp.require_auth = ("other", "pw")
    with pytest.raises(ErpRejected, match="401"):
        connector.get_stock(["P-1"])
    erp.require_auth = None

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    for status in (500, 502, 503, 429):

        def answer(request, status=status):
            return httpx.Response(status, json={"error": {"message": "busy"}})

        client = PriorityClient(BASE_URL, "u", "p", transport=httpx.MockTransport(answer))
        with pytest.raises(ErpUnavailable, match="busy"):
            PriorityConnector(client).get_stock(["P-1"])
    client = PriorityClient(BASE_URL, "u", "p", transport=httpx.MockTransport(boom))
    with pytest.raises(ErpUnavailable):
        PriorityConnector(client).list_customers()


def test_rejection_carries_the_erp_message_json_and_xml(erp):
    erp.fail_next = "reject_line"
    with pytest.raises(ErpRejected, match="TRBAD"):
        make(erp).create_order(request())
    erp.fail_next = "reject"
    with pytest.raises(ErpRejected, match="does not exist") as caught:
        make(erp).create_order(request())
    assert "InterfaceErrors" not in str(caught.value) and "FORM" not in str(caught.value)

    odata = httpx.MockTransport(lambda r: httpx.Response(400, json={"error": {"message": "Bad"}}))
    client = PriorityClient(BASE_URL, "u", "p", transport=odata)
    with pytest.raises(ErpRejected, match="Bad"):
        PriorityConnector(client).get_stock(["P-1"])

    many = {"FORM": {"InterfaceErrors": {"text": ["First", "Second"]}}}
    client = PriorityClient(
        BASE_URL, "u", "p", transport=httpx.MockTransport(lambda r: httpx.Response(400, json=many))
    )
    with pytest.raises(ErpRejected, match="First Second"):
        PriorityConnector(client).get_stock(["P-1"])

    page = "<HTML><BODY><H1>403 ERROR</H1><H2>The request could not be satisfied</H2></BODY></HTML>"
    client = PriorityClient(
        BASE_URL, "u", "p", transport=httpx.MockTransport(lambda r: httpx.Response(403, text=page))
    )
    with pytest.raises(ErpRejected, match="The request could not be satisfied") as caught:
        PriorityConnector(client).get_stock(["P-1"])
    assert "<" not in str(caught.value)

    xml = "<FORM><InterfaceErrors><text>Bad value</text></InterfaceErrors></FORM>"
    client = PriorityClient(
        BASE_URL, "u", "p", transport=httpx.MockTransport(lambda r: httpx.Response(400, text=xml))
    )
    with pytest.raises(ErpRejected, match="Bad value"):
        PriorityConnector(client).get_stock(["P-1"])


def test_non_json_success_body_is_unavailable(erp):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))
    client = PriorityClient(BASE_URL, "u", "p", transport=transport)
    with pytest.raises(ErpUnavailable):
        PriorityConnector(client).get_stock(["P-1"])


# -- orders ----------------------------------------------------------------------------


def test_create_order_payload_is_a_deep_insert(erp):
    created = make(erp, currency="$").create_order(request())
    assert created.number == "SO00000001" and created.reference == "REF-1"
    body = erp.post_bodies[0]
    assert body == {
        "CUSTNAME": "C1",
        "REFERENCE": "REF-1",
        "ORDERITEMS_SUBFORM": [
            {
                "PARTNAME": "P-1",
                "TQUANT": 24,
                "TUNITNAME": "ea",
                "PRICE": 8.0,
                "PERCENT": 0,
                "ICODE": "$",
            },
            {
                "PARTNAME": "P-2",
                "TQUANT": 3,
                "TUNITNAME": "ea",
                "PRICE": 5.0,
                "PERCENT": 0,
                "ICODE": "$",
            },
        ],
    }
    post = [r for r in erp.requests if r.method == "POST"][0]
    assert post.url.path.endswith("/ORDERS")


def test_zero_line_discount_can_be_switched_off(erp):
    make(erp, zero_line_discount=False).create_order(request())
    assert all("PERCENT" not in item for item in erp.post_bodies[0]["ORDERITEMS_SUBFORM"])


# -- the ERP's total -----------------------------------------------------------------------


def test_created_and_found_order_carry_the_total_after_discount(erp):
    erp.vat_rate = Decimal("0.17")  # TOTPRICE includes VAT and must not be used
    erp.order_discount = Decimal("10")  # the order's general discount lowers DISPRICE
    connector = make(erp)
    created = connector.create_order(request())  # lines 192.00 and 15.00
    assert created.total == Decimal("186.30")  # DISPRICE, not QPRICE 207.00 or TOTPRICE
    assert connector.find_order("REF-1").total == Decimal("186.30")
    select = [r for r in erp.requests if r.url.path.endswith("/ORDERS") and r.method == "GET"][-1]
    assert "DISPRICE" in select.url.params["$select"]


def test_the_customers_part_discount_is_not_added_when_the_line_states_zero(erp):
    erp.part_discounts[("C1", "P-2")] = Decimal("8")
    lines = [ErpOrderLine("P-2", 10, "ea", 10, Decimal("20"), Decimal("200.00"))]
    created = make(erp).create_order(request(lines=lines))
    assert created.total == Decimal("200.00")
    assert erp.orders[0]["ORDERITEMS_SUBFORM"][0]["PERCENT"] == 0


def test_without_the_zero_discount_priority_applies_its_own_and_the_total_shows_it(erp):
    erp.part_discounts[("C1", "P-2")] = Decimal("8")
    lines = [ErpOrderLine("P-2", 1, "ea", 1, Decimal("249"), Decimal("249.00"))]
    created = make(erp, zero_line_discount=False).create_order(request(lines=lines))
    assert created.total == Decimal("229.08")  # sent 249, line percent 8


def test_total_is_read_again_when_the_post_answer_has_none(erp):
    erp.post_answer_omits = {"DISPRICE"}
    created = make(erp).create_order(request())
    assert created.total == Decimal("207.00")
    assert any(
        r.method == "GET" and r.url.path.endswith("ORDERS('SO00000001')") for r in erp.requests
    )


def test_missing_total_is_none_and_never_an_error(erp):
    erp.post_answer_omits = {"DISPRICE"}
    for order in erp.orders:
        order.pop("DISPRICE", None)
    connector = make(erp)
    connector.create_order(request())
    erp.orders[0].pop("DISPRICE")  # the ERP reports none on the read either
    assert connector.find_order("REF-1").total is None


def test_reference_field_is_configurable(erp):
    connector = make(erp, reference_field="BOOKNUM", reference_max_length=16)
    connector.create_order(request("ABC-123"))
    assert erp.post_bodies[0]["BOOKNUM"] == "ABC-123" and "REFERENCE" not in erp.post_bodies[0]
    assert connector.find_order("ABC-123").number == "SO00000001"
    assert connector.find_order("OTHER") is None


def test_too_long_reference_is_rejected_before_any_request(erp):
    with pytest.raises(ErpRejected):
        make(erp).create_order(request("R" * 26))
    assert erp.requests == []


def test_find_order_quotes_the_reference(erp):
    connector = make(erp)
    assert connector.find_order("it's") is None
    flt = erp.requests[-1].url.params["$filter"]
    assert flt == "REFERENCE eq 'it''s'"


def test_failure_after_creation_then_find_order_prevents_a_second_order(erp):
    connector = make(erp)
    erp.fail_next = "after"
    with pytest.raises(ErpUnavailable):
        connector.create_order(request())
    assert len(erp.orders) == 1  # the order exists although the call failed
    found = connector.find_order("REF-1")
    assert found is not None and found.number == "SO00000001"
    assert len(erp.orders) == 1  # a careful caller stops here


def test_timeout_after_creation_is_unavailable_and_order_is_findable(erp):
    connector = make(erp)
    erp.fail_next = "after_timeout"
    with pytest.raises(ErpUnavailable):
        connector.create_order(request())
    assert connector.find_order("REF-1") is not None


def test_failure_before_creation_then_retry_creates_exactly_one(erp):
    connector = make(erp)
    erp.fail_next = "before"
    with pytest.raises(ErpUnavailable):
        connector.create_order(request())
    assert connector.find_order("REF-1") is None and erp.orders == []
    assert connector.create_order(request()).number == "SO00000001"
    assert len(erp.orders) == 1 and connector.find_order("REF-1") is not None


def test_missing_order_number_in_answer_is_unavailable(erp):
    def answer(r: httpx.Request) -> httpx.Response:
        if r.method == "POST":
            return httpx.Response(201, json={"CUSTNAME": "C1"})
        return httpx.Response(200, json={"value": [{"PARTNAME": "P-1", "UNITNAME": "ea"}]})

    client = PriorityClient(BASE_URL, "u", "p", transport=httpx.MockTransport(answer))
    with pytest.raises(ErpUnavailable):
        PriorityConnector(client).create_order(request(lines=[request().lines[0]]))


def test_unknown_form_is_a_clean_rejection(erp):
    client = PriorityClient(BASE_URL, "u", "p", transport=erp.transport)
    with pytest.raises(ErpRejected, match="404"):
        client.get("NOPE")


def test_rejected_line_leaves_no_order_the_desk_would_adopt(erp):
    connector = make(erp)
    erp.fail_next = "reject_line"
    with pytest.raises(ErpRejected):
        connector.create_order(request())
    # Priority kept a header without lines; it is cancelled and never reported as an order
    assert len(erp.orders) == 1 and erp.orders[0]["ORDERITEMS_SUBFORM"] == []
    assert erp.patch_bodies == [{"ORDSTATUSDES": "Canceled"}]
    assert erp.orders[0]["ORDSTATUSDES"] == "Canceled"
    assert connector.find_order("REF-1") is None
    # the same reference can be created afterwards and is then the order that is found
    created = connector.create_order(request())
    assert connector.find_order("REF-1").number == created.number


def test_rejection_without_a_leftover_touches_nothing(erp):
    erp.fail_next = "reject"
    with pytest.raises(ErpRejected):
        make(erp).create_order(request())
    assert erp.orders == [] and erp.patch_bodies == []


def test_cleanup_can_be_switched_off_and_find_order_still_ignores_the_header(erp):
    connector = make(erp, cancel_status="")
    erp.fail_next = "reject_line"
    with pytest.raises(ErpRejected):
        connector.create_order(request())
    assert erp.patch_bodies == [] and connector.find_order("REF-1") is None


def test_find_order_rejects_a_filter_priority_ignored(erp):
    # Priority answers 200 with unrelated rows when $filter names an unknown field
    def answer(r: httpx.Request) -> httpx.Response:
        rows = [{"ORDNAME": "SO1", "ORDERITEMS_SUBFORM": [{"KLINE": 1}]}]
        return httpx.Response(200, json={"value": rows})

    client = PriorityClient(BASE_URL, "u", "p", transport=httpx.MockTransport(answer))
    with pytest.raises(ErpRejected, match="reference_field|REFERENCE"):
        PriorityConnector(client).find_order("REF-1")


def test_customer_part_price_comes_first_within_its_dates(erp):
    own = [
        {"PARTNAME": "P-1", "UNITNAME": "ea", "PRICE": Decimal("6"),
         "FROMDATE": "2000-01-01T00:00:00Z", "EXPIRYDATE": "2999-12-31T00:00:00Z"},
        {"PARTNAME": "P-2", "UNITNAME": "ea", "PRICE": Decimal("1"),
         "FROMDATE": "2000-01-01T00:00:00Z", "EXPIRYDATE": "2001-01-01T00:00:00Z"},
        {"PARTNAME": "P-3", "UNITNAME": "ea", "PRICE": Decimal("2"),
         "FROMDATE": "2999-01-01T00:00:00Z", "EXPIRYDATE": None},
    ]  # fmt: skip
    erp.add_customer("C4", "Customer Four", lists=[("Wholesale", 1)], part_prices=own)
    prices = make(erp).get_prices("C4", ["P-1", "P-2", "P-3"])
    # P-1: own price beats the Wholesale list (8); P-2: expired, so the Base list (5);
    # P-3: not yet valid and not in any list, so nothing
    assert prices == {"P-1": Decimal("6"), "P-2": Decimal("5")}


def test_customer_price_lists_are_tried_from_the_lowest_ord(erp):
    erp.add_part("P-5", "Part five", lists=[("A", 3, 1), ("B", 2, 1)])
    erp.add_customer("C5", "Customer Five", lists=[("A", 2), ("B", 1)])
    erp.add_customer("C6", "Customer Six", lists=[("A", 1), ("B", 2)])
    assert make(erp).get_prices("C5", ["P-5"]) == {"P-5": Decimal("2")}
    assert make(erp).get_prices("C6", ["P-5"]) == {"P-5": Decimal("3")}


def test_price_list_line_in_another_unit_is_not_used(erp):
    erp.add_part("P-6", "Part six", unit="ea", sell_unit="box", conv=12, base_price=0,
                 lists=[("Base", 90, 1)], list_unit="box")  # fmt: skip
    erp.add_part("P-7", "Part seven", unit="ea", sell_unit="box", conv=1, base_price=0,
                 lists=[("Base", 4, 1)], list_unit="box")  # fmt: skip
    prices = make(erp).get_prices("C2", ["P-6", "P-7"])
    # the box price of P-6 would need the direction of CONV; P-7 has CONV 1
    assert prices == {"P-7": Decimal("4")}


def test_customer_and_stock_filters_are_applied(erp):
    connector = make(erp, customer_filter="CUSTNAME eq 'C2'", stock_filter="WARHSNAME eq 'Main'")
    assert [c.id for c in connector.list_customers()] == ["C2"]
    assert connector.get_stock(["P-1"]) == {"P-1": 100}
    flt = [r.url.params.get("$filter") for r in erp.requests if "PARTBAL" in r.url.path][-1]
    assert flt == "(PARTNAME eq 'P-1') and (WARHSNAME eq 'Main')"
