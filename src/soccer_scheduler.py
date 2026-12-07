"""Background refresh of the soccer data from ESPN.

Clients never trigger ESPN calls: they read the payloads prepared here. Each competition has three jobs:
- full: the whole date window, month by month (ESPN rejects date ranges), every `idle_seconds`;
- live: only the days of matches in progress or about to start, every `live_seconds`;
- teams: the team list, every `teams_seconds`;
- standings: the league table, every `standings_seconds` (every `standings_live_seconds` while a match is live,
  brought forward when a match kicks off and once more right after the competition's last live match ends).
Two more jobs fill the day scoreboards of /scores and /upcoming from ESPN's all-competitions scoreboard:
- scores: the current ESPN day, every `live_seconds` while a configured competition is playing, else `scores_seconds`;
- upcoming: the day after, every `upcoming_seconds`;
- last: the day before (ESPN's soccer day rolls over during the night), every `last_seconds`.
Both are reloaded right away when the ESPN day changes.
Team schedules (/team): every tracked team (config/teams.json) at fixed times, every `team_refresh_hours` hours from
00:00 local time (00:00, 06:00, 12:00, 18:00), plus once as soon as a team becomes tracked (startup). These jobs only
run when no other job is due, so they never delay live updates.
Jobs run one at a time, with a pause between two ESPN requests. A failed job keeps the last valid
data and is retried with an increasing delay.
"""
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from . import soccer_espn as espn
from . import soccer_team

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer/"
TEAM_SCHEDULE_URL = BASE_URL + "all/teams/{id}/schedule"
STANDINGS_URL = "https://site.api.espn.com/apis/v2/sports/soccer/{code}/standings"


@dataclass
class Settings:
    tz: ZoneInfo
    days_before: int = 1
    days_after: int = 14
    live_seconds: int = 20
    idle_seconds: int = 60 * 60       # Matches of a competition, outside live periods
    standings_seconds: int = 120 * 60  # League tables, outside live periods
    retry_max_seconds: int = 30 * 60  # Longest delay between two retries after an ESPN error
    prematch_minutes: int = 10
    teams_seconds: int = 24 * 3600
    request_pause_seconds: float = 1.0
    retry_base_seconds: int = 30
    scores_seconds: int = 5 * 60
    standings_live_seconds: int = 10 * 60
    upcoming_seconds: int = 30 * 60
    last_seconds: int = 60 * 60
    team_refresh_hours: int = 6  # Team schedules at fixed times from 00:00 local time (must divide 24)
    team_last_games: int = 10


@dataclass
class Payload:
    """Ready-to-serve JSON body with its ETag."""
    body: bytes
    etag: str

    @classmethod
    def of(cls, data) -> "Payload":
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return cls(body, '"' + hashlib.sha1(body).hexdigest() + '"')


@dataclass
class CompetitionState:
    key: str
    espn_code: str
    name: str
    country: Optional[str]
    events: Dict[str, dict] = field(default_factory=dict)
    teams_response: Optional[dict] = None
    matches: Optional[Payload] = None
    teams: Optional[Payload] = None
    matches_updated_at: Optional[datetime] = None
    teams_updated_at: Optional[datetime] = None
    next_full_at: Optional[datetime] = None
    next_live_at: Optional[datetime] = None
    next_teams_at: Optional[datetime] = None
    full_failures: int = 0
    live_failures: int = 0
    teams_failures: int = 0
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None
    league_id: Optional[str] = None  # ESPN league id ('775'), used to recognise the competition in day scoreboards
    has_standings: bool = True  # False for knockout cups ("standings": false in competitions.json)
    standings_response: Optional[dict] = None
    standings_updated_at: Optional[datetime] = None
    next_standings_at: Optional[datetime] = None
    standings_failures: int = 0
    was_live: bool = False  # Live at the previous matches update (to refresh the table right after the matches end)


@dataclass
class TeamState:
    """Schedule of a tracked team (flat games, see soccer_team.game_from_schedule)."""
    id: str
    league_key: Optional[str]
    info: Optional[dict] = None  # ESPN 'team' block of the schedule response
    season_games: Optional[List[dict]] = None
    previous_games: List[dict] = field(default_factory=list)
    updated_at: Optional[datetime] = None
    next_at: Optional[datetime] = None
    failures: int = 0
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None

    @property
    def key(self) -> str:  # For the error logs shared with the competitions
        return f"team {self.id}"


