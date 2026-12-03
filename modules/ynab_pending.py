"""Mirror Akahu pending transactions into YNAB and settle them in place.

Akahu gives pending transactions no ID, and a settled transaction carries no
reference to the pending one it replaces. So this module:

1. Creates each Akahu pending transaction in YNAB as an *uncleared import*
   with our own import_id, "AKP:<amount>:<date>:<random>". Because it is an
   import, YNAB applies the user's payee rename rules to it. The amount and
   date in the ID are the bank's original values, used to recognise it later.
2. Pairs each newly settled Akahu transaction with an open pending one in the
   same account: same original amount, settled date from SETTLE_DAYS_BEFORE
   days before to SETTLE_DAYS_AFTER days after the pending date. Ties go to
   the closest payee name, then the closest date. The pending transaction is
   updated in place (cleared, settled date), so the user's payee, category
   and memo stay put, and the settled transaction is not imported separately.
3. Records each pairing in the mapping file under LINKS_KEY (settled Akahu
   ID -> YNAB transaction ID), because the sync re-fetches recent settled
   transactions every run and YNAB's import_id de-duplication cannot catch
   them. Links are pruned once they fall outside that re-fetch window.
4. Handles open pending transactions that Akahu no longer lists:
   - Akahu sometimes re-dates a pending transaction. If a new pending one has
     the same amount, a compatible name and a date within REDATE_DAYS, the
     existing YNAB transaction stands in for it instead of being recreated.
   - Ones the user has taken over (approved, cleared, or changed the amount)
     are never deleted. They stay open for SETTLE_DAYS_AFTER days in case the
     settled transaction arrives late, then are flagged and a warning logged
     for the user to resolve. Clearing one marks it as intended, which stops
     the warnings.
   - Anything else is deleted (a cancelled authorisation, or one that settled
     at a different amount and was imported normally).

It also stops YNAB matching bank transactions to the wrong manual entry.
YNAB matches any transaction imported with an import_id to an unmatched
manual entry with the same amount up to about 10 days away, and does not
always pick the closest one. So:

5. Before importing, each settled transaction that did not settle a pending
   one is paired with an uncleared manual entry in the same account: same
   amount, date within MANUAL_MATCH_DAYS, closest date first, then closest
   payee name. The manual entry is cleared in place (its date, payee,
   category and memo are left alone) and the pairing is recorded under
   LINKS_KEY like a settled pending one.
6. After importing, any new transaction YNAB matched to an entry more than
   MANUAL_MATCH_DAYS away is flagged and a warning logged for the user to
   check, because it may have been matched to the wrong entry.
"""

from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
import decimal
import logging
import re
import secrets

import requests

from modules.config import HTTP_TIMEOUT_SECONDS
from modules.mapping_store import load_existing_mapping, save_mapping
from modules.transaction_handler import (
    AKAHU_LOOKBACK,
    convert_to_nzt,
    load_transactions_into_ynab,
)

PENDING_IMPORT_PREFIX = "AKP"
PENDING_IMPORT_ID_RE = re.compile(
    rf"^{PENDING_IMPORT_PREFIX}:(-?\d+):(\d{{4}}-\d{{2}}-\d{{2}}):[0-9a-f]{{6}}$"
)
YNAB_IMPORT_ID_MAX_LENGTH = 36

LINKS_KEY = "ynab_pending_links"

SETTLE_DAYS_BEFORE = 2
SETTLE_DAYS_AFTER = 10
REDATE_DAYS = 7
MANUAL_MATCH_DAYS = 3
ATTENTION_FLAG = "red"

# Card pending descriptions end with masked card number, last four digits,
# and optionally DD/MM [HH:MM], e.g. "Glendene Bakery 524651****** 2382 19/11 13:06".
CARD_SUFFIX_RE = re.compile(
    r"\s+\d{4,6}\*+\s*\d{4}(\s+\d{2}/\d{2}(\s+\d{2}:\d{2})?)?$"
)

# Pending authorisations normally expire within about a week. This lookback
# makes sure we still find any pending transactions older than that.
YNAB_PENDING_LOOKBACK = timedelta(days=60)


def _today():
    return date.today()


def _to_milliunits(dollars):
    return int(decimal.Decimal(str(dollars)) * 1000)


