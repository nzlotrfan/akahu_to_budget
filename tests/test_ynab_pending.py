"""Tests for mirroring Akahu pending transactions into YNAB and settling them."""

import json

import pandas as pd
import pytest


@pytest.fixture(autouse=True)
def _env(full_env, reload_config):
    reload_config()


@pytest.fixture
def mapping_file(tmp_path):
    """A mapping file with one account; returns (path, write_entry_fields)."""
    path = tmp_path / "akahu_budget_mapping.json"

    def write(**entry_fields):
        path.write_text(json.dumps({
            "akahu_accounts": {},
            "actual_accounts": {},
            "ynab_accounts": {},
            "mapping": {"akahu_acc": {"akahu_name": "Westpac", **entry_fields}},
        }))

    write()
    return path, write


def _entry(path):
    return json.loads(path.read_text())["mapping"]["akahu_acc"]


class FakeResponse:
    def __init__(self, payload=None):
        self._payload = payload or {}
        self.text = ""

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _akahu(amount, description="COFFEE CO", date="2026-11-19T22:00:00Z"):
    # 22:00 UTC on the 19th is the 20th in NZ (convert_to_nzt adds 13h).
    return {"date": date, "amount": amount, "description": description}


def _ynab(txn_id, amount, date="2026-11-20", original_amount=None,
          original_date=None, cleared="uncleared", payee="COFFEE CO", **extra):
    original_amount = amount if original_amount is None else original_amount
    original_date = original_date or date
    return {
        "id": txn_id,
        "date": date,
        "amount": amount,
        "memo": None,
        "payee_name": payee,
        "import_payee_name": payee,
        "cleared": cleared,
        "flag_color": None,
        "import_id": f"AKP:{original_amount}:{original_date}:abc123",
        "deleted": False,
        **extra,
    }


def _settled(akahu_id, amount, date="2026-11-21", payee="COFFEE CO"):
    return {
        "id": akahu_id,
        "date": date,
        "amount": str(amount),
        "payee_name": payee,
        "cleared": "cleared",
        "import_id": akahu_id,
        "account_id": "ynab_acc",
    }


def _fake_ynab(mocker, ynab_existing):
    from modules import ynab_pending

    calls = []

    def fake_request(method, uri, **kwargs):
        calls.append((method, uri, kwargs))
        if method == "GET":
            return FakeResponse({"data": {"transactions": list(ynab_existing)}})
        return FakeResponse({"data": {}})

    mocker.patch.object(ynab_pending.requests, "request", side_effect=fake_request)
    return calls


def _writes(calls):
    return [(m, u, k) for m, u, k in calls if m != "GET"]


ZERO_COUNTS = {"created": 0, "deleted": 0, "redated": 0, "kept": 0, "flagged": 0}


def _run_pending(mocker, mapping_path, akahu_pending, ynab_existing,
                 today="2026-11-23"):
    from datetime import date

    from modules import ynab_pending

    mocker.patch.object(ynab_pending, "_today", return_value=date.fromisoformat(today))
    mocker.patch.object(
        ynab_pending.requests, "get",
        return_value=FakeResponse({"success": True, "items": akahu_pending}),
    )
    calls = _fake_ynab(mocker, ynab_existing)
    counts = ynab_pending.sync_pending_to_ynab(
        "akahu_acc", "bud", "ynab_acc", "https://akahu", {}, "https://ynab/", {},
        str(mapping_path),
    )
    return counts, _writes(calls)


def _run_settled(mocker, mapping_path, settled_rows, ynab_existing,
                 after_load=()):
    """Run load_settled_into_ynab; after_load is added to YNAB by the import."""
    from modules import ynab_pending

    ynab_existing = list(ynab_existing)
    calls = _fake_ynab(mocker, ynab_existing)

    def fake_load(df, *args, **kwargs):
        ynab_existing.extend(after_load)
        return len(df)

    loaded = mocker.patch.object(
        ynab_pending, "load_transactions_into_ynab", side_effect=fake_load
    )
    count = ynab_pending.load_settled_into_ynab(
        pd.DataFrame(settled_rows), "akahu_acc", "bud", "ynab_acc",
        "https://ynab/", {}, str(mapping_path),
    )
    posted = [list(c.args[0]["id"]) for c in loaded.call_args_list]
    return count, _writes(calls), posted, calls


