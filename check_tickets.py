#!/usr/bin/env python3
"""Alert via ntfy.sh when QFX Birtamode has bookable shows for a movie."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin

import requests
from playwright.sync_api import Error as PWError, sync_playwright

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # optional: fall back to plain os.environ
    pass

BASE_DIR = Path(__file__).resolve().parent
SITE_URL = os.environ.get("QFX_URL", "https://www.qfxcinemas.com/")
# Doomsday's detail page, tried if the home page doesn't link to the movie.
MOVIE_PATH = os.environ.get("MOVIE_PATH", "movie-details/723/1/3")
CLICK_URL = "https://www.qfxcinemas.com/"
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
STATE_FILE = Path(os.environ.get("STATE_FILE", BASE_DIR / "state.json"))
DEBUG_DIR = BASE_DIR / "debug"
MOVIE = os.environ.get("MOVIE", "doomsday").lower()
# "birtamod" also matches "birtamode". Add comma-separated aliases if needed.
LOCATIONS = [s.strip().lower() for s in os.environ.get("LOCATIONS", "birtamod").split(",") if s.strip()]

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
NAV_TIMEOUT_MS = 45_000
IDLE_TIMEOUT_MS = 15_000

TIME_RE = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b")
BOOK_RE = re.compile(r"\b(?:buy (?:now|tickets?)|book (?:now|tickets?)|get tickets?|select seats?)\b")
SOON_RE = re.compile(r"\b(?:coming soon|upcoming|releasing (?:on|soon))\b")


def log(event: str, **fields) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    extra = " ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in fields.items())
    print(f"{stamp} [{event}] {extra}".rstrip(), flush=True)


def norm(text: str) -> str:
    return " ".join(text.lower().split())


def has_location(text: str) -> bool:
    return any(loc in text for loc in LOCATIONS)


# Other QFX branches, so their showtimes are never credited to Birtamode.
OTHER_CINEMAS_RE = re.compile(
    r"apex mall|bageshwori|bhatbhateni|cg mall|chhaya|cineflix|city square|civil mall|"
    r"durbar cinemax|jalma|labim|guna cinema|rising mall|skyline mall|trade mall")


def at_location(text: str) -> bool:
    """True if a bookable signal belongs to our cinema within this text."""
    if not (has_location(text) and bookable(text)):
        return False
    if not OTHER_CINEMAS_RE.search(text):
        return True
    for loc in LOCATIONS:  # only look between our name and the next cinema's
        for hit in re.finditer(re.escape(loc), text):
            if bookable(OTHER_CINEMAS_RE.split(text[hit.start():])[0]):
                return True
    return False


def bookable(text: str) -> bool:
    """A showtime or booking button, and not a coming-soon teaser."""
    return bool(TIME_RE.search(text) or BOOK_RE.search(text)) and not SOON_RE.search(text)


def snippet(text: str, width: int = 240) -> str:
    i = max(text.find(MOVIE), 0)
    for loc in LOCATIONS:
        if loc in text:
            i = text.find(loc)
            break
    return text[max(i - width // 2, 0): i + width // 2]


# ---------------------------------------------------------------- API payloads

def _own_text(node: dict) -> str:
    """A record's own scalar values, including one-level {name: ...} objects."""
    parts = []
    for value in node.values():
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            parts += [v for v in value.values() if isinstance(v, str)]
    return norm(" ".join(parts))


def _records(node, path=()):
    if isinstance(node, dict):
        path = path + (node,)
        yield path
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return
    for child in children:
        yield from _records(child, path)


def _has_show_data(node, key: str = "") -> bool:
    k = key.lower().replace("_", "")
    if re.search(r"release|created|updated|modified", k):
        return False
    if isinstance(node, dict):
        return any(_has_show_data(v, str(n)) for n, v in node.items())
    if isinstance(node, list):
        return any(_has_show_data(v, key) for v in node)
    if re.fullmatch(r"(show|session)(id|time|datetime)|starttime", k):
        return node not in (None, "", 0, "00:00", "00:00:00")
    if re.fullmatch(r"(is)?(booking(open|available)|bookable)", k):
        return node is True
    if isinstance(node, str):
        times = [t for t in TIME_RE.findall(node) if t not in ("0:00", "00:00")]
        return bool(times) and len(node) < 40
    return False