@dataclass
class DayBoard:
    """Raw ESPN events of one day of the all-competitions scoreboard."""
    name: str
    date: Optional[str] = None
    events: Optional[List[dict]] = None
    updated_at: Optional[datetime] = None
    next_at: Optional[datetime] = None
    failures: int = 0
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None


def backoff(failures: int, base: float, cap: float) -> float:
    """base, 2*base, 4*base... capped"""
    return min(base * 2 ** max(failures - 1, 0), cap)


class SoccerScheduler:
    def __init__(self, competitions: List[dict], aliases: Dict[str, dict], settings: Settings,
                 fetch_json: Callable[[str], Awaitable[dict]], logger: logging.Logger,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = time.monotonic, team_rule: Optional[dict] = None):
        self.settings = settings
        self.aliases = aliases
        self.fetch_json = fetch_json
        self.logger = logger
        self.clock = clock
        self.sleep = sleep
        self.monotonic = monotonic
        self.competitions: Dict[str, CompetitionState] = {
            c["key"]: CompetitionState(c["key"], c["espnCode"], c.get("name", c["key"]), c.get("country"),
                                       has_standings=c.get("standings", True))
            for c in competitions
        }
        now = clock()
        for state in self.competitions.values():
            state.next_full_at = now
            state.next_teams_at = now
            state.next_standings_at = now if state.has_standings else None
        self.boards: Dict[str, DayBoard] = {name: DayBoard(name, next_at=now) for name in ("scores", "upcoming", "last")}
        self._request_lock = asyncio.Lock()
        self._last_request_end: Optional[float] = None
        self.requests_made = 0
        self.team_rule = team_rule
        self.teams: Dict[str, TeamState] = {}  # Tracked teams by ESPN id, filled once tables and teams are loaded
        self.teams_complete = False  # True once every source of the tracked-team rule was loaded

    # ── ESPN access: one request at a time, with a pause between requests ──────

    async def request(self, url: str) -> dict:
        async with self._request_lock:
            if self._last_request_end is not None:
                wait = self.settings.request_pause_seconds - (self.monotonic() - self._last_request_end)
                if wait > 0:
                    await self.sleep(wait)
            try:
                self.requests_made += 1
                return await self.fetch_json(url)
            finally:
                self._last_request_end = self.monotonic()

    async def fetch_scoreboard(self, state: CompetitionState, dates: str) -> List[dict]:
        data = await self.request(f"{BASE_URL}{state.espn_code}/scoreboard?dates={dates}&limit=1000")
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            raise ValueError(f"unexpected scoreboard response for dates={dates}")
        league_id = ((data.get("leagues") or [{}])[0] or {}).get("id")
        if league_id:
            state.league_id = str(league_id)
        return data["events"]

    def league_keys(self) -> Dict[str, str]:
        """ESPN league id -> competition key, from the competition scoreboards (or, failing that, event uids)."""
        keys = {}
        for state in self.competitions.values():
            league_id = state.league_id or next(
                (espn.league_id_from_uid(e.get("uid")) for e in state.events.values() if e.get("uid")), None)
            if league_id:
                keys[league_id] = state.key
        return keys

    async def fetch_all_scoreboard(self, date: Optional[str] = None) -> dict:
        query = f"dates={date.replace('-', '')}&limit=1000" if date else "limit=1000"  # Default limit is 100 matches
        data = await self.request(f"{BASE_URL}all/scoreboard?{query}")
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            raise ValueError("unexpected all-competitions scoreboard response")
        return data

    # ── Jobs ───────────────────────────────────────────────────────────────────

    async def refresh_full(self, state: CompetitionState):
        now = self.clock()
        start, end = espn.window_bounds(now, self.settings.tz, self.settings.days_before, self.settings.days_after)
        events = {}
        for month in espn.months_to_fetch(now, self.settings.tz, self.settings.days_before, self.settings.days_after):
            for event in await self.fetch_scoreboard(state, month):
                if espn.in_window(event, start, end):
                    projected = espn.project_event(event)
                    events[projected["id"]] = projected
        state.events = events  # Replaced only once every month was fetched successfully
        self._matches_updated(state, now)

    async def refresh_live(self, state: CompetitionState):
        now = self.clock()
        start, end = espn.window_bounds(now, self.settings.tz, self.settings.days_before, self.settings.days_after)
        days = []
        for event in state.events.values():
            if espn.needs_live_refresh(event, now, self.settings.prematch_minutes):
                days += [d for d in espn.event_days(event, self.settings.tz) if d not in days]
        updates = {}
        for day in days:
            for event in await self.fetch_scoreboard(state, day):
                if espn.in_window(event, start, end):
                    projected = espn.project_event(event)
                    updates[projected["id"]] = projected
        state.events.update(updates)
        self._matches_updated(state, now)

    async def refresh_teams(self, state: CompetitionState):
        data = await self.request(f"{BASE_URL}{state.espn_code}/teams")
        if not isinstance(data, dict) or not isinstance(data.get("sports"), list):
            raise ValueError("unexpected teams response")
        state.teams_response = data
        state.teams_updated_at = self.clock()
        self.rebuild_teams_payloads()
        self.update_tracked_teams()

    async def refresh_standings(self, state: CompetitionState):
        data = await self.request(STANDINGS_URL.format(code=state.espn_code))
        # A knockout cup (Coupe de France) has a valid response without any table ('children')
        if not isinstance(data, dict) or not ("children" in data or "name" in data):
            raise ValueError("unexpected standings response")
        state.standings_response = data
        state.standings_updated_at = self.clock()
        self.update_tracked_teams()

    async def fetch_team_schedule(self, team_id: str, query: str = "") -> dict:
        data = await self.request(TEAM_SCHEDULE_URL.format(id=team_id) + query)
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            raise ValueError("unexpected team schedule response")
        return data

    async def refresh_team(self, team: TeamState):
        """Played games and fixtures of the season (all competitions), plus the previous season while the
        team has played fewer than `team_last_games` official games (start of the season)."""
        played = await self.fetch_team_schedule(team.id)
        fixtures = await self.fetch_team_schedule(team.id, "?fixture=true")
        games = {}
        for event in played["events"] + fixtures["events"]:
            game = soccer_team.game_from_schedule(event)
            games[game["id"]] = game
        previous = []
        official = [g for g in games.values() if soccer_team.is_played(g) and not soccer_team.is_friendly(g)]
        year = (played.get("season") or {}).get("year")
        if len(official) < self.settings.team_last_games and isinstance(year, int):
            data = await self.fetch_team_schedule(team.id, f"?season={year - 1}")
            previous = [soccer_team.game_from_schedule(e) for e in data["events"]]
        team.info = played.get("team") or fixtures.get("team") or team.info
        team.season_games, team.previous_games = list(games.values()), previous
        team.updated_at = self.clock()

    def update_tracked_teams(self):
        """Follow the teams given by config/teams.json; a team is only dropped once every source is loaded."""
        if not self.team_rule:
            return
        wanted, complete = soccer_team.tracked_teams(
            self.team_rule,
            {k: s.teams_response for k, s in self.competitions.items()},
            {k: s.standings_response for k, s in self.competitions.items()})
        now = self.clock()
        for team_id, league_key in wanted.items():
            if team_id in self.teams:
                self.teams[team_id].league_key = league_key
            else:
                self.teams[team_id] = TeamState(team_id, league_key, next_at=now)  # Loaded as soon as possible
        if complete:
            for team_id in [t for t in self.teams if t not in wanted]:
                del self.teams[team_id]
        self.teams_complete = complete

    def find_team(self, wanted: str) -> Optional[TeamState]:
        """Tracked team by ESPN id, abbreviation, name or alias."""
        for team in self.teams.values():
            info = dict(self.league_team(team) or {})
            info.update({k: v for k, v in (team.info or {}).items() if v})
            info["id"] = team.id
            if espn.team_matches({"team": info}, wanted, self.aliases):
                return team
        return None

    def league_team(self, team: TeamState) -> Optional[dict]:
        """ESPN team object of the team in its league's /teams data (has both colors)."""
        for key in [team.league_key] + list(self.competitions):
            state = self.competitions.get(key) if key else None
            for info in espn.espn_teams((state.teams_response if state else None) or {}):
                if str(info.get("id")) == team.id:
                    return info
        return None

    def national_countries(self) -> Dict[str, str]:
        """Country of each team from the national leagues it plays in."""
        national = {}
        for state in self.competitions.values():
            if state.country and state.teams_response:
                for team in espn.espn_teams(state.teams_response):
                    national.setdefault(str(team.get("id")), state.country)
        return national

    def team_summary(self, team: TeamState, tz: ZoneInfo) -> dict:
        info = {**(self.league_team(team) or {}), **{k: v for k, v in (team.info or {}).items() if v}}
        color = lambda c: f"#{c.lstrip('#')}" if isinstance(c, str) and c else None
        league = self.competitions.get(team.league_key) if team.league_key else None
        identity = {
            "id": team.id,
            "displayName": info.get("displayName"),
            "abbreviation": info.get("abbreviation"),
            "color": color(info.get("color")),
            "alternateColor": color(info.get("alternateColor")),
            "logo": f"/soccer/logo/{team.id}.png",
            "country": espn.team_country(team.id, league.country if league else None, self.aliases,
                                         self.national_countries()),
        }
        competitions = [{"key": s.key, "espnCode": s.espn_code, "name": s.name} for s in self.competitions.values()]
        summary = soccer_team.build_team_summary(
            identity, team.id, team.league_key, team.season_games or [], team.previous_games,
            {name: board.events for name, board in self.boards.items()}, competitions, self.league_keys(),
            {k: s.standings_response for k, s in self.competitions.items()}, tz, self.clock(),
            last_count=self.settings.team_last_games)
        summary["updatedAt"] = team.updated_at.isoformat() if team.updated_at else None
        return summary

    def team_colors(self, key: str) -> Dict[str, str]:
        """'#rrggbb' color of each team of a competition, from its /teams data."""
        state = self.competitions[key]
        return {str(t.get("id")): f"#{t['color'].lstrip('#')}" for t in espn.espn_teams(state.teams_response or {})
                if t.get("color")}

    async def refresh_scores(self, board: DayBoard):
        data = await self.fetch_all_scoreboard()
        day = (data.get("day") or {}).get("date")
        if not day:  # ESPN days follow US Eastern time
            day = self.clock().astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        if board.date and day != board.date:  # New ESPN day: yesterday and tomorrow changed too
            for name in ("upcoming", "last"):
                self.boards[name].next_at = self.clock()
        board.date, board.events, board.updated_at = day, data["events"], self.clock()

    async def refresh_relative_day(self, board: DayBoard, days: int):
        """The day `days` away from the current ESPN day (+1 for /upcoming, -1 for /lastMatches)."""
        current = self.boards["scores"].date
        if not current:
            raise ValueError("current ESPN day not known yet")
        day = (datetime.strptime(current, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")
        data = await self.fetch_all_scoreboard(day)
        board.date, board.events, board.updated_at = day, data["events"], self.clock()

    def scores_live(self, now: datetime, name: str = "scores") -> bool:
        """True if a match of a configured competition is live or about to start on that day's board."""
        board, keys = self.boards[name], self.league_keys()
        return any(espn.needs_live_refresh(e, now, self.settings.prematch_minutes)
                   for e in board.events or [] if espn.league_id_from_uid(e.get("uid")) in keys)

    # ── Payloads and scheduling ────────────────────────────────────────────────

    def _matches_updated(self, state: CompetitionState, now: datetime):
        start, end = espn.window_bounds(now, self.settings.tz, self.settings.days_before, self.settings.days_after)
        state.matches = Payload.of(espn.build_matches_payload(state.events.values(), start, end))
        state.matches_updated_at = now
        state.next_live_at = self.next_live_time(state, now)
        # The table must follow the matches: at kickoff it switches to the live cadence, and once the
        # last live match is over it is refreshed again soon instead of waiting for the slow cadence
        live = self.is_live(state, now)
        if state.has_standings and state.next_standings_at and (live or state.was_live):
            soon = now + timedelta(seconds=self.settings.standings_live_seconds)
            state.next_standings_at = min(state.next_standings_at, soon)
        state.was_live = live

    def next_live_time(self, state: CompetitionState, now: datetime) -> Optional[datetime]:
        """In `live_seconds` while a match is live or about to start, else when the next match gets close."""
        if any(espn.needs_live_refresh(e, now, self.settings.prematch_minutes) for e in state.events.values()):
            return now + timedelta(seconds=self.settings.live_seconds)
        kickoffs = [espn.parse_espn_date(e.get("date", "")) for e in state.events.values()
                    if e.get("status", {}).get("type", {}).get("state") == "pre"]
        upcoming = [k for k in kickoffs if k and k > now]
        if not upcoming:
            return None
        return min(upcoming) - timedelta(minutes=self.settings.prematch_minutes)

    def is_live(self, state: CompetitionState, now: datetime) -> bool:
        return any(espn.needs_live_refresh(e, now, self.settings.prematch_minutes) for e in state.events.values())

    def rebuild_teams_payloads(self):
        national = self.national_countries()  # Used for the European cups
        for state in self.competitions.values():
            if state.teams_response:
                state.teams = Payload.of(espn.build_teams_payload(
                    state.teams_response, state.key, state.country, self.aliases, national))

    def next_job(self):
        """(due time, kind, state) of the next job; full refreshes first, then live, then teams."""
        jobs = []
        for order, state in enumerate(self.competitions.values()):
            jobs.append((state.next_full_at, 0, order, "full", state))
            if state.next_live_at:
                jobs.append((state.next_live_at, 1, order, "live", state))
            jobs.append((state.next_teams_at, 2, order, "teams", state))
            if state.next_standings_at:
                jobs.append((state.next_standings_at, 5, order, "standings", state))
        jobs.append((self.boards["scores"].next_at, 3, 0, "scores", self.boards["scores"]))
        jobs.append((self.boards["upcoming"].next_at, 4, 0, "upcoming", self.boards["upcoming"]))
        jobs.append((self.boards["last"].next_at, 4, 1, "last", self.boards["last"]))
        due, _, _, kind, state = min(jobs, key=lambda j: j[:3])
        # Team schedules: only when nothing else is due (all teams share the same refresh times)
        team = min(self.teams.values(), key=lambda t: t.next_at, default=None)
        if team is None or due <= self.clock() or due <= team.next_at:
            return due, kind, state
        return team.next_at, "team", team

    async def run_job(self, kind: str, state):
        if kind in ("scores", "upcoming", "last"):
            return await self.run_board_job(kind, state)
        if kind == "team":
            return await self.run_team_job(state)
        s = self.settings
        try:
            if kind == "full":
                await self.refresh_full(state)
                state.full_failures = 0
                state.next_full_at = self.clock() + timedelta(seconds=s.idle_seconds)
            elif kind == "live":
                await self.refresh_live(state)
                state.live_failures = 0
            elif kind == "standings":
                await self.refresh_standings(state)
                state.standings_failures = 0
                now = self.clock()
                state.next_standings_at = now + timedelta(
                    seconds=s.standings_live_seconds if self.is_live(state, now) else s.standings_seconds)
            else:
                await self.refresh_teams(state)
                state.teams_failures = 0
                state.next_teams_at = self.clock() + timedelta(seconds=s.teams_seconds)
        except Exception as e:  # Keep the last valid data, log and retry later
            now = self.clock()
            state.last_error = f"{kind}: {type(e).__name__}: {getattr(e, 'detail', e)}"
            state.last_error_at = now
            if kind == "full":
                state.full_failures += 1
                delay = backoff(state.full_failures, s.retry_base_seconds, s.retry_max_seconds)
                state.next_full_at = now + timedelta(seconds=delay)
            elif kind == "live":
                state.live_failures += 1
                delay = backoff(state.live_failures, s.live_seconds, s.retry_max_seconds)
                state.next_live_at = now + timedelta(seconds=delay)
            elif kind == "standings":
                state.standings_failures += 1
                delay = backoff(state.standings_failures, s.retry_base_seconds, s.retry_max_seconds)
                state.next_standings_at = now + timedelta(seconds=delay)
            else:
                state.teams_failures += 1
                delay = backoff(state.teams_failures, s.retry_base_seconds, s.teams_seconds)
                state.next_teams_at = now + timedelta(seconds=delay)
            self.logger.error(f"{state.key} {kind} refresh failed ({state.last_error}), retry in {delay:.0f}s")

    async def run_board_job(self, kind: str, board: DayBoard):
        s = self.settings
        try:
            if kind == "scores":
                await self.refresh_scores(board)
                now = self.clock()
                board.next_at = now + timedelta(seconds=s.live_seconds if self.scores_live(now) else s.scores_seconds)
            elif kind == "last":
                await self.refresh_relative_day(board, -1)
                now = self.clock()
                # A late match of yesterday (after midnight) may still be playing: follow it live
                board.next_at = now + timedelta(seconds=s.live_seconds if self.scores_live(now, "last") else s.last_seconds)
            else:
                await self.refresh_relative_day(board, 1)
                board.next_at = self.clock() + timedelta(seconds=s.upcoming_seconds)
            board.failures = 0
        except Exception as e:  # Keep the last valid day, log and retry later
            now = self.clock()
            board.failures += 1
            board.last_error = f"{kind}: {type(e).__name__}: {getattr(e, 'detail', e)}"
            board.last_error_at = now
            delay = backoff(board.failures, s.retry_base_seconds, s.upcoming_seconds)
            board.next_at = now + timedelta(seconds=delay)
            self.logger.error(f"{kind} refresh failed ({board.last_error}), retry in {delay:.0f}s")

    async def run_team_job(self, team: TeamState):
        s = self.settings
        try:
            await self.refresh_team(team)
            team.failures = 0
            team.next_at = soccer_team.next_slot(self.clock(), s.tz, s.team_refresh_hours)
        except Exception as e:  # Keep the last schedule, retry before the next fixed time if possible
            now = self.clock()
            team.failures += 1
            team.last_error = f"team: {type(e).__name__}: {getattr(e, 'detail', e)}"
            team.last_error_at = now
            retry = now + timedelta(seconds=backoff(team.failures, s.retry_base_seconds, s.retry_max_seconds))
            team.next_at = min(retry, soccer_team.next_slot(now, s.tz, s.team_refresh_hours))
            self.logger.error(f"team {team.id} refresh failed ({team.last_error}), "
                              f"retry in {(team.next_at - now).total_seconds():.0f}s")

    async def step(self, max_wait: float = 1.0):
        """Run the next job if it's due, otherwise wait (at most `max_wait` seconds)."""
        due, kind, state = self.next_job()
        wait = (due - self.clock()).total_seconds()
        if wait > 0:
            await self.sleep(min(wait, max_wait))
            return
        await self.run_job(kind, state)

    async def run(self):
        self.logger.info(f"Soccer scheduler started for {len(self.competitions)} competitions")
        while True:
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # Never let the scheduler die
                self.logger.error(f"Soccer scheduler error: {type(e).__name__}: {e}")
                await self.sleep(5)

    # ── Health ─────────────────────────────────────────────────────────────────

    def health(self) -> dict:
        now = self.clock()
        iso = lambda d: d.isoformat() if d else None
        competitions = {}
        for state in self.competitions.values():
            competitions[state.key] = {
                "espnCode": state.espn_code,
                "matchesReady": state.matches is not None,
                "matchesUpdatedAt": iso(state.matches_updated_at),
                "events": len(json.loads(state.matches.body)["events"]) if state.matches else 0,
                "live": self.is_live(state, now),
                "nextMatchesRefresh": iso(min(d for d in (state.next_full_at, state.next_live_at) if d)),
                "teamsReady": state.teams is not None,
                "teamsUpdatedAt": iso(state.teams_updated_at),
                "standingsReady": state.standings_response is not None if state.has_standings else None,  # None: no table
                "standingsUpdatedAt": iso(state.standings_updated_at),
                "lastError": state.last_error,
                "lastErrorAt": iso(state.last_error_at),
            }
        boards = {
            name: {
                "ready": board.events is not None,
                "date": board.date,
                "events": len(board.events or []),
                "updatedAt": iso(board.updated_at),
                "nextRefresh": iso(board.next_at),
                "lastError": board.last_error,
                "lastErrorAt": iso(board.last_error_at),
            }
            for name, board in self.boards.items()
        }
        teams = None
        if self.team_rule:
            next_team = min((t.next_at for t in self.teams.values()), default=None)
            failing = {t.id: t.last_error for t in self.teams.values() if t.failures}
            teams = {
                "tracked": len(self.teams),
                "ready": sum(1 for t in self.teams.values() if t.season_games is not None),
                "listComplete": self.teams_complete,
                "nextRefresh": iso(next_team),
                "errors": failing or None,
            }
        ready = all(c["matchesReady"] and c["teamsReady"] and c["standingsReady"] is not False
                    for c in competitions.values()) and all(
            b["ready"] for b in boards.values()) and (
            teams is None or (teams["listComplete"] and teams["ready"] == teams["tracked"]))
        started = any(c["matchesReady"] for c in competitions.values())
        return {
            "status": "ok" if ready else ("degraded" if started else "starting"),
            "espnRequests": self.requests_made,
            "competitions": competitions,
            "dayScoreboards": boards,
            "teams": teams,
        }
