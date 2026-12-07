"""Soccer scores proxy (ESPN), same API as epl-vps.duckdns.org, for Node-RED / AWTRIX.

For each competition of config/competitions.json:
  GET /{key}UpcomingMatches  matches from J-1 to J+14 (ESPN scoreboard fields, reduced)
  GET /{key}Teams            teams with aliases, competitionKey and country
  GET /{key}Standings        league table(s), with qualification/relegation zones
  GET /scores                all matches of the current ESPN day (configured competitions, ?all=true for every one)
  GET /upcoming              matches of the next day
  GET /lastMatches           matches of the previous day
  GET /team?team=psg         summary of a tracked team (config/teams.json) across its competitions
Data comes from a background scheduler (soccer_scheduler.py): requests only read memory.
"""
import json
import os
import re
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, Request, Response

from .common import setup_logger, create_app, fetch_data, handle_request
from . import soccer_espn as espn
from .soccer_scheduler import Payload, Settings, SoccerScheduler

logger = setup_logger("SOCCER")

CONFIG_DIR = Path(os.getenv("SOCCER_PROXY_CONFIG_DIR", str(Path(__file__).parent.parent / "config")))
KEY_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def load_settings() -> Settings:
    return Settings(
        tz=ZoneInfo(os.getenv("SOCCER_PROXY_TZ", "Europe/Paris")),
        days_before=env_int("SOCCER_PROXY_DAYS_BEFORE", 1),
        days_after=env_int("SOCCER_PROXY_DAYS_AFTER", 14),
        live_seconds=env_int("SOCCER_PROXY_LIVE_REFRESH_SECONDS", 20),
        idle_seconds=env_int("SOCCER_PROXY_IDLE_REFRESH_MINUTES", 60) * 60,
        standings_seconds=env_int("SOCCER_PROXY_STANDINGS_REFRESH_MINUTES", 120) * 60,
        prematch_minutes=env_int("SOCCER_PROXY_PREMATCH_MINUTES", 10),
        teams_seconds=env_int("SOCCER_PROXY_TEAMS_REFRESH_HOURS", 24) * 3600,
        request_pause_seconds=env_int("SOCCER_PROXY_REQUEST_PAUSE_MS", 1000) / 1000,
        retry_base_seconds=env_int("SOCCER_PROXY_RETRY_BASE_SECONDS", 30),
        scores_seconds=env_int("SOCCER_PROXY_SCORES_REFRESH_MINUTES", 5) * 60,
        upcoming_seconds=env_int("SOCCER_PROXY_UPCOMING_REFRESH_MINUTES", 30) * 60,
        last_seconds=env_int("SOCCER_PROXY_LAST_REFRESH_MINUTES", 60) * 60,
        standings_live_seconds=env_int("SOCCER_PROXY_STANDINGS_LIVE_REFRESH_MINUTES", 10) * 60,
        team_refresh_hours=team_refresh_hours(),
    )


def team_refresh_hours() -> int:
    hours = env_int("SOCCER_PROXY_TEAM_SUMMARY_REFRESH_HOURS", 6)
    if hours <= 0 or 24 % hours:
        raise RuntimeError(f"SOCCER_PROXY_TEAM_SUMMARY_REFRESH_HOURS must divide 24 (1, 2, 3, 4, 6, 8, 12 or 24), got {hours}")
    return hours


def load_competitions(path: Path) -> list:
    competitions = json.loads(path.read_text(encoding="utf-8"))
    keys = set()
    for c in competitions:
        if not KEY_PATTERN.match(c.get("key", "")) or not c.get("espnCode"):
            raise RuntimeError(f"Invalid competition in {path}: {c}")
        if c["key"] in keys:
            raise RuntimeError(f"Duplicate competition key in {path}: {c['key']}")
        keys.add(c["key"])
    return competitions


def load_aliases(path: Path) -> dict:
    if not path.exists():
        logger.warning(f"{path} not found, teams will only get automatic aliases")
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_team_rule(path: Path, competitions: list) -> Optional[dict]:
    """config/teams.json: which teams /team follows. Missing file: /team is disabled."""
    if not path.exists():
        logger.warning(f"{path} not found, /team is disabled")
        return None
    rule = json.loads(path.read_text(encoding="utf-8"))
    keys = {c["key"] for c in competitions}
    unknown = [k for k in list(rule.get("leagues", {})) + rule.get("europeanCompetitions", []) if k not in keys]
    if unknown:
        raise RuntimeError(f"Unknown competition key(s) in {path}: {', '.join(unknown)}")
    return rule


SETTINGS = load_settings()
COMPETITIONS = load_competitions(CONFIG_DIR / "competitions.json")
ALIASES = load_aliases(CONFIG_DIR / "aliases.json")
TEAM_RULE = load_team_rule(CONFIG_DIR / "teams.json", COMPETITIONS)


async def fetch_espn(url: str) -> dict:
    return await fetch_data(url, logger, timeout=20, app_name="soccer")


scheduler = SoccerScheduler(COMPETITIONS, ALIASES, SETTINGS, fetch_espn, logger, team_rule=TEAM_RULE)

