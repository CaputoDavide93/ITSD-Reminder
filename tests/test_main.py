"""Dedup and pagination behaviour of the reminder loop (Slack client mocked)."""

import importlib
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("CHANNEL_ID", "C1")
    monkeypatch.setenv("HELPDESK_BOT_ID", "BHELP")
    monkeypatch.setenv("REMINDER_LOG_FILE", str(tmp_path / "reminded.json"))
    monkeypatch.setenv("HEARTBEAT_FILE", str(tmp_path / "hb"))
    import main
    main = importlib.reload(main)
    main.client = mock.Mock()
    main.client.auth_test.return_value = {"user_id": "UBOT"}
    return main


def old_ts():
    return str(time.time() - 4 * 3600)


def test_existing_reminder_by_bot_user_is_not_repeated(bot):
    ts = old_ts()
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.client.conversations_replies.return_value = {"messages": [
        {"ts": ts, "user": "U1"},
        {"ts": "2", "user": "UBOT", "text": "any wording at all"},
    ]}
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_not_called()


def test_reminds_when_no_helpdesk_or_bot_reply(bot):
    ts = old_ts()
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.client.conversations_replies.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_called_once()


def test_history_is_paginated(bot):
    bot.client.conversations_history.side_effect = [
        {"messages": [{"ts": "1"}], "response_metadata": {"next_cursor": "abc"}},
        {"messages": [{"ts": "2"}], "response_metadata": {"next_cursor": ""}},
    ]
    assert [m["ts"] for m in bot.fetch_history(0)] == ["1", "2"]
    assert bot.client.conversations_history.call_args_list[1].kwargs["cursor"] == "abc"


def test_heartbeat_touched(bot):
    bot.touch_heartbeat()
    assert time.time() - os.path.getmtime(bot.HEARTBEAT_FILE) < 5


def test_message_with_other_braces_does_not_crash(bot, monkeypatch):
    monkeypatch.setattr(bot, "REMINDER_MESSAGE", "Hi <@{user}>, use {category} please {}")
    ts = old_ts()
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.client.conversations_replies.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.check_and_remind()
    assert bot.client.chat_postMessage.call_args.kwargs["text"] == "Hi <@U1>, use {category} please {}"


def test_unwritable_log_does_not_crash_the_check(bot, monkeypatch):
    ts = old_ts()
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.client.conversations_replies.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    monkeypatch.setattr(bot, "REMINDER_LOG_FILE", "/nonexistent-dir/reminded.json")
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_called_once()


def test_log_is_written_atomically(bot, tmp_path):
    bot.save_reminded_messages({"1.0", "2.0"})
    assert sorted(bot.load_reminded_messages()) == ["1.0", "2.0"]
    assert not (tmp_path / "reminded.json.tmp").exists()


def test_fetch_window_reaches_back_threshold_plus_interval(bot):
    start = bot.get_fetch_start_unix()
    expected = time.time() - (bot.AGE_THRESHOLD_SECONDS + bot.CHECK_INTERVAL_HOURS * 3600)
    assert abs(start - expected) < 5
    bot.client.conversations_history.return_value = {"messages": []}
    bot.check_and_remind()
    sent = float(bot.client.conversations_history.call_args.kwargs["oldest"])
    assert abs(sent - expected) < 5


@pytest.mark.parametrize("name,value", [
    ("AGE_THRESHOLD_SECONDS", "3h"),
    ("CHECK_INTERVAL_HOURS", "soon"),
    ("CHECK_INTERVAL_HOURS", "0"),
])
def test_bad_numeric_env_exits_naming_the_variable(bot, monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit):
        importlib.reload(bot)
    assert name in capsys.readouterr().out


def _one_old_ticket(bot, replies=None):
    ts = old_ts()
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.client.conversations_replies.return_value = {
        "messages": [{"ts": ts, "user": "U1"}] + (replies or [])}
    return ts


def test_helpdesk_reply_means_no_reminder_and_is_logged(bot):
    ts = _one_old_ticket(bot, [{"ts": "2", "bot_id": "BHELP"}])
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_not_called()
    assert bot.load_reminded_messages() == {ts}