def make_pending_import_id(amount_milliunits, txn_date):
    """Build a unique YNAB import_id that records the original amount and date."""
    import_id = (
        f"{PENDING_IMPORT_PREFIX}:{amount_milliunits}:{txn_date}:{secrets.token_hex(3)}"
    )
    if len(import_id) > YNAB_IMPORT_ID_MAX_LENGTH:
        raise RuntimeError(f"Pending import_id is too long for YNAB: {import_id}")
    return import_id


def parse_pending_import_id(import_id):
    """Return (original_amount_milliunits, original_date), or None if not ours."""
    if not import_id:
        return None
    match = PENDING_IMPORT_ID_RE.match(import_id)
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def pending_payee_name(description):
    """Strip the card number/time suffix banks add to pending descriptions."""
    return CARD_SUFFIX_RE.sub("", description).strip() or description


def _normalise_name(name):
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def _name_similarity(a, b):
    return SequenceMatcher(None, _normalise_name(a), _normalise_name(b)).ratio()


def _bank_name(ynab_txn):
    """The raw name this module sent to YNAB, before rename rules or user edits."""
    return ynab_txn.get("import_payee_name") or ynab_txn.get("payee_name")


def _names_compatible(a, b):
    """True if two bank names plausibly describe the same merchant."""
    a, b = _normalise_name(pending_payee_name(str(a or ""))), _normalise_name(
        pending_payee_name(str(b or ""))
    )
    if not a or not b:
        return True
    return a.startswith(b) or b.startswith(a) or _name_similarity(a, b) >= 0.6


def _is_user_owned(ynab_txn):
    """True if the user has approved, cleared or re-priced the transaction."""
    return (
        bool(ynab_txn.get("approved"))
        or ynab_txn.get("cleared") != "uncleared"
        or ynab_txn["amount"] != ynab_txn["_original_amount"]
    )


# --- Pairing records in the mapping file -----------------------------------


def load_pending_links(akahu_account_id, mapping_file):
    """Return this account's pairing records, or None if pending sync never ran."""
    _, _, _, mappings = load_existing_mapping(mapping_file)
    if akahu_account_id not in mappings:
        raise RuntimeError(
            f"Akahu account {akahu_account_id} is missing from {mapping_file}"
        )
    return mappings[akahu_account_id].get(LINKS_KEY)


def save_pending_links(akahu_account_id, links, mapping_file):
    akahu_accounts, actual_accounts, ynab_accounts, mappings = load_existing_mapping(
        mapping_file
    )
    if akahu_account_id not in mappings:
        raise RuntimeError(
            f"Akahu account {akahu_account_id} is missing from {mapping_file}"
        )
    mappings[akahu_account_id][LINKS_KEY] = links
    save_mapping(
        {
            "akahu_accounts": akahu_accounts,
            "actual_accounts": actual_accounts,
            "ynab_accounts": ynab_accounts,
            "mapping": mappings,
        },
        mapping_file,
    )


def _prune_links(links, last_synced_at):
    """Drop links for settled transactions the sync will never fetch again."""
    if not last_synced_at:
        return links
    synced = datetime.fromisoformat(last_synced_at.replace("Z", "+00:00"))
    # One extra day covers the NZ/UTC date difference.
    cutoff = (synced - AKAHU_LOOKBACK - timedelta(days=1)).date().isoformat()
    return {
        akahu_id: link
        for akahu_id, link in links.items()
        if link["settled_date"] >= cutoff
    }


def _prune_saved_links(akahu_account_id, links, mapping_file):
    """Save links without the ones the sync will never fetch again, if any."""
    _, _, _, mappings = load_existing_mapping(mapping_file)
    pruned = _prune_links(
        links, mappings[akahu_account_id].get("ynab_synced_datetime")
    )
    if pruned != links:
        save_pending_links(akahu_account_id, pruned, mapping_file)


