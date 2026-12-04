"""`python -m toast` — the Toast side of the Zoho Books cycle (see Taskfile: zoho:toast-*)."""
from __future__ import annotations

import sys
from pathlib import Path

import click

from toast import INPUTS_DIR
from toast.mapping import load as load_mapping
from toast.preview import collect, format_deposit, format_summary

_DATE = click.DateTime(formats=["%Y-%m-%d"])


@click.group()
def cli() -> None:
    """Toast exports: download the reports, preview the deposit splits."""


@cli.command("export")
@click.option("--from", "from_date", type=_DATE, default=None,
              help="Payout range start (default: day after the latest payout zip).")
@click.option("--to", "to_date", type=_DATE, default=None, help="Payout range end (default: today).")
@click.option("--inputs-dir", type=click.Path(file_okay=False, path_type=Path), default=INPUTS_DIR, hidden=True)
@click.option("--no-window", is_flag=True, default=False,
              help="Never open a browser window: a login the credentials cannot complete exits 3 at once "
                   "(for unattended runs; TOAST_EXPORT_NO_WINDOW=1 does the same).")
def export(from_date, to_date, inputs_dir, no_window):
    """Download Toast payout-overview + per-day sales-summary zips.

    Skips files already present; opens a browser only when something is
    missing; asks you to log in to Toast only when Toast asks. Exit 0 means
    every planned file was re-verified on disk.
    """
    from toast.export import run_export

    code = run_export(inputs_dir, from_date.date() if from_date else None,
                      to_date.date() if to_date else None, say=click.echo,
                      allow_window=False if no_window else None)
    sys.exit(code)


@cli.command()
@click.option("--from", "from_date", type=_DATE, default=None,
              help="Only preview payouts settled on or after this date.")
@click.option("--to", "to_date", type=_DATE, default=None,
              help="Only preview payouts settled on or before this date.")
def preview(from_date, to_date):
    """Print the previewed deposit split for every Mercury Toast credit in the range."""
    mapping = load_mapping()
    if mapping.has_placeholders():
        click.echo("WARNING: toast_mapping.yaml still contains TODO placeholders.", err=True)
    fd = from_date.date() if from_date else None
    td = to_date.date() if to_date else None
    result = collect(mapping, from_date=fd, to_date=td)
    for d in result.deposits:
        click.echo(format_deposit(d))
        click.echo()
    click.echo("-" * 78)
    click.echo(format_summary(result, fd, td))
    sys.exit(1 if result.has_problems else 0)


@cli.command("mercury-transactions")
@click.option("--from", "from_date", type=_DATE, required=True, help="Window start (inclusive).")
@click.option("--to", "to_date", type=_DATE, required=True, help="Window end (inclusive).")
@click.option("--refresh-mercury", is_flag=True, default=False,
              help="Bypass the local Mercury cache and re-fetch from the API.")
def mercury_transactions(from_date, to_date, refresh_mercury):
    """Print Mercury transactions for the Toast deposit account in the window."""
    from toast.mercury import MercuryCache, MercuryClient, MercuryError, get_transactions, resolve_toast_account_id

    fd, td = from_date.date(), to_date.date()
    try:
        client = MercuryClient()
        account_id = resolve_toast_account_id(client)
        txns = get_transactions(client, MercuryCache(), account_id, fd, td, force_refresh=refresh_mercury)
    except MercuryError as e:
        click.echo(f"ERROR: {e}", err=True)
        sys.exit(2)
    txns = sorted(txns, key=lambda t: t.get("postedAt") or "")
    click.echo(f"{'POSTED':<12} {'CREATED':<12} {'AMOUNT':>12}  {'STATUS':<10} DESCRIPTION")
    click.echo("-" * 90)
    for t in txns:
        posted = (t.get("postedAt") or "")[:10] or "(pending)"
        created = (t.get("createdAt") or "")[:10]
        desc = (t.get("bankDescription") or t.get("note") or t.get("counterpartyName") or "")[:55]
        click.echo(f"{posted:<12} {created:<12} {t.get('amount', 0):>12.2f}  {t.get('status', ''):<10} {desc}")
    click.echo(f"\n{len(txns)} transaction(s) in {fd} .. {td}.")


if __name__ == "__main__":
    cli()
