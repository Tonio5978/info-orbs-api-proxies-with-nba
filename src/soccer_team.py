"""Pure functions of the per-team summary (/soccer/team): tracked teams, games, form, last and next games.

Games come from ESPN team schedules (`soccer/all/teams/{id}/schedule`, `?fixture=true` for the next games),
completed by the day scoreboards of /scores and /lastMatches so that a match just finished shows up before
the next schedule refresh. No I/O here, so everything can be unit-tested on recorded ESPN responses.
"""
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from . import soccer_espn as espn

RESULT_LETTERS = {"Won": "W", "Draw": "D", "Lost": "L"}


# ── Tracked teams ─────────────────────────────────────────────────────────────

def tracked_teams(rule: dict, teams_by_key: Dict[str, Optional[dict]],
                  standings_by_key: Dict[str, Optional[dict]]) -> Tuple[Dict[str, Optional[str]], bool]:
    """Teams followed by /soccer/team, as {team id: league key}, and whether every source was loaded.

    rule (config/teams.json): teams of the leagues ("leagues": {key: N}) that play one of the European
    competitions ("europeanCompetitions"), plus the first N of each league, plus "extraTeams" (ESPN ids).
    teams_by_key / standings_by_key: ESPN /teams and standings responses by competition key (None if not loaded).
    """
    leagues: Dict[str, int] = rule.get("leagues", {})
    european_keys: List[str] = rule.get("europeanCompetitions", [])
    complete = all(teams_by_key.get(k) is not None for k in list(leagues) + european_keys) and all(
        standings_by_key.get(k) is not None for k in leagues)
    european = {str(t.get("id")) for k in european_keys for t in espn.espn_teams(teams_by_key.get(k) or {})}
    members = {k: [str(t.get("id")) for t in espn.espn_teams(teams_by_key.get(k) or {})] for k in leagues}

    result: Dict[str, Optional[str]] = {}
    for key, top in leagues.items():
        for team_id in members[key]:
            if team_id in european:
                result.setdefault(team_id, key)
        for row in league_rows(standings_by_key.get(key)):
            if row["rank"] is not None and row["rank"] <= top:
                result.setdefault(str(row["teamId"]), key)
    for team_id in rule.get("extraTeams", []):
        team_id = str(team_id)
        home = next((k for k, ids in members.items() if team_id in ids), None)
        result.setdefault(team_id, home)
    return result, complete


def league_rows(standings: Optional[dict]) -> List[dict]:
    """Rows of every table of an ESPN standings response (see soccer_espn.build_standings_payload)."""
    if not standings:
        return []
    payload = espn.build_standings_payload(standings, "", {})
    return [row for group in payload["groups"] for row in group["teams"]]


# ── Games ─────────────────────────────────────────────────────────────────────

def _int(value) -> Optional[int]:
    if isinstance(value, dict):
        value = value.get("value", value.get("displayValue"))
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _competitor(c: dict) -> dict:
    team = c.get("team") or {}
    score = c.get("score")
    shootout = c.get("shootoutScore")
    if shootout is None and isinstance(score, dict):
        shootout = score.get("shootoutScore")
    return {
        "id": str(team.get("id") or c.get("id") or "") or None,
        "homeAway": c.get("homeAway"),
        "abbreviation": team.get("abbreviation"),
        "displayName": team.get("displayName"),
        "score": _int(score),
        "shootout": _int(shootout),
        "winner": c.get("winner"),
    }


def _broadcast(competition: dict) -> Optional[str]:
    for broadcast in competition.get("broadcasts") or []:
        name = (broadcast.get("media") or {}).get("shortName") or next(iter(broadcast.get("names") or []), None)
        if name:
            return name
    return None


def game_from_schedule(event: dict) -> dict:
    """Event of an ESPN team schedule (status on the competition, scores as dicts) as a flat game."""
    competition = (event.get("competitions") or [{}])[0]
    status = competition.get("status") or event.get("status") or {}
    league = event.get("league") or {}
    venue = competition.get("venue") or {}
    return {
        "id": str(event.get("id")),
        "date": event.get("date"),
        "leagueId": str(league.get("id")) if league.get("id") else espn.league_id_from_uid(event.get("uid")),
        "leagueSlug": league.get("slug"),
        "leagueName": league.get("name"),
        "state": espn.match_state(status),
        "completed": bool(status.get("type", {}).get("completed")),
        "competitors": [_competitor(c) for c in competition.get("competitors", [])],
        "venue": venue.get("fullName") or venue.get("displayName"),
        "tvBroadcast": _broadcast(competition),
    }


def game_from_scoreboard(event: dict) -> dict:
    """Event of an ESPN scoreboard (status on the event, scores as strings) as a flat game."""
    competition = (event.get("competitions") or [{}])[0]
    status = event.get("status") or competition.get("status") or {}
    venue = event.get("venue") or competition.get("venue") or {}
    return {
        "id": str(event.get("id")),
        "date": event.get("date"),
        "leagueId": espn.league_id_from_uid(event.get("uid")),
        "leagueSlug": None,
        "leagueName": competition.get("altGameNote"),
        "state": espn.match_state(status),
        "completed": bool(status.get("type", {}).get("completed")),
        "competitors": [_competitor(c) for c in competition.get("competitors", [])],
        "venue": venue.get("fullName") or venue.get("displayName"),
        "tvBroadcast": _broadcast(competition),
    }