def _require_links(links, our_pending, akahu_account_id, mapping_file):
    """Fail if YNAB has our pending transactions but the pairing records are gone."""
    if links is not None or not our_pending:
        return
    listing = "; ".join(
        f"{t['date']} {t.get('payee_name')} {t['amount'] / 1000:.2f} "
        f"({t.get('cleared')})"
        for t in our_pending
    )
    raise RuntimeError(
        f"YNAB has {len(our_pending)} pending transaction(s) created by this sync "
        f"for Akahu account {akahu_account_id}, but '{LINKS_KEY}' is missing from "
        f"that account's entry in {mapping_file}. Without it, settled transactions "
        f"could be imported twice. Restore the mapping file from a backup. If there "
        f"is no backup, delete the uncleared ones in YNAB, add "
        f"\"{LINKS_KEY}\": {{}} to the account's entry, and check for duplicates of "
        f"the cleared ones after the next sync. Transactions: {listing}"
    )


# --- YNAB and Akahu requests -----------------------------------------------


def _ynab_request(method, uri, ynab_headers, action, **kwargs):
    try:
        response = requests.request(
            method, uri, headers=ynab_headers, timeout=HTTP_TIMEOUT_SECONDS, **kwargs
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        detail = ""
        if getattr(e, "response", None) is not None:
            detail = f" - response: {e.response.text[:500]}"
        raise RuntimeError(f"YNAB request failed while {action}: {e}{detail}") from None
    return response


def get_akahu_pending(akahu_account_id, akahu_endpoint, akahu_headers):
    """Fetch the current pending transactions for an Akahu account."""
    url = f"{akahu_endpoint}/accounts/{akahu_account_id}/transactions/pending"
    try:
        response = requests.get(
            url, headers=akahu_headers, timeout=HTTP_TIMEOUT_SECONDS
        )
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


def _get_account_transactions(
    ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
):
    """Fetch this account's recent YNAB transactions, excluding deleted ones."""
    since = (_today() - YNAB_PENDING_LOOKBACK).isoformat()
    uri = (
        f"{ynab_endpoint}budgets/{ynab_budget_id}"
        f"/accounts/{ynab_account_id}/transactions"
    )
    response = _ynab_request(
        "GET", uri, ynab_headers, "fetching account transactions",
        params={"since_date": since},
    )
    return [
        txn for txn in response.json()["data"]["transactions"]
        if not txn.get("deleted")
    ]


def _our_pending(account_txns):
    """The pending transactions this module created, with their original values."""
    ours = []
    for txn in account_txns:
        parsed = parse_pending_import_id(txn.get("import_id"))
        if parsed is None:
            continue
        original_amount, original_date = parsed
        ours.append({
            **txn,
            "_original_amount": original_amount,
            "_original_date": original_date,
        })
    return ours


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
        "cleared": "uncleared",
        "import_id": make_pending_import_id(amount, txn_date),
    }


# --- Settling pending transactions -----------------------------------------


def _pair_settled(settled_rows, open_pending):
    """Pair settled rows with open pending YNAB transactions.

    Returns a list of (settled_row, ynab_txn). Each pending transaction is used
    at most once.
    """
    available = list(open_pending)
    pairs = []
    for row in sorted(settled_rows, key=lambda r: (r["date"], r["id"])):
        amount = int(row["amount"])
        settled_date = date.fromisoformat(row["date"])

        def days_after_pending(txn):
            return (settled_date - date.fromisoformat(txn["_original_date"])).days

        candidates = [
            txn for txn in available
            if txn["_original_amount"] == amount
            and -SETTLE_DAYS_BEFORE <= days_after_pending(txn) <= SETTLE_DAYS_AFTER
        ]
        if not candidates:
            continue
        best = min(candidates, key=lambda txn: (
            -_name_similarity(_bank_name(txn), row["payee_name"]),
            abs(days_after_pending(txn)),
            txn["_original_date"],
            txn["id"],
        ))
        available.remove(best)
        pairs.append((row, best))
    return pairs


# --- Matching manual entries ------------------------------------------------


def _is_open_manual(txn, linked_ynab_ids):
    """True if txn is a manual entry still waiting for its bank transaction."""
    return (
        not txn.get("import_id")
        and not txn.get("matched_transaction_id")
        and txn.get("cleared") == "uncleared"
        and txn["id"] not in linked_ynab_ids
    )


