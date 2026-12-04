"""Read-only Desktop SDK inspection, using Windows' built-in COM support."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ET

from ..domain import DataError


def query_xml(kind: str, names: list[str] | None = None, *, invoice_ids=None, invoice_lines=True) -> str:
    if kind not in ("Company", "Customer", "Item", "Invoice", "Preferences"):
        raise DataError("Only supported read-only queries are allowed")
    root = ET.Element("QBXML")
    messages = ET.SubElement(root, "QBXMLMsgsRq", onError="stopOnError")
    query = ET.SubElement(messages, kind + "QueryRq", requestID=kind)
    if kind == "Invoice":
        if invoice_ids is not None:
            if not invoice_ids or any(not value for value in invoice_ids):
                raise DataError('Invoice IDs cannot be empty')
            for value in invoice_ids:
                ET.SubElement(query, 'TxnID').text = value
        else:
            query.set("iterator", "Start")
            ET.SubElement(query, "MaxReturned").text = "100"
        ET.SubElement(query, "IncludeLineItems").text = "true" if invoice_lines else "false"
    elif kind not in ("Company", "Preferences"):
        if names:
            for name in names:
                if not name.strip():
                    raise DataError("QuickBooks names cannot be blank")
                ET.SubElement(query, "FullName").text = name
        else:
            query.set("iterator", "Start")
            ET.SubElement(query, "MaxReturned").text = "100"
            ET.SubElement(query, "ActiveStatus").text = "All"
    return '<?xml version="1.0"?><?qbxml version="6.0"?>' + ET.tostring(root, encoding="unicode")


def _response(xml: str, kind: str) -> ET.Element:
    try:
        root = ET.fromstring(xml)
        response = root.find("./QBXMLMsgsRs/" + kind + "QueryRs")
        if response is None:
            raise ValueError()
        code = int(response.attrib["statusCode"])
    except (ET.ParseError, ValueError, KeyError) as exc:
        raise DataError("Invalid QuickBooks query response") from exc
    # 1 means a successful query with no matching records. Other warnings
    # must be reviewed rather than presented as a complete inventory.
    if code not in (0, 1):
        raise DataError(f"QuickBooks {kind} query returned status {code}; inspection incomplete")
    if int(response.get("iteratorRemainingCount", "0")) < 0:
        raise DataError("Invalid QuickBooks pagination")
    return response


def parse_inspection(payload: dict, customer_names=None, item_names=None, *, include_lists=True) -> dict:
    result = {"read_only": True, "imported": False,
              "company_file": payload["company_file"],
              "qbxml_version": "6.0", "supported_versions": payload["versions"],
              "company": {}, "customers": [], "items": []}
    for kind in (("Company", "Customer", "Item") if include_lists else ("Company",)):
        pages = payload["responses"][kind]
        if not pages:
            raise DataError(f"Missing QuickBooks {kind} response")
        for index, xml in enumerate(pages):
            response = _response(xml, kind)
            remaining = int(response.get("iteratorRemainingCount", "0"))
            if index == len(pages) - 1 and remaining:
                raise DataError("QuickBooks inspection pagination incomplete")
            for record in response:
                if kind == "Company" and record.tag == "CompanyRet":
                    result["company"] = {key: record.findtext(key) for key in
                                         ("CompanyName", "LegalCompanyName", "IsSampleCompany")}
                elif kind == "Customer" and record.tag == "CustomerRet":
                    result["customers"].append(_record(record))
                elif kind == "Item" and record.tag.startswith("Item") and record.tag.endswith("Ret"):
                    item = _record(record)
                    item["type"] = record.tag[4:-3]
                    for key in ("UnitOfMeasureSetRef", "IncomeAccountRef", "COGSAccountRef",
                                "AssetAccountRef", "AccountRef"):
                        ref = record.find(key)
                        if ref is not None:
                            item[key] = {child.tag: child.text for child in ref}
                    for key in ("SalesPrice", "SalesTaxCodeRef/FullName", "QuantityOnHand"):
                        if record.find(key) is not None:
                            item[key] = record.findtext(key)
                    for key in ("SalesOrPurchase", "SalesAndPurchase"):
                        settings = record.find(key)
                        if settings is not None:
                            item[key] = _fields(settings)
                    result["items"].append(item)
    if not result["company_file"] or not result["company"].get("CompanyName"):
        raise DataError("QuickBooks company identity could not be read")
    result["missing_customers"] = _missing(customer_names, result["customers"])
    result["missing_items"] = _missing(item_names, result["items"])
    if "Invoice" in payload["responses"]:
        from .transactions import parse_invoices
        result["invoices"] = parse_invoices(payload["responses"]["Invoice"])
    if "Preferences" in payload["responses"]:
        response = _response(payload["responses"]["Preferences"][0], "Preferences")
        preferences = response.find("PreferencesRet")
        if preferences is None:
            raise DataError("Missing QuickBooks preferences")
        result["preferences"] = _fields(preferences)
    return result


def _record(record):
    if not record.findtext("ListID") or not record.findtext("FullName"):
        raise DataError("QuickBooks returned a record without ListID or FullName")
    return {key: record.findtext(key) for key in ("ListID", "FullName", "IsActive")}


def _fields(element):
    return {child.tag: _fields(child) if len(child) else child.text for child in element}


def _missing(names, records):
    found = {record["FullName"].casefold() for record in records}
    return [name for name in names or [] if name.casefold() not in found]


def inspect_quickbooks(customer_names=None, item_names=None, *, include_invoices=False, include_preferences=False,
                      include_lists=True, invoice_ids=None, invoice_lines=True, transport=None,
                      expected_company='') -> dict:
    if os.name != "nt":
        raise DataError("QuickBooks Desktop inspection requires Windows")
    requests = {'Company': query_xml('Company')}
    if include_lists:
        requests.update({kind: query_xml(kind, names) for kind, names in
                         (("Customer", customer_names), ("Item", item_names))})
    if include_invoices:
        requests["Invoice"] = query_xml("Invoice", invoice_ids=invoice_ids, invoice_lines=invoice_lines)
    if include_preferences:
        requests["Preferences"] = query_xml("Preferences")
    if transport is not None:
        try:
            payload = transport(requests, expected_company)
            if 'hresult' in payload:
                _connection_error(payload)
            return parse_inspection(payload, customer_names, item_names, include_lists=include_lists)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            if isinstance(exc, DataError):
                raise
            raise DataError('Invalid QuickBooks inspection output') from exc
    windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    # QuickBooks 2018 registers a 32-bit in-process request processor. Launch
    # the matching host even when this project's Python is 64-bit.
    shell = windows / "SysWOW64/WindowsPowerShell/v1.0/powershell.exe"
    if not shell.is_file():
        shell = windows / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_name("inspect.ps1")
    try:
        # Run the packaged code as a command, without changing execution policy.
        command = base64.b64encode(script.read_text(encoding="utf-8").encode("utf-16-le")).decode("ascii")
        completed = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
            input=json.dumps(requests, ensure_ascii=True), capture_output=True,
            encoding="utf-8", timeout=180, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DataError("QuickBooks inspection timed out. Check its authorization dialog, then retry") from exc
    except OSError as exc:
        raise DataError("Cannot start Windows PowerShell for QuickBooks inspection") from exc
    if completed.returncode:
        try:
            failure = json.loads(completed.stdout)
            stage = failure.get("stage", "unknown")
            code = failure.get("hresult", "unknown")
        except (ValueError, AttributeError):
            stage, code = "PowerShell startup", "unknown"
        _connection_error({'stage': stage, 'hresult': code})
    try:
        payload = json.loads(completed.stdout)
        return parse_inspection(payload, customer_names, item_names, include_lists=include_lists)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, DataError):
            raise
        raise DataError("Invalid QuickBooks inspection output") from exc


def _connection_error(failure):
    stage, code = failure.get('stage', 'unknown'), failure.get('hresult', 'unknown')
    if stage == 'BeginSession' and code == '80040420':
        raise DataError('QuickBooks did not authorize read-only inspection (80040420). '
                        'Log in as the QuickBooks company administrator and check '
                        'Edit > Preferences > Integrated Applications > Company Preferences '
                        'for Salesflo QuickBooks Read Only Inspector.')
    if stage == 'company verification':
        raise DataError('The open QuickBooks company differs from the selected company. Open the correct company first.')
    raise DataError(f'QuickBooks connection/query failed at {stage} (HRESULT {code}). '
                    'Check the open company and QuickBooks authorization, then reconnect. No invoices were written.')
