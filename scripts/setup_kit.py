"""One-command environment checker & plugin/skill installer for Literature-Supp-Rescue."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "literature-supp-rescue"
SKILLS = ("supp-triage", "supp-execute", "supp-deliver")
REQUIRED_PKGS = ("requests", "bs4", "lxml", "pymupdf", "openpyxl", "urllib3", "scansci_pdf")


def discover_python() -> dict[str, Any]:
    home = Path.home()
    cands = [
        REPO_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
        home / ".scansci-pdf" / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
        Path(sys.executable),
    ]
    code = (
        "import importlib.util, json, sys; "
        f"pkgs={list(REQUIRED_PKGS)!r}; "
        "res={p: bool(importlib.util.find_spec(p)) for p in pkgs}; "
        "print(json.dumps({'exe': sys.executable, 'ver': list(sys.version_info[:3]), 'pkgs': res}))"
    )
    for cp in cands:
        if not cp.is_file() or "windowsapps" in str(cp).lower():
            continue
        try:
            r = subprocess.run([str(cp), "-c", code], capture_output=True, text=True, timeout=15)
            if r.returncode == 0 and r.stdout.strip():
                info = json.loads(r.stdout.strip().splitlines()[-1])
                info["missing"] = [k for k, v in info["pkgs"].items() if not v]
                if not info["missing"]:
                    return info
        except Exception:
            continue
    return {"exe": sys.executable, "ver": list(sys.version_info[:3]), "pkgs": {}, "missing": list(REQUIRED_PKGS)}


def _runtime_note(py_exe: str) -> str:
    return (
        f"\n> **本机安装根目录**：`{REPO_ROOT}`\n"
        f"> - 脚本目录：`{REPO_ROOT / 'scripts'}`\n"
        f"> - 共享校园预设：`{REPO_ROOT.parent / 'Literature-Rescue' / 'presets' / 'my_school.local.json'}`\n"
        f"> - 已验证 Python 3.11+ 解释器：`{py_exe}`\n\n"
    )


def _inject_note(md_path: Path, note: str) -> None:
    txt = md_path.read_text(encoding="utf-8")
    txt = re.sub(r"\n> \*\*本机安装根目录\*\*：[\s\S]*?\n\n", "\n", txt, count=1)
    m = re.match(r"^(---\r?\n[\s\S]*?\r?\n---[ \t]*\r?\n)", txt)
    if m:
        md_path.write_text(m.group(1) + note + txt[m.end():], encoding="utf-8")


def install_agy_plugin(dst: Path, note: str) -> str:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for fn in ("plugin.json", "README.md", "LICENSE", "NOTICE"):
        if (REPO_ROOT / fn).is_file():
            shutil.copy2(REPO_ROOT / fn, dst / fn)
    for sub in ("skills", "scripts", "vendor"):
        if (REPO_ROOT / sub).is_dir():
            shutil.copytree(REPO_ROOT / sub, dst / sub, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (dst / "rules").mkdir(exist_ok=True)
    (dst / "rules" / "AGENTS.md").write_text(
        (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").rstrip() + "\n" + note.strip() + "\n", encoding="utf-8"
    )
    for name in SKILLS:
        _inject_note(dst / "skills" / name / "SKILL.md", note)
    return str(dst)


def install_skills_dir(dst_root: Path, note: str) -> list[str]:
    dst_root.mkdir(parents=True, exist_ok=True)
    out: list[str] = []
    for name in SKILLS:
        dst = dst_root / name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(REPO_ROOT / "skills" / name, dst)
        _inject_note(dst / "SKILL.md", note)
        out.append(str(dst))
    return out


def install_dsh_bundle(profile_dir: Path) -> str:
    pkg_path = profile_dir / "package.json"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    bundles = pkg.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
    deps = pkg.setdefault("dependencies", {})
    pnpm_cjs = Path.home() / ".dsh" / "dsh-runtimes" / "dsh-primary-runtime" / "dependencies" / "pnpm" / "bin" / "pnpm.cjs"
    link_spec = "link:" + str(REPO_ROOT).replace("\\", "/")
    nm_dst = profile_dir / "node_modules" / PKG_NAME
    if deps.get(PKG_NAME) != link_spec or not nm_dst.exists():
        bak = profile_dir / f"package.json.before-{PKG_NAME}.bak"
        if not bak.exists():
            shutil.copy2(pkg_path, bak)
        linked_via_pnpm = False
        if pnpm_cjs.is_file():
            r = subprocess.run(
                ["node", str(pnpm_cjs), "--dir", str(profile_dir), "add", link_spec, "--offline"],
                capture_output=True, text=True,
            )
            linked_via_pnpm = (r.returncode == 0)
        if not linked_via_pnpm:
            nm_dst.parent.mkdir(parents=True, exist_ok=True)
            if nm_dst.is_symlink() or nm_dst.exists():
                nm_dst.unlink() if nm_dst.is_symlink() else shutil.rmtree(nm_dst)
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(nm_dst), str(REPO_ROOT)], check=True, capture_output=True)
            else:
                os.symlink(str(REPO_ROOT), str(nm_dst))
            deps[PKG_NAME] = link_spec
            pkg_path.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        bundles = pkg.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
    if PKG_NAME not in bundles:
        bundles.append(PKG_NAME)
        pkg_path.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "linked_and_registered (restart DSH to take effect)"


def main() -> None:
    ap = argparse.ArgumentParser(description="Check environment and install Literature-Supp-Rescue plugin/skills.")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--agents", default="auto", help="auto or comma-separated subset of agy,codex,claude,dsh")
    args = ap.parse_args()
    py = discover_python()
    home = Path.home()
    dsh_profile = home / ".dsh" / "profiles" / "desktop"
    detected: dict[str, str] = {}
    if (home / ".gemini" / "config").is_dir():
        detected["agy"] = str(home / ".gemini" / "config" / "plugins" / PKG_NAME)
    if (home / ".codex").is_dir():
        detected["codex"] = str(home / ".codex" / "skills")
    if (home / ".claude").is_dir():
        detected["claude"] = str(home / ".claude" / "skills")
    if (dsh_profile / "package.json").is_file():
        detected["dsh"] = str(dsh_profile)
    report: dict[str, Any] = {"repo": str(REPO_ROOT), "python": py, "detected_agents": detected, "installed": {}}
    if args.install:
        note = _runtime_note(py["exe"])
        targets = list(detected.keys()) if args.agents == "auto" else [x.strip().lower() for x in args.agents.split(",") if x.strip()]
        if "agy" in targets and "agy" in detected:
            report["installed"]["agy"] = install_agy_plugin(Path(detected["agy"]), note)
        if "codex" in targets and "codex" in detected:
            report["installed"]["codex"] = install_skills_dir(Path(detected["codex"]), note)
        if "claude" in targets and "claude" in detected:
            report["installed"]["claude"] = install_skills_dir(Path(detected["claude"]), note)
        if "dsh" in targets and "dsh" in detected:
            report["installed"]["dsh"] = install_dsh_bundle(Path(detected["dsh"]))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