def _pair_manual(settled_rows, open_manual):
    """Pair settled rows with uncleared manual entries.

    Returns a list of (settled_row, ynab_txn). Each manual entry is used at
    most once.
    """
    available = list(open_manual)
    pairs = []
    for row in sorted(settled_rows, key=lambda r: (r["date"], r["id"])):
        amount = int(row["amount"])
        settled_date = date.fromisoformat(row["date"])

        def day_gap(txn):
            return abs((date.fromisoformat(txn["date"]) - settled_date).days)

        candidates = [
            txn for txn in available
            if txn["amount"] == amount and day_gap(txn) <= MANUAL_MATCH_DAYS
        ]
        if not candidates:
            continue
        best = min(candidates, key=lambda txn: (
            day_gap(txn),
            -_name_similarity(txn.get("payee_name"), row["payee_name"]),
            txn["date"],
            txn["id"],
        ))
        available.remove(best)
        pairs.append((row, best))
    return pairs


def _flag_distant_matches(
    sent, ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
):
    """Flag new imports that YNAB matched to an entry far from the bank date.

    sent maps each newly sent import_id to its payload (date, amount,
    payee_name). When YNAB matches an import to a manual entry, the surviving
    transaction keeps the import_id and the manual entry's date, so the date
    gap shows how far apart the two were.
    """
    distant = []
    for txn in _get_account_transactions(
        ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
    ):
        payload = sent.get(txn.get("import_id"))
        if payload is None or not txn.get("matched_transaction_id"):
            continue
        gap = abs(
            (date.fromisoformat(txn["date"]) - date.fromisoformat(payload["date"])).days
        )
        if gap <= MANUAL_MATCH_DAYS:
            continue
        distant.append(txn)
        logging.warning(
            f"YNAB matched the bank transaction '{payload['payee_name']}' "
            f"{int(payload['amount']) / 1000:.2f} on {payload['date']} to your "
            f"entry '{txn.get('payee_name')}' dated {txn['date']}, {gap} days "
            f"apart (YNAB id {txn['id']}). It may be the wrong entry. Check it in "
            f"YNAB, and unmatch it if it is wrong."
        )

    to_flag = [txn for txn in distant if not txn.get("flag_color")]
    if to_flag:
        _ynab_request(
            "PATCH", f"{ynab_endpoint}budgets/{ynab_budget_id}/transactions",
            ynab_headers, "flagging distant YNAB matches",
            json={"transactions": [
                {"id": txn["id"], "flag_color": ATTENTION_FLAG} for txn in to_flag
            ]},
        )
    return len(distant)


def _settle_pending_update(row, txn):
    """The YNAB update that settles pending txn against settled row.

    The pending transaction moves to the settled date, unless the user split
    it: YNAB rejects any date change on a split transaction, which would
    otherwise fail the whole sync. A split is the user's edit, so it keeps its
    date, as manual entries do.
    """
    update = {"id": txn["id"], "cleared": "cleared"}
    if row["date"] == txn["date"]:
        return update
    if txn.get("subtransactions"):
        logging.info(
            f"Pending transaction '{txn.get('payee_name')}' "
            f"{txn['amount'] / 1000:.2f} is split, so it keeps its date "
            f"{txn['date']} rather than the bank's settled date {row['date']} "
            f"(YNAB does not allow changing the date of a split transaction)"
        )
        return update
    return {**update, "date": row["date"]}