# --- Helpers ----------------------------------------------------------------


def test_pending_import_id_round_trip():
    from modules.ynab_pending import make_pending_import_id, parse_pending_import_id

    import_id = make_pending_import_id(-12500, "2026-11-20")
    assert import_id.startswith("AKP:-12500:2026-11-20:")
    assert parse_pending_import_id(import_id) == (-12500, "2026-11-20")
    assert make_pending_import_id(-12500, "2026-11-20") != import_id
    assert len(make_pending_import_id(-999999990, "2026-11-20")) <= 36
    assert parse_pending_import_id("akahu_txn_1") is None
    assert parse_pending_import_id(None) is None


@pytest.mark.parametrize("description,expected", [
    ("Glendene Bakery 524651****** 2382 19/11 13:06", "Glendene Bakery"),
    ("MYLOTTO 524651****** 2382 18/11 09:25", "MYLOTTO"),
    ("COUNTDOWN 524651****** 2382 18/11", "COUNTDOWN"),
    ("Newsfeed 524651****** 2382", "Newsfeed"),
    ("Direct Debit Power Co", "Direct Debit Power Co"),
])
def test_pending_payee_name_strips_card_suffix(description, expected):
    from modules.ynab_pending import pending_payee_name

    assert pending_payee_name(description) == expected


# --- Mirroring the pending list ---------------------------------------------


def test_new_pending_is_created_as_uncleared_import(mocker, mapping_file):
    path, _ = mapping_file
    counts, writes = _run_pending(mocker, path, [_akahu(-12.5)], [])

    assert counts["created"] == 1
    [(method, uri, kwargs)] = writes
    assert method == "POST"
    [txn] = kwargs["json"]["transactions"]
    assert txn["cleared"] == "uncleared"
    assert txn["import_id"].startswith("AKP:-12500:2026-11-20:")
    assert "memo" not in txn
    assert "flag_color" not in txn
    assert txn["amount"] == -12500
    assert txn["payee_name"] == "COFFEE CO"


def test_first_run_records_empty_links(mocker, mapping_file):
    path, _ = mapping_file
    _run_pending(mocker, path, [_akahu(-12.5)], [])

    assert _entry(path)["ynab_pending_links"] == {}


def test_missing_links_with_existing_pending_fails_loud(mocker, mapping_file):
    path, _ = mapping_file
    with pytest.raises(RuntimeError, match="ynab_pending_links"):
        _run_pending(mocker, path, [], [_ynab("y1", -12500)])