def is_friendly(game: dict) -> bool:
    return "friendly" in (game.get("leagueSlug") or "").lower() or "friendly" in (game.get("leagueName") or "").lower()


def is_played(game: dict) -> bool:
    return game.get("state") == "post" and game.get("completed")


def sides(game: dict, team_id: str):
    """(team, opponent) competitors of the game, or None if the team doesn't play it."""
    me = next((c for c in game["competitors"] if c["id"] == str(team_id)), None)
    if me is None:
        return None
    opponent = next((c for c in game["competitors"] if c is not me), {})
    return me, opponent


def result_of(me: dict, opponent: dict) -> str:
    """Won / Draw / Lost; after a penalty shoot-out the winner of the shoot-out has won."""
    if me.get("winner"):
        return "Won"
    if opponent.get("winner"):
        return "Lost"
    mine, theirs = (me.get("score"), me.get("shootout")), (opponent.get("score"), opponent.get("shootout"))
    if mine[0] is not None and theirs[0] is not None and mine[0] != theirs[0]:
        return "Won" if mine[0] > theirs[0] else "Lost"
    if mine[1] is not None and theirs[1] is not None and mine[1] != theirs[1]:
        return "Won" if mine[1] > theirs[1] else "Lost"
    return "Draw"


def score_text(me: dict, opponent: dict) -> str:
    """Team's goals first: '2-0', with the shoot-out when there was one: '1-1 (4-3 tab)'."""
    text = f"{me.get('score') if me.get('score') is not None else '?'}-" \
           f"{opponent.get('score') if opponent.get('score') is not None else '?'}"
    if me.get("shootout") is not None and opponent.get("shootout") is not None:
        text += f" ({me['shootout']}-{opponent['shootout']} tab)"
    return text


def opponent_names(opponent: dict) -> Tuple[str, str]:
    """(abbreviation, name); 'TBD' while ESPN doesn't know the opponent yet (later rounds of a cup)."""
    name = opponent.get("displayName")
    if (not name or name.upper().startswith("TBD")) and not opponent.get("abbreviation"):  # ESPN: 'TBD Away'
        return "TBD", "TBD"
    abbreviation = opponent.get("abbreviation") or espn.strip_accents(name).replace(" ", "")[:3].upper()
    return abbreviation, name or abbreviation


class CompetitionNames:
    """ESPN league (slug or id) -> configured competition key and name."""

    def __init__(self, competitions: Iterable[dict], league_keys: Dict[str, str]):
        competitions = list(competitions)
        self.by_slug = {c["espnCode"]: c["key"] for c in competitions}
        self.by_id = dict(league_keys)
        self.names = {c["key"]: c.get("name") or c["key"] for c in competitions}
        self.order = [c["key"] for c in competitions]

    def key(self, game: dict) -> Optional[str]:
        return self.by_slug.get(game.get("leagueSlug")) or self.by_id.get(game.get("leagueId"))

    def name(self, game: dict) -> Optional[str]:
        key = self.key(game)
        return self.names.get(key) if key else game.get("leagueName")


def _when(game: dict, tz: ZoneInfo) -> Optional[datetime]:
    when = espn.parse_espn_date(game.get("date") or "")
    return when.astimezone(tz) if when else None


def game_entry(game: dict, team_id: str, tz: ZoneInfo, names: CompetitionNames, played: bool) -> dict:
    me, opponent = sides(game, team_id)
    when = _when(game, tz)
    abbreviation, name = opponent_names(opponent)
    entry = {
        "date": when.strftime("%d/%m") if when else None,
        "day": when.strftime("%a") if when else None,
        "time": when.strftime("%H:%M") if when else None,
        "competition": names.key(game),
        "competitionName": names.name(game),
        "opponent": abbreviation,
        "opponentName": name,
        "location": "Home" if me.get("homeAway") == "home" else "Away",
    }
    if played:
        entry["score"] = score_text(me, opponent)
        entry["result"] = result_of(me, opponent)
    else:
        entry["venue"] = game.get("venue")
        entry["tvBroadcast"] = game.get("tvBroadcast")
    return entry


def merge_games(team_id: str, schedule: Iterable[dict], boards: Iterable[Iterable[dict]],
                league_keys: Dict[str, str]) -> Dict[str, dict]:
    """Games of the team by id: schedule games, updated by the matches of the day scoreboards
    (configured competitions only, so no friendly) which are more recent."""
    games = {g["id"]: g for g in schedule if sides(g, team_id)}
    for events in boards:
        for event in events or []:
            if espn.league_id_from_uid(event.get("uid")) not in league_keys:
                continue
            game = game_from_scoreboard(event)
            if sides(game, team_id):
                old = games.get(game["id"])
                if old:  # Keep what only the schedule has (ESPN league slug and name, broadcast)
                    game = {**game, "leagueSlug": old["leagueSlug"], "leagueName": old["leagueName"] or game["leagueName"],
                            "tvBroadcast": game["tvBroadcast"] or old["tvBroadcast"]}
                games[game["id"]] = game
    return games