def match_api(payload) -> str | None:
    """Match only when movie and cinema are structurally linked, with show data.

    One record must name one of them and contain (or be) a record naming the
    other, so separate "all movies" and "all cinemas" lists never match.
    """
    for path in _records(payload):
        inner = path[-1]
        inner_text = _own_text(inner)
        is_movie, is_loc = MOVIE in inner_text, has_location(inner_text)
        if not (is_movie or is_loc):
            continue
        for outer in path:
            outer_text = _own_text(outer)
            linked = (is_movie and has_location(outer_text)) or (is_loc and MOVIE in outer_text)
            if linked and _has_show_data(inner):
                blob = norm(json.dumps(inner, ensure_ascii=False))
                if not SOON_RE.search(blob):
                    return f"{outer_text[:120]} -> {blob[:240]}"
    return None


# ------------------------------------------------------------------------- DOM

# Returns visible text of page blocks, ignoring nav/header/footer and any
# section that is labelled or headed "coming soon" / "upcoming".
BLOCKS_JS = r"""
() => {
  const soon = /coming[ -]?soon|upcoming/i;
  const skip = el => {
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      if (n.matches('nav,header,footer,[role=navigation],[role=contentinfo],[class*=footer i],[class*=navbar i]')) return true;
      if (soon.test((n.id || '') + ' ' + (n.getAttribute('class') || ''))) return true;
      const h = n.querySelector(':scope > h1, :scope > h2, :scope > h3, :scope > h4');
      if (h && soon.test(h.innerText)) return true;
    }
    return false;
  };
  const blocks = [], body = [];
  for (const el of document.body.querySelectorAll('div,li,article,section,tr,a')) {
    const text = (el.innerText || '').trim();
    if (text && text.length <= 900 && !skip(el)) blocks.push(text);
  }
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let t; (t = walker.nextNode());) {
    const p = t.parentElement;
    if (p && p.checkVisibility() && !p.closest('script,style,noscript,option') && !skip(p)) body.push(t.textContent);
  }
  return {blocks, body: body.join(' ')};
}
"""


def match_dom(page, *, movie_page: bool, location_selected: bool) -> tuple[str, str] | None:
    """Return (source, snippet). Smallest matching block wins."""
    data = page.evaluate(BLOCKS_JS)
    body = norm(data["body"])
    for text in sorted((norm(b) for b in data["blocks"]), key=len):
        if not bookable(text):
            continue
        if MOVIE in text and at_location(text):
            return "dom-card", text[:300]
        if location_selected and MOVIE in text:
            return "dom-location-filtered", text[:300]
        # On the movie's own page, showtime blocks don't repeat the title.
        if movie_page and MOVIE in body and at_location(text):
            return "dom-movie-page", text[:300]
    if movie_page and location_selected and MOVIE in body and bookable(body):
        return "dom-movie-page-filtered", snippet(body)
    # Low-confidence fallback: whole page text, all three signals close together.
    for hit in re.finditer(re.escape(MOVIE), body):
        window = body[max(hit.start() - 250, 0): hit.end() + 250]
        if at_location(window):
            return "full-page-fallback", window
    return None


def settle(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=IDLE_TIMEOUT_MS)
    except PWError:
        log("warn", reason="networkidle timed out; continuing with current DOM")
    page.wait_for_timeout(1500)