app = create_app(
    "soccer_proxy", default_requests_per_minute=60, banner_title="Soccer Service Configuration",
    banner_lines=lambda: [
        f"Competitions: {', '.join(c['key'] + '=' + c['espnCode'] for c in COMPETITIONS)}",
        f"Window: J-{SETTINGS.days_before} to J+{SETTINGS.days_after} ({SETTINGS.tz.key})",
        f"Refresh: {SETTINGS.live_seconds}s when live (or kickoff within {SETTINGS.prematch_minutes} min), "
        f"{SETTINGS.idle_seconds // 60} min otherwise, teams every {SETTINGS.teams_seconds // 3600} h",
        f"/scores: every {SETTINGS.live_seconds}s when a configured competition is live, "
        f"{SETTINGS.scores_seconds // 60} min otherwise; /upcoming: {SETTINGS.upcoming_seconds // 60} min; "
        f"/lastMatches: {SETTINGS.last_seconds // 60} min",
        f"/team: " + (f"team schedules every {SETTINGS.team_refresh_hours} h from 00:00 ({SETTINGS.tz.key})"
                      if TEAM_RULE else "disabled (no config/teams.json)"),
        f"ESPN requests: one at a time, {SETTINGS.request_pause_seconds:g}s pause",
    ],
    background=scheduler.run,
    health_details=scheduler.health,
)

COMMON_HEADERS = {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=10"}


def json_response(request: Request, payload: Optional[Payload], what: str) -> Response:
    if payload is None:
        # Nothing fetched yet since startup: never serve an empty list in place of real data
        body = json.dumps({"error": "warming_up", "message": f"{what} not loaded yet, retry shortly"}).encode()
        return Response(body, status_code=503, media_type="application/json",
                        headers={**COMMON_HEADERS, "Cache-Control": "no-store", "Retry-After": "10"})
    headers = {**COMMON_HEADERS, "ETag": payload.etag}
    if payload.etag in [tag.strip() for tag in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(payload.body, media_type="application/json", headers=headers)


def matches_endpoint(key: str) -> Callable:
    async def endpoint(request: Request):
        return json_response(request, scheduler.competitions[key].matches, f"{key} matches")
    return endpoint


def teams_endpoint(key: str) -> Callable:
    async def endpoint(request: Request):
        return json_response(request, scheduler.competitions[key].teams, f"{key} teams")
    return endpoint


def standings_endpoint(key: str) -> Callable:
    """League table of a competition; ?team= keeps one team (abbreviation, name or alias)."""
    async def endpoint(request: Request):
        state = scheduler.competitions[key]
        if state.standings_response is None:
            return json_response(request, None, f"{key} standings")
        data = espn.build_standings_payload(state.standings_response, key, scheduler.team_colors(key),
                                            team=request.query_params.get("team"), aliases_config=ALIASES)
        return json_response(request, Payload.of(data), f"{key} standings")
    return endpoint


def day_endpoint(name: str) -> Callable:
    """/scores and /upcoming: ?all=true, ?competition=<key>, ?team=<abbreviation|name|alias>, ?tz= (default Europe/Paris)"""
    async def endpoint(request: Request):
        board = scheduler.boards[name]
        if board.events is None:
            return json_response(request, None, f"{name} scoreboard")
        params = request.query_params
        competition = params.get("competition")
        if competition and competition not in scheduler.competitions:
            raise HTTPException(status_code=400, detail=f"Unknown competition: {competition}")
        tz_name = params.get("tz") or "Europe/Paris"
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(status_code=400, detail=f"Unknown time zone: {tz_name}")
        data = espn.build_day_payload(
            board.date, board.events, scheduler.league_keys(), tz,
            include_all=params.get("all", "").lower() == "true", competition=competition,
            team=params.get("team"), aliases_config=ALIASES)
        return json_response(request, Payload.of(data), f"{name} scoreboard")
    return endpoint


def error_response(status: int, error: str, message: str, retry: bool = False) -> Response:
    headers = {**COMMON_HEADERS, "Cache-Control": "no-store"}
    if retry:
        headers["Retry-After"] = "10"
    return Response(json.dumps({"error": error, "message": message}).encode(), status_code=status,
                    media_type="application/json", headers=headers)


async def team_endpoint(request: Request):
    """/team?team=<id|abbreviation|name|alias>&tz=<zone> (default Europe/Paris)"""
    if TEAM_RULE is None:
        return error_response(404, "disabled", "/team is disabled (no config/teams.json)")
    params = request.query_params
    wanted = (params.get("team") or "").strip()
    if not wanted:
        raise HTTPException(status_code=400, detail="Missing ?team= (ESPN id, abbreviation, name or alias)")
    tz_name = params.get("tz") or "Europe/Paris"
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(status_code=400, detail=f"Unknown time zone: {tz_name}")
    team = scheduler.find_team(wanted)
    if team is None:
        if not scheduler.teams_complete:  # The list of tracked teams is still being built
            return error_response(503, "warming_up", "tracked teams not loaded yet, retry shortly", retry=True)
        return error_response(404, "unknown_team", f"{wanted} is not a tracked team (see config/teams.json)")
    if team.season_games is None:
        return error_response(503, "warming_up", f"{wanted} not loaded yet, retry shortly", retry=True)
    return json_response(request, Payload.of(scheduler.team_summary(team, tz)), f"{wanted} summary")


handle_request(app, logger, team_endpoint, methods=("GET",), path="/team")
handle_request(app, logger, day_endpoint("scores"), methods=("GET",), path="/scores")
handle_request(app, logger, day_endpoint("upcoming"), methods=("GET",), path="/upcoming")
handle_request(app, logger, day_endpoint("last"), methods=("GET",), path="/lastMatches")

for competition in COMPETITIONS:
    handle_request(app, logger, matches_endpoint(competition["key"]), methods=("GET",),
                   path=f"/{competition['key']}UpcomingMatches")
    handle_request(app, logger, teams_endpoint(competition["key"]), methods=("GET",),
                   path=f"/{competition['key']}Teams")
    if competition.get("standings", True):  # Knockout cups have no table
        handle_request(app, logger, standings_endpoint(competition["key"]), methods=("GET",),
                       path=f"/{competition['key']}Standings")