def load_settled_into_ynab(
    cleaned_txn,
    akahu_account_id,
    ynab_budget_id,
    ynab_account_id,
    ynab_endpoint,
    ynab_headers,
    mapping_file,
    debug_mode=None,
):
    """Load settled transactions, settling pending and manual entries in place.

    cleaned_txn is the DataFrame from clean_txn_for_ynab. This runs whether or
    not pending sync is enabled: pending transactions created while it was on
    still need settling, and manual entries always need matching. Returns the
    number of YNAB transactions created or settled.
    """
    links = load_pending_links(akahu_account_id, mapping_file)
    account_txns = _get_account_transactions(
        ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
    )
    our_pending = _our_pending(account_txns)
    _require_links(links, our_pending, akahu_account_id, mapping_file)
    links = dict(links or {})

    already_linked = cleaned_txn["id"].isin(list(links))
    if already_linked.any():
        logging.info(
            f"Skipping {int(already_linked.sum())} settled transaction(s) already "
            f"settled against pending or manual entries"
        )
    to_process = cleaned_txn[~already_linked]
    rows = to_process.to_dict(orient="records")

    linked_ynab_ids = {link["ynab_transaction_id"] for link in links.values()}
    open_pending = [t for t in our_pending if t["id"] not in linked_ynab_ids]
    pending_pairs = _pair_settled(rows, open_pending)

    pending_paired_ids = {row["id"] for row, _ in pending_pairs}
    open_manual = [t for t in account_txns if _is_open_manual(t, linked_ynab_ids)]
    manual_pairs = _pair_manual(
        [row for row in rows if row["id"] not in pending_paired_ids], open_manual
    )

    if pending_pairs or manual_pairs:
        # Pending ones take the settled date; manual entries keep the user's.
        updates = [
            _settle_pending_update(row, txn) for row, txn in pending_pairs
        ] + [{"id": txn["id"], "cleared": "cleared"} for _, txn in manual_pairs]
        _ynab_request(
            "PATCH", f"{ynab_endpoint}budgets/{ynab_budget_id}/transactions",
            ynab_headers, "settling pending and manual transactions",
            json={"transactions": updates},
        )
        for row, txn in pending_pairs + manual_pairs:
            links[row["id"]] = {
                "ynab_transaction_id": txn["id"],
                "settled_date": row["date"],
            }
        for row, txn in pending_pairs:
            logging.info(
                f"Settled pending: {txn.get('payee_name')} "
                f"{txn['amount'] / 1000:.2f} ({txn['_original_date']} -> "
                f"{row['date']}), bank name '{row['payee_name']}'"
            )
        for row, txn in manual_pairs:
            logging.info(
                f"Matched manual entry: {txn.get('payee_name')} "
                f"{txn['amount'] / 1000:.2f} on {txn['date']} to bank "
                f"transaction '{row['payee_name']}' on {row['date']}"
            )
        save_pending_links(akahu_account_id, links, mapping_file)
    _prune_saved_links(akahu_account_id, links, mapping_file)

    paired_ids = pending_paired_ids | {row["id"] for row, _ in manual_pairs}
    remaining = to_process[~to_process["id"].isin(paired_ids)]
    created = 0
    if not remaining.empty:
        created = load_transactions_into_ynab(
            remaining, ynab_budget_id, ynab_account_id, ynab_endpoint,
            ynab_headers, debug_mode=debug_mode,
        )
    if created:
        known_import_ids = {t.get("import_id") for t in account_txns}
        sent = {
            row["import_id"]: row
            for row in remaining.to_dict(orient="records")
            if row["import_id"] not in known_import_ids
        }
        _flag_distant_matches(
            sent, ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
        )
    return created + len(pending_pairs) + len(manual_pairs)


# --- Mirroring the pending list --------------------------------------------


def _find_redated(stale_txn, new_pending):
    """Return the new pending payload that is stale_txn re-dated by Akahu, or None."""
    original_date = date.fromisoformat(stale_txn["_original_date"])

    def day_gap(payload):
        return abs((date.fromisoformat(payload["date"]) - original_date).days)

    candidates = [
        payload for payload in new_pending
        if payload["amount"] == stale_txn["_original_amount"]
        and day_gap(payload) <= REDATE_DAYS
        and _names_compatible(_bank_name(stale_txn), payload["payee_name"])
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda payload: (
        day_gap(payload),
        -_name_similarity(_bank_name(stale_txn), payload["payee_name"]),
    ))


