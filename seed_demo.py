#!/usr/bin/env python3
"""Seed synthetic demo data and printable assets for ParkPulse.

The server now bootstraps the same registry automatically. This script remains
useful for refreshing demo credentials and generating printable paper plates.

Run once (optional):
    python seed_demo.py
    python seed_demo.py --force
"""
from __future__ import annotations

import html
import json
import os
import sys
from pathlib import Path

import db_schema
import demo_data

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("PARKPULSE_DB", str(ROOT / "parkpulse.db")))
DEMO_DIR = ROOT / "demo_assets"

# Printed only. This plate is deliberately absent from the registry so the
# camera workflow can demonstrate a confident OCR read followed by a server
# denial rather than a local normalization failure.
TEST_PLATES = ("ZZZ9999",)


def generate_qr_svg(data: str, label: str) -> str:
    """Return a real QR SVG when qrcode is installed, otherwise a clear ID card.

    The fallback is deliberately labelled as a sticker ID card, not a QR code,
    so the demonstration never claims a scannable code that does not exist.
    """
    try:
        import qrcode  # type: ignore
        import qrcode.image.svg  # type: ignore

        image = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage)
        qr_markup = image.to_string().decode("utf-8")
        qr_markup = qr_markup[qr_markup.index("<svg"):]
        return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="220" height="270" viewBox="0 0 220 270">
  <rect width="220" height="270" fill="white" stroke="#333" stroke-width="2" rx="8"/>
  <g transform="translate(10,10) scale(0.5)">{qr_markup}</g>
  <text x="110" y="222" text-anchor="middle" font-family="Arial" font-size="12" font-weight="bold" fill="#222">{html.escape(label)}</text>
  <text x="110" y="240" text-anchor="middle" font-family="monospace" font-size="10" fill="#555">{html.escape(data)}</text>
  <text x="110" y="258" text-anchor="middle" font-family="Arial" font-size="9" fill="#888">ParkPulse Demo Sticker</text>
</svg>'''
    except Exception:
        return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="220" height="270" viewBox="0 0 220 270">
  <rect width="220" height="270" fill="white" stroke="#333" stroke-width="2" rx="8"/>
  <rect x="20" y="20" width="180" height="160" fill="#f4f4f4" stroke="#999" stroke-width="1" rx="4"/>
  <text x="110" y="82" text-anchor="middle" font-family="Arial" font-size="12" font-weight="bold" fill="#333">STICKER ID CARD</text>
  <text x="110" y="104" text-anchor="middle" font-family="Arial" font-size="9" fill="#666">Not a QR code — type this ID</text>
  <text x="110" y="134" text-anchor="middle" font-family="monospace" font-size="13" fill="#111">{html.escape(data)}</text>
  <text x="110" y="222" text-anchor="middle" font-family="Arial" font-size="12" font-weight="bold" fill="#222">{html.escape(label)}</text>
  <text x="110" y="240" text-anchor="middle" font-family="Arial" font-size="9" fill="#888">ParkPulse Demo Sticker</text>
</svg>'''


def generate_plate_svg(plate: str) -> str:
    """Generate a printable SVG plate image for camera recognition."""
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="300" height="80" viewBox="0 0 300 80">
  <rect width="300" height="80" fill="white" stroke="#222" stroke-width="3" rx="6"/>
  <rect x="4" y="4" width="292" height="72" fill="none" stroke="#ccc" stroke-width="1" rx="4"/>
  <text x="150" y="12" text-anchor="middle" font-family="Arial" font-size="8" fill="#888">REPUBLIC OF THE PHILIPPINES</text>
  <text x="150" y="52" text-anchor="middle" font-family="'Arial Black', sans-serif" font-size="32" font-weight="900" fill="#111" letter-spacing="4">{plate}</text>
  <text x="150" y="72" text-anchor="middle" font-family="Arial" font-size="8" fill="#888">DEMO — NOT AN OFFICIAL PLATE</text>
</svg>'''


def write_print_sheet(path: Path):
    """One-page printable sheet with every demo plate at camera-friendly size."""
    cards = []
    for v in demo_data.VEHICLES:
        student = demo_data.STUDENTS[v["student_idx"]]
        status = "REVOKED" if v["status"] == "revoked" else (
            "EXPIRED" if v["expiry"] < "2026-11-29" else "ACTIVE"
        )
        cards.append(f'''<div class="card">
  <img src="plates/{v['plate']}.svg" alt="{v['plate']}"/>
  <div class="meta"><strong>{v['plate']}</strong><span>{html.escape(student['name'])} · {v['sticker']} · {status}</span></div>