def select_location(page) -> bool:
    """Best effort: native <select>, then a dropdown or modal."""
    pattern = re.compile("|".join(map(re.escape, LOCATIONS)), re.I)
    try:
        for select in page.locator("select").all():
            for option in select.locator("option").all():
                label = option.inner_text().strip()
                if pattern.search(label) and select.is_visible():
                    select.select_option(label=label)
                    settle(page)
                    return True

        popup = ("[role=dialog], [role=listbox], [role=menu], [class*=modal i], "
                 "[class*=dropdown-menu i]")

        def pick() -> bool:
            options = page.locator(popup).get_by_text(pattern)
            for i in range(options.count()):
                if options.nth(i).is_visible():
                    options.nth(i).click(timeout=3000)
                    settle(page)
                    return True
            return False

        if pick():
            return True
        trigger = page.get_by_text(re.compile(
            r"^\s*(select|choose)?\s*(your\s+)?(location|city|cinema|theat(re|er))s?\s*$|^\s*all cinemas\s*$", re.I))
        for i in range(min(trigger.count(), 3)):
            if trigger.nth(i).is_visible():
                trigger.nth(i).click(timeout=3000)
                page.wait_for_timeout(800)
                if pick():
                    return True
    except PWError as exc:
        log("warn", reason="location selector failed", error=str(exc).splitlines()[0])
    return False


def open_movie_page(page) -> bool:
    """Click the movie's title or poster, if the current page shows one."""
    pattern = re.compile(re.escape(MOVIE), re.I)
    for target in (page.get_by_role("link", name=pattern), page.get_by_alt_text(pattern),
                   page.get_by_text(pattern)):
        for i in range(min(target.count(), 3)):
            try:
                if not target.nth(i).is_visible():
                    continue
                before = page.url
                target.nth(i).click(timeout=4000)
                settle(page)
                if page.url != before:
                    return True
            except PWError:
                continue
    return False


def date_tabs(page):
    """Date buttons such as "18 Dec" or "Fri 18": advance shows hide behind them."""
    month = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
    day = r"(mon|tue|wed|thu|fri|sat|sun|today|tomorrow)[a-z]*"
    pattern = re.compile(
        rf"^\s*({day}[\s,]*)?(\d{{1,2}}(st|nd|rd|th)?\s*{month}|{month}\s*\d{{1,2}}|{day}\s*\d{{1,2}})"
        rf"([\s,]*{day})?\s*$|^\s*tomorrow\s*$", re.I)
    return page.locator("button, [role=tab], li, a").filter(has_text=pattern)


