#!/usr/bin/env python3
"""Refresh GKS Tychy match data from publicly visible Flashscore match lists.

Flashscore changes its markup periodically. This intentionally uses visible page
text and common event selectors; inspect selectors when the source layout changes.
No login, CAPTCHA solving, proxy rotation, or access-control bypass is performed.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.sync_api import Error as PlaywrightError, sync_playwright, TimeoutError as PlaywrightTimeoutError

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "mecze.json"
SOURCES = {
    "football": {"label": "Piłka nożna", "venue": "Stadion Miejski w Tychach", "url": "https://www.flashscore.pl/druzyna/gks-tychy/baXtU8YQ/mecze/"},
    "hockey": {"label": "Hokej na lodzie", "venue": "Stadion Zimowy w Tychach", "url": "https://www.flashscore.pl/druzyna/gks-tychy/AqXMmxEb/mecze/"},
    "basketball": {"label": "Koszykówka", "venue": "Hala Sportowa w Tychach", "url": "https://www.flashscore.pl/druzyna/gks-tychy/SUc5rgKq/mecze/"},
}
TEAM = "GKS Tychy"
WARSAW = ZoneInfo("Europe/Warsaw")


def parse_round_number(text: str) -> int | None:
    """Return a round number when the match details expose one."""
    match = re.search(r"\b(?:KOLEJKA|RUNDA|ROUND|MATCHDAY)\s*(?:NR\.?\s*)?(\d+)\b", text, re.I)
    return int(match.group(1)) if match else None


def parse_event_text(
    text: str,
    sport: str,
    previous: dict[str, dict],
    competition: str | None = None,
    event_id: str | None = None,
) -> dict | None:
    """Parse common Polish Flashscore match-row text; unrecognized rows are skipped."""
    lines = [re.sub(r"\s+", " ", part).strip() for part in text.splitlines() if part.strip()]
    joined = " | ".join(lines)
    if TEAM.casefold() not in joined.casefold():
        return None
    # Rows typically contain a date/time, two team names and optionally a score.
    date_match = re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(?:(\d{4})(?!\d))?(?:\s*[,.| ]\s*(\d{1,2}):(\d{2}))?", joined)
    if not date_match:
        return None
    day, month, year, hour, minute = date_match.groups()
    try:
        if year:
            start = datetime(int(year), int(month), int(day), int(hour or 18), int(minute or 0), tzinfo=WARSAW)
        else:
            now = datetime.now(WARSAW)
            candidates = [
                datetime(int(candidate_year), int(month), int(day), int(hour or 18), int(minute or 0), tzinfo=WARSAW)
                for candidate_year in (now.year - 1, now.year, now.year + 1)
            ]
            start = min(candidates, key=lambda candidate: abs(candidate - now))
    except ValueError:
        return None
    # Team names from the row are more dependable than a fixed home/away assumption.
    team_names = [line for line in lines if len(line) > 2 and not re.search(r"\d{1,2}\.\d{1,2}\.\d{4}|\d{1,2}:\d{2}|\b(HT|FT|Koniec)\b", line, re.I)]
    score_text = joined[:date_match.start()] + joined[date_match.end():]
    score_match = re.search(r"(?<!\d)(\d{1,3})\s*[:–-]\s*(\d{1,3})(?!\d)", score_text)
    score = f"{score_match.group(1)}:{score_match.group(2)}" if score_match else None
    # Flashscore match rows generally list the home team before the away team.
    names_joined = " | ".join(team_names)
    home = True
    opponent = next((name for name in team_names if TEAM.casefold() not in name.casefold()), None)
    if not opponent:
        # Common compact rows put both names in one line.
        for line in lines:
            parts = re.split(r"\s+[–-]\s+", line)
            opponent = next((part.strip() for part in parts if part.strip() and TEAM.casefold() not in part.casefold()), None)
            if opponent:
                break
    if not opponent:
        return None
    # Refine home status when names are visibly ordered around the club name.
    team_position = names_joined.casefold().find(TEAM.casefold())
    opponent_position = names_joined.casefold().find(opponent.casefold())
    if opponent_position >= 0 and team_position >= 0:
        home = team_position < opponent_position
    # Stable key allows the next run to compare the kickoff time with the prior snapshot.
    start_iso = start.isoformat().replace("+00:00", "Z")
    slug = re.sub(r"[^a-z0-9]+", "-", f"{sport}-{opponent}".lower()).strip("-")
    fallback_id = f"{slug}-{re.sub(r'[^0-9]', '', start_iso)}"
    old = previous.get(event_id) or previous.get(fallback_id) or previous.get(slug)
    changed = bool(old and old.get("start") != start_iso)
    parsed = {
        "id": event_id or fallback_id, "sport": sport, "opponent": opponent,
        "start": start_iso, "home": home, "score": score,
        "venue": SOURCES[sport]["venue"], "source": SOURCES[sport]["url"],
        "changed": changed,
        "previousStart": old.get("start") if changed else old.get("previousStart") if old else None,
    }
    if competition:
        parsed["competition"] = competition
    round_number = parse_round_number(joined)
    if round_number is not None:
        parsed["round"] = round_number
    if old:
        for field in ("competition", "round"):
            if field not in parsed and old.get(field) is not None:
                parsed[field] = old[field]
    return parsed


def extract_rows(page) -> list[dict[str, str]]:
    # Common current/legacy Flashscore row selectors, with a visible-text fallback.
    match_rows = page.locator(".event__match")
    if match_rows.count() > 0:
        return match_rows.evaluate_all(
            """rows => rows.map(row => {
                const text = selector => row.querySelector(selector)?.innerText.trim() || "";
                const date = text(".event__stageTime") || text(".event__time");
                const home = text(".event__homeParticipant") || text(".event__participant--home");
                const away = text(".event__awayParticipant") || text(".event__participant--away");
                const homeScore = text(".event__score--home");
                const awayScore = text(".event__score--away");
                const structuredText = date && home && away
                    ? [date, home, away, homeScore && awayScore ? `${homeScore}:${awayScore}` : ""]
                        .filter(Boolean).join("\\n")
                    : row.innerText;
                let header = row.previousElementSibling;
                while (header && !header.matches(".headerLeague__wrapper")) {
                    header = header.previousElementSibling;
                }
                return {
                    text: structuredText,
                    competition: header ? header.innerText.split("\\n")[0].trim() : "",
                    url: row.querySelector("a.eventRowLink")?.href || "",
                    rowId: row.id
                };
            })"""
        )
    selectors = ["[data-testid*='event']", "[class*='eventRow']", "[class*='event__match']"]
    for selector in selectors:
        rows = page.locator(selector)
        if rows.count() > 0:
            texts = rows.all_text_contents()
            if texts:
                return [{"text": text, "competition": "", "url": "", "rowId": ""} for text in texts]
    return [{"text": page.locator("body").inner_text(), "competition": "", "url": "", "rowId": ""}]


def load_all_fixtures(page) -> None:
    rows = page.locator(".event__match")
    previous_count = -1
    stable_passes = 0
    for _ in range(12):
        count = rows.count()
        stable_passes = stable_passes + 1 if count == previous_count else 0
        if stable_passes >= 2:
            break
        previous_count = count
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(500)
    page.evaluate("window.scrollTo(0, 0)")


def main() -> None:
    previous_data = json.loads(OUTPUT.read_text(encoding="utf-8")) if OUTPUT.exists() else {"matches": []}
    previous = {m["id"]: m for m in previous_data.get("matches", []) if m.get("id")}
    collected: dict[str, dict] = {}
    fixture_errors: list[str] = []
    today = datetime.now(WARSAW).date()
    season_start = date(today.year if today.month >= 7 else today.year - 1, 7, 1)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="pl-PL", timezone_id="Europe/Warsaw")
        for sport, config in SOURCES.items():
            listings = [
                (config["url"].replace("/mecze/", "/wyniki/"), True),
                (config["url"], False),
            ]
            for listing_url, is_results in listings:
                listing_type = "results" if is_results else "fixtures"
                print(f"Reading {sport} {listing_type}: {listing_url}")
                try:
                    response = page.goto(listing_url, wait_until="domcontentloaded", timeout=60000)
                    if response is not None and not response.ok:
                        raise RuntimeError(f"Source returned HTTP {response.status}")
                    page.wait_for_timeout(2500)
                    try:
                        page.get_by_role("button", name=re.compile("Akceptuj|Zgadzam|Accept", re.I)).click(timeout=1500)
                    except PlaywrightTimeoutError:
                        pass
                    if "gks tychy" not in page.title().casefold():
                        raise RuntimeError("Source page did not load the expected GKS Tychy team")
                    if not is_results:
                        load_all_fixtures(page)
                    rows = extract_rows(page)
                    parsed_fixture_count = 0
                    for row in rows:
                        parsed = parse_event_text(
                            row["text"],
                            sport,
                            {} if is_results else previous,
                            row["competition"],
                            f"{sport}-{row['rowId']}" if row["rowId"] else None,
                        )
                        if not parsed:
                            continue

                        if is_results:
                            if not parsed["score"]:
                                continue
                            match_date = datetime.fromisoformat(parsed["start"]).date()
                            if not season_start <= match_date <= today:
                                continue
                            if row["rowId"]:
                                parsed["id"] = f"{sport}-{row['rowId']}"
                            old = previous.get(parsed["id"])
                            if old:
                                for field in ("competition", "round"):
                                    if field not in parsed and old.get(field) is not None:
                                        parsed[field] = old[field]
                        else:
                            parsed_fixture_count += 1
                            if row["url"] and row["rowId"]:
                                try:
                                    page.locator(f"#{row['rowId']}").click(timeout=15000)
                                    page.wait_for_url(row["url"], timeout=20000)
                                    attempts = 2 if "puchar" in row["competition"].casefold() else 10
                                    round_number = None
                                    for _ in range(attempts):
                                        round_number = parse_round_number(page.locator("body").inner_text(timeout=10000))
                                        if round_number is not None:
                                            break
                                        page.wait_for_timeout(500)
                                    if round_number is not None:
                                        parsed["round"] = round_number
                                except PlaywrightError as exc:
                                    print(f"Could not read round for {parsed['id']}: {exc}")
                                finally:
                                    if page.url != listing_url:
                                        try:
                                            page.go_back(wait_until="domcontentloaded", timeout=20000)
                                            page.wait_for_selector(".event__match", timeout=10000)
                                        except PlaywrightError as exc:
                                            print(f"Could not return to {sport} fixtures: {exc}")
                                            page.goto(listing_url, wait_until="domcontentloaded", timeout=60000)
                                            page.wait_for_selector(".event__match", timeout=10000)
                        collected[parsed["id"]] = parsed
                    if not is_results and page.locator(".event__match").count() and not parsed_fixture_count:
                        raise RuntimeError("Fixture rows were found but none could be parsed")
                except Exception as exc:
                    print(f"Could not parse {sport} {listing_type}: {exc}")
                    if not is_results:
                        fixture_errors.append(f"{sport}: {exc}")
        browser.close()
    if fixture_errors:
        raise SystemExit("Fixture refresh failed; keeping existing mecze.json unchanged: " + "; ".join(fixture_errors))
    # Do not clobber a valid published file if all source pages failed/changed markup.
    if not collected:
        raise SystemExit("No matches were parsed; keeping existing mecze.json unchanged. Check Flashscore markup/selectors.")
    # Keep existing results and future fixtures if a source page omits them temporarily.
    for match_id, old in previous.items():
        old_date = datetime.fromisoformat(old["start"]).date()
        if match_id not in collected and (old.get("score") or old_date >= today):
            collected[match_id] = old
    payload = {"updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "matches": sorted(collected.values(), key=lambda m: m["start"])}
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(payload['matches'])} matches to {OUTPUT}")


if __name__ == "__main__":
    main()