def test_existing_pending_is_not_duplicated(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    counts, writes = _run_pending(mocker, path, [_akahu(-12.5)], [_ynab("y1", -12500)])

    assert counts == ZERO_COUNTS
    assert writes == []


def test_pending_matched_by_original_date_after_user_changes_date(
    mocker, mapping_file
):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [_ynab("y1", -12500, date="2026-11-25", original_date="2026-11-20")]
    counts, writes = _run_pending(mocker, path, [_akahu(-12.5)], existing)

    assert writes == []


def test_two_identical_pending_both_created(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    counts, _ = _run_pending(
        mocker, path, [_akahu(-5), _akahu(-5)], [_ynab("y1", -5000)]
    )

    assert counts["created"] == 1


def test_vanished_untouched_pending_is_deleted(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    counts, writes = _run_pending(mocker, path, [], [_ynab("y1", -80000)])

    assert counts["deleted"] == 1
    [(method, uri, _)] = writes
    assert method == "DELETE"
    assert uri.endswith("/transactions/y1")


@pytest.mark.parametrize("edit", [
    {"approved": True},
    {"cleared": "cleared"},
    {"amount": -75000, "original_amount": -80000},
])
def test_vanished_user_owned_pending_is_kept_while_it_may_settle(
    mocker, mapping_file, caplog, edit
):
    path, write = mapping_file
    write(ynab_pending_links={})
    fields = {"amount": -80000, **edit}
    existing = [_ynab("y1", fields.pop("amount"), date="2026-11-20", **fields)]
    counts, writes = _run_pending(mocker, path, [], existing, today="2026-11-25")

    assert counts["kept"] == 1
    assert writes == []
    assert not any(r.levelname == "WARNING" for r in caplog.records)


def test_vanished_approved_pending_is_flagged_once_window_passes(
    mocker, mapping_file, caplog
):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [_ynab("y1", -80000, date="2026-11-01", approved=True)]
    counts, writes = _run_pending(mocker, path, [], existing, today="2026-11-23")

    assert counts["flagged"] == 1
    [(method, _, kwargs)] = writes
    assert method == "PATCH"
    assert kwargs["json"]["transactions"] == [{"id": "y1", "flag_color": "red"}]
    assert any(
        r.levelname == "WARNING" and "never settled" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("extra", [
    {"approved": True, "flag_color": "red"},
    {"approved": True, "cleared": "cleared"},
])
def test_vanished_pending_already_flagged_or_cleared_is_left_quietly(
    mocker, mapping_file, caplog, extra
):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [_ynab("y1", -80000, date="2026-11-01", **extra)]
    counts, writes = _run_pending(mocker, path, [], existing, today="2026-11-23")

    assert writes == []
    assert not any(r.levelname == "WARNING" for r in caplog.records)


def test_redated_pending_keeps_existing_transaction(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [_ynab("y1", -5600, date="2026-11-20", payee="MYLOTTO",
                      payee_name="MyLotto.co.nz", approved=True)]
    redated = _akahu(-5.6, "MYLOTTO 524651****** 2382", date="2026-11-22T22:00:00Z")
    counts, writes = _run_pending(mocker, path, [redated], existing)

    assert counts == {**ZERO_COUNTS, "redated": 1}
    assert writes == []


def test_same_amount_different_merchant_is_not_treated_as_redated(
    mocker, mapping_file
):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [_ynab("y1", -6000, date="2026-11-20", payee="Z ENERGY")]
    counts, writes = _run_pending(
        mocker, path, [_akahu(-6, "ANASTASIS COFFEE", date="2026-11-22T22:00:00Z")],
        existing,
    )

    assert counts["deleted"] == 1
    assert counts["created"] == 1


def test_redated_settled_pending_is_not_recreated(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={
        "akahu_1": {"ynab_transaction_id": "y1", "settled_date": "2026-11-21"},
    })
    existing = [_ynab("y1", -12500, date="2026-11-21", original_date="2026-11-20",
                      cleared="cleared")]
    counts, writes = _run_pending(
        mocker, path, [_akahu(-12.5, date="2026-11-22T22:00:00Z")], existing
    )

    assert writes == []


def test_settled_but_still_listed_pending_is_left_alone(mocker, mapping_file):
    """Akahu can still list a transaction as pending after it has settled.
    It must not be re-created or deleted."""
    path, write = mapping_file
    write(ynab_pending_links={
        "akahu_1": {"ynab_transaction_id": "y1", "settled_date": "2026-11-21"},
    })
    existing = [_ynab("y1", -12500, cleared="cleared")]
    counts, writes = _run_pending(mocker, path, [_akahu(-12.5)], existing)

    assert counts == ZERO_COUNTS
    assert writes == []


def test_settled_pending_no_longer_listed_is_not_deleted(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={
        "akahu_1": {"ynab_transaction_id": "y1", "settled_date": "2026-11-21"},
    })
    existing = [_ynab("y1", -12500, cleared="cleared")]
    counts, writes = _run_pending(mocker, path, [], existing)

    assert writes == []


def test_unrelated_transactions_are_ignored(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [_ynab("y1", -12500, import_id="akahu_txn_1"),
                _ynab("y2", -12500, import_id=None)]
    counts, writes = _run_pending(mocker, path, [], existing)

    assert writes == []


def test_old_links_are_pruned(mocker, mapping_file):
    path, write = mapping_file
    write(
        ynab_synced_datetime="2026-11-20T00:00:00Z",
        ynab_pending_links={
            "old": {"ynab_transaction_id": "y_old", "settled_date": "2026-10-01"},
            "recent": {"ynab_transaction_id": "y_new", "settled_date": "2026-11-10"},
        },
    )
    _run_pending(mocker, path, [], [])

    assert list(_entry(path)["ynab_pending_links"]) == ["recent"]


def test_akahu_failure_fails_loud(mocker, mapping_file):
    import requests as real_requests
    from modules import ynab_pending

    path, _ = mapping_file
    mocker.patch.object(
        ynab_pending.requests, "get",
        side_effect=real_requests.exceptions.ConnectionError("down"),
    )
    with pytest.raises(RuntimeError, match="pending transactions from Akahu"):
        ynab_pending.sync_pending_to_ynab(
            "akahu_acc", "bud", "ynab_acc", "https://akahu", {}, "https://ynab/", {},
            str(path),
        )


# --- Settling pending transactions ------------------------------------------


def test_settled_transaction_settles_pending_in_place(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    count, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -12500)], [_ynab("y1", -12500)]
    )

    assert count == 1
    assert posted == []
    [(method, _, kwargs)] = writes
    assert method == "PATCH"
    assert kwargs["json"]["transactions"] == [
        {"id": "y1", "cleared": "cleared", "date": "2026-11-21"}
    ]
    assert _entry(path)["ynab_pending_links"] == {
        "akahu_1": {"ynab_transaction_id": "y1", "settled_date": "2026-11-21"}
    }


def test_split_pending_settles_without_changing_its_date(
    mocker, mapping_file, caplog
):
    """YNAB rejects date changes on split transactions with a 400, which used
    to fail the whole sync."""
    caplog.set_level("INFO")
    path, write = mapping_file
    write(ynab_pending_links={})
    split = _ynab(
        "y1", -5500, date="2026-11-28",
        subtransactions=[{"amount": -3000}, {"amount": -2500}],
    )
    count, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -5500, date="2026-11-29")], [split]
    )

    assert count == 1
    assert posted == []
    [(_, _, kwargs)] = writes
    assert kwargs["json"]["transactions"] == [{"id": "y1", "cleared": "cleared"}]
    assert _entry(path)["ynab_pending_links"] == {
        "akahu_1": {"ynab_transaction_id": "y1", "settled_date": "2026-11-29"}
    }
    assert "is split, so it keeps its date 2026-11-28" in caplog.text


def test_pending_settling_on_same_date_sends_no_date(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    _, writes, _, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -12500, date="2026-11-20")],
        [_ynab("y1", -12500, date="2026-11-20")],
    )

    [(_, _, kwargs)] = writes
    assert kwargs["json"]["transactions"] == [{"id": "y1", "cleared": "cleared"}]


