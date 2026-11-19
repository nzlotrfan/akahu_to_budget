"""Mirror Akahu pending transactions into YNAB as uncleared transactions.

This copies how YNAB treats pending transactions in its own direct import:

1. Each Akahu pending transaction is created in YNAB as an *uncleared*
   transaction with no import_id. YNAB treats it as user-entered, and the memo
   starts with a marker that records the original amount.
2. When the transaction settles, the normal sync posts it with an import_id.
   YNAB then matches it to the pending transaction itself (same account, same
   amount, date within 10 days) and marks the result cleared.
3. Each run, pending transactions that YNAB has matched get the marker
   removed. Unmatched ones that Akahu no longer reports as pending (the
   authorisation was cancelled, or it settled at a different amount) are
   deleted. If the user edited one in YNAB, it is kept and a warning is logged.

Akahu gives pending transactions no stable ID, so a pending transaction is
identified by its (date, amount).
"""

from datetime import date, timedelta
import decimal
import logging
import re

import requests

from modules.transaction_handler import convert_to_nzt

PENDING_MARKER_RE = re.compile(r"^\[pending (-?\d+\.\d{2})\] ?")

# Card pending descriptions end with masked card number, last four digits,
# and DD/MM [HH:MM], e.g. "Glendene Bakery 524651****** 2382 19/11 13:06".
CARD_SUFFIX_RE = re.compile(r"\s+\d{4,6}\*+\s*\d{4}\s+\d{2}/\d{2}(\s+\d{2}:\d{2})?$")

# Pending authorisations normally expire within about a week. This lookback
# makes sure we still find any marker transactions older than that.
YNAB_PENDING_LOOKBACK = timedelta(days=60)


def _to_milliunits(dollars):
    return int(decimal.Decimal(str(dollars)) * 1000)


def _format_marker(amount_milliunits):
    dollars = decimal.Decimal(amount_milliunits) / 1000
    return f"[pending {dollars:.2f}]"


def parse_pending_marker(memo):
    """Return (original_amount_milliunits, memo_without_marker), or None if unmarked."""
    if not memo:
        return None
    match = PENDING_MARKER_RE.match(memo)
    if not match:
        return None
    return _to_milliunits(match.group(1)), memo[match.end():]


def pending_payee_name(description):
    """Strip the card number/time suffix banks add to pending descriptions."""
    return CARD_SUFFIX_RE.sub("", description).strip() or description


def get_akahu_pending(akahu_account_id, akahu_endpoint, akahu_headers):
    """Fetch the current pending transactions for an Akahu account."""
    url = f"{akahu_endpoint}/accounts/{akahu_account_id}/transactions/pending"
    try:
        response = requests.get(url, headers=akahu_headers, timeout=30)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise RuntimeError(
            f"Failed to fetch pending transactions from Akahu for account "
            f"{akahu_account_id}: {e}"
        ) from None

    body = response.json()
    if "items" not in body:
        raise RuntimeError(
            f"Unexpected Akahu pending response for account {akahu_account_id}: "
            f"missing 'items' (keys: {sorted(body)})"
        )
    return body["items"]


def _pending_to_ynab(item, ynab_account_id):
    """Convert one Akahu pending item to a YNAB transaction payload."""
    try:
        amount = _to_milliunits(item["amount"])
        description = str(item["description"]).strip()
        txn_date = convert_to_nzt(item["date"])
    except (KeyError, decimal.InvalidOperation, TypeError) as e:
        raise RuntimeError(
            f"Malformed Akahu pending transaction {item!r}: {e}"
        ) from None
    if txn_date is None:
        raise RuntimeError(f"Unparseable date on Akahu pending transaction {item!r}")

    return {
        "account_id": ynab_account_id,
        "date": txn_date,
        "amount": amount,
        "payee_name": pending_payee_name(description)[:200],
        "memo": f"{_format_marker(amount)} {description}"[:500],
        "cleared": "uncleared",
        "flag_color": "red",
    }


