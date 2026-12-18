import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

# === CONFIGURATION (loaded from environment variables) ===
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
CHANNEL_ID = os.environ.get("CHANNEL_ID")


def _env_number(name, default, cast):
    """Read a positive number from the environment; stop with a clear message if it is not one."""
    raw = os.environ.get(name, "").strip() or default
    try:
        value = cast(raw)
    except ValueError:
        value = None
    if value is None or not value > 0:
        kind = "a whole number" if cast is int else "a number"
        print(f"❌ {name} must be {kind} greater than zero, got {raw!r}")
        sys.exit(1)
    return value


AGE_THRESHOLD_SECONDS = _env_number("AGE_THRESHOLD_SECONDS", "10800", int)  # Default: 3 hours
REMINDER_LOG_FILE = os.environ.get("REMINDER_LOG_FILE", "/app/data/reminded_messages.json")
HELPDESK_BOT_ID = os.environ.get("HELPDESK_BOT_ID")
CHECK_INTERVAL_HOURS = _env_number("CHECK_INTERVAL_HOURS", "2", float)  # Default: 2 hours
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/tmp/itsd-reminder.heartbeat")
# Dry run: read from Slack, print what would be posted, post nothing and log nothing.
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")
REMINDER_MESSAGE = os.environ.get(
    "REMINDER_MESSAGE",
    "👋 Hi <@{user}>, you've started a ticket but forgot the category! Help us help you, select one to get things moving."
)


def validate_config():
    """Validate required configuration is present."""
    missing = []
    if not SLACK_BOT_TOKEN:
        missing.append("SLACK_BOT_TOKEN")
    if not CHANNEL_ID:
        missing.append("CHANNEL_ID")
    if not HELPDESK_BOT_ID:
        missing.append("HELPDESK_BOT_ID")
    
    if missing:
        print(f"❌ Missing required environment variables: {', '.join(missing)}")
        print("Please set them in your .env file or environment.")
        sys.exit(1)
    
    print("✅ Configuration validated successfully")


# Validate config on startup
validate_config()

client = WebClient(token=SLACK_BOT_TOKEN)
# Wait and retry when Slack answers 429 (Retry-After), instead of failing the thread.
client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))

# A message with any other subtype (channel_join, pinned_item, ...) is a system
# event, not a ticket, and must never be reminded.
TICKET_SUBTYPES = {None, "file_share", "me_message"}

_bot_user_id = None


def get_bot_user_id():
    """Our own bot user ID, used to spot reminders we already posted
    (matching on message text broke whenever REMINDER_MESSAGE changed)."""
    global _bot_user_id
    if _bot_user_id is None:
        _bot_user_id = client.auth_test()["user_id"]
    return _bot_user_id


def touch_heartbeat():
    """Container HEALTHCHECK checks this file's age."""
    try:
        with open(HEARTBEAT_FILE, "a"):
            os.utime(HEARTBEAT_FILE, None)
    except OSError as e:
        print(f"Could not update heartbeat file {HEARTBEAT_FILE}: {e}")


def fetch_history(oldest):
    """All top-level channel messages since `oldest`, following pagination."""
    messages, cursor = [], None
    while True:
        kwargs = {"channel": CHANNEL_ID, "oldest": str(oldest), "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        response = client.conversations_history(**kwargs)
        messages.extend(response["messages"])
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return messages


def get_fetch_start_unix():
    """Oldest message worth fetching: one threshold plus one check interval ago.

    A message posted at T becomes eligible at T + threshold and is seen by the
    next check, at most one interval later, so nothing older can still need a
    reminder. This does not depend on the clock hour, so a ticket posted just
    before midnight UTC is not lost.
    """
    window = AGE_THRESHOLD_SECONDS + int(CHECK_INTERVAL_HOURS * 3600)
    return (datetime.now(UTC) - timedelta(seconds=window)).timestamp()


def get_cutoff_unix(seconds_ago=AGE_THRESHOLD_SECONDS):
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).timestamp()


def load_reminded_messages():
    if not os.path.exists(REMINDER_LOG_FILE):
        return set()
    try:
        with open(REMINDER_LOG_FILE, "r") as f:
            return set(json.load(f))
    except (json.JSONDecodeError, OSError) as e:
        print(f"Could not read {REMINDER_LOG_FILE}, starting from an empty log: {e}")
        return set()