def competition_rows(team_id: str, season_games: Iterable[dict], names: CompetitionNames, home_key: Optional[str],
                     standings_by_key: Dict[str, Optional[dict]]) -> List[dict]:
    """Competitions the team plays this season: its league first, then the configured ones, then the others
    (Super Cup...); with its table position when the competition has a table."""
    seen: Dict[Tuple, dict] = {}
    for game in sorted(season_games, key=lambda g: g.get("date") or ""):
        key = names.key(game)
        ident = ("key", key) if key else ("name", game.get("leagueName"))
        if ident not in seen:
            seen[ident] = {"competition": key, "competitionName": names.name(game)}
    if home_key and ("key", home_key) not in seen:
        seen[("key", home_key)] = {"competition": home_key, "competitionName": names.names.get(home_key)}

    def order(item):
        ident, row = item
        if row["competition"] == home_key:
            return (0, 0)
        if row["competition"] in names.order:
            return (1, names.order.index(row["competition"]))
        return (2, 0)

    rows = []
    for _, row in sorted(seen.items(), key=order):
        standing = next((r for r in league_rows(standings_by_key.get(row["competition"]))
                         if str(r["teamId"]) == str(team_id)), None)
        if standing:
            row.update({k: standing[k] for k in ("rank", "points", "played", "wins", "draws", "losses",
                                                 "goalDifference", "zone")})
        else:
            row["rank"] = None
        rows.append(row)
    return rows


def build_team_summary(team: dict, team_id: str, home_key: Optional[str], season_games: List[dict],
                       previous_games: List[dict], boards: Dict[str, Optional[List[dict]]],
                       competitions: List[dict], league_keys: Dict[str, str],
                       standings_by_key: Dict[str, Optional[dict]], tz: ZoneInfo, now: datetime,
                       last_count: int = 10, next_count: int = 5, form_count: int = 5) -> dict:
    """Summary of a team across its competitions: table positions, form, live game, last and next games.

    team: identity block ({id, displayName, abbreviation, color, alternateColor, logo, country}).
    season_games / previous_games: flat games of the current and previous season schedules.
    boards: raw events of the /scores and /lastMatches day scoreboards (live game, just finished games).
    Friendlies are left out everywhere.
    """
    names = CompetitionNames(competitions, league_keys)
    merged = merge_games(team_id, season_games, [boards.get("last"), boards.get("scores")], league_keys)
    games = [g for g in merged.values() if not is_friendly(g)]
    previous = [g for g in previous_games if not is_friendly(g) and g["id"] not in merged and sides(g, team_id)]

    played = sorted((g for g in games + previous if is_played(g)), key=lambda g: g.get("date") or "", reverse=True)
    played = played[:last_count]
    upcoming = sorted((g for g in games if g.get("state") == "pre" and (espn.parse_espn_date(g.get("date") or "")
                                                                         or now) > now - timedelta(hours=3)),
                      key=lambda g: g.get("date") or "")[:next_count]

    last_games = [game_entry(g, team_id, tz, names, played=True) for g in played]
    next_games = [game_entry(g, team_id, tz, names, played=False) for g in upcoming]
    results = [g["result"] for g in last_games]

    live = None
    for name in ("scores", "last"):
        for event in boards.get(name) or []:
            if espn.match_state(event.get("status") or {}) != "in":
                continue
            if sides(game_from_scoreboard(event), team_id):
                live = espn.format_day_game(event, league_keys.get(espn.league_id_from_uid(event.get("uid"))), tz)
                break
        if live:
            break

    return {
        "team": team,
        "competitions": competition_rows(team_id, games, names, home_key, standings_by_key),
        "form": "".join(RESULT_LETTERS[r] for r in results[:form_count]),
        "lastTen": f"{results.count('Won')}-{results.count('Draw')}-{results.count('Lost')}",
        "liveGame": live,
        "lastGame": last_games[0] if last_games else None,
        "lastGames": last_games,
        "nextGame": next_games[0] if next_games else None,
        "nextGames": next_games,
    }


def next_slot(now: datetime, tz: ZoneInfo, every_hours: int) -> datetime:
    """Next refresh time strictly after `now`: every `every_hours` hours from 00:00 local time (00:00, 06:00...)."""
    local = now.astimezone(tz)
    day = datetime.combine(local.date(), datetime.min.time(), tz)
    for step in range(0, 48, every_hours):
        hours, extra_days = step % 24, step // 24
        candidate = datetime.combine(local.date() + timedelta(days=extra_days),
                                     datetime.min.time().replace(hour=hours), tz)
        if candidate > now:
            return candidate
    return day + timedelta(days=2)
