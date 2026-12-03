"""Every Akahu/YNAB request must carry a timeout so a stalled API fails loudly
instead of hanging the sync forever."""

import pytest
import requests


@pytest.fixture(autouse=True)
def _env(full_env, reload_config):
    reload_config()


def test_get_ynab_transactions_passes_timeout(mocker):
    from modules import transaction_handler
    from modules.config import HTTP_TIMEOUT_SECONDS

    response = mocker.Mock()
    response.json.return_value = {"data": {"transactions": []}}
    get = mocker.patch.object(
        transaction_handler.requests, "get", return_value=response
    )

    transaction_handler.get_ynab_transactions("budget", "https://ynab/", {})

    assert get.call_args.kwargs["timeout"] == HTTP_TIMEOUT_SECONDS


def test_get_ynab_transactions_timeout_raises_the_real_error(mocker):
    """Previously a timeout surfaced as UnboundLocalError, hiding the cause."""
    from modules import transaction_handler

    mocker.patch.object(
        transaction_handler.requests,
        "get",
        side_effect=requests.exceptions.ReadTimeout("read timed out"),
    )

    with pytest.raises(requests.exceptions.ReadTimeout, match="read timed out"):
        transaction_handler.get_ynab_transactions("budget", "https://ynab/", {})


def test_akahu_transaction_fetch_timeout_raises_runtime_error(mocker):
    from modules import transaction_handler
    from modules.config import HTTP_TIMEOUT_SECONDS

    get = mocker.patch.object(
        transaction_handler.requests,
        "get",
        side_effect=requests.exceptions.ReadTimeout("read timed out"),
    )

    with pytest.raises(RuntimeError, match="read timed out"):
        transaction_handler.get_all_akahu(
            "acc_1", "https://akahu", {}, "2026-12-01T00:00:00Z"
        )

    assert get.call_args.kwargs["timeout"] == HTTP_TIMEOUT_SECONDS


def test_load_transactions_into_ynab_passes_timeout(mocker):
    import pandas as pd
    from modules import transaction_handler
    from modules.config import HTTP_TIMEOUT_SECONDS

    post = mocker.patch.object(
        transaction_handler.requests,
        "post",
        side_effect=requests.exceptions.ReadTimeout("read timed out"),
    )

    with pytest.raises(RuntimeError, match="read timed out"):
        transaction_handler.load_transactions_into_ynab(
            pd.DataFrame([{"import_id": "x", "amount": 1000}]),
            "budget", "account", "https://ynab/", {},
        )

    assert post.call_args.kwargs["timeout"] == HTTP_TIMEOUT_SECONDS
