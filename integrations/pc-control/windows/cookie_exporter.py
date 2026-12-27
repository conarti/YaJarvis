import json
import os
from pathlib import Path
from typing import Any

BASE_DIR = Path(os.path.expandvars(r"%LOCALAPPDATA%\YaJarvis-PC"))
COOKIES_EXPORT_FILE = BASE_DIR / "cookies.json"


def export_browser_cookies(domain_filter: str = "") -> dict[str, Any]:
    """Читает подготовленный пользователем файл кук (формат Cookie-Editor JSON или Playwright storageState)."""
    if not COOKIES_EXPORT_FILE.exists():
        return {
            "ok": False,
            "browser": "file",
            "count": 0,
            "cookies": [],
            "hint": f"Положите экспортированный JSON кук в {COOKIES_EXPORT_FILE}",
        }
    raw = json.loads(COOKIES_EXPORT_FILE.read_text(encoding="utf-8"))
    items = raw.get("cookies", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    q = domain_filter.strip().lower()
    out: list[dict[str, Any]] = []
    same_site_norm = {
        "no_restriction": "None",
        "unspecified": "Lax",
        "lax": "Lax",
        "strict": "Strict",
        "none": "None",
    }
    for c in items:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        if not domain or not name:
            continue
        if q and q not in domain.lower():
            continue
        secure = bool(c.get("secure", False))
        raw_ss = str(c.get("sameSite") or "Lax").strip().lower()
        ss = same_site_norm.get(raw_ss, "Lax")
        if ss == "None" and not secure:
            ss = "Lax"
        exp_raw = c.get("expires", c.get("expirationDate", -1))
        try:
            exp = float(exp_raw) if exp_raw is not None else -1.0
        except (TypeError, ValueError):
            exp = -1.0
        out.append({
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(c.get("path") or "/"),
            "expires": exp,
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": secure,
            "sameSite": ss,
        })
    return {
        "ok": True,
        "browser": "cookies.json",
        "count": len(out),
        "cookies": out,
    }