def _ynab_request(method, uri, ynab_headers, action, **kwargs):
    try:
        response = requests.request(
            method, uri, headers=ynab_headers, timeout=30, **kwargs
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        detail = ""
        if getattr(e, "response", None) is not None:
            detail = f" - response: {e.response.text[:500]}"
        raise RuntimeError(f"YNAB request failed while {action}: {e}{detail}") from None
    return response


def _get_marked_ynab_transactions(
    ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
):
    since = (date.today() - YNAB_PENDING_LOOKBACK).isoformat()
    uri = (
        f"{ynab_endpoint}budgets/{ynab_budget_id}"
        f"/accounts/{ynab_account_id}/transactions"
    )
    response = _ynab_request(
        "GET", uri, ynab_headers, "fetching account transactions",
        params={"since_date": since},
    )
    transactions = response.json()["data"]["transactions"]

    marked = []
    for txn in transactions:
        if txn.get("deleted"):
            continue
        parsed = parse_pending_marker(txn.get("memo"))
        if parsed is None:
            continue
        original_amount, memo_without_marker = parsed
        marked.append({
            **txn,
            "_original_amount": original_amount,
            "_memo_without_marker": memo_without_marker,
        })
    return marked


def _is_settled(txn):
    """True once YNAB has matched the marker transaction to a settled import."""
    return (
        txn.get("cleared") != "uncleared"
        or bool(txn.get("import_id"))
        or bool(txn.get("matched_transaction_id"))
    )


def sync_pending_to_ynab(
    akahu_account_id,
    ynab_budget_id,
    ynab_account_id,
    akahu_endpoint,
    akahu_headers,
    ynab_endpoint,
    ynab_headers,
):
    """Make YNAB's uncleared pending transactions match Akahu's pending list.

    Run this *after* the settled transactions have been loaded, so YNAB has
    already matched anything that settled during this run.

    Returns a dict of counts: created, deleted, settled, kept_edited.
    """
    pending_items = get_akahu_pending(akahu_account_id, akahu_endpoint, akahu_headers)
    desired = [_pending_to_ynab(item, ynab_account_id) for item in pending_items]

    marked = _get_marked_ynab_transactions(
        ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
    )
    settled = [t for t in marked if _is_settled(t)]
    open_pending = [t for t in marked if not _is_settled(t)]

    transactions_uri = f"{ynab_endpoint}budgets/{ynab_budget_id}/transactions"
    counts = {"created": 0, "deleted": 0, "settled": 0, "kept_edited": 0}

    # 1. Compare by (date, original amount). A transaction that has settled can
    #    still be in Akahu's pending list for a while, so a settled marker
    #    transaction also counts as present, which stops it being re-created.
    #    Its marker stays until Akahu stops listing it as pending.
    def by_key(txns):
        grouped = {}
        for txn in txns:
            grouped.setdefault((txn["date"], txn["_original_amount"]), []).append(txn)
        return grouped

    open_by_key = by_key(open_pending)
    settled_by_key = by_key(settled)

    to_create = []
    for d in desired:
        key = (d["date"], d["amount"])
        if open_by_key.get(key):
            open_by_key[key].pop()
        elif settled_by_key.get(key):
            settled_by_key[key].pop()
        else:
            to_create.append(d)

    # 2. Remove the marker from settled transactions that Akahu no longer
    #    lists as pending.
    finished = [txn for txns in settled_by_key.values() for txn in txns]
    if finished:
        _ynab_request(
            "PATCH", transactions_uri, ynab_headers, "removing pending markers",
            json={"transactions": [
                {"id": t["id"], "memo": t["_memo_without_marker"]} for t in finished
            ]},
        )
        counts["settled"] = len(finished)
        logging.info(
            f"{len(finished)} pending transaction(s) settled and matched in YNAB"
        )

    # 3. Any open pending transaction left over is no longer pending in Akahu,
    #    and YNAB did not match it to a settled import.
    stale = [txn for txns in open_by_key.values() for txn in txns]
    for txn in stale:
        if txn["amount"] != txn["_original_amount"]:
            counts["kept_edited"] += 1
            logging.warning(
                f"Pending transaction '{txn.get('payee_name')}' on {txn['date']} is no "
                f"longer pending in Akahu, but its amount was edited in YNAB "
                f"({txn['_original_amount'] / 1000:.2f} -> {txn['amount'] / 1000:.2f}) "
                f"so it was not deleted. Check YNAB for a duplicate of the "
                f"settled transaction. YNAB id: {txn['id']}"
            )
            continue
        _ynab_request(
            "DELETE", f"{transactions_uri}/{txn['id']}", ynab_headers,
            f"deleting stale pending transaction {txn['id']}",
        )
        counts["deleted"] += 1
        logging.info(
            f"Removed pending transaction no longer reported by Akahu: "
            f"{txn.get('payee_name')} {txn['amount'] / 1000:.2f} on {txn['date']}"
        )

    # 4. Create the new pending transactions.
    if to_create:
        _ynab_request(
            "POST", transactions_uri, ynab_headers, "creating pending transactions",
            json={"transactions": to_create},
        )
        counts["created"] = len(to_create)
        for d in to_create:
            logging.info(
                f"Added pending: {d['payee_name']} "
                f"{d['amount'] / 1000:.2f} on {d['date']}"
            )

    logging.info(
        f"Pending sync: {len(desired)} pending in Akahu, "
        f"{counts['created']} created, {counts['deleted']} removed, "
        f"{counts['settled']} settled, {counts['kept_edited']} kept (edited)"
    )
    return counts
