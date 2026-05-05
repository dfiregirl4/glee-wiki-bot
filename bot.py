import os
import time
import json
import logging
import requests
from collections import Counter
from datetime import datetime, timezone, timedelta

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")
API_URL = "https://glee.fandom.com/api.php"
WIKI_BASE = "https://glee.fandom.com/wiki/"
POLL_INTERVAL = 5 * 60
DIGEST_HOUR_UTC = 0
SEEN_FILE = os.path.join(os.path.dirname(__file__), "seen.json")
STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")

HEADERS = {"User-Agent": "GleeWikiBot/1.0 (Discord notification bot)"}

CHANGE_TYPE_COLORS = {
    "edit": 0x5865F2,
    "new": 0x57F287,
    "log": 0xFEE75C,
    "categorize": 0xEB459E,
}

CHANGE_TYPE_LABELS = {
    "edit": "Page Edited",
    "new": "New Page",
    "log": "Log Entry",
    "categorize": "Categorized",
}


def load_seen() -> set:
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE, "r") as f:
                return set(json.load(f))
        except Exception:
            pass
    return set()


def save_seen(seen: set) -> None:
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen), f)


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def fetch_recent_changes(limit: int = 50) -> list:
    try:
        resp = requests.get(
            API_URL,
            params={
                "action": "query",
                "list": "recentchanges",
                "rcprop": "title|ids|sizes|flags|user|timestamp|comment|loginfo",
                "rclimit": str(limit),
                "format": "json",
            },
            headers=HEADERS,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("query", {}).get("recentchanges", [])
    except Exception as exc:
        logger.error("Error fetching recent changes: %s", exc)
        return []


def fetch_changes_since(since: str) -> list:
    params = {
        "action": "query",
        "list": "recentchanges",
        "rcprop": "title|ids|sizes|flags|user|timestamp|comment|loginfo",
        "rclimit": "500",
        "rcend": since,
        "format": "json",
    }
    all_changes = []
    try:
        while True:
            resp = requests.get(API_URL, params=params, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            all_changes.extend(data.get("query", {}).get("recentchanges", []))
            cont = data.get("continue", {})
            if not cont:
                break
            params.update(cont)
    except Exception as exc:
        logger.error("Error fetching changes since %s: %s", since, exc)
    return all_changes


def format_timestamp(ts: str) -> str:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return f"<t:{int(dt.timestamp())}:R>"
    except Exception:
        return ts


def size_diff(old: int, new: int) -> str:
    diff = new - old
    if diff > 0:
        return f"+{diff:,} bytes"
    elif diff < 0:
        return f"{diff:,} bytes"
    return "no size change"


def post_to_discord(payload: dict) -> bool:
    try:
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=10)
        if resp.status_code in (200, 204):
            return True
        logger.warning("Discord returned %s: %s", resp.status_code, resp.text[:200])
        return False
    except requests.RequestException as exc:
        logger.error("Failed to post to Discord: %s", exc)
        return False


def post_change(change: dict) -> bool:
    title = change.get("title", "Unknown page")
    change_type = change.get("type", "edit")
    user = change.get("user", "Unknown")
    timestamp = change.get("timestamp", "")
    comment = change.get("comment", "").strip()
    old_len = change.get("oldlen", 0)
    new_len = change.get("newlen", 0)

    page_url = WIKI_BASE + title.replace(" ", "_")
    user_url = f"https://glee.fandom.com/wiki/User:{user.replace(' ', '_')}"

    color = CHANGE_TYPE_COLORS.get(change_type, 0x99AAB5)
    type_label = CHANGE_TYPE_LABELS.get(change_type, change_type.title())

    embed = {
        "title": title,
        "url": page_url,
        "color": color,
        "author": {"name": type_label},
        "footer": {"text": "Glee Wiki • Recent Changes"},
        "fields": [
            {"name": "Editor", "value": f"[{user}]({user_url})", "inline": True},
            {"name": "When", "value": format_timestamp(timestamp), "inline": True},
        ],
    }

    if change_type == "edit" and old_len is not None and new_len is not None:
        embed["fields"].append({
            "name": "Size Change",
            "value": size_diff(old_len, new_len),
            "inline": True,
        })

    if comment:
        embed["fields"].append({
            "name": "Summary",
            "value": comment[:1024],
            "inline": False,
        })

    return post_to_discord({
        "username": "Glee Wiki",
        "avatar_url": "https://i.imgur.com/MaHrrrk.jpeg",
        "embeds": [embed],
    })


def post_daily_digest() -> bool:
    logger.info("Building daily digest...")
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    changes = fetch_changes_since(since)

    if not changes:
        logger.info("No changes in the last 24 hours — skipping digest.")
        return True

    edits = [c for c in changes if c.get("type") == "edit"]
    new_pages = [c for c in changes if c.get("type") == "new"]
    total = len(changes)

    editor_counts = Counter(c.get("user", "?") for c in changes if c.get("type") in ("edit", "new"))
    page_counts = Counter(c.get("title", "?") for c in changes if c.get("type") in ("edit", "new"))

    top_editors = editor_counts.most_common(5)
    top_pages = page_counts.most_common(5)

    def editor_line(rank: int, user: str, count: int) -> str:
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        prefix = medals.get(rank, f"{rank}.")
        user_url = f"https://glee.fandom.com/wiki/User:{user.replace(' ', '_')}"
        return f"{prefix} [{user}]({user_url}) — {count} edit{'s' if count != 1 else ''}"

    def page_line(rank: int, title: str, count: int) -> str:
        page_url = WIKI_BASE + title.replace(" ", "_")
        return f"**{rank}.** [{title}]({page_url}) — {count} edit{'s' if count != 1 else ''}"

    embed = {
        "title": "Glee Wiki — Daily Activity Digest",
        "url": "https://glee.fandom.com/wiki/Special:RecentChanges",
        "color": 0xF5A623,
        "description": (
            f"Here's a summary of wiki activity in the last 24 hours.\n\n"
            f"**{total}** total change{'s' if total != 1 else ''} · "
            f"**{len(edits)}** edit{'s' if len(edits) != 1 else ''} · "
            f"**{len(new_pages)}** new page{'s' if len(new_pages) != 1 else ''}"
        ),
        "fields": [],
        "footer": {"text": "Glee Wiki • Daily Digest"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    if top_editors:
        embed["fields"].append({
            "name": "Top Editors",
            "value": "\n".join(
                editor_line(i + 1, user, count)
                for i, (user, count) in enumerate(top_editors)
            ),
            "inline": False,
        })

    if top_pages:
        embed["fields"].append({
            "name": "Most Edited Pages",
            "value": "\n".join(
                page_line(i + 1, title, count)
                for i, (title, count) in enumerate(top_pages)
            ),
            "inline": False,
        })

    embed["fields"].append({
        "name": "View All Changes",
        "value": "[Recent Changes](https://glee.fandom.com/wiki/Special:RecentChanges)",
        "inline": False,
    })

    success = post_to_discord({
        "username": "Glee Wiki",
        "avatar_url": "https://i.imgur.com/MaHrrrk.jpeg",
        "embeds": [embed],
    })

    if success:
        logger.info("Daily digest posted successfully (%d changes).", total)
    return success


def should_post_digest(state: dict) -> bool:
    last_digest = state.get("last_digest_date")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    current_hour = datetime.now(timezone.utc).hour
    return current_hour >= DIGEST_HOUR_UTC and last_digest != today


def run():
    if not WEBHOOK_URL:
        logger.error("DISCORD_WEBHOOK_URL environment variable is not set. Exiting.")
        return

    logger.info("Glee Wiki bot starting. Polling every %d minutes. Daily digest at %02d:00 UTC.",
                POLL_INTERVAL // 60, DIGEST_HOUR_UTC)

    seen = load_seen()
    state = load_state()

    if not seen:
        logger.info("First run — seeding latest entries so we don't post old history.")
        changes = fetch_recent_changes(limit=50)
        for change in changes:
            seen.add(str(change.get("rcid")))
        save_seen(seen)
        logger.info("Seeded %d entries. Watching for new changes...", len(seen))
    else:
        logger.info("Loaded %d previously seen entries.", len(seen))

    if not state.get("last_digest_date"):
        state["last_digest_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        save_state(state)

    while True:
        logger.info("Checking for new changes...")
        changes = fetch_recent_changes()
        new_changes = [c for c in changes if str(c.get("rcid")) not in seen]

        if new_changes:
            batch = list(reversed(new_changes))[:10]
            skipped = len(new_changes) - len(batch)
            if skipped:
                logger.info("Found %d new change(s), posting the latest %d (skipping %d backlog).",
                            len(new_changes), len(batch), skipped)
                for change in new_changes:
                    seen.add(str(change.get("rcid")))
            else:
                logger.info("Found %d new change(s). Posting to Discord...", len(new_changes))
            for change in batch:
                if post_change(change):
                    seen.add(str(change.get("rcid")))
                    logger.info("Posted: %s (%s)", change.get("title"), change.get("type"))
                    time.sleep(1)
            save_seen(seen)
        else:
            logger.info("No new changes.")

        if should_post_digest(state):
            if post_daily_digest():
                state["last_digest_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                save_state(state)

        logger.info("Next check in %d minutes.", POLL_INTERVAL // 60)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run()