def dump_debug(page, payloads, name: str) -> None:
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        (DEBUG_DIR / f"{name}.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(DEBUG_DIR / f"{name}.png"), full_page=True)
        (DEBUG_DIR / "api_payloads.json").write_text(
            json.dumps(payloads, ensure_ascii=False, indent=1), encoding="utf-8")
    except (PWError, OSError) as exc:
        log("warn", reason="could not write debug files", error=str(exc))


def check_site(debug: bool = False) -> dict | None:
    """Return match details, None if not live, or raise if the check failed."""
    payloads: list[dict] = []

    def on_response(response):
        if response.request.resource_type not in ("xhr", "fetch"):
            return
        try:
            payloads.append({"url": response.url, "data": response.json()})
        except Exception:  # not JSON, or body no longer available
            pass

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(user_agent=USER_AGENT, locale="en-US",
                                          timezone_id="Asia/Kathmandu",
                                          viewport={"width": 1366, "height": 900})
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.on("response", on_response)

            def evaluate(stage: str, movie_page: bool, selected: bool):
                log("scan", stage=stage, url=page.url, location_selected=selected)
                if debug:
                    dump_debug(page, payloads, stage)
                for item in payloads:
                    found = match_api(item["data"])
                    if found:
                        return {"source": "api", "url": item["url"], "snippet": found}
                found = match_dom(page, movie_page=movie_page, location_selected=selected)
                if found:
                    return {"source": found[0], "url": page.url, "snippet": found[1]}
                return None

            response = page.goto(SITE_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            if response and response.status >= 400:
                raise RuntimeError(f"site returned HTTP {response.status}")
            settle(page)
            if len(page.inner_text("body").strip()) < 50:
                raise RuntimeError("page rendered almost no text (blocked, or app failed to load)")
            selected = select_location(page)
            match = evaluate("home", False, selected)

            reached = False
            if not match:
                reached = open_movie_page(page)
                if not reached and MOVIE_PATH:
                    try:
                        direct = page.goto(urljoin(SITE_URL, MOVIE_PATH),
                                           wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                        if direct and direct.status < 400:
                            settle(page)
                            reached = True
                    except PWError as exc:
                        log("warn", reason="movie page failed to load", error=str(exc).splitlines()[0])
            if reached:
                selected = select_location(page) or selected
                match = evaluate("movie", True, selected)
                for i in range(min(date_tabs(page).count(), 10)):
                    if match:
                        break
                    try:
                        date_tabs(page).nth(i).click(timeout=3000)
                        settle(page)
                    except PWError:
                        continue
                    match = evaluate(f"movie-date-{i + 1}", True, selected)

            if not match:
                seen = norm(page.inner_text("body") + " " + json.dumps([x["data"] for x in payloads]))
                log("not-found",
                    reason="no bookable show linking movie and location",
                    movie_seen=MOVIE in seen, location_seen=has_location(seen),
                    api_urls=sorted({x["url"] for x in payloads})[:15],
                    context=snippet(seen) if MOVIE in seen or has_location(seen) else "")
            return match
        finally:
            browser.close()


# ------------------------------------------------------------ state and alerts

def load_state() -> dict:
    state = {"notified": False, "last_checked": None, "last_match": None}
    try:
        state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (ValueError, TypeError, OSError) as exc:
        log("warn", reason="state file unreadable; starting fresh", error=str(exc))
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def ntfy_topic() -> str:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        raise RuntimeError("NTFY_TOPIC is not set. Export it, add it to .env, "
                           "or add it as a GitHub Actions secret.")
    return topic


def notify(topic: str, match: dict | None) -> None:
    if match:
        title = f"QFX Birtamode: {MOVIE.title()} tickets are live"
        body = f"Book now.\nFound via {match['source']}: {match['snippet'][:300]}"
    else:
        title = "QFX monitor: TEST (not live yet)"
        body = f"Test alert. No bookable {MOVIE.title()} show found at Birtamode."
    response = requests.post(
        f"{NTFY_SERVER}/{quote(topic, safe='')}",
        data=body.encode("utf-8"),
        headers={"Title": title, "Priority": "high", "Tags": "ticket,popcorn", "Click": CLICK_URL},
        timeout=20,
    )
    response.raise_for_status()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="send a notification even if not live or already sent")
    parser.add_argument("--reset", action="store_true", help="clear the notified flag and exit")
    parser.add_argument("--debug", action="store_true", help="save HTML, screenshots and API payloads to debug/")
    args = parser.parse_args(argv)

    state = load_state()
    if args.reset:
        state.update(notified=False, last_match=None)
        save_state(state)
        log("reset", state_file=str(STATE_FILE))
        return 0

    try:
        topic = ntfy_topic()
    except RuntimeError as exc:
        log("error", reason=str(exc))
        return 2

    log("start", url=SITE_URL, movie=MOVIE, locations=LOCATIONS, notified=state["notified"])
    match, failed = None, False
    try:
        match = check_site(args.debug)
    except (PWError, RuntimeError) as exc:
        failed = True
        log("error", reason="check failed", url=SITE_URL, error=str(exc).splitlines()[0])

    state["last_checked"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if match:
        state["last_match"] = {**match, "found_at": state["last_checked"]}
        log("LIVE", **match)

    if args.force or (match and not state["notified"]):
        try:
            notify(topic, match)
            log("notified", forced=args.force, live=bool(match))
            if match:  # a test alert must not suppress the real one
                state["notified"] = True
        except requests.RequestException as exc:
            failed = True
            # The exception text contains the topic URL, so don't print it.
            log("error", reason="ntfy request failed; will retry next run", type=type(exc).__name__)
    elif match:
        log("skip", reason="already notified; run --reset to re-arm")

    save_state(state)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
