"""Tests of the per-team summary (/soccer/team) on recorded ESPN responses (PSG schedule of December 2026)."""
import asyncio
import json
import logging
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src import soccer_team
from src.soccer_scheduler import Settings, SoccerScheduler, TeamState

FIXTURES = Path(__file__).parent / "fixtures" / "soccer"
load = lambda name: json.loads((FIXTURES / name).read_text(encoding="utf-8"))
SCHEDULE, FIXTURE_LIST = load("team_160_schedule.json"), load("team_160_fixtures.json")
TEAMS = {"ligue1": load("teams_fra.1.json"), "cl": load("teams_uefa.champions.json")}
STANDINGS = {"ligue1": load("standings_fra.1.json"), "cl": load("standings_uefa.champions.json")}
COMPETITIONS = json.loads((Path(__file__).parent.parent / "config" / "competitions.json").read_text(encoding="utf-8"))
PARIS = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
GAMES = [soccer_team.game_from_schedule(e) for e in SCHEDULE["events"] + FIXTURE_LIST["events"]]
IDENTITY = {"id": "160", "displayName": "Paris Saint-Germain"}


def summary(boards=None, games=GAMES, previous=(), standings=STANDINGS):
    return soccer_team.build_team_summary(IDENTITY, "160", "ligue1", list(games), list(previous), boards or {},
                                          COMPETITIONS, {"710": "ligue1", "775": "cl"}, standings, PARIS, NOW)


def scoreboard_event(event_id, state, completed, home, away, league="710", date="2026-12-07T11:00Z"):
    """Minimal ESPN all-scoreboard event: home/away = (id, abbreviation, name, score)."""
    def competitor(side, team):
        return {"homeAway": side, "score": team[3], "team": {"id": team[0], "abbreviation": team[1],
                                                           "displayName": team[2], "color": "011F68"}}
    return {"id": event_id, "uid": f"s:600~l:{league}~e:{event_id}", "date": date,
            "status": {"period": 2, "displayClock": "67'", "type": {"state": state, "completed": completed,
                                                                    "name": "STATUS_X", "shortDetail": "67'"}},
            "competitions": [{"altGameNote": "Ligue 1", "competitors": [competitor("home", home),
                                                                         competitor("away", away)]}]}


class SummaryTest(unittest.TestCase):
    def test_last_games_form_and_friendlies(self):
        data = summary()
        self.assertEqual(data["lastGame"], {
            "date": "04/12", "day": "Fri", "time": "20:45", "competition": "ligue1", "competitionName": "Ligue 1",
            "opponent": "TOU", "opponentName": "Toulouse", "location": "Away", "score": "2-0", "result": "Won"})
        self.assertEqual(len(data["lastGames"]), 10)
        self.assertEqual(data["form"], "WWDWW")
        self.assertEqual(data["lastTen"], "9-1-0")
        self.assertEqual(data["lastGames"][2]["result"], "Draw")  # PSG 2-2 Roma
        self.assertIsNone(data["liveGame"])

    def test_friendlies_left_out(self):
        friendly_ids = {e["id"] for e in SCHEDULE["events"] if e["league"]["slug"] == "club.friendly"}
        self.assertTrue(friendly_ids)
        few = [g for g in GAMES if g["date"] < "2026-08-10" or g["state"] == "pre"]  # Two friendlies only
        self.assertEqual(summary(games=few)["lastGames"], [])

    def test_next_games(self):
        data = summary()
        self.assertEqual(data["nextGame"], {
            "date": "08/12", "day": "Tue", "time": "21:00", "competition": "cl",
            "competitionName": "UEFA Champions League", "opponent": "AVL", "opponentName": "Aston Villa",
            "location": "Away", "venue": "Villa Park", "tvBroadcast": "Paramount+"})
        self.assertEqual([g["opponent"] for g in data["nextGames"]], ["AVL", "PAR", "TBD", "MIL", "RCL"])
        cup = data["nextGames"][2]  # Intercontinental Cup: not configured, opponent not known yet
        self.assertEqual((cup["competition"], cup["competitionName"], cup["opponentName"]),
                         (None, "FIFA Intercontinental Cup", "TBD"))

    def test_competitions(self):
        rows = summary()["competitions"]
        self.assertEqual([r["competition"] for r in rows], ["ligue1", "coupeDeFrance", "cl", None, None, None])
        self.assertNotIn("Club Friendly", [r["competitionName"] for r in rows])
        ligue1 = rows[0]
        self.assertIsInstance(ligue1["rank"], int)
        self.assertEqual(set(ligue1), {"competition", "competitionName", "rank", "points", "played", "wins", "draws",
                                       "losses", "goalDifference", "zone"})
        self.assertIsNone(rows[1]["rank"])  # Coupe de France: no table

    def test_live_and_just_finished_games_from_the_day_boards(self):
        live = scoreboard_event("900", "in", False, ("160", "PSG", "Paris Saint-Germain", "1"),
                                ("273", "LOR", "Lorient", "0"))
        data = summary({"scores": [live]})
        self.assertEqual((data["liveGame"]["gameId"], data["liveGame"]["status"], data["liveGame"]["clock"]),
                         ("900", "in", "67'"))
        done = scoreboard_event("900", "post", True, ("160", "PSG", "Paris Saint-Germain", "1"),
                                ("273", "LOR", "Lorient", "2"))
        data = summary({"scores": [done]})
        self.assertIsNone(data["liveGame"])
        self.assertEqual((data["lastGame"]["opponent"], data["lastGame"]["score"], data["lastGame"]["result"]),
                         ("LOR", "1-2", "Lost"))
        self.assertEqual(data["form"], "LWWDW")
        # Unconfigured competitions of the boards (friendlies...) are ignored
        other = scoreboard_event("901", "post", True, ("160", "PSG", "Paris Saint-Germain", "5"),
                                 ("1", "X", "X", "0"), league="9999")
        self.assertEqual(summary({"scores": [other]})["lastGame"]["opponent"], "TOU")

    def test_previous_season_completes_the_last_games(self):
        recent = [g for g in GAMES if g["date"] >= "2026-11-20"]
        old = [g for g in GAMES if "2026-10-01" <= g["date"] < "2026-11-20"]
        data = summary(games=recent, previous=old)
        self.assertEqual(len(data["lastGames"]), 10)
        self.assertEqual([r["competition"] for r in data["competitions"]],
                         ["ligue1", "coupeDeFrance", "cl", None])  # Only this season's competitions

    def test_shootout(self):
        me = {"score": 1, "shootout": 4, "winner": None}
        opponent = {"score": 1, "shootout": 3, "winner": None}
        self.assertEqual(soccer_team.score_text(me, opponent), "1-1 (4-3 tab)")
        self.assertEqual(soccer_team.result_of(me, opponent), "Won")
        self.assertEqual(soccer_team.result_of(opponent, me), "Lost")

    def test_opponent_without_abbreviation(self):
        self.assertEqual(soccer_team.opponent_names({"displayName": "Étoile Rouge"}), ("ETO", "Étoile Rouge"))
        self.assertEqual(soccer_team.opponent_names({}), ("TBD", "TBD"))


