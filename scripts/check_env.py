"""Check shared .scansci-pdf/venv dependencies and vendor/jsd import health."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
JSD_DIR = REPO_ROOT / "vendor" / "jsd"

CORE_PKGS = {
    "requests": "requests",
    "bs4": "beautifulsoup4",
    "lxml": "lxml",
    "pymupdf": "pymupdf",
    "openpyxl": "openpyxl",
    "urllib3": "urllib3",
    "scansci_pdf": "scansci-pdf",
}
OPTIONAL_PKGS = {
    "patchright": "patchright",
    "playwright": "playwright",
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodome",
    "pytest": "pytest",
    "scrapling": "scrapling (optional, skipped in v1)",
}


def check_modules(mapping: dict[str, str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for mod in mapping:
        try:
            m = importlib.import_module(mod)
            out[mod] = str(getattr(m, "__version__", "ok"))
        except Exception:
            out[mod] = None
    return out


def check_jsd_imports() -> dict[str, str]:
    if str(JSD_DIR) not in sys.path:
        sys.path.insert(0, str(JSD_DIR))
    res: dict[str, str] = {}
    for mod in ("supp_finder", "oa_resolver", "repository_resolver", "discovery_state", "playwright_utils"):
        try:
            importlib.import_module(mod)
            res[mod] = "ok"
        except Exception as exc:
            res[mod] = f"ERR: {type(exc).__name__}: {exc}"
    return res


def main() -> None:
    core = check_modules(CORE_PKGS)
    opt = check_modules(OPTIONAL_PKGS)
    jsd = check_jsd_imports()
    missing_core = [CORE_PKGS[k] for k, v in core.items() if not v]
    report = {
        "python": sys.executable,
        "version": list(sys.version_info[:3]),
        "core_packages": core,
        "missing_core": missing_core,
        "optional_packages": opt,
        "vendor_jsd_imports": jsd,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if missing_core or any(v != "ok" for v in jsd.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