def save_reminded_messages(reminded):
    """Write the log atomically (temp file, then rename); log and carry on if it cannot be written."""
    tmp_path = f"{REMINDER_LOG_FILE}.tmp"
    try:
        with open(tmp_path, "w") as f:
            json.dump(list(reminded), f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, REMINDER_LOG_FILE)
    except OSError as e:
        print(f"Could not save {REMINDER_LOG_FILE}: {e}. Carrying on; threads may be re-checked next run.")
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def check_and_remind():
    fetch_start = get_fetch_start_unix()
    cutoff_time = get_cutoff_unix()
    reminded = load_reminded_messages()
    known = len(reminded)

    try:
        bot_user_id = get_bot_user_id()

        for message in fetch_history(fetch_start):
            ts = float(message["ts"])
            thread_ts = message["ts"]

            # Skip bot messages, system events and replies
            if message.get("subtype") not in TICKET_SUBTYPES:
                continue
            if "bot_id" in message or "user" not in message:
                continue
            if "thread_ts" in message and message["thread_ts"] != message["ts"]:
                continue
            if ts > cutoff_time:
                continue
            if thread_ts in reminded:
                continue

            user = message["user"]

            # Get replies to check for HelpDesk or prior reminders
            try:
                replies = client.conversations_replies(channel=CHANNEL_ID, ts=thread_ts)
            except SlackApiError as e:
                print(f"Failed to fetch replies for {thread_ts}: {e.response['error']}")
                continue

            helpdesk_found = any(
                reply.get("bot_id") == HELPDESK_BOT_ID
                for reply in replies["messages"]
                if reply.get("ts") != thread_ts
            )

            already_reminded = any(
                reply.get("user") == bot_user_id
                for reply in replies["messages"]
                if reply.get("ts") != thread_ts
            )

            if helpdesk_found or already_reminded:
                reminded.add(thread_ts)
                continue

            if DRY_RUN:
                print(f"🧪 Dry run: would remind <@{user}> in thread {thread_ts}")
                continue

            print(f"⏰ Sending reminder for thread: {thread_ts}")
            try:
                client.chat_postMessage(
                    channel=CHANNEL_ID,
                    thread_ts=thread_ts,
                    text=REMINDER_MESSAGE.replace("{user}", user)
                )
                reminded.add(thread_ts)
            except SlackApiError as e:
                print(f"Slack API Error on message {thread_ts}: {e.response['error']}")
                if e.response['error'] == "cannot_reply_to_message":
                    reminded.add(thread_ts)  # Prevent retrying

    except SlackApiError as e:
        print(f"Slack API Error: {e.response['error']}")
    finally:
        # Save even after a failure part-way, so threads already reminded are not re-checked.
        if len(reminded) != known and not DRY_RUN:
            save_reminded_messages(reminded)


def run_check():
    """One check that cannot take the loop down: a network blip is logged and retried next time."""
    try:
        check_and_remind()
    except Exception as e:  # noqa: BLE001 - the loop must outlive any single failed check
        print(f"Check failed, will retry at the next interval: {type(e).__name__}: {e}")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Remind Slack ticket authors to pick a category.")
    parser.add_argument("--once", action="store_true", help="run one check and exit")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="read from Slack but post nothing and write no log (same as DRY_RUN=1)")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    DRY_RUN = DRY_RUN or args.dry_run
    print("🤖 ITSD Reminder Bot starting...")
    if DRY_RUN:
        print("🧪 Dry run: nothing will be posted and the log will not be written")
    print(f"📺 Monitoring channel: {CHANNEL_ID}")
    print(f"⏰ Age threshold: {AGE_THRESHOLD_SECONDS} seconds")
    print(f"🔄 Check interval: {CHECK_INTERVAL_HOURS} hours")
    
    while True:
        print(f"\n🚀 Running reminder check at {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M')}")
        touch_heartbeat()
        run_check()
        if args.once:
            break

        total_wait = int(CHECK_INTERVAL_HOURS * 60 * 60)  # Convert hours to seconds
        interval = 15 * 60  # 15 minutes in seconds
        elapsed = 0

        while elapsed < total_wait:
            time.sleep(interval)
            elapsed += interval
            touch_heartbeat()
            remaining = total_wait - elapsed
            mins = remaining // 60
            print(f"⏳ Next run in {mins} minutes... ({datetime.now().astimezone().strftime('%H:%M:%S')})")