class TrackedTeamsTest(unittest.TestCase):
    def test_rule(self):
        rule = {"europeanCompetitions": ["cl"], "leagues": {"ligue1": 3}, "extraTeams": ["999"]}
        teams, complete = soccer_team.tracked_teams(rule, TEAMS, STANDINGS)
        self.assertTrue(complete)
        self.assertIn("160", teams)
        self.assertEqual(teams["999"], None)
        ranks = {str(r["teamId"]): r["rank"] for r in soccer_team.league_rows(STANDINGS["ligue1"])}
        top3 = {t for t, rank in ranks.items() if rank <= 3}
        cl = {str(t["id"]) for t in TEAMS["cl"]["sports"][0]["leagues"][0]["teams"] for t in [t["team"]]}
        ligue1 = set(ranks)
        self.assertEqual(set(teams) - {"999"}, top3 | (cl & ligue1))

    def test_incomplete_until_every_source_is_loaded(self):
        rule = {"europeanCompetitions": ["cl"], "leagues": {"ligue1": 3}}
        _, complete = soccer_team.tracked_teams(rule, {"ligue1": TEAMS["ligue1"]}, STANDINGS)
        self.assertFalse(complete)

    def test_next_slot(self):
        at = lambda h, m=0, d=7: datetime(2026, 12, d, h, m, tzinfo=PARIS)
        self.assertEqual(soccer_team.next_slot(at(5, 59), PARIS, 6), at(6))
        self.assertEqual(soccer_team.next_slot(at(6), PARIS, 6), at(12))
        self.assertEqual(soccer_team.next_slot(at(23, 30), PARIS, 6), at(0, d=8))
        self.assertEqual(soccer_team.next_slot(at(0, 1), PARIS, 12), at(12))


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def monotonic(self):
        return self.now.timestamp()

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(datetime(2026, 12, 7, 9, 20, tzinfo=timezone.utc))  # 10:20 in Paris
        self.urls = []

        async def fetch(url):
            self.urls.append(url)
            if "/all/teams/160/schedule" in url:
                return FIXTURE_LIST if "fixture=true" in url else SCHEDULE
            if "/all/teams/" in url:
                return {"events": [], "team": {}, "season": {"year": 2026}}
            if url.endswith("fra.1/teams"):
                return TEAMS["ligue1"]
            if url.endswith("uefa.champions/teams"):
                return TEAMS["cl"]
            if "fra.1/standings" in url:
                return STANDINGS["ligue1"]
            if "uefa.champions/standings" in url:
                return STANDINGS["cl"]
            return {"events": [], "day": {"date": "2026-12-07"}}

        self.scheduler = SoccerScheduler(
            [{"key": "ligue1", "espnCode": "fra.1", "country": "france"},
             {"key": "cl", "espnCode": "uefa.champions", "country": None}],
            {}, Settings(tz=PARIS, request_pause_seconds=0), fetch, logging.getLogger("test"),
            clock=self.clock, sleep=self.clock.sleep, monotonic=self.clock.monotonic,
            team_rule={"europeanCompetitions": ["cl"], "leagues": {"ligue1": 3}})

    def run_steps(self, n):
        async def go():
            for _ in range(n):
                await self.scheduler.step()
        asyncio.run(go())

    def test_team_jobs_after_the_other_jobs_then_at_fixed_times(self):
        self.run_steps(12)  # 2 competitions x (full, teams, standings) + 3 day boards, then the teams
        team_urls = [u for u in self.urls if "/all/teams/" in u]
        first_team = self.urls.index(team_urls[0])
        self.assertTrue(all("/all/teams/" not in u for u in self.urls[:first_team]))
        self.assertTrue(self.scheduler.teams_complete)
        self.run_steps(len(self.scheduler.teams) * 2)
        psg = self.scheduler.teams["160"]
        self.assertIsNotNone(psg.season_games)
        self.assertEqual(psg.next_at, datetime(2026, 12, 7, 12, 0, tzinfo=PARIS))
        # Teams with fewer than 10 official games also fetch the previous season
        self.assertTrue(any("?season=2025" in u for u in self.urls))
        self.assertFalse(any("/all/teams/160/schedule?season" in u for u in self.urls))
        data = self.scheduler.team_summary(psg, PARIS)
        self.assertEqual((data["team"]["abbreviation"], data["team"]["color"], data["team"]["country"]),
                         ("PSG", "#" + psg.info["color"], "france"))
        self.assertEqual(data["team"]["logo"], "/soccer/logo/160.png")
        self.assertEqual(self.scheduler.find_team("paris saint-germain"), psg)
        self.assertEqual(self.scheduler.health()["teams"]["ready"], len(self.scheduler.teams))

    def test_team_jobs_wait_for_due_jobs(self):
        self.run_steps(12)
        team = TeamState("160", "ligue1", next_at=self.clock.now)
        self.scheduler.teams = {"160": team}
        self.scheduler.boards["scores"].next_at = self.clock.now
        self.assertEqual(self.scheduler.next_job()[1], "scores")
        self.scheduler.boards["scores"].next_at = self.clock.now + timedelta(minutes=5)
        self.assertEqual(self.scheduler.next_job()[1], "team")

    def test_failed_team_is_retried_before_the_next_fixed_time(self):
        async def fail(url):
            raise ValueError("boom")
        self.scheduler.fetch_json = fail
        team = TeamState("160", "ligue1", next_at=self.clock.now)
        asyncio.run(self.scheduler.run_team_job(team))
        self.assertEqual(team.next_at, self.clock.now + timedelta(seconds=30))
        self.assertIsNone(team.season_games)


class RouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from src import soccer_proxy
        cls.proxy = soccer_proxy
        cls.client = TestClient(soccer_proxy.app)

    def setUp(self):
        self.scheduler = self.proxy.scheduler
        self.saved = (dict(self.scheduler.teams), self.scheduler.teams_complete)

    def tearDown(self):
        self.scheduler.teams, self.scheduler.teams_complete = dict(self.saved[0]), self.saved[1]

    def test_team_route(self):
        team = TeamState("160", "ligue1", info=SCHEDULE["team"], season_games=GAMES,
                         updated_at=datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc))
        self.scheduler.teams, self.scheduler.teams_complete = {"160": team}, True
        response = self.client.get("/team?team=psg")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(list(data), ["team", "competitions", "form", "lastTen", "liveGame", "lastGame", "lastGames",
                                      "nextGame", "nextGames", "updatedAt"])
        self.assertEqual(data["team"]["displayName"], "Paris Saint-Germain")
        etag = response.headers["etag"]
        self.assertEqual(self.client.get("/team?team=160", headers={"If-None-Match": etag}).status_code, 304)
        # Dates in ?tz=: the game of 2026-12-08 at 20:00Z, and the last one, are computed for the request time
        new_york = self.client.get("/team?team=psg&tz=America/New_York").json()
        self.assertEqual(new_york["lastGame"]["time"], "14:45")

    def test_errors(self):
        self.scheduler.teams, self.scheduler.teams_complete = {}, False
        self.assertEqual(self.client.get("/team?team=psg").status_code, 503)  # List not built yet
        self.scheduler.teams_complete = True
        response = self.client.get("/team?team=psg")
        self.assertEqual((response.status_code, response.json()["error"]), (404, "unknown_team"))
        self.scheduler.teams = {"160": TeamState("160", "ligue1", info=SCHEDULE["team"])}
        self.assertEqual(self.client.get("/team?team=psg").status_code, 503)  # Tracked, not loaded yet
        self.assertEqual(self.client.get("/team").status_code, 400)
        self.assertEqual(self.client.get("/team?team=psg&tz=Mars/Base").status_code, 400)


if __name__ == "__main__":
    unittest.main()