def test_other_bots_reply_does_not_count_as_helpdesk(bot):
    _one_old_ticket(bot, [{"ts": "2", "bot_id": "BOTHER"}])
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_called_once()


def test_young_message_is_left_alone(bot):
    ts = str(time.time() - 60)
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.check_and_remind()
    bot.client.conversations_replies.assert_not_called()
    bot.client.chat_postMessage.assert_not_called()


@pytest.mark.parametrize("extra", [
    {"bot_id": "B1"},
    {"subtype": "bot_message"},
    {"subtype": "channel_join"},
    {"subtype": "pinned_item"},
    {"thread_ts": "1.0"},
])
def test_bots_system_events_and_replies_are_ignored(bot, extra):
    message = {"ts": old_ts(), "user": "U1", **extra}
    bot.client.conversations_history.return_value = {"messages": [message]}
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_not_called()


def test_file_share_message_is_a_ticket(bot):
    ts = old_ts()
    bot.client.conversations_history.return_value = {
        "messages": [{"ts": ts, "user": "U1", "subtype": "file_share"}]}
    bot.client.conversations_replies.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_called_once()


def test_logged_thread_is_not_fetched_again(bot):
    ts = _one_old_ticket(bot)
    bot.save_reminded_messages({ts})
    bot.check_and_remind()
    bot.client.conversations_replies.assert_not_called()


def _slack_error(code):
    from slack_sdk.errors import SlackApiError
    return SlackApiError(code, {"error": code})


def test_cannot_reply_is_logged_so_it_is_not_retried(bot):
    ts = _one_old_ticket(bot)
    bot.client.chat_postMessage.side_effect = _slack_error("cannot_reply_to_message")
    bot.check_and_remind()
    assert bot.load_reminded_messages() == {ts}


def test_other_post_errors_are_retried_next_check(bot):
    _one_old_ticket(bot)
    bot.client.chat_postMessage.side_effect = _slack_error("ratelimited")
    bot.check_and_remind()
    assert bot.load_reminded_messages() == set()


def test_failed_replies_fetch_skips_the_thread_only(bot):
    ts = old_ts()
    bot.client.conversations_history.return_value = {"messages": [{"ts": ts, "user": "U1"}]}
    bot.client.conversations_replies.side_effect = _slack_error("thread_not_found")
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_not_called()


def test_dry_run_posts_nothing_and_writes_no_log(bot, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(bot, "DRY_RUN", True)
    _one_old_ticket(bot)
    bot.check_and_remind()
    bot.client.chat_postMessage.assert_not_called()
    assert not (tmp_path / "reminded.json").exists()
    assert "would remind <@U1>" in capsys.readouterr().out


def test_dry_run_from_environment(bot, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    assert importlib.reload(bot).DRY_RUN is True


def test_dry_run_is_off_by_default(bot):
    assert bot.DRY_RUN is False


def test_run_check_survives_an_unexpected_error(bot, capsys):
    bot.client.auth_test.side_effect = ConnectionError("network down")
    bot.run_check()
    assert "network down" in capsys.readouterr().out


def test_partial_failure_still_saves_what_was_reminded(bot):
    ts = old_ts()
    later = str(float(ts) + 1)
    bot.client.conversations_history.return_value = {"messages": [
        {"ts": ts, "user": "U1"}, {"ts": later, "user": "U2"}]}
    bot.client.conversations_replies.side_effect = [
        {"messages": [{"ts": ts, "user": "U1"}]}, RuntimeError("boom")]
    with pytest.raises(RuntimeError):
        bot.check_and_remind()
    assert bot.load_reminded_messages() == {ts}


def test_rate_limit_retries_are_enabled(bot):
    fresh = importlib.reload(bot)
    kinds = {type(h).__name__ for h in fresh.client.retry_handlers}
    assert "RateLimitErrorRetryHandler" in kinds


def test_parse_args(bot):
    args = bot.parse_args(["--once", "--dry-run"])
    assert args.once and args.dry_run
    assert not bot.parse_args([]).once


def test_missing_required_variable_exits_naming_it(bot, monkeypatch, capsys):
    monkeypatch.delenv("HELPDESK_BOT_ID")
    with pytest.raises(SystemExit):
        importlib.reload(bot)
    assert "HELPDESK_BOT_ID" in capsys.readouterr().out
