"""Package tracking tool: queries lastscanned.com (551 carriers, free
tier) with package.place as a fallback. An optional lastscanned API
key (app setting `tracking_api_key`) raises the daily limit from
1 to 5 lookups.
"""

import re

import httpx

from ..settings_store import get_app_setting

TIMEOUT = 20.0
MAX_EVENTS = 8


async def _lastscanned(number: str) -> dict | None:
    headers = {}
    try:
        key = get_app_setting("tracking_api_key")
    except Exception:  # noqa: BLE001 - DB may be unavailable in tests
        key = None
    if key:
        headers["Authorization"] = f"Bearer {key}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.get(f"https://api.lastscanned.com/v1/track/{number}", headers=headers)
    if r.status_code == 404:
        return {"error": "not_found"}
    if r.status_code == 429:
        return {"error": "rate_limited"}
    r.raise_for_status()
    data = r.json()
    err = data.get("error")
    if isinstance(err, dict):
        code = err.get("code", "")
        if "rate" in code or "limit" in code or "quota" in code:
            return {"error": "rate_limited"}
        return {"error": "not_found", "detail": err.get("message", "")}
    if err:
        return {"error": "not_found", "detail": str(err)}
    return data


async def _packageplace(number: str) -> dict | None:
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.get(f"https://package.place/api/track/{number}")
    r.raise_for_status()
    data = r.json()
    if not data:
        return None
    # {"FEDEX": [{status, timestamp, location}, ...], ...}
    out = {"carrier": next(iter(data)), "status": None, "events": []}
    for carrier, events in data.items():
        out["carrier"] = carrier
        out["events"] = [
            {
                "timestamp": e.get("timestamp"),
                "description": e.get("status"),
                "location": e.get("location") if isinstance(e.get("location"), str) else None,
            }
            for e in (events or [])
        ]
        if out["events"]:
            out["status"] = out["events"][0].get("description")
        break
    return out


def _fmt_lastscanned(d: dict) -> str:
    if d.get("error") == "not_found":
        return "Tracking not found — the carrier hasn't received the package yet, the number may be invalid, or the carrier doesn't share data."
    if d.get("error") == "rate_limited":
        return "Tracking lookup limit reached for today — try again tomorrow or add a lastscanned API key in Settings."
    carrier = d.get("carrier") or "unknown"
    status = d.get("statusDescription") or d.get("status") or "unknown"
    lines = [f"Carrier: {carrier} — Status: {status}"]
    if d.get("deliveredAt"):
        lines.append(f"Delivered: {d['deliveredAt'][:10]}")
    if d.get("estimatedDelivery"):
        lines.append(f"Estimated delivery: {d['estimatedDelivery'][:10]}")
    events = d.get("events") or []
    if events:
        lines.append("Recent scans:")
        for e in events[:MAX_EVENTS]:
            ts = (e.get("timestamp") or e.get("localTime") or "")[:16].replace("T", " ")
            loc = e.get("location") or ""
            lines.append(f"- {ts} {e.get('description') or e.get('status')} {loc}".strip())
    return "\n".join(lines)


def _fmt_generic(d: dict) -> str:
    carrier = d.get("carrier") or "unknown"
    status = d.get("status") or "unknown"
    lines = [f"Carrier: {carrier} — Status: {status}"]
    for e in (d.get("events") or [])[:MAX_EVENTS]:
        ts = (e.get("timestamp") or "")[:16].replace("T", " ")
        lines.append(f"- {ts} {e.get('description')} {e.get('location') or ''}".strip())
    return "\n".join(lines)


def _carrier_page(number: str) -> str | None:
    """Best-effort carrier detection → direct tracking page URL.
    Carrier sites are bot-walled to plain HTTP, so these are meant for
    the browser tools, not server-side scraping."""
    n = number.strip().replace(" ", "").upper()
    # UK carriers first — their formats are distinctive
    if re.fullmatch(r"[A-Z]{2}\d{9}GB", n) and not n.startswith(("EA", "EB", "EC", "ED", "EE", "CP")):
        return f"Royal Mail — https://www.royalmail.com/track-your-item#/tracking-results/{n}"
    if re.fullmatch(r"(JD|JJD)\d{16}", n) or re.fullmatch(r"8YDR\d{9}", n):
        return f"InPost UK (ex-Yodel) — https://inpost.co.uk/tracking"
    if n.startswith("1Z"):
        return f"UPS — https://www.ups.com/track?tracknum={n}&loc=en_US"
    if re.fullmatch(r"[A-Z0-9]{16}", n) and n[0].isalpha():
        return f"Evri (guessed) — https://www.evri.com/track/parcel/{n}"
    if n.isdigit():
        if len(n) == 10:
            return f"DHL Express (guessed) — https://www.dhl.com/en/express/tracking.html?AWB={n}"
        if n.startswith("96") and len(n) in (12, 14, 15, 20, 22):
            return f"FedEx — https://www.fedex.com/fedextrack/?trknbr={n}"
        if n.startswith("9") and len(n) in (20, 22, 26, 30, 34):
            return f"USPS (guessed) — https://tools.usps.com/go/TrackConfirmAction?tLabels={n}"
        if len(n) in (12, 14, 15):
            return f"FedEx (guessed) — https://www.fedex.com/fedextrack/?trknbr={n}"
    return None


def _with_hint(text: str, number: str) -> str:
    page = _carrier_page(number)
    if page:
        text += (f"\n\nCarrier site: {page}\n(CARRIER SITES BLOCK PLAIN HTTP — if you need "
                 "live/fresher data or the API had none, open this URL with the browser tools.)")
    return text


async def track_package(number: str) -> str:
    number = number.strip().replace(" ", "")
    if not number:
        return "No tracking number provided."
    ls_error = None
    try:
        d = await _lastscanned(number)
        if d and "error" not in d:
            return _with_hint(_fmt_lastscanned(d), number)
        ls_error = d.get("error") if d else None
    except Exception:  # noqa: BLE001 - fall through to package.place
        pass
    try:
        d = await _packageplace(number)
        if d:
            return _with_hint(_fmt_generic(d), number)
    except Exception:  # noqa: BLE001
        pass
    if ls_error == "rate_limited":
        return _with_hint(_fmt_lastscanned({"error": "rate_limited"}), number)
    if ls_error == "not_found":
        return _with_hint(_fmt_lastscanned({"error": "not_found"}), number)
    return _with_hint(
        "No tracking data found for that number on either provider. "
        "The package may not be registered yet, or the carrier doesn't share tracking data.",
        number)


TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "track_package",
            "description": "Track a package/shipment by tracking number. Returns carrier, current status, and recent scan events. Works with 500+ carriers. Also returns the carrier's direct tracking-page URL — if the API has no data or looks stale, open that URL with the browser tools (carrier sites block plain HTTP).",
            "parameters": {
                "type": "object",
                "properties": {
                    "number": {"type": "string", "description": "The tracking number to look up"},
                },
                "required": ["number"],
            },
        },
    },
]