def test_clean_txn_for_ynab_does_not_flag():
    from modules.transaction_handler import clean_txn_for_ynab

    cleaned = clean_txn_for_ynab(pd.DataFrame([{
        "_id": "akahu_1", "date": "2026-11-19T11:00:00Z", "amount": -14.2,
        "description": "WENDYS TE ATATU AUCKLAND",
    }]), "ynab_acc")

    assert "flag_color" not in cleaned.columns


def test_unmatched_settled_transaction_is_imported(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    count, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -9990)], [_ynab("y1", -12500)]
    )

    assert writes == []
    assert posted == [["akahu_1"]]
    assert count == 1


def test_settled_outside_date_window_is_imported(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -12500, date="2026-12-05")],
        [_ynab("y1", -12500)],
    )

    assert writes == []
    assert posted == [["akahu_1"]]


def test_already_linked_settled_is_skipped(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={
        "akahu_1": {"ynab_transaction_id": "y1", "settled_date": "2026-11-21"},
    })
    count, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -12500)],
        [_ynab("y1", -12500, cleared="cleared"), _ynab("y2", -12500)],
    )

    assert count == 0
    assert writes == []
    assert posted == []


def test_pairing_prefers_closest_name(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    existing = [
        _ynab("y_fuel", -5000, payee="Z ENERGY"),
        _ynab("y_cafe", -5000, payee="Glendene Bakery"),
    ]
    _, writes, _, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -5000, payee="GLENDENE BAKERY")], existing
    )

    [(_, _, kwargs)] = writes
    assert kwargs["json"]["transactions"][0]["id"] == "y_cafe"


