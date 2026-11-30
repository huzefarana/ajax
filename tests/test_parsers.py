import json
from decimal import Decimal
from pathlib import Path

import pytest

from salesflo_qb.domain import DataError, decimal_value
from salesflo_qb.salesflo.parsers import SessionExpired, parse_details, parse_list
from salesflo_qb.validation import validate


def test_four_synthetic_lines_ignore_100_numbered_placeholders(detail_text):
    rows = "".join(f'<tr style="display:none"><td>{i}</td>' + '<td></td>' * 6 + '</tr>' for i in range(6, 100))
    details = parse_details(detail_text.replace("</tbody>", rows + "</tbody>"))
    assert len(details.lines) == 4
    assert [line.sku for line in details.lines] == ["SKU00833", "SKU00835", "SKU00837", "SKU00852"]
    assert details.lines[0].total == Decimal("685.0986230412")
    assert details.footer_total_raw == "2792.60"


def test_actual_capture_when_supplied():
    path = Path(__file__).parent / "fixtures" / "salesflo_invoice_details.html"
    if not path.exists():
        pytest.skip("Original Salesflo HTML capture is absent; synthetic layout tests are not capture verification")
    details = parse_details(path.read_text(encoding="utf-8-sig"))
    assert len(details.lines) == 4
    assert {line.sku for line in details.lines} == {"SKU00833", "SKU00835", "SKU00837", "SKU00852"}
    assert not {"missing_metadata", "incomplete_line", "invalid_line_number"} & {i.code for i in details.issues}


def test_discrepancies_and_unresolved_rules_block_readiness(invoice):
    codes = {i.code for i in validate(invoice)}
    assert {"total_discrepancy", "line_amount_discrepancy", "line_sum_discrepancy", "currency_unconfirmed",
            "tax_unconfirmed", "discount_rounding_unconfirmed", "units_unconfirmed", "status_unconfirmed",
            "date_unconfirmed", "production_adapter_unavailable"} <= codes
    assert invoice.source.business_date != invoice.source.created_at


@pytest.mark.parametrize("label", ["Invoice Total With Tax:", "invoice total with tax", " Invoice\u00a0 Total With Tax: "])
def test_salesflo_total_with_tax_label_preserves_precision(detail_text, invoice, label):
    details = parse_details(detail_text.replace(">Total:</span>", f">{label}</span>"))
    assert details.metadata["invoice total with tax"] == "2792.5922695883"
    assert details.metadata["_total"] == "2792.5922695883"
    assert not any(issue.code == "missing_metadata" for issue in details.issues)
    assert len(details.lines) == 4
    assert details.footer_total_raw == "2792.60"
    invoice.details = details
    # Recognizing the header must not suppress real accounting discrepancies.
    assert any(issue.code == "total_discrepancy" and "footer" in issue.message
               for issue in validate(invoice))


def test_salesflo_total_with_tax_is_checked_against_list_total(detail_text, invoice):
    text = detail_text.replace(">Total:</span>", ">Invoice Total With Tax:</span>")
    text = text.replace(">2792.5922695883</span>", ">3000.0000000001</span>")
    invoice.details = parse_details(text)
    assert any(issue.code == "total_discrepancy" and "detail_header total 3000.0000000001" in issue.message
               for issue in validate(invoice))


def test_fractional_quantities_and_nonbreaking_whitespace(list_text, detail_text):
    data = json.loads(list_text)
    data["rows"][0]["cell"][1] = " Synthetic\u00a0 Distributor  [ DEMO ] "
    data["rows"][0]["cell"][6] = " DEMO-STORE-1 "
    source = parse_list(json.dumps(data), "https://synthetic.invalid").invoices[0]
    assert source.distributor == "Synthetic Distributor [ DEMO ]"
    assert source.customer_code == "DEMO-STORE-1"
    assert "\u00a0" in source.raw_cells[1]
    details = parse_details(detail_text.replace("<td>6</td>", "<td>0.125</td>", 1))
    assert details.lines[0].quantity == Decimal("0.125")


@pytest.mark.parametrize("raw", ["1,000.00", "NaN", "Infinity", "1e3", "", "1.2.3"])
def test_numeric_format_is_not_guessed(raw):
    with pytest.raises(DataError):
        decimal_value(raw)


@pytest.mark.parametrize("raw", ["not json", "[]", '{"page":true,"total":1,"records":0,"rows":[]}',
                                  '{"page":1,"total":0,"records":1,"rows":[]}'])
def test_malformed_list(raw):
    with pytest.raises(DataError):
        parse_list(raw, "https://synthetic.invalid")


@pytest.mark.parametrize('column_count', [12, 13, 14, 16])
def test_business_trailing_columns_do_not_change_required_invoice_fields(list_text, column_count):
    value = json.loads(list_text)
    expected = parse_list(list_text, 'https://synthetic.invalid').invoices[0]
    cells = value['rows'][0]['cell'][:12] + ['optional'] * (column_count - 12)
    value['rows'][0]['cell'] = cells
    actual = parse_list(json.dumps(value), 'https://synthetic.invalid').invoices[0]
    assert actual.raw_cells == cells
    assert actual.key == expected.key
    assert actual.customer_code == expected.customer_code
    assert actual.customer_name == expected.customer_name
    assert actual.invoice_number == expected.invoice_number
    assert actual.business_date == expected.business_date
    assert actual.created_at == expected.created_at
    assert actual.amount == expected.amount
    assert actual.status == expected.status
    assert actual.issues == expected.issues


@pytest.mark.parametrize('column_count', range(12))
def test_malformed_row_not_silently_dropped(list_text, column_count):
    value = json.loads(list_text)
    value["rows"][0]["cell"] = value["rows"][0]["cell"][:column_count]
    with pytest.raises(DataError, match='12 required cells'):
        parse_list(json.dumps(value), "https://synthetic.invalid")


@pytest.mark.parametrize('index,invalid', [(0, '999'), (1, ''), (5, ''), (6, ''), (10, 'invalid'), (11, None)])
def test_shorter_business_layout_still_validates_required_fields(list_text, index, invalid):
    value = json.loads(list_text)
    value['rows'][0]['cell'] = value['rows'][0]['cell'][:13]
    value['rows'][0]['cell'][index] = invalid
    with pytest.raises(DataError):
        parse_list(json.dumps(value), 'https://synthetic.invalid')


@pytest.mark.parametrize("parse", [parse_details, lambda text: parse_list(text, "https://synthetic.invalid")])
def test_login_html_is_session_expiry(parse):
    with pytest.raises(SessionExpired):
        parse('<html><form><input type="password" name="secret"></form></html>')


def test_incomplete_rows_and_ambiguous_codes_are_reviewed(detail_text):
    text = detail_text.replace("[SKU00833]", "[SKU00833] [SKU99999]")
    text = text.replace("<td>857.65857628972</td>", "<td></td>")
    details = parse_details(text)
    assert {"ambiguous_sku", "incomplete_line"} <= {i.code for i in details.issues}
    assert details.lines[0].sku == ""
    assert len(details.lines) == 3


def test_required_metadata_and_layout_changes_fail_clearly(detail_text):
    details = parse_details(detail_text.replace("Invoice Number:", "Unknown Field:"))
    assert "missing_metadata" in {i.code for i in details.issues}
    with pytest.raises(DataError):
        parse_details(detail_text.replace("Item Price Exclude Tax", "Unknown Price"))


def test_identity_mismatch_blocks_join(invoice):
    invoice.details.metadata["_invoice_number"] = "DIFFERENT-INVOICE"
    assert "detail_identity_mismatch" in {i.code for i in validate(invoice)}