</div>''')
    for plate in TEST_PLATES:
        cards.append(f'''<div class="card">
  <img src="plates/{plate}.svg" alt="{plate}"/>
  <div class="meta"><strong>{plate}</strong><span>Denial test · UNREGISTERED</span></div>
</div>''')
    path.write_text(f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"/>
<title>ParkPulse printable demo plates</title>
<style>
  @page {{ margin: 12mm; }}
  body {{ font-family: Arial, Helvetica, sans-serif; color:#111; margin:0; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  p {{ font-size: 12px; color:#444; margin: 0 0 16px; }}
  .grid {{ display:grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }}
  .card {{ border:1px solid #bbb; border-radius:6px; padding:10px; page-break-inside: avoid; }}
  .card img {{ width:100%; height:auto; display:block; }}
  .meta {{ display:flex; justify-content:space-between; gap:8px; font-size:11px; margin-top:6px; }}
  .meta span {{ color:#555; text-align:right; }}
</style></head><body>
<h1>Mapúa ParkPulse — printable demo plates</h1>
<p>Print at 100% scale on white paper. Hold the plate flat and well-lit in front of the entrance camera.
These are demonstration plates, not official documents. Sticker validity is checked in the registry;
a physical sticker scan is not required for the paper-plate prototype.</p>
<div class="grid">{''.join(cards)}</div>
</body></html>''', encoding="utf-8")


def main():
    conn = db_schema.init_db(DB_PATH)
    force = "--force" in sys.argv
    summary = demo_data.ensure_demo_data(conn, force=force)

    DEMO_DIR.mkdir(exist_ok=True)
    stickers_dir = DEMO_DIR / "stickers"
    plates_dir = DEMO_DIR / "plates"
    stickers_dir.mkdir(exist_ok=True)
    plates_dir.mkdir(exist_ok=True)

    for v in demo_data.VEHICLES:
        s = demo_data.STUDENTS[v["student_idx"]]
        (stickers_dir / f"{v['sticker']}.svg").write_text(
            generate_qr_svg(v["sticker"], f"{s['name']} - {v['plate']}"), encoding="utf-8"
        )
        (plates_dir / f"{v['plate']}.svg").write_text(
            generate_plate_svg(v["plate"]), encoding="utf-8"
        )
    for plate in TEST_PLATES:
        (plates_dir / f"{plate}.svg").write_text(
            generate_plate_svg(plate), encoding="utf-8"
        )

    registry = {
        "formats": ["LLLDDDD", "LLLDDDL"],
        "registered": {
            v["plate"]: {
                "sticker": v["sticker"],
                "student": demo_data.STUDENTS[v["student_idx"]]["student_id"],
            }
            for v in demo_data.VEHICLES
        },
    }
    (ROOT / "demo_plates.json").write_text(
        json.dumps(registry, indent=2), encoding="utf-8"
    )
    write_print_sheet(DEMO_DIR / "print_plates.html")

    print(f"Seeded {summary['students']} students, {summary['vehicles']} vehicles, "
          f"{summary['cameras']} cameras")
    print(f"Demo sticker cards: {stickers_dir}")
    print(f"Demo plate SVGs:    {plates_dir}")
    print(f"Printable sheet:    {DEMO_DIR / 'print_plates.html'}")
    print(f"Demo plate registry: {ROOT / 'demo_plates.json'}")
    print(f"Database:           {DB_PATH}")
    print()
    print("Demo credentials:")
    print(f"  {'Student ID':<14} {'Name':<22} {'Password':<20} {'Plate':<10} {'Sticker':<16} Status")
    print(f"  {'-'*14} {'-'*22} {'-'*20} {'-'*10} {'-'*16} {'-'*10}")
    for i, s in enumerate(demo_data.STUDENTS):
        v = demo_data.VEHICLES[i]
        status = "EXPIRED" if v["expiry"] < "2026-11-29" else (
            "REVOKED" if v["status"] == "revoked" else "Active"
        )
        print(f"  {s['student_id']:<14} {s['name']:<22} {s['password']:<20} "
              f"{v['plate']:<10} {v['sticker']:<16} {status}")
    print()
    print("Admin: admin.demo / DemoAdmin#26")


if __name__ == "__main__":
    main()
