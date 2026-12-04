"""Toast POS exports for the Zoho Books reconciliation.

Downloads the payout-overview and sales-summary reports from Toast's admin
site (`toast.export`), parses them (`toast.parsers`), and builds one previewed
deposit per Mercury bank credit with the line items the ledger posts
(`toast.builder`, `toast.preview`). Extracted on 2026-12-03 from the retired
Xero project's `toast_xero` package; Zoho Books replaced Xero on 2026-11-17.

Where things live (override the inputs folder with TOAST_INPUTS_DIR):
  finance-tools/data/toast/          the downloaded Toast zips (gitignored)
  finance-tools/data/toast/.mercury_cache.json
  finance-tools/toast_mapping.yaml   Toast category -> account code + sign
  finance-tools/.env                 MERCURY_API_TOKEN, MERCURY_INCOME_ACCOUNT_ID,
                                     TOAST_USERNAME / TOAST_PASSWORD (headless login)
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
INPUTS_DIR = Path(os.getenv("TOAST_INPUTS_DIR") or ROOT / "data" / "toast")
CONFIG_PATH = ROOT / "toast_mapping.yaml"
