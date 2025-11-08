import frappe
import os
import re
import json
import requests
from datetime import datetime

def _clean_cui(value: str) -> str:
    """Return digits only (strip 'RO' etc.)."""
    if not value:
        return ""
    return "".join(ch for ch in str(value) if ch.isdigit())

def _bool(env_name: str, default=False):
    v = os.getenv(env_name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y"}

# ===== E-FACTURA CONFIG (env with safe fallbacks) =====
EFACTURA_API_URL       = os.getenv("EFACTURA_API_URL", "http://host.docker.internal:8000").rstrip("/")
EFACTURA_COMPANY_ID    = os.getenv("EFACTURA_COMPANY_ID", "2")           # numeric string required by API
EFACTURA_AUTH_TYPE     = os.getenv("EFACTURA_AUTH_TYPE", "Bearer")

# 🔒 IMPORTANT: Get a fresh token from /rest/api/v1/auth/login (valid 30 minutes)
# To get a new token, run this command or use Swagger UI:
# curl -X POST http://localhost:8000/rest/api/v1/auth/login \
#   -H 'Content-Type: application/json' \
#   -d '{"email": "robert.tuvec@ecas.ro", "password": "Str0ng!Pass1!"}'
EFACTURA_AUTH_TOKEN    = os.getenv("EFACTURA_AUTH_TOKEN", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIzIiwiZXhwIjoxNzYyNjQ1ODYyLCJ0eXBlIjoiYWNjZXNzIn0.pmnARknULgHWP_NPYJ4YTLDCrxkgkrLMLxIkCh8ZfkI")

EFACTURA_API_KEY_HEADER= os.getenv("EFACTURA_API_KEY_HEADER", "X-API-Key")
EFACTURA_SERIES_ID     = os.getenv("EFACTURA_SERIES_ID", "")             # optional, e.g. "1"
EFACTURA_SUPPLIER_CUI  = os.getenv("EFACTURA_SUPPLIER_CUI", "2596172")   # ECAS CUI digits only
EFACTURA_DEBUG_MODE    = _bool("EFACTURA_DEBUG", False)                  # ✅ PRODUCTION MODE

# Sanity check for numeric company id:
try:
    _ = int(EFACTURA_COMPANY_ID)
except Exception as _e:
    raise RuntimeError(f"EFACTURA_COMPANY_ID must be numeric. Got: {EFACTURA_COMPANY_ID!r}")

def _ef_headers() -> dict:
    """Build headers for E-Factura API."""
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Company-Id": str(int(EFACTURA_COMPANY_ID)),  # force numeric
    }
    if EFACTURA_AUTH_TYPE and EFACTURA_AUTH_TOKEN:
        # Support Bearer/Basic/X-API-Key styles
        lt = EFACTURA_AUTH_TYPE.strip().lower()
        if lt in {"bearer", "basic"}:
            h["Authorization"] = f"{EFACTURA_AUTH_TYPE} {EFACTURA_AUTH_TOKEN}"
        elif lt == "x-api-key":
            h[EFACTURA_API_KEY_HEADER] = EFACTURA_AUTH_TOKEN
    return h

def _convert_date_format(date_str):
    """
    Convert date from DD-MM-YYYY to YYYY-MM-DD format
    Handles both string dates and datetime objects
    """
    if not date_str:
        return None
    
    # If it's already a datetime object, format it
    if isinstance(date_str, datetime):
        return date_str.strftime("%Y-%m-%d")
    
    # Convert to string
    date_str = str(date_str)
    
    # If already in YYYY-MM-YYYY format, return as is
    if len(date_str) >= 10 and date_str[4] == '-':
        return date_str[:10]
    
    # If in DD-MM-YYYY format, convert it
    if len(date_str) >= 10 and date_str[2] == '-':
        try:
            parts = date_str[:10].split('-')
            if len(parts) == 3:
                day, month, year = parts
                return f"{year}-{month}-{day}"
        except Exception:
            pass
    
    # Default: return first 10 chars
    return date_str[:10]

def build_efactura_payload_from_sales_invoice(si) -> dict:
    """
    si: Sales Invoice document (dict-like). We only take the minimum mandatory set now.
    Fallbacks: if customer CUI missing, send empty (server will 422 with message).
    """
    # Pull basics from SI; adapt keys if needed:
    invoice_number = si.get("name") or si.get("invoice_number") or "ACC-SINV-TEST"
    
    # ✅ FIX: Convert date format from DD-MM-YYYY to YYYY-MM-DD
    raw_date = si.get("posting_date") or si.get("posting_datetime") or si.get("posting_time") or ""
    issue_date = _convert_date_format(raw_date) or "2025-11-08"
    
    currency = si.get("currency") or "RON"

    # Company (supplier) CUI: get from Company document if available
    company_name = si.get("company")
    supplier_cui = EFACTURA_SUPPLIER_CUI  # default fallback
    if company_name:
        try:
            company_doc = frappe.get_doc("Company", company_name)
            supplier_cui = _clean_cui(getattr(company_doc, "tax_id", None) or EFACTURA_SUPPLIER_CUI)
        except Exception:
            pass  # use fallback

    # Customer CUI: from linked customer if present, else from field on SI (custom) if you have it
    customer_cui = _clean_cui(si.get("tax_id") or si.get("customer_tax_id") or si.get("customer_taxid") or "")
    # If not in SI, try to get from Customer document
    if not customer_cui and si.get("customer"):
        try:
            customer_doc = frappe.get_doc("Customer", si.get("customer"))
            customer_cui = _clean_cui(getattr(customer_doc, "tax_id", None) or "")
        except Exception:
            pass

    # Lines: take from si.items child table (ERPNext standard)
    lines = []
    items = si.get("items") or []
    if not items:
        # fallback: create 1 test line if none
        items = [{
            "qty": 1,
            "uom": "C62",  # will be used directly as unit_code if already UN/CEFACT
            "item_name": "Produs test",
            "rate": 59,
            "tax_percent": 19,
            "tax_category_code": "S",
        }]

    for idx, it in enumerate(items, 1):
        qty  = float(it.get("qty") or it.get("invoiced_quantity") or 1)
        uom  = it.get("uom") or "C62"  # if your UOMs aren't UN/CEFACT codes, map them here.
        name = it.get("item_name") or it.get("description") or "Produs"
        rate = float(it.get("rate") or it.get("price_amount") or 0)

        # best-effort VAT inference
        tax_percent = it.get("tax_percent")
        if tax_percent is None:
            # try to infer from taxes table if present on SI; else default 19
            tax_percent = 19

        tax_cat = it.get("tax_category_code")
        if not tax_cat:
            tax_cat = "S" if float(tax_percent) > 0 else "Z"

        lines.append({
            "line_id": str(idx),
            "invoiced_quantity": qty,
            "unit_code": str(uom),
            "item_name": str(name),
            "tax_category_code": str(tax_cat),
            "tax_percent": float(tax_percent),
            "price_amount": rate,
            "sequence": idx  # ✅ Added sequence
        })

    payload = {
        "invoice_number": invoice_number,
        "issue_date": issue_date,  # ✅ Now in YYYY-MM-DD format
        "invoice_type_code": "380" if not si.get("is_return") else "381",
        "document_currency_code": currency or "RON",
        "supplier_cui": supplier_cui,
        "customer_cui": customer_cui,
        "lines": lines
    }

    # Optional fields that help some backends:
    if si.get("due_date"):
        payload["due_date"] = _convert_date_format(si["due_date"])
    if EFACTURA_SERIES_ID:
        try:
            payload["series_id"] = int(EFACTURA_SERIES_ID)
        except Exception:
            pass
    # Optional: payment means if available
    mop = (si.get("mode_of_payment") or "").strip().lower()
    if mop:
        # simple map: cash->10, bank transfer->30, card->48
        code = 30
        if "cash" in mop or "numerar" in mop:
            code = 10
        if "card" in mop:
            code = 48
        payload["payment_means_code"] = str(code)

    return payload

def resolve_mode_of_payment_for_si(si_name: str) -> str | None:
    """Returnează metoda/metodele de plată pentru o Sales Invoice.
    1) încearcă din rândurile 'Sales Invoice Payment' (POS / plăți atașate direct facturii)
    2) dacă nu găsește, caută un Payment Entry (docstatus=1) legat de factură
    3) dacă sunt mai multe, returnează un string combinat (ex: 'Cash + Card')
    """
    # 1) Din rândurile de plată atașate facturii (child table)
    rows = frappe.get_all(
        "Sales Invoice Payment",
        filters={"parent": si_name, "parenttype": "Sales Invoice"},
        fields=["mode_of_payment", "amount"],
        order_by="idx asc",
    )
    modes = [r.get("mode_of_payment") for r in rows if r.get("mode_of_payment")]
    if modes:
        # elimină duplicatele, păstrând ordinea
        unique_modes = list(dict.fromkeys(modes).keys())
        return " + ".join(unique_modes)

    # 2) Din Payment Entry legat de factură
    pe = frappe.db.sql(
        """
        SELECT pe.mode_of_payment
        FROM `tabPayment Entry` pe
        JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
        WHERE per.reference_doctype = 'Sales Invoice'
          AND per.reference_name = %s
          AND pe.docstatus = 1
        ORDER BY pe.posting_date DESC, pe.name DESC
        LIMIT 1
        """,
        (si_name,),
        as_dict=True,
    )
    if pe and pe[0].get("mode_of_payment"):
        return pe[0]["mode_of_payment"]

    return None

@frappe.whitelist()
def sync_efactura(invoice_name: str):
    """
    Button entrypoint (called from Client Script). Loads the Sales Invoice,
    builds minimal payload, and posts to E-Factura API with hardcoded/env config.
    """
    si = frappe.get_doc("Sales Invoice", invoice_name).as_dict()

    # Update UI status if custom fields exist (safe try)
    def _set_status(status: str, msg: str = ""):
        try:
            si_doc = frappe.get_doc("Sales Invoice", invoice_name)
            # Fix: Use hasattr to check if custom field exists
            if hasattr(si_doc, "custom_efactura_status"):
                si_doc.db_set("custom_efactura_status", status, update_modified=False)
            if msg and hasattr(si_doc, "custom_efactura_notes"):
                si_doc.db_set("custom_efactura_notes", msg[:1000], update_modified=False)
            frappe.db.commit()
        except Exception as e:
            frappe.log_error(f"[E-FACTURA] Failed to set status to {status}: {str(e)}")

    _set_status("In Progress", "Se trimite către E-Factura...")

    payload = build_efactura_payload_from_sales_invoice(si)

    # ✅ DEBUG MODE is now OFF by default
    if EFACTURA_DEBUG_MODE:
        frappe.logger().info("[E-FACTURA DEBUG] Would POST to %s/rest/api/v1/efactura/invoices/" % EFACTURA_API_URL)
        frappe.logger().info(json.dumps(payload, indent=2, ensure_ascii=False))
        _set_status("Success", "DEBUG MODE - no API call made")
        return {"success": True, "efactura_id": "DEBUG-TEST-12345", "message": "DEBUG MODE - No API call made"}

    url = f"{EFACTURA_API_URL}/rest/api/v1/efactura/invoices/"
    headers = _ef_headers()

    try:
        frappe.logger().info(f"[E-FACTURA] Sending to {url}")
        frappe.logger().info(f"[E-FACTURA] Payload: {json.dumps(payload, indent=2, ensure_ascii=False)}")
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
    except Exception as e:
        msg = f"Connection error to E-Factura API: {e}"
        frappe.log_error(msg, "E-Factura Sync Exception")
        _set_status("Failed", msg)
        frappe.throw(msg)

    # Log for diagnostics
    try:
        frappe.logger().info(f"[E-FACTURA] Response status: {resp.status_code}")
        frappe.logger().info(f"[E-FACTURA] Response body: {resp.text[:1000]}")
    except Exception:
        pass

    if resp.status_code == 201:
        # Success
        data = resp.json()
        efactura_id = str(data.get("id", ""))
        msg = f"Factura sincronizată! ID E-Factura: {efactura_id}"
        _set_status("Success", msg)
        
        # Store the efactura_id in a custom field if it exists
        try:
            si_doc = frappe.get_doc("Sales Invoice", invoice_name)
            if hasattr(si_doc, "custom_efactura_identificator"):
                si_doc.db_set("custom_efactura_identificator", efactura_id, update_modified=False)
            frappe.db.commit()
        except Exception:
            pass

        frappe.msgprint(
            f"✅ Sincronizare Reușită<br><br>"
            f"Factura a fost sincronizată cu succes cu ANAF E-Factura SPV.<br><br>"
            f"<strong>Identificator E-Factura:</strong> {efactura_id}<br><br>"
            f"Verifică statusul în portalul SPV ANAF.",
            title="E-Factura",
            indicator="green"
        )
        return {"success": True, "efactura_id": efactura_id}

    elif resp.status_code in {400, 422}:
        # Validation errors
        try:
            err = resp.json()
            detail = err.get("detail", str(err))
        except Exception:
            detail = resp.text[:500]
        
        msg = f"Eroare de validare: {detail}"
        frappe.log_error(msg, "E-Factura Validation Error")
        _set_status("Failed", msg)
        frappe.throw(f"❌ Eroare de Validare<br><br>{detail}")

    elif resp.status_code == 403:
        # Authentication/Authorization error
        msg = "Eroare de autentificare. Token-ul a expirat sau nu ești membru al companiei."
        frappe.log_error(f"{msg}\n\nResponse: {resp.text}", "E-Factura Auth Error")
        _set_status("Failed", msg)
        frappe.throw(
            f"❌ Eroare de Autentificare<br><br>"
            f"Token-ul JWT a expirat (valabil 30 minute) sau nu ești membru al companiei.<br><br>"
            f"<strong>Soluție:</strong><br>"
            f"1. Obține un token nou de la: <code>/rest/api/v1/auth/login</code><br>"
            f"2. Actualizează EFACTURA_AUTH_TOKEN în fișier<br>"
            f"3. Restart Docker<br><br>"
            f"Detalii tehnice: {resp.text[:200]}"
        )

    else:
        # Other errors
        try:
            err = resp.json()
            detail = err.get("detail", str(err))
        except Exception:
            detail = resp.text[:500]
        
        msg = f"E-Factura API Error: {resp.status_code} - {detail}"
        frappe.log_error(f"{msg}\n\nFull response: {resp.text}", "E-Factura Sync Exception")
        _set_status("Failed", msg)
        
        frappe.throw(
            f"❌ Sincronizare Eșuată<br><br>"
            f"<strong>Status HTTP:</strong> {resp.status_code}<br>"
            f"<strong>Eroare:</strong> {detail}<br><br>"
            f"Verifică Error Log pentru mai multe detalii."
        )


# ===== ENHANCED PAYLOAD BUILDER =====

def build_comprehensive_efactura_payload(si) -> dict:
    """
    Enhanced payload builder with all optional fields and better error handling
    """
    
    # Basic invoice info
    invoice_number = si.get("name") or "UNKNOWN"
    issue_date = _convert_date_format(si.get("posting_date")) or datetime.now().strftime("%Y-%m-%d")
    due_date = _convert_date_format(si.get("due_date"))
    currency = si.get("currency") or "RON"
    
    # Determine invoice type
    invoice_type = determine_invoice_type(si)
    
    # Company (Supplier) info
    company_name = si.get("company")
    supplier_cui = EFACTURA_SUPPLIER_CUI
    
    if company_name:
        try:
            company_doc = frappe.get_doc("Company", company_name)
            supplier_cui = _clean_cui(getattr(company_doc, "tax_id", None) or EFACTURA_SUPPLIER_CUI)
        except Exception:
            pass
    
    # Customer info
    customer_cui = _clean_cui(si.get("tax_id") or "")
    
    if not customer_cui and si.get("customer"):
        try:
            customer_doc = frappe.get_doc("Customer", si.get("customer"))
            customer_cui = _clean_cui(getattr(customer_doc, "tax_id", None) or "")
        except Exception:
            pass
    
    # Payment information
    mode_of_payment = resolve_mode_of_payment_for_si(si.get("name"))
    payment_means_code = determine_payment_means_code(mode_of_payment)
    
    # Build invoice lines
    lines = []
    items = si.get("items") or []
    
    for idx, item in enumerate(items, 1):
        qty = float(item.get("qty") or 1)
        uom = map_uom_to_uncl7065(item.get("uom") or "Nos")
        item_name = item.get("item_name") or item.get("item_code") or "Produs"
        item_description = clean_html_description(item.get("description") or "")
        rate = float(item.get("rate") or 0)
        
        # Tax information
        tax_percent = float(item.get("tax_percent") or 19)
        tax_category = "S" if tax_percent > 0 else "Z"
        
        line = {
            "line_id": str(idx),
            "invoiced_quantity": qty,
            "unit_code": uom,
            "item_name": item_name,
            "tax_category_code": tax_category,
            "tax_percent": tax_percent,
            "price_amount": rate,
            "sequence": idx
        }
        
        # Add optional fields if available
        if item_description:
            line["item_description"] = item_description[:200]
        
        if item.get("item_code"):
            line["item_seller_id"] = str(item["item_code"])
        
        lines.append(line)
    
    # Build base payload
    payload = {
        "invoice_number": invoice_number,
        "issue_date": issue_date,
        "invoice_type_code": invoice_type,
        "document_currency_code": currency,
        "supplier_cui": supplier_cui,
        "customer_cui": customer_cui,
        "lines": lines
    }
    
    # Add optional fields
    if due_date:
        payload["due_date"] = due_date
    
    if EFACTURA_SERIES_ID:
        try:
            payload["series_id"] = int(EFACTURA_SERIES_ID)
        except Exception:
            pass
    
    if payment_means_code:
        payload["payment_means_code"] = payment_means_code
    
    # Payment terms
    if si.get("payment_terms_template"):
        payload["payment_terms"] = si.get("payment_terms_template")
    
    # Order reference
    if si.get("po_no"):
        payload["order_reference_id"] = si.get("po_no")
    
    return payload


def determine_invoice_type(si):
    """
    Determine invoice type code based on Sales Invoice properties
    
    Args:
        si: Sales Invoice document
        
    Returns:
        string invoice type code
    """
    
    # Check if it's a credit note
    if si.is_return:
        return "381"  # Credit note
    
    # Check if it's a debit note
    if hasattr(si, 'is_debit_note') and si.is_debit_note:
        return "383"  # Debit note
    
    # Default: Commercial invoice
    return "380"


def determine_payment_means_code(mode_of_payment):
    """
    Determine payment means code
    
    Args:
        mode_of_payment: Mode of payment string (can be single or multiple like "Cash + Card")
        
    Returns:
        string payment means code or None
    """
    
    if not mode_of_payment:
        return None
    
    # Map ERPNext mode of payment to UN/CEFACT code list
    payment_means_map = {
        "Cash": "10",
        "Credit Card": "48",
        "Bank Transfer": "30",
        "Check": "20",
        "Wire Transfer": "30",
        "Numerar": "10",
        "Card": "48",
        "Transfer Bancar": "30",
        "Cec": "20"
    }
    
    # If multiple modes (e.g., "Cash + Card"), use the first one
    if " + " in mode_of_payment:
        first_mode = mode_of_payment.split(" + ")[0].strip()
        return payment_means_map.get(first_mode, "30")  # Default: Bank transfer
    
    return payment_means_map.get(mode_of_payment, "30")  # Default: Bank transfer


def map_uom_to_uncl7065(uom):
    """
    Map ERPNext UOM to UN/CEFACT UNCL7065 codes
    
    Args:
        uom: Unit of Measure string
        
    Returns:
        string UNCL7065 code
    """
    
    # Common Romanian UOM mappings
    uom_map = {
        "Nos": "C62",
        "Unit": "C62",
        "Buc": "C62",
        "Bucata": "C62",
        "Bucati": "C62",
        "Pc": "C62",
        "Piece": "C62",
        "Pcs": "C62",
        
        "Kg": "KGM",
        "Kilogram": "KGM",
        "g": "GRM",
        "Gram": "GRM",
        "Tone": "TNE",
        "Tonne": "TNE",
        
        "L": "LTR",
        "Liter": "LTR",
        "Litru": "LTR",
        "Litri": "LTR",
        "ml": "MLT",
        
        "m": "MTR",
        "Meter": "MTR",
        "Metru": "MTR",
        "Metri": "MTR",
        "cm": "CMT",
        "mm": "MMT",
        "km": "KMT",
        
        "m2": "MTK",
        "m²": "MTK",
        "sqm": "MTK",
        
        "m3": "MTQ",
        "m³": "MTQ",
        
        "Hour": "HUR",
        "Ora": "HUR",
        "Ore": "HUR",
        
        "Day": "DAY",
        "Zi": "DAY",
        "Zile": "DAY",
        
        "Box": "BX",
        "Cutie": "BX",
        "Cutii": "BX",
        
        "Set": "SET"
    }
    
    return uom_map.get(uom, "C62")  # Default: C62 (piece/unit)


def clean_html_description(text):
    """
    Remove HTML tags and clean up description text
    
    Args:
        text: HTML text
        
    Returns:
        Clean text string
    """
    
    if not text:
        return ""
    
    import re
    
    # Replace </td> with comma for table cell separation
    text = re.sub(r'</td>\s*<td>', ', ', text)
    
    # Replace <br>, </tr>, </p> with space
    text = re.sub(r'<br\s*/?>', ' ', text)
    text = re.sub(r'</tr>', ' ', text)
    text = re.sub(r'</p>', ' ', text)
    
    # Remove all remaining HTML tags
    text = re.sub(r'<[^>]+>', '', text)
    
    # Clean up whitespace
    text = re.sub(r'\s+', ' ', text)
    text = text.strip()
    
    return text


# ===== BULK EXPORT FUNCTIONALITY =====

@frappe.whitelist()
def sync_bulk_efactura(invoice_names):
    """
    Synchronize multiple Sales Invoices with E-Factura
    
    Args:
        invoice_names: JSON string with list of invoice names
        
    Returns:
        dict with success, count, processed, failed
    """
    
    try:
        # Parse invoice list
        if isinstance(invoice_names, str):
            invoice_names = json.loads(invoice_names)
        
        if not invoice_names or len(invoice_names) == 0:
            frappe.throw("Nu există facturi de sincronizat")
        
        frappe.logger().info(f"[E-FACTURA BULK] Sincronizăm {len(invoice_names)} Sales Invoices")
        
        results = {
            "success": [],
            "failed": []
        }
        
        # Process each invoice
        for invoice_name in invoice_names:
            try:
                result = sync_efactura(invoice_name)
                
                if result.get("success"):
                    results["success"].append({
                        "invoice": invoice_name,
                        "efactura_id": result.get("efactura_id")
                    })
                    
                    # Update status
                    frappe.db.set_value("Sales Invoice", invoice_name, {
                        "custom_efactura_status": "Success",
                        "custom_efactura_identificator": result.get("efactura_id")
                    })
                else:
                    results["failed"].append({
                        "invoice": invoice_name,
                        "error": "Sync failed"
                    })
                    
                    frappe.db.set_value("Sales Invoice", invoice_name, "custom_efactura_status", "Failed")
                    
            except Exception as e:
                frappe.logger().error(f"[E-FACTURA BULK] Error at {invoice_name}: {str(e)}")
                results["failed"].append({
                    "invoice": invoice_name,
                    "error": str(e)
                })
                
                frappe.db.set_value("Sales Invoice", invoice_name, "custom_efactura_status", "Failed")
                continue
        
        # Commit all status updates
        frappe.db.commit()
        
        frappe.logger().info(f"[E-FACTURA BULK] Completed! Success: {len(results['success'])}, Failed: {len(results['failed'])}")
        
        return {
            "success": True,
            "count": len(invoice_names),
            "processed": len(results["success"]),
            "failed": len(results["failed"]),
            "results": results
        }
        
    except Exception as e:
        frappe.log_error(str(e), "E-Factura Bulk Sync Exception")
        frappe.throw(f"Sincronizare bulk eșuată: {str(e)}")