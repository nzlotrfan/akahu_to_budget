"""Tests for sync_cli argument helpers."""

import sys
from unittest.mock import Mock


def test_set_env_override_ignores_missing_value(monkeypatch):
    from sync_cli import set_env_override

    monkeypatch.delenv("MAPPING_FILE", raising=False)

    set_env_override("MAPPING_FILE", None)

    assert "MAPPING_FILE" not in __import__("os").environ


def test_set_env_override_preserves_empty_string(monkeypatch):
    from sync_cli import set_env_override

    set_env_override("LOG_FILE", "")

    assert __import__("os").environ["LOG_FILE"] == ""


def test_refresh_only_calls_refresh_and_skips_sync(clean_env, reload_config, monkeypatch):
    clean_env.setenv("RUN_SYNC_TO_YNAB", "true")
    clean_env.setenv("RUN_SYNC_TO_AB", "false")
    clean_env.setenv("AKAHU_USER_TOKEN", "akahu-user")
    clean_env.setenv("AKAHU_APP_TOKEN", "akahu-app")
    clean_env.setenv("YNAB_BEARER_TOKEN", "ynab-bearer")
    reload_config()
    import modules.sync_runner as sync_runner
    from sync_cli import main

    refresh = Mock()
    run_sync = Mock()
    monkeypatch.setattr(sync_runner, "refresh_akahu", refresh)
    monkeypatch.setattr(sync_runner, "run_sync", run_sync)
    monkeypatch.setattr(sys, "argv", ["sync_cli.py", "--refresh-only"])

    main()

    refresh.assert_called_once_with()
    run_sync.assert_not_called()


def test_skip_akahu_refresh_passes_through(clean_env, reload_config, monkeypatch):
    clean_env.setenv("RUN_SYNC_TO_YNAB", "true")
    clean_env.setenv("RUN_SYNC_TO_AB", "false")
    clean_env.setenv("AKAHU_USER_TOKEN", "akahu-user")
    clean_env.setenv("AKAHU_APP_TOKEN", "akahu-app")
    clean_env.setenv("YNAB_BEARER_TOKEN", "ynab-bearer")
    reload_config()
    import modules.sync_runner as sync_runner
    from sync_cli import main

    refresh = Mock()
    run_sync = Mock()
    monkeypatch.setattr(sync_runner, "refresh_akahu", refresh)
    monkeypatch.setattr(sync_runner, "run_sync", run_sync)
    monkeypatch.setattr(sys, "argv", ["sync_cli.py", "--skip-akahu-refresh"])

    main()

    refresh.assert_not_called()
    run_sync.assert_called_once_with(
        None,
        debug_mode=None,
        skip_akahu_refresh=True,
    )


def test_default_cli_still_refreshes_before_sync(clean_env, reload_config, monkeypatch):
    clean_env.setenv("RUN_SYNC_TO_YNAB", "true")
    clean_env.setenv("RUN_SYNC_TO_AB", "false")
    clean_env.setenv("AKAHU_USER_TOKEN", "akahu-user")
    clean_env.setenv("AKAHU_APP_TOKEN", "akahu-app")
    clean_env.setenv("YNAB_BEARER_TOKEN", "ynab-bearer")
    reload_config()
    import modules.sync_runner as sync_runner
    from sync_cli import main

    refresh = Mock()
    run_sync = Mock()
    monkeypatch.setattr(sync_runner, "refresh_akahu", refresh)
    monkeypatch.setattr(sync_runner, "run_sync", run_sync)
    monkeypatch.setattr(sys, "argv", ["sync_cli.py"])

    main()

    refresh.assert_not_called()
    run_sync.assert_called_once_with(
        None,
        debug_mode=None,
        skip_akahu_refresh=False,
    )


def _setup_ynab_env(clean_env, reload_config):
    clean_env.setenv("RUN_SYNC_TO_YNAB", "true")
    clean_env.setenv("RUN_SYNC_TO_AB", "false")
    clean_env.setenv("AKAHU_USER_TOKEN", "akahu-user")
    clean_env.setenv("AKAHU_APP_TOKEN", "akahu-app")
    clean_env.setenv("YNAB_BEARER_TOKEN", "ynab-bearer")
    reload_config()


def test_sync_crash_is_logged_with_traceback_and_exits_nonzero(
    clean_env, reload_config, monkeypatch, caplog
):
    import pytest

    _setup_ynab_env(clean_env, reload_config)
    import modules.sync_runner as sync_runner
    from sync_cli import main

    monkeypatch.setattr(sync_runner, "configure_logging", Mock())
    monkeypatch.setattr(
        sync_runner, "run_sync", Mock(side_effect=RuntimeError("YNAB timed out"))
    )
    monkeypatch.setattr(sys, "argv", ["sync_cli.py"])

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    failure = next(r for r in caplog.records if r.levelname == "ERROR")
    assert "did not complete" in failure.getMessage()
    assert failure.exc_info[1].args == ("YNAB timed out",)


def test_refresh_only_crash_is_logged_and_exits_nonzero(
    clean_env, reload_config, monkeypatch, caplog
):
    import pytest

    _setup_ynab_env(clean_env, reload_config)
    import modules.sync_runner as sync_runner
    from sync_cli import main

    monkeypatch.setattr(sync_runner, "configure_logging", Mock())
    monkeypatch.setattr(
        sync_runner, "refresh_akahu", Mock(side_effect=ValueError("bad mapping"))
    )
    monkeypatch.setattr(sys, "argv", ["sync_cli.py", "--refresh-only"])

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    assert any(r.exc_info and r.levelname == "ERROR" for r in caplog.records)


def test_interrupt_exits_nonzero_so_run_is_not_reported_as_finished():
    import pytest
    from sync_cli import EXIT_INTERRUPTED, signal_handler

    with pytest.raises(SystemExit) as exc_info:
        signal_handler(2, None)

    assert exc_info.value.code == EXIT_INTERRUPTED != 0
