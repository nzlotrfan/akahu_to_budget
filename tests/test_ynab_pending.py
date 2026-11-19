"""Tests for mirroring Akahu pending transactions into YNAB."""

import pytest


@pytest.fixture(autouse=True)
def _env(full_env, reload_config):
    reload_config()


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


def _ynab(txn_id, memo, amount, date="2026-11-20", cleared="uncleared", **extra):
    return {
        "id": txn_id,
        "date": date,
        "amount": amount,
        "memo": memo,
        "payee_name": "COFFEE CO",
        "cleared": cleared,
        "import_id": None,
        "matched_transaction_id": None,
        "deleted": False,
        **extra,
    }


def _run(mocker, akahu_pending, ynab_existing):
    from modules import ynab_pending

    mocker.patch.object(
        ynab_pending.requests, "get",
        return_value=FakeResponse({"success": True, "items": akahu_pending}),
    )
    calls = []

    def fake_request(method, uri, **kwargs):
        calls.append((method, uri, kwargs))
        if method == "GET":
            return FakeResponse({"data": {"transactions": ynab_existing}})
        return FakeResponse({"data": {}})

    mocker.patch.object(ynab_pending.requests, "request", side_effect=fake_request)
    counts = ynab_pending.sync_pending_to_ynab(
        "akahu_acc", "bud", "ynab_acc", "https://akahu", {}, "https://ynab/", {}
    )
    writes = [(m, u, k) for m, u, k in calls if m != "GET"]
    return counts, writes


def test_parse_pending_marker_round_trip():
    from modules.ynab_pending import parse_pending_marker

    assert parse_pending_marker("[pending -12.50] COFFEE CO") == (-12500, "COFFEE CO")
    assert parse_pending_marker("COFFEE CO") is None
    assert parse_pending_marker(None) is None


@pytest.mark.parametrize("description,expected", [
    ("Glendene Bakery 524651****** 2382 19/11 13:06", "Glendene Bakery"),
    ("MYLOTTO 524651****** 2382 18/11 09:25", "MYLOTTO"),
    ("COUNTDOWN 524651****** 2382 18/11", "COUNTDOWN"),
    ("Direct Debit Power Co", "Direct Debit Power Co"),
])
def test_pending_payee_name_strips_card_suffix(description, expected):
    from modules.ynab_pending import pending_payee_name

    assert pending_payee_name(description) == expected


def test_new_pending_is_created_uncleared_with_marker(mocker):
    counts, writes = _run(mocker, [_akahu(-12.5)], [])

    assert counts["created"] == 1
    [(method, uri, kwargs)] = writes
    assert method == "POST"
    [txn] = kwargs["json"]["transactions"]
    assert txn["cleared"] == "uncleared"
    assert "import_id" not in txn
    assert "flag_color" not in txn
    assert txn["amount"] == -12500
    assert txn["date"] == "2026-11-20"
    assert txn["memo"] == "[pending -12.50] COFFEE CO"


def test_existing_pending_is_not_duplicated(mocker):
    existing = [_ynab("y1", "[pending -12.50] COFFEE CO", -12500)]
    counts, writes = _run(mocker, [_akahu(-12.5)], existing)

    assert counts == {"created": 0, "deleted": 0, "settled": 0, "kept_edited": 0}
    assert writes == []


def test_two_identical_pending_both_created(mocker):
    existing = [_ynab("y1", "[pending -5.00] COFFEE CO", -5000)]
    counts, writes = _run(mocker, [_akahu(-5), _akahu(-5)], existing)

    assert counts["created"] == 1


def test_vanished_untouched_pending_is_deleted(mocker):
    existing = [_ynab("y1", "[pending -80.00] FUEL", -80000)]
    counts, writes = _run(mocker, [], existing)

    assert counts["deleted"] == 1
    [(method, uri, _)] = writes
    assert method == "DELETE"
    assert uri.endswith("/transactions/y1")


def test_vanished_edited_pending_is_kept_and_warned(mocker, caplog):
    existing = [_ynab("y1", "[pending -80.00] FUEL", -75000)]
    counts, writes = _run(mocker, [], existing)

    assert counts["kept_edited"] == 1
    assert writes == []
    assert any("was not deleted" in r.getMessage() for r in caplog.records)


def test_matched_pending_marker_removed_once_akahu_drops_it(mocker):
    existing = [_ynab("y1", "[pending -12.50] COFFEE CO", -12500,
                      cleared="cleared", import_id="akahu_txn_1")]
    counts, writes = _run(mocker, [], existing)

    assert counts["settled"] == 1
    [(method, _, kwargs)] = writes
    assert method == "PATCH"
    assert kwargs["json"]["transactions"] == [{"id": "y1", "memo": "COFFEE CO"}]


def test_matched_but_still_listed_pending_is_left_alone(mocker):
    """Akahu can still list a transaction as pending after it has settled.
    It must not be re-created, and its marker stays until Akahu drops it."""
    existing = [_ynab("y1", "[pending -12.50] COFFEE CO", -12500,
                      cleared="cleared", import_id="akahu_txn_1")]
    counts, writes = _run(mocker, [_akahu(-12.5)], existing)

    assert counts == {"created": 0, "deleted": 0, "settled": 0, "kept_edited": 0}
    assert writes == []


def test_unmarked_transactions_are_ignored(mocker):
    existing = [_ynab("y1", "my own note", -12500)]
    counts, writes = _run(mocker, [], existing)

    assert writes == []


def test_akahu_failure_fails_loud(mocker):
    import requests as real_requests
    from modules import ynab_pending

    mocker.patch.object(
        ynab_pending.requests, "get",
        side_effect=real_requests.exceptions.ConnectionError("down"),
    )
    with pytest.raises(RuntimeError, match="pending transactions from Akahu"):
        ynab_pending.sync_pending_to_ynab(
            "akahu_acc", "bud", "ynab_acc", "https://akahu", {}, "https://ynab/", {}
        )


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
