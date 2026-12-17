"""
Clipper Auto-Submit (one account at a time)
Asks which Instagram account + campaign to use, reads that account's newest
Reel links, and submits them to the MonsterLab campaign using a dedicated
Chrome profile where you are logged in. Your passwords are never stored.

Usage:
  python clipper_autosubmit.py --login     (one time: log in to MonsterLab)
  python clipper_autosubmit.py             (normal run: asks username + campaign)
  python clipper_autosubmit.py --dry-run   (shows what WOULD be submitted)
"""
import argparse
import json
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = Path(__file__).parent
CONFIG_FILE = BASE / "config.json"
LOG_FILE = BASE / "submitted.json"
PROFILE_DIR = BASE / "browser_profile"
ERROR_DIR = BASE / "errors"

REEL_RE = re.compile(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)")


def load_config():
    if not CONFIG_FILE.exists():
        sys.exit("config.json not found next to the script.")
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def load_log():
    if LOG_FILE.exists():
        return json.loads(LOG_FILE.read_text(encoding="utf-8"))
    return {}


def save_log(log):
    LOG_FILE.write_text(json.dumps(log, indent=2), encoding="utf-8")


def canonical(href):
    m = REEL_RE.search(href)
    if not m:
        return None
    return f"https://www.instagram.com/reel/{m.group(1)}/"


def pause(rng):
    time.sleep(random.uniform(rng[0], rng[1]))


def read_reel_links(page, limit):
    hrefs = page.eval_on_selector_all(
        'a[href*="/reel/"]', "els => els.map(e => e.getAttribute('href'))"
    )
    links, seen = [], set()
    for h in hrefs:
        c = canonical(h or "")
        if c and c not in seen:
            seen.add(c)
            links.append(c)
    return links[:limit]


def _default_login_wait():
    print("\nInstagram wants you to log in.")
    input("Log in to Instagram in the browser window, then press Enter here... ")


def get_recent_reels(page, username, limit, on_login=None):
    """Read the newest Reel links from the account's Instagram profile.
    on_login: optional function called when Instagram shows a login wall."""
    url = f"https://www.instagram.com/{username}/reels/"
    for attempt in range(2):
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        if "accounts/login" in page.url:
            (on_login or _default_login_wait)()
            continue
        break
    try:
        page.wait_for_selector('a[href*="/reel/"]', timeout=15000)
    except Exception:
        print(f"  ! No Reels found for @{username} (typo in username, private account, or no Reels yet).")
        return []
    page.mouse.wheel(0, 1500)
    page.wait_for_timeout(1500)
    return read_reel_links(page, limit)


def submit_link(page, campaigns_url, campaign, link):
    """Open the campaign, click Submit Clip, paste the link, submit. Returns (ok, message)."""
    page.goto(campaigns_url, wait_until="domcontentloaded")
    title = page.get_by_text(re.compile(re.escape(campaign), re.I)).first
    try:
        title.wait_for(timeout=20000)
    except Exception:
        return False, f"Campaign '{campaign}' not found on the page."

    # Nearest ancestor of the title that contains a button = that campaign's card.
    card = title.locator("xpath=ancestor::*[.//button or .//a[@role='button']][1]")
    card_btn = card.get_by_role("button", name=re.compile(r"submit campaign", re.I)).first
    if card_btn.count() == 0:
        return False, ("This campaign has no 'Submit Campaign' button "
                       "(maybe you haven't joined it yet). Join it manually first.")
    card_btn.click()

    try:
        page.get_by_role("button", name=re.compile(r"submit clip", re.I)).first.click(timeout=15000)
    except Exception:
        return False, ("'Submit Clip' could not be clicked (identity verification "
                       "or another requirement may be blocking it).")

    url_box = page.locator("input[placeholder*='https://']").first
    try:
        url_box.wait_for(timeout=15000)
    except Exception:
        return False, "Link box did not appear."
    url_box.fill(link)
    # Notes are intentionally left empty.
    page.get_by_role("button", name=re.compile(r"submit content", re.I)).first.click()

    try:
        url_box.wait_for(state="hidden", timeout=15000)
    except Exception:
        return False, "Form stayed open after submit (error or duplicate message?)."
    return True, "Submitted."


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("username", nargs="?", help="Instagram username (optional, otherwise asked)")
    ap.add_argument("campaign", nargs="?", help="Campaign name (optional, otherwise asked)")
    args = ap.parse_args()

    cfg = load_config()
    campaigns_url = cfg["monsterlab_campaigns_url"]
    limit = cfg.get("max_recent_reels_per_account", 10)
    delay = cfg.get("delay_between_submissions_seconds", [6, 12])
    default_campaign = cfg.get("default_campaign", "")

    if not args.login:
        user = (args.username or input("Instagram username (no @): ")).strip().lstrip("@")
        if not user:
            sys.exit("No username entered.")
        prompt = (f"Campaign name (part of the title) [{default_campaign}]: "
                  if default_campaign else "Campaign name (part of the title): ")
        campaign = (args.campaign or input(prompt)).strip() or default_campaign
        if not campaign:
            sys.exit("No campaign entered.")

    log = load_log()

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR), channel="chrome", headless=False,
            viewport={"width": 1400, "height": 900},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if args.login:
            page.goto(campaigns_url)
            input("Log in to MonsterLab in the browser window, then press Enter here... ")
            ctx.close()
            print("Login saved.")
            return

        ERROR_DIR.mkdir(exist_ok=True)
        print(f"\n@{user}  ->  {campaign}")
        reels = get_recent_reels(page, user, limit)
        new = [l for l in reels if l not in log]
        print(f"  {len(reels)} recent Reels found, {len(new)} not submitted yet")

        ok_count = fail_count = 0
        for link in reversed(new):  # oldest first
            if args.dry_run:
                print(f"  [dry-run] would submit {link}")
                continue
            ok, msg = submit_link(page, campaigns_url, campaign, link)
            if ok:
                ok_count += 1
                log[link] = {"campaign": campaign, "account": user, "status": "submitted",
                             "time": datetime.now().isoformat(timespec="seconds")}
                save_log(log)
                print(f"  OK   {link}")
            else:
                fail_count += 1
                shot = ERROR_DIR / f"{int(time.time())}.png"
                page.screenshot(path=str(shot))
                print(f"  FAIL {link}\n       {msg}\n       screenshot: {shot}")
            pause(delay)

        ctx.close()
        if not args.dry_run:
            print(f"\nDone. Submitted: {ok_count}, failed: {fail_count}")


if __name__ == "__main__":
    main()