def test_each_pending_settles_only_once(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    count, writes, posted, _ = _run_settled(
        mocker, path,
        [_settled("akahu_1", -5000), _settled("akahu_2", -5000)],
        [_ynab("y1", -5000)],
    )

    [(_, _, kwargs)] = writes
    assert [t["id"] for t in kwargs["json"]["transactions"]] == ["y1"]
    assert posted == [["akahu_2"]]
    assert count == 2


def test_settled_load_works_before_pending_sync_ever_ran(mocker, mapping_file):
    path, _ = mapping_file
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -12500)], []
    )

    assert writes == []
    assert posted == [["akahu_1"]]
    assert "ynab_pending_links" not in _entry(path)


def test_settled_load_fails_loud_when_links_missing(mocker, mapping_file):
    path, _ = mapping_file
    with pytest.raises(RuntimeError, match="ynab_pending_links"):
        _run_settled(mocker, path, [_settled("akahu_1", -12500)], [_ynab("y1", -12500)])


# --- Matching manual entries ------------------------------------------------


def _manual(txn_id, amount, date="2026-11-21", payee="Transfer : IBKR", **extra):
    return _ynab(txn_id, amount, date=date, payee=payee, import_id=None,
                 import_payee_name=None, **extra)


def test_manual_entry_is_cleared_in_place(mocker, mapping_file):
    path, _ = mapping_file
    count, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000, date="2026-11-25")],
        [_manual("m1", -200000, date="2026-11-24")],
    )

    assert count == 1
    assert posted == []
    [(method, _, kwargs)] = writes
    assert method == "PATCH"
    assert kwargs["json"]["transactions"] == [{"id": "m1", "cleared": "cleared"}]
    assert _entry(path)["ynab_pending_links"] == {
        "akahu_1": {"ynab_transaction_id": "m1", "settled_date": "2026-11-25"}
    }


def test_manual_match_picks_closest_date(mocker, mapping_file):
    """The reported bug: an older entry must not take the new transaction."""
    path, _ = mapping_file
    _, writes, _, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000, date="2026-11-25")],
        [_manual("older", -200000, date="2026-11-23"),
         _manual("today", -200000, date="2026-11-25")],
    )

    [(_, _, kwargs)] = writes
    assert kwargs["json"]["transactions"][0]["id"] == "today"


def test_manual_entry_outside_window_is_left_to_import(mocker, mapping_file):
    path, _ = mapping_file
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000, date="2026-11-25")],
        [_manual("m1", -200000, date="2026-11-17")],
    )

    assert writes == []
    assert posted == [["akahu_1"]]


@pytest.mark.parametrize("extra", [
    {"cleared": "cleared"},
    {"matched_transaction_id": "other"},
    {"import_id": "akahu_9"},
])
def test_only_open_manual_entries_are_matched(mocker, mapping_file, extra):
    path, _ = mapping_file
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000)],
        [{**_manual("m1", -200000), **extra}],
    )

    assert writes == []
    assert posted == [["akahu_1"]]


def test_linked_manual_entry_is_not_matched_again(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={
        "akahu_1": {"ynab_transaction_id": "m1", "settled_date": "2026-11-21"},
    })
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_2", -200000)], [_manual("m1", -200000)],
    )

    assert writes == []
    assert posted == [["akahu_2"]]


def test_pending_is_settled_before_manual_entries(mocker, mapping_file):
    path, write = mapping_file
    write(ynab_pending_links={})
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -12500)],
        [_ynab("y1", -12500), _manual("m1", -12500)],
    )

    [(_, _, kwargs)] = writes
    assert kwargs["json"]["transactions"] == [
        {"id": "y1", "cleared": "cleared", "date": "2026-11-21"}
    ]
    assert posted == []


