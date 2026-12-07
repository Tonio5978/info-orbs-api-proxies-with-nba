"""Next 5 games, last 10 results and last-10 record of /nbadata/proxy and /nbadata/standings
(recorded ESPN data of Dec 7, 2026: Lakers schedule and team, league standings)."""
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src import nbadata_proxy
from src.sports_common import find_last_games, find_next_games

FIXTURES = Path(__file__).parent / "fixtures" / "nba"
load = lambda name: json.loads((FIXTURES / name).read_text(encoding="utf-8"))
SCHEDULE = load("schedule_13_2027.json")["events"]
TEAM = load("team_13.json")
STANDINGS = load("standings_2027_dec.json")
NOW = datetime(2026, 12, 7, 14, 4, tzinfo=timezone.utc)
ET = ZoneInfo("America/New_York")


class TeamGamesTest(unittest.TestCase):
    def test_next_five_games(self):
        games = [nbadata_proxy.build_upcoming_entry(e, "13", ET) for e in find_next_games(SCHEDULE, NOW, 5)]
        self.assertEqual(games[0], {"date": "Dec 10", "day": "Thu", "gameTime": "10:00 PM", "opponent": "UTAH",
                                    "opponentFullName": "Utah Jazz", "location": "Home", "gameId": "401937115"})
        self.assertEqual([(g["date"], g["opponent"], g["location"]) for g in games],
                         [("Dec 10", "UTAH", "Home"), ("Dec 14", "NO", "Home"), ("Dec 16", "MIN", "Away"),
                          ("Dec 18", "MIN", "Away"), ("Dec 19", "DEN", "Away")])

    def test_next_games_in_paris_time(self):
        first = nbadata_proxy.build_upcoming_entry(find_next_games(SCHEDULE, NOW, 1)[0], "13", ZoneInfo("Europe/Paris"))
        self.assertEqual((first["date"], first["day"], first["gameTime"]), ("Dec 11", "Fri", "4:00 AM"))

    def test_last_ten_results(self):
        results = [nbadata_proxy.build_result_entry(e, "13", ET) for e in find_last_games(SCHEDULE, NOW, 10)]
        self.assertEqual(len(results), 10)
        self.assertEqual(results[0], {"date": "Dec 6", "opponent": "OKC", "location": "Away", "score": "117-113", "result": "Won"})
        self.assertEqual([(r["date"], r["score"], r["result"]) for r in results[:3]],
                         [("Dec 6", "117-113", "Won"), ("Dec 2", "129-123", "Won"), ("Nov 30", "105-110", "Lost")])
        for r in results:  # Score from the team's point of view
            mine, theirs = map(int, r["score"].split("-"))
            self.assertEqual(r["result"], "Won" if mine > theirs else "Lost")

    def test_shorter_lists_at_season_edges(self):
        self.assertEqual(find_next_games(SCHEDULE, datetime(2027, 6, 1, tzinfo=timezone.utc), 5), [])
        self.assertEqual(len(find_last_games(SCHEDULE, datetime(2026, 10, 25, tzinfo=timezone.utc), 10)) < 10, True)


class LastTenTest(unittest.TestCase):
    def test_standings_last_ten(self):
        teams = [t for c in nbadata_proxy.build_standings_response(STANDINGS)["conferences"] for t in c["teams"]]
        self.assertEqual(len(teams), 30)
        for t in teams:
            self.assertRegex(t["lastTen"], r"^\d+-\d+$")
            self.assertEqual(sum(map(int, t["lastTen"].split("-"))), 10)
        keys = list(teams[0])
        self.assertEqual(keys[keys.index("vsConference") + 1], "lastTen")

    def test_absent_before_the_season(self):
        east = nbadata_proxy.build_standings_response(load("standings_2027_preseason.json"))["conferences"][0]
        self.assertTrue(all(t["lastTen"] is None for t in east["teams"]))

    def test_team_standings_last_ten_from_league_standings(self):
        board = nbadata_proxy.scheduler.boards["standings"]
        board.data = STANDINGS
        try:
            expected = next(t["lastTen"] for c in nbadata_proxy.build_standings_response(STANDINGS)["conferences"]
                            for t in c["teams"] if t["teamId"] == "13")
            self.assertEqual(nbadata_proxy.standings_last_ten("13"), expected)
        finally:
            board.data = None
        self.assertEqual(nbadata_proxy.standings_last_ten("13"), "N/A")  # Standings not loaded yet


class ProxyRouteTest(unittest.TestCase):
    def test_proxy_response(self):
        async def team_details(team_id):
            return TEAM

        async def schedule(team_id, season):
            return SCHEDULE

        originals = nbadata_proxy.get_team_details, nbadata_proxy.get_schedule
        nbadata_proxy.get_team_details, nbadata_proxy.get_schedule = team_details, schedule
        nbadata_proxy.scheduler.boards["standings"].data = STANDINGS
        nbadata_proxy.CACHE._entries.clear()
        try:
            body = TestClient(nbadata_proxy.app).get("/proxy?teamName=LAL&force=true").json()
        finally:
            nbadata_proxy.get_team_details, nbadata_proxy.get_schedule = originals
            nbadata_proxy.scheduler.boards["standings"].data = None
            nbadata_proxy.CACHE._entries.clear()
        self.assertEqual(list(body), ["teamId", "season", "team", "standings", "lastGame", "nextGame", "nextGames",
                                      "lastGames", "liveGame", "proxy-info"])
        self.assertEqual(len(body["lastGames"]), 10)
        self.assertLessEqual(len(body["nextGames"]), 5)
        self.assertEqual(list(body["lastGames"][0]), ["date", "opponent", "location", "score", "result"])
        self.assertRegex(body["standings"]["lastTen"], r"^\d+-\d+$")


if __name__ == "__main__":
    unittest.main()