def sync_pending_to_ynab(
    akahu_account_id,
    ynab_budget_id,
    ynab_account_id,
    akahu_endpoint,
    akahu_headers,
    ynab_endpoint,
    ynab_headers,
    mapping_file,
):
    """Make YNAB's open pending transactions match Akahu's pending list.

    Run this *after* load_settled_into_ynab, so anything that settled during
    this run has already been settled in place.

    Returns a dict of counts: created, deleted, redated, kept, flagged.
    """
    pending_items = get_akahu_pending(akahu_account_id, akahu_endpoint, akahu_headers)
    desired = [_pending_to_ynab(item, ynab_account_id) for item in pending_items]

    our_pending = _our_pending(_get_account_transactions(
        ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers
    ))
    links = load_pending_links(akahu_account_id, mapping_file)
    _require_links(links, our_pending, akahu_account_id, mapping_file)
    if links is None:
        # Written before anything is created, so a lost record is detectable.
        links = {}
        save_pending_links(akahu_account_id, links, mapping_file)

    linked_ynab_ids = {link["ynab_transaction_id"] for link in links.values()}
    settled = [t for t in our_pending if t["id"] in linked_ynab_ids]
    open_pending = [t for t in our_pending if t["id"] not in linked_ynab_ids]

    transactions_uri = f"{ynab_endpoint}budgets/{ynab_budget_id}/transactions"
    counts = {"created": 0, "deleted": 0, "redated": 0, "kept": 0, "flagged": 0}

    # 1. Compare by original (date, amount). A transaction that has settled can
    #    still be in Akahu's pending list for a while, so a settled one also
    #    counts as present, which stops it being re-created.
    def by_key(txns):
        grouped = {}
        for txn in txns:
            key = (txn["_original_date"], txn["_original_amount"])
            grouped.setdefault(key, []).append(txn)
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

    #    A settled one that Akahu re-dated while still listing it as pending
    #    also counts as present.
    for txn in (t for txns in settled_by_key.values() for t in txns):
        replacement = _find_redated(txn, to_create)
        if replacement is not None:
            to_create.remove(replacement)

    # 2. Any open pending transaction left over is no longer pending in Akahu
    #    under its original date, and nothing settled against it.
    stale = sorted(
        (txn for txns in open_by_key.values() for txn in txns),
        key=lambda t: (t["_original_date"], t["id"]),
    )
    for txn in stale:
        replacement = _find_redated(txn, to_create)
        if replacement is not None:
            to_create.remove(replacement)
            counts["redated"] += 1
            logging.info(
                f"Pending transaction '{txn.get('payee_name')}' "
                f"{txn['amount'] / 1000:.2f} was re-dated by Akahu "
                f"({txn['_original_date']} -> {replacement['date']}); "
                f"keeping the existing YNAB transaction"
            )
            continue

        if not _is_user_owned(txn):
            _ynab_request(
                "DELETE", f"{transactions_uri}/{txn['id']}", ynab_headers,
                f"deleting stale pending transaction {txn['id']}",
            )
            counts["deleted"] += 1
            logging.info(
                f"Removed pending transaction no longer reported by Akahu: "
                f"{txn.get('payee_name')} {txn['amount'] / 1000:.2f} on {txn['date']}"
            )
            continue

        counts["kept"] += 1
        description = (
            f"'{txn.get('payee_name')}' {txn['amount'] / 1000:.2f} on {txn['date']} "
            f"(YNAB id {txn['id']})"
        )
        age = (_today() - date.fromisoformat(txn["_original_date"])).days
        if age <= SETTLE_DAYS_AFTER:
            logging.info(
                f"Pending transaction {description} is no longer listed by Akahu; "
                f"keeping it because you have edited it, in case it settles late"
            )
        elif txn.get("cleared") != "uncleared":
            logging.info(
                f"Pending transaction {description} never settled, but you marked "
                f"it cleared, so it is left as is"
            )
        elif txn.get("flag_color"):
            logging.info(
                f"Pending transaction {description} never settled and is flagged "
                f"for review"
            )
        else:
            _ynab_request(
                "PATCH", transactions_uri, ynab_headers,
                f"flagging unsettled pending transaction {txn['id']}",
                json={"transactions": [
                    {"id": txn["id"], "flag_color": ATTENTION_FLAG}
                ]},
            )
            counts["flagged"] += 1
            logging.warning(
                f"Pending transaction {description} never settled and Akahu no "
                f"longer lists it. It was not deleted because you had edited it; "
                f"it is now flagged {ATTENTION_FLAG}. Delete it if the purchase was "
                f"cancelled or is a duplicate of a settled transaction, or mark it "
                f"cleared to keep it."
            )

    # 3. Create the new pending transactions.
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
        _flag_distant_matches(
            {d["import_id"]: d for d in to_create},
            ynab_budget_id, ynab_account_id, ynab_endpoint, ynab_headers,
        )

    # 4. Forget pairings the settled sync can no longer re-fetch.
    _prune_saved_links(akahu_account_id, links, mapping_file)

    logging.info(
        f"Pending sync: {len(desired)} pending in Akahu, "
        f"{counts['created']} created, {counts['deleted']} removed, "
        f"{counts['redated']} re-dated, {counts['kept']} kept (edited), "
        f"{counts['flagged']} newly flagged"
    )
    return counts