def _imported(akahu_id, amount, date, **extra):
    return _ynab(akahu_id + "_ynab", amount, date=date, import_id=akahu_id,
                 cleared="cleared", **extra)


def test_distant_ynab_match_is_flagged(mocker, mapping_file, caplog):
    path, _ = mapping_file
    merged = _imported("akahu_1", -200000, "2026-11-17",
                       matched_transaction_id="hidden")
    _, writes, posted, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000, date="2026-11-25")], [],
        after_load=[merged],
    )

    assert posted == [["akahu_1"]]
    [(method, _, kwargs)] = writes
    assert method == "PATCH"
    assert kwargs["json"]["transactions"] == [
        {"id": "akahu_1_ynab", "flag_color": "red"}
    ]
    assert any(
        r.levelname == "WARNING" and "8 days apart" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("merged_date,matched", [
    ("2026-11-23", "hidden"),
    ("2026-11-17", None),
])
def test_close_or_unmatched_import_is_not_flagged(
    mocker, mapping_file, caplog, merged_date, matched
):
    path, _ = mapping_file
    merged = _imported("akahu_1", -200000, merged_date,
                       matched_transaction_id=matched)
    _, writes, _, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000, date="2026-11-25")], [],
        after_load=[merged],
    )

    assert writes == []
    assert not any(r.levelname == "WARNING" for r in caplog.records)


def test_previously_imported_match_is_not_flagged_again(mocker, mapping_file):
    """Re-sent duplicates must not re-flag a match the user already reviewed."""
    path, _ = mapping_file
    merged = _imported("akahu_1", -200000, "2026-11-17",
                       matched_transaction_id="hidden")
    _, writes, _, _ = _run_settled(
        mocker, path, [_settled("akahu_1", -200000, date="2026-11-25")], [merged],
    )

    assert writes == []


def test_distant_match_on_new_pending_is_flagged(mocker, mapping_file):
    from modules import ynab_pending

    path, write = mapping_file
    write(ynab_pending_links={})
    mocker.patch.object(ynab_pending.secrets, "token_hex", return_value="abc123")
    merged = _ynab("y1", -5600, date="2026-11-12", original_date="2026-11-20",
                   matched_transaction_id="hidden")
    ynab_existing = []
    calls = []

    def fake_request(method, uri, **kwargs):
        calls.append((method, uri, kwargs))
        if method == "POST":
            ynab_existing.append(merged)
        if method == "GET":
            return FakeResponse({"data": {"transactions": list(ynab_existing)}})
        return FakeResponse({"data": {}})

    mocker.patch.object(ynab_pending.requests, "request", side_effect=fake_request)
    mocker.patch.object(
        ynab_pending.requests, "get",
        return_value=FakeResponse({"items": [_akahu(-5.6, "MYLOTTO")]}),
    )
    ynab_pending.sync_pending_to_ynab(
        "akahu_acc", "bud", "ynab_acc", "https://akahu", {}, "https://ynab/", {},
        str(path),
    )

    writes = _writes(calls)
    assert [m for m, _, _ in writes] == ["POST", "PATCH"]
    assert writes[1][2]["json"]["transactions"] == [
        {"id": "y1", "flag_color": "red"}
    ]


# --- Wiring -----------------------------------------------------------------


def test_sync_to_ynab_runs_pending_only_when_enabled(mocker, clean_env, reload_config):
    for enabled in ("false", "true"):
        clean_env.setenv("SYNC_PENDING_TO_YNAB", enabled)
        reload_config()
        from modules import sync_handler

        mocker.patch.object(sync_handler, "update_mapping_timestamps")
        mocker.patch.object(sync_handler, "get_all_akahu", return_value=None)
        pending = mocker.patch.object(sync_handler, "sync_pending_to_ynab")

        sync_handler.sync_to_ynab({
            "acc": {
                "akahu_name": "Westpac",
                "ynab_budget_id": "bud",
                "ynab_account_id": "ynab_acc",
                "account_type": "On Budget",
            }
        })
        assert pending.called == (enabled == "true")
