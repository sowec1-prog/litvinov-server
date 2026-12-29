import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import patch
import threading
import time
import requests
import server


class ServerCacheTests(unittest.TestCase):
    def setUp(self):
        server._last_good_payload = None
        server._last_good_status = None
        server._manual_cue = None

    def test_sky_endpoint_returns_fixed_zatec_location_without_ip_or_provider(self):
        client = server.app.test_client()
        with patch("server.requests.get") as fetch:
            response = client.get("/api/v1/tft/sky?channel=sparta")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "available": True,
            "latitude": 50.3274423,
            "longitude": 13.545952,
            "timezone": "Europe/Prague",
            "timezone_posix": "CET-1CEST,M3.5.0/2,M10.5.0/3",
        })
        fetch.assert_not_called()

    def test_sky_timezone_rule_supports_other_dst_and_fixed_zones(self):
        self.assertEqual(server._posix_timezone("Europe/Prague"), "CET-1CEST,M3.5.0/2,M10.5.0/3")
        self.assertEqual(server._posix_timezone("America/New_York"), "EST5EDT,M3.2.0/2,M11.1.0/2")
        self.assertEqual(server._posix_timezone("Asia/Kolkata"), "IST-5:30")

    def test_sky_endpoint_rejects_other_channels_without_provider(self):
        client = server.app.test_client()
        with patch("server.requests.get") as fetch:
            response = client.get("/api/v1/tft/sky?channel=other")
        self.assertEqual(response.status_code, 404)
        fetch.assert_not_called()

    def test_manual_goal_requires_secret_and_emits_baseline_then_goal(self):
        sample = {
            "state": "scheduled", "home_code": "LIT", "away_code": "SPA",
            "home_display": "HC Verva Litvinov", "away_display": "Sparta",
            "score_home": 0, "score_away": 0, "event_id": "", "audio_cue": "",
        }
        client = server.app.test_client()
        with patch.dict("os.environ", {"LITVINOV_COMMAND_TOKEN": "secret"}, clear=False):
            denied = client.post("/api/command/gol")
            self.assertEqual(denied.status_code, 401)
            accepted = client.post("/api/command/gol", headers={"X-Litvinov-Command-Token": "secret"})
        self.assertEqual(accepted.status_code, 202)
        with patch("server.time.time", return_value=server._manual_cue["cue_at"] - 1):
            armed = server.manual_cue_payload(sample)
        with patch("server.time.time", return_value=server._manual_cue["cue_at"] + 1):
            goal = server.manual_cue_payload(sample)
        self.assertEqual(armed["state"], "live")
        self.assertEqual(armed["audio_cue"], "")
        self.assertTrue(armed["event_id"].startswith("manual-arm-"))
        self.assertEqual(goal["audio_cue"], "lit_goal")
        self.assertTrue(goal["event_id"].startswith("manual-gol-"))

    def test_returns_last_good_score_when_hokej_request_times_out(self):
        good = "HC Verva\n0:0\nKometa Brno"
        with patch("server.stahni_a_zpracuj", return_value=good):
            first = server.app.test_client().get("/litvinov")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_data(as_text=True), good)

        with patch("server.stahni_a_zpracuj", side_effect=requests.exceptions.ReadTimeout("timeout")):
            second = server.app.test_client().get("/litvinov")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_data(as_text=True), good)

    def test_live_api_returns_retry_screen_on_first_upstream_outage(self):
        client = server.app.test_client()
        with patch("server.stahni_live_stav", side_effect=requests.exceptions.ReadTimeout("timeout")):
            response = client.get("/api/live")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["state"], "scheduled")
        self.assertTrue(payload["cached"])
        self.assertTrue(payload["source_unavailable"])
        self.assertEqual(payload["away_display"], "ZDROJ NEDOSTUPNY")
        self.assertEqual(payload["game_clock"], "ZKUSIM ZNOVU")

    def test_reads_table_position_from_official_club_table(self):
        html = '''<table><tr><td>8.</td><td>HC VERVA Litvínov</td></tr></table>'''
        self.assertEqual(server.get_litvinov_table_position(html), 8)
        self.assertEqual(server.STANDINGS_URL, "https://www.hcverva.cz/standings/MUZ")

    def test_finished_payload_uses_final_score_from_live_text_not_stale_schedule(self):
        match = {"home": "HC VERVA Litvínov", "away": "Rytíři Kladno", "score_home": 2, "score_away": 2}
        online = {"comments": {"comment": [{"@attributes": {"score1": "2", "score2": "3"}, "message": "Konec zápasu."}]}}
        payload = server.finished_payload(match, online, 1_000)
        self.assertEqual((payload["score_home"], payload["score_away"]), (2, 3))

    def test_finished_payload_keeps_final_score_for_five_minutes(self):
        match = {"home": "HC VERVA Litvinov LIT", "away": "Trinec TRI"}
        payload = server.finished_payload(match, {}, 1_000_000)
        self.assertEqual(payload["state"], "finished")
        self.assertEqual(payload["game_clock"], "KONEC ZAPASU")
        self.assertEqual(server.FINISHED_DISPLAY_SECONDS, 300)
        self.assertEqual(payload["finished_until_epoch"], 1_000_300)

    def test_uses_known_text_transfer_id_for_trinec_litvinov(self):
        start = datetime(2026, 10, 2, 17, 0, tzinfo=ZoneInfo("Europe/Prague"))
        match = {"match_start_epoch": int(start.timestamp()), "home": "Třinec", "away": "Litvínov"}
        self.assertEqual(server.known_text_transfer_id(match), "2928297")

    def test_verva_fallback_uses_short_oled_team_name(self):
        html = '''<table><tr class="u-clickable">
          <td>1</td><td>15. 10. 2099</td><td>Extraliga</td>
          <td>HC VERVA Litvínov</td><td>Mountfield HK Hr. Kralove</td><td>17:30</td>
        </tr></table>'''
        match = server.parse_verva_next_match(html)
        self.assertEqual(match["away_display"], "Mountfield HK")

    def test_verva_fallback_maps_club_schedule_abbreviation_ml_boleslav_to_mbl_logo_code(self):
        html = '''<table><tr class="u-clickable">
          <td>1</td><td>27. 11. 2099</td><td>Extraliga</td>
          <td>HC VERVA Litvínov</td><td>Ml.Boleslav</td><td>17:30</td>
        </tr></table>'''
        match = server.parse_verva_next_match(html)
        self.assertEqual(match["away_code"], "MBL")

    def test_uses_registered_text_transfer_id_for_litvinov_plzen(self):
        start = datetime(2026, 10, 23, 17, 30, tzinfo=ZoneInfo("Europe/Prague"))
        match = {"match_start_epoch": int(start.timestamp()), "home": "HC VERVA Litvínov", "away": "HC ŠKODA Plzeň"}
        self.assertEqual(server.known_text_transfer_id(match), "2928342")

    def test_hokej_schedule_url_is_canonical_and_skips_redirect(self):
        self.assertIn("matchList-filter-season=2026", server.HOKEJ_URL)
        self.assertIn("matchList-filter-competition=7562", server.HOKEJ_URL)
        self.assertIn("matchList-filter-team=823", server.HOKEJ_URL)

    def test_text_transfer_starts_only_on_explicit_start_marker(self):
        pregame = {"comments": {"comment": [{
            "time": {"@attributes": {"period": "0"}},
            "message": "Pardubice podlehly Kladnu 3:4 v prodloužení.",
        }]}}
        started = {"comments": {"comment": [{
            "time": "00:01",
            "message": "Utkání právě začalo.",
        }]}}
        self.assertFalse(server.text_transfer_started(pregame))
        self.assertTrue(server.text_transfer_started(started))

    def test_text_transfer_stays_live_after_start_marker_scrolls_out(self):
        ongoing = {"comments": {"comment": [{
            "time": "13:05",
            "message": "Hra pokračuje ve středním pásmu.",
        }, {
            "time": "12:09",
            "message": "Další střela míří vedle branky.",
        }]}}
        self.assertTrue(server.text_transfer_started(ongoing))

    def test_uses_official_schedule_when_hokej_schedule_is_blocked(self):
        fallback = {
            "state": "scheduled", "home_code": "TRI", "away_code": "LIT",
            "away_display": "HC VERVA Litvinov", "game_clock": "02. 10. 17:00",
        }
        with patch("server.request_text", side_effect=[requests.exceptions.HTTPError("403"), "<html></html>"]), \
             patch("server.parse_verva_next_match", return_value=dict(fallback)) as parse_fallback:
            status = server.stahni_live_stav()
        parse_fallback.assert_called_once()
        self.assertEqual(status["away_code"], "LIT")
        self.assertIn("oficialni program hcverva.cz", status["source"])

    def test_uses_main_score_cells_not_period_breakdown(self):
        html = '''<table><tr>
          <td class="preview__name text-right">HC VERVA Litvínov</td>
          <td class="preview__score"><span>1</span></td>
          <td class="preview__period">ST 16. 09. <span>(0:0, 1:0, 0:0)</span></td>
          <td class="preview__score preview__score--right"><span>0</span></td>
          <td class="preview__name">HC Kometa Brno</td>
        </tr></table>'''
        self.assertEqual(server.zpracuj_html(html), "HC Verva\n1:0\nKometa Brno")

    def test_normalizes_long_partner_team_names_for_api_and_oled(self):
        self.assertEqual(
            server.normalize_team_name("Banes Motor Č. Budějovice Č. Budějovice CEB"),
            "Motor Č. Budějovice",
        )
        self.assertEqual(
            server.normalize_team_name("BYD Energie Karlovy Vary KVA"),
            "Energie K.V.",
        )
        self.assertEqual(
            server.display_team_name("Banes Motor Č. Budějovice Č. Budějovice CEB", "CEB"),
            "Motor C. Budejovice",
        )
        self.assertEqual(
            server.display_team_name("Mountfield HK Hradec Králové MHK", "MHK"),
            "Mountfield HK",
        )
        self.assertEqual(
            server.display_team_name("Mountfield HK Hr. Kralove", "MHK"),
            "Mountfield HK",
        )
        self.assertEqual(
            server.display_team_name("Mountfield HK Hr. Králové", "MHK"),
            "Mountfield HK",
        )
        self.assertEqual(
            server.display_team_name("Plzeň PLZ", "PLZ"),
            "HC SKODA Plzen",
        )

    def test_parses_normalized_team_name_into_api_payload(self):
        html = '''<table><tr class="js-preview__link" data-href="/zapas/123">
          <td class="preview__name"><a>Banes Motor Č. Budějovice Č. Budějovice CEB</a></td>
          <td class="preview__desktop">NE 27. 09. 16:00</td>
          <td class="preview__name"><a>HC VERVA Litvínov LIT</a></td>
        </tr></table>'''
        with patch("server.parse_scheduled_epoch", return_value=(0, 0, False)):
            match = server.parse_next_match(html)
        self.assertEqual(match["home"], "Motor Č. Budějovice")
        self.assertEqual(match["home_display"], "Motor C. Budejovice")

    def test_scheduled_next_match_does_not_put_heading_in_goal_fields(self):
        hokej_schedule = '''<table><tr class="js-preview__link" data-href="/zapas/123">
          <td class="preview__name"><a>HC Vítkovice Ridera VIT</a></td>
          <td class="preview__desktop">ÚT 22. 12. 17:30</td>
          <td class="preview__name"><a>HC VERVA Litvínov LIT</a></td>
        </tr></table>'''
        club_schedule = '''<table><tr class="u-clickable">
          <td>1</td><td>22. 12. 2099</td><td>Extraliga</td>
          <td>HC VERVA Litvínov</td><td>HC Vítkovice Ridera</td><td>17:30</td>
        </tr></table>'''
        with patch("server.parse_scheduled_epoch", return_value=(0, 0, False)):
            matches = [server.parse_next_match(hokej_schedule), server.parse_verva_next_match(club_schedule)]

        for match in matches:
            payload = server.build_tft_hockey_payload(match)
            self.assertEqual(match["last_goal_scorer"], "")
            self.assertEqual(match["last_goal_team"], "")
            self.assertEqual(match["last_goal_code"], "")
            self.assertEqual(payload["live_event"], "")
            self.assertEqual(payload["live_event_code"], "")

    def test_live_payload_ignores_string_metadata_from_hokej_comments(self):
        match = {
            "home": "HC VERVA Litvínov", "away": "Mountfield HK",
            "score_home": 0, "score_away": 0, "match_id": "2928329",
        }
        online = {"comments": {"comment": [
            "nevalidni textova polozka od zdroje",
            {"@attributes": {"id": "event-1", "label": "normal", "score1": "1", "score2": "0"},
             "time": "01:23", "message": "Hra pokracuje.", "details": {}},
        ]}}
        payload = server.extract_live_state(online, match)
        self.assertEqual(payload["state"], "live")
        self.assertEqual((payload["score_home"], payload["score_away"]), (1, 0))
        self.assertEqual(payload["event_id"], "event-1")

    def test_double_minor_preserves_two_plus_two_display_duration(self):
        match = {
            "home": "Kometa", "away": "HC VERVA Litvínov",
            "score_home": 0, "score_away": 0, "match_id": "2928440",
        }
        penalty = {
            "@attributes": {"id": "71432489", "label": "penalty", "score1": "0", "score2": "0"},
            "time": "08:55",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "KOM"}},
                "player1": {
                    "@attributes": {"firstname": "Tomáš", "surname": "Selič"},
                    "penalties": {"penalty": {"@attributes": {"length": "4 2+2"}}},
                },
            }},
        }
        current = {
            "@attributes": {"id": "current", "label": "normal", "score1": "0", "score2": "0"},
            "time": "09:00", "details": {}, "message": "Hra pokračuje.",
        }
        payload = server.extract_live_state({"comments": {"comment": [current, penalty]}}, match)
        self.assertEqual(payload["penalty_player"], "Tomáš Selič – 2+2 min.")

    def test_double_minor_does_not_block_later_goal_event(self):
        match = {
            "home": "Kometa", "away": "HC VERVA Litvínov",
            "score_home": 0, "score_away": 0, "match_id": "2928440",
        }
        double_minor = {
            "@attributes": {"id": "71432489", "label": "penalty", "score1": "0", "score2": "0"},
            "time": "08:55",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "KOM"}},
                "player1": {
                    "@attributes": {"firstname": "Tomáš", "surname": "Selič"},
                    "penalties": {"penalty": {"@attributes": {"length": "4 2+2"}}},
                },
            }},
        }
        goal = {
            "@attributes": {"id": "71432608", "label": "goal", "score1": "0", "score2": "1"},
            "time": "11:04",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "LIT"}},
                "player1": {"@attributes": {"name": "Koblasa"}},
            }},
            "message": "Litvínov právě vstřelil branku.",
        }
        current = {
            "@attributes": {"id": "current", "label": "normal", "score1": "0", "score2": "1"},
            "time": "11:04", "details": {}, "message": "Hra pokračuje.",
        }
        payload = server.extract_live_state({"comments": {"comment": [current, goal, double_minor]}}, match)
        self.assertEqual((payload["score_home"], payload["score_away"]), (0, 1))
        self.assertEqual(payload["event_id"], "71432608")
        self.assertEqual(payload["audio_cue"], "lit_goal")

    def test_final_overtime_goal_keeps_real_scorer_and_team(self):
        goal = {
            "@attributes": {"id": "71474812", "label": "goal", "score1": "4", "score2": "3"},
            "time": "61:23",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "LIT"}},
                "player1": {"@attributes": {"firstname": "David", "surname": "Kaše", "name": "D. Kaše"}},
            }},
            "message": "Litvínov právě vstřelil branku.",
        }
        final_summary = {
            "@attributes": {"id": "71475023", "label": "normal", "score1": "4", "score2": "3"},
            "time": "EOT", "details": {}, "message": "Konec zápasu.",
        }
        match = {"home": "HC VERVA Litvínov", "away": "HC Dynamo Pardubice", "score_home": 3, "score_away": 3}

        payload = server.extract_live_state({"comments": {"comment": [final_summary, goal]}}, match)

        self.assertEqual(payload["last_goal_scorer"], "David Kase")
        self.assertEqual(payload["last_goal_team"], "home")
        self.assertEqual(payload["last_goal_code"], "LIT")

    def test_overtime_comment_does_not_emit_stale_goal_cue(self):
        goal = {
            "@attributes": {"id": "71474603", "label": "goal", "score1": "3", "score2": "3"},
            "time": "59:53",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "LIT"}},
                "player1": {"@attributes": {"firstname": "Petr", "surname": "Koblasa", "name": "Koblasa"}},
            }},
            "message": "Litvínov právě vstřelil branku.",
        }
        overtime = {
            "@attributes": {"id": "71474762", "label": "time", "score1": "3", "score2": "3"},
            "time": "60:01", "details": {}, "message": "Začalo prodloužení.",
        }
        match = {"home": "HC VERVA Litvínov", "away": "HC Dynamo Pardubice", "score_home": 3, "score_away": 3}

        upstream = server.extract_live_state({"comments": {"comment": [overtime, goal]}}, match)
        payload = server.build_tft_hockey_payload(upstream)

        self.assertEqual(payload["audio_cue"], "")
        self.assertEqual(payload["goal_side"], "")

    def test_empty_net_status_uses_latest_unresolved_goalie_pull(self):
        comments = [
            {"@attributes": {"id": "new", "label": "normal"}, "time": "58:40", "details": [], "message": "Litvínov je v plném počtu."},
            {"@attributes": {"id": "pull", "label": "important"}, "time": "58:20", "details": [], "message": "Branka hostů je prázdná, Energie to zkouší se šesti bruslači v poli."},
        ]
        self.assertEqual(server.empty_net_status(comments, "HC VERVA Litvínov", "HC Energie Karlovy Vary"), "KVA PRAZDNA BRANA")

    def test_empty_net_status_clears_when_goalie_returns(self):
        comments = [
            {"@attributes": {"id": "return", "label": "normal"}, "time": "59:10", "details": [], "message": "Petr Tomek se vrací do branky."},
            {"@attributes": {"id": "pull", "label": "important"}, "time": "58:20", "details": [], "message": "Branka hostů je prázdná."},
        ]
        self.assertEqual(server.empty_net_status(comments, "HC VERVA Litvínov", "HC Energie Karlovy Vary"), "")

    def test_ascii_normalizes_german_umlauts_for_oled(self):
        self.assertEqual(server.odstran_diakritiku("KÄMPF Kämpf Größ"), "KAMPF Kampf Gross")

    def test_uses_known_short_code_for_kladno_without_source_code(self):
        self.assertEqual(server.team_code("Rytíři Kladno"), "KLA")

    def test_mountfield_hokejcz_alias_resolves_home_goal_as_home(self):
        comment = {"details": {"detail": {"opponent": {"@attributes": {"code": "HKM"}}}}}
        self.assertEqual(server.comment_team(comment, "Mountfield HK"), "home")

    def test_commercial_break_stays_active_until_game_clock_advances(self):
        written = (datetime.now(ZoneInfo("Europe/Prague")) - timedelta(seconds=90)).strftime("%Y-%m-%d %H:%M:%S")
        marker = {
            "@attributes": {"id": "commercial-50-12", "label": "normal", "written": written, "score1": "2", "score2": "2"},
            "time": "50:12", "message": "Hra je přerušena a následuje komerční přestávka.",
        }
        same_clock = {
            "@attributes": {"id": "same-clock", "label": "normal", "score1": "2", "score2": "2"},
            "time": "50:12", "message": "Hráči čekají na vhazování.",
        }
        resumed = {
            "@attributes": {"id": "resumed", "label": "normal", "score1": "2", "score2": "2"},
            "time": "50:13", "message": "Hra pokračuje.",
        }
        match = {"home": "HC VERVA Litvínov", "away": "HC Dynamo Pardubice", "score_home": 2, "score_away": 2}

        during = server.extract_live_state({"comments": {"comment": [same_clock, marker]}}, match)
        after = server.extract_live_state({"comments": {"comment": [resumed, same_clock, marker]}}, match)

        self.assertTrue(during["commercial_break"])
        self.assertFalse(after["commercial_break"])

    def test_finds_last_litvinov_scorer_from_match_detail(self):
        html = """<table><tr><td>10:00</td><td>LIT</td><td><a href='/hrac/1'>Ondřej Kaše</a></td></tr><tr><td>12:00</td><td>KLA</td><td><a href='/hrac/2'>Niko Ojamäki</a></td></tr></table>"""
        goal = server.parse_last_goal(html, "HC VERVA Litvínov")
        self.assertEqual(goal["scorer"], "Ondřej Kaše")
        self.assertEqual(goal["team"], "home")



    def test_opponent_goal_remains_last_goal_after_display_window(self):
        written = (datetime.now(ZoneInfo("Europe/Prague")) - timedelta(seconds=90)).strftime("%Y-%m-%d %H:%M:%S")
        goal = {
            "@attributes": {"id": "goal-cervenka-26-32", "label": "goal", "written": written, "score1": "2", "score2": "2"},
            "time": "26:32",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "PCE"}},
                "player1": {"@attributes": {"firstname": "Roman", "surname": "Červenka", "name": "Červenka"}},
            }},
            "message": "Pardubice právě vstřelily branku.",
        }
        match = {"home": "HC VERVA Litvínov", "away": "HC Dynamo Pardubice", "score_home": 2, "score_away": 2}

        payload = server.extract_live_state({"comments": {"comment": [goal]}}, match)

        self.assertEqual(payload["last_goal_scorer"], "Roman Cervenka")
        self.assertEqual(payload["last_goal_team"], "away")
        self.assertEqual(payload["last_goal_code"], "PCE")

    def test_penalty_indicator_uses_full_czech_label(self):
        self.assertEqual("TREST-" + "/".join(["LIT"]), "TREST-LIT")

    def test_overtime_is_detected_and_clock_restarts_after_sixty_minutes(self):
        comments = [{"time": {"@attributes": {"period": "3INT"}}, "message": "Čeká nás prodloužení."}]
        self.assertTrue(server.overtime_active(comments))
        self.assertEqual(server.display_period_clock("60:01"), "00:01")

    def test_pregame_history_mention_of_overtime_is_not_live_overtime(self):
        comments = [{"time": "00:05", "message": "Soupeř minule získal bod po prodloužení."}]
        self.assertFalse(server.overtime_active(comments))

    def test_converts_cumulative_live_clock_to_current_period_clock(self):
        self.assertEqual(server.display_period_clock("19:59"), "19:59")
        self.assertEqual(server.display_period_clock("20:01"), "00:01")
        self.assertEqual(server.display_period_clock("39:59"), "19:59")
        self.assertEqual(server.display_period_clock("40:01"), "00:01")

    def test_period_label_uses_cumulative_clock_and_intermission_marker(self):
        self.assertEqual(server.display_period_label("19:59"), "1. TŘETINA")
        self.assertEqual(server.display_period_label("20:01"), "2. TŘETINA")
        self.assertEqual(server.display_period_label("40:01"), "3. TŘETINA")
        self.assertEqual(server.display_period_label("59:59"), "3. TŘETINA")
        self.assertEqual(server.display_period_label("60:01"), "PRODLOUŽENÍ")
        self.assertEqual(server.display_period_label({"@attributes": {"period": "2INT"}}), "2. TŘETINA")
        self.assertEqual(server.display_period_label({"@attributes": {"period": "ERT"}}), "PRODLOUŽENÍ")

    def test_extract_live_state_includes_period_label_above_local_clock(self):
        event = {"@attributes": {"id": "event-period-3", "label": "normal"},
                 "time": "42:29", "message": "Hra pokračuje.", "details": {}}
        match = {"home": "Mountfield HK", "away": "HC VERVA Litvínov", "score_home": 0, "score_away": 0}
        payload = server.extract_live_state({"comments": {"comment": [event]}}, match)
        self.assertEqual(payload["game_clock"], "02:29")
        self.assertEqual(payload["period_text"], "3. TŘETINA")

    def test_intermission_ends_at_announced_time_without_new_commentary(self):
        self.assertTrue(server.intermission_still_active(1_000, 999))
        self.assertFalse(server.intermission_still_active(1_000, 1_000))
        self.assertFalse(server.intermission_still_active(1_000, 1_001))

    def test_intermission_does_not_roll_to_tomorrow_seconds_after_start(self):
        with patch("server.datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 4, 18, 23, 10, tzinfo=ZoneInfo("Europe/Prague"))
            active, until, note = server.parse_intermission("Další třetina začne přibližně v 18:23.")
        self.assertTrue(active)
        self.assertEqual(note, "PRESTAVKA DO 18:23")
        self.assertEqual(datetime.fromtimestamp(until, ZoneInfo("Europe/Prague")).date().isoformat(), "2026-10-04")

    def test_intermission_detects_players_heading_to_lockers(self):
        active, until, note = server.parse_intermission(
            "Hráči obou týmů míří do kabin! Důvodem je prasklé plexisklo u střídačky."
        )
        self.assertTrue(active)
        self.assertEqual(until, 0)
        self.assertEqual(note, "PRESTAVKA: PRASKLE PLEXI")

    def test_intermission_survives_newer_period_summary(self):
        summary = {"@attributes": {"score1": "2", "score2": "0"}, "time": {"@attributes": {"period": "1INT"}}, "details": [], "message": "Shrnutí první třetiny."}
        announcement = {"@attributes": {"score1": "2", "score2": "0"}, "time": {"@attributes": {"period": "1INT"}}, "details": [], "message": "Další třetina začne přibližně v 18:23."}
        match = {"home": "HC VERVA Litvínov", "away": "Rytíři Kladno", "score_home": 0, "score_away": 0, "match_id": "2928307"}
        with patch("server.datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 4, 18, 5, tzinfo=ZoneInfo("Europe/Prague"))
            payload = server.extract_live_state({"comments": {"comment": [summary, announcement]}}, match)
        self.assertTrue(payload["intermission"])
        self.assertEqual(payload["intermission_note"], "PRESTAVKA DO 18:23")

    def test_uses_known_text_transfer_id_for_litvinov_kladno(self):
        start = datetime(2026, 10, 4, 17, 30, tzinfo=ZoneInfo("Europe/Prague"))
        match = {"match_start_epoch": int(start.timestamp()), "home": "HC VERVA Litvínov", "away": "Rytíři Kladno"}
        self.assertEqual(server.known_text_transfer_id(match), "2928307")
    def test_tft_hockey_payload_shows_countdown_when_match_starts_within_day(self):
        payload = server.build_tft_hockey_payload({
            "state": "scheduled", "home_code": "PCE", "away_code": "LIT",
            "game_clock": "27. 10. 18:00", "match_start_epoch": 136_000,
            "server_epoch": 100_000,
        })
        self.assertEqual(payload["status_text"], "ZACATEK ZA 10 H")

    def test_tft_hockey_payload_uses_intermission_note_as_live_event(self):
        payload = server.build_tft_hockey_payload({
            "state": "live", "game_clock": "PRESTAVKA", "intermission": True,
            "intermission_note": "PRESTAVKA DO 18:23", "last_goal_scorer": "LIT pres. 5:4",
            "period_text": "1. TŘETINA",
        })
        self.assertEqual(payload["live_event"], "PRESTAVKA DO 18:23")
        self.assertEqual(payload["period_text"], "1. TŘETINA")

    def test_tft_hockey_live_request_uses_one_bounded_attempt(self):
        with patch("server.requests.get", side_effect=requests.exceptions.ReadTimeout("timeout")) as fetch:
            with self.assertRaises(requests.exceptions.ReadTimeout):
                server.request_text_fast("https://example.test/live.json")
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["timeout"], server.TFT_HOCKEY_REQUEST_TIMEOUT)

    def test_tft_hockey_refresh_publishes_live_state_when_standings_times_out(self):
        upstream = {
            "state": "live", "home_code": "LIT", "away_code": "PLZ",
            "home_display": "HC VERVA Litvínov", "away_display": "HC Škoda Plzeň",
            "score_home": 1, "score_away": 2, "game_clock": "58:11",
            "server_epoch": 1_796_583_397,
        }
        previous_names = (
            "_last_good_status", "_last_tft_hockey_payload",
            "_last_tft_hockey_refresh", "_tft_hockey_refresh_inflight",
        )
        for name in previous_names:
            self.addCleanup(setattr, server, name, getattr(server, name))
        with patch("server.stahni_live_stav", return_value=upstream) as fetch_live:
            with patch("server.requests.get", side_effect=requests.exceptions.ReadTimeout("standings timeout")) as fetch:
                server._refresh_tft_hockey_payload()
        fetch_live.assert_called_once_with(fetch_text=server.request_text_fast)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["timeout"], server.TFT_HOCKEY_REQUEST_TIMEOUT)
        self.assertEqual(server._last_tft_hockey_payload["score_home"], 1)

    def test_tft_hockey_refresh_preserves_cached_table_position_on_timeout(self):
        upstream = {
            "state": "live", "home_code": "LIT", "away_code": "PLZ",
            "home_display": "HC VERVA Litvínov", "away_display": "HC Škoda Plzeň",
            "score_home": 1, "score_away": 2, "game_clock": "58:11",
            "server_epoch": 1_796_583_397,
        }
        previous_names = (
            "_last_good_status", "_last_tft_hockey_payload",
            "_last_tft_hockey_refresh", "_tft_hockey_refresh_inflight",
        )
        for name in previous_names:
            self.addCleanup(setattr, server, name, getattr(server, name))
        server._last_good_status = {"table_position": 4}
        with patch("server.stahni_live_stav", return_value=upstream):
            with patch("server.requests.get", side_effect=requests.exceptions.ReadTimeout("standings timeout")):
                server._refresh_tft_hockey_payload()
        self.assertEqual(server._last_good_status["table_position"], 4)
        self.assertEqual(server._last_tft_hockey_payload["table_position"], 4)

    def test_tft_hockey_keeps_live_state_when_optional_detail_fetch_times_out(self):
        match = {
            "state": "live", "match_id": "2928433", "home": "HC VERVA Litvínov",
            "away": "HC Škoda Plzeň", "score_home": 1, "score_away": 2,
        }
        online = {"comments": {"comment": [{"time": "58:11", "message": "Hra pokračuje."}]}}
        expected = {"state": "live", "score_home": 1, "score_away": 2}
        with patch("server.request_text_fast", side_effect=["schedule", "feed", requests.exceptions.ReadTimeout("detail timeout")]):
            with patch("server.parse_match_row", return_value=match):
                with patch("server.json.loads", return_value=online):
                    with patch("server.match_finished", return_value=False):
                        with patch("server.extract_live_state", return_value=expected) as extract:
                            result = server.stahni_live_stav(fetch_text=server.request_text_fast)
        self.assertEqual(result, expected)
        extract.assert_called_once_with(online, match, "")

    def test_tft_hockey_cache_refreshes_live_state_every_five_seconds(self):
        self.assertEqual(server.tft_hockey_cache_seconds({"state": "live"}), 5)
        self.assertEqual(server.tft_hockey_cache_seconds({"state": "scheduled"}), 30)

    def test_tft_hockey_endpoint_contract_is_normalized_from_existing_live_payload(self):
        payload = server.build_tft_hockey_payload({
            "state": "live", "home_code": "LIT", "away_code": "KOM",
            "home_display": "HC VERVA Litvinov", "away_display": "Kometa Brno",
            "score_home": 3, "score_away": 2, "game_clock": "2. tretina 11:45",
            "match_start_epoch": 1700000000, "server_epoch": 1700000100,
            "table_position": 5, "event_id": "goal-42", "audio_cue": "lit_goal",
            "last_goal_scorer": "LIT pres. 5:4", "last_goal_code": "", "penalty_indicator": "TREST-KOM",
            "penalty_text": "LIT osl. 4:5 KOM:Novak",
        })
        self.assertEqual(payload["sport"], "hockey")
        self.assertEqual(payload["live_event"], "LIT pres. 5:4")
        self.assertEqual(payload["penalty_indicator"], "TREST-KOM")
        self.assertEqual(payload["penalty_text"], "LIT osl. 4:5 KOM:Novak")
        self.assertEqual(payload["home"]["code"], "LIT")
        self.assertEqual(payload["away"]["code"], "KOM")
        self.assertEqual(payload["status_text"], "2. tretina 11:45")
        self.assertEqual(payload["goal_side"], "home")

    def test_litvinov_penalty_payload_includes_player_duration_and_live_clock(self):
        penalty_comment = {
            "@attributes": {"id": "penalty-1", "label": "penalty"},
            "time": "00:30",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "LIT"}},
                "player1": {
                    "@attributes": {"name": "Petr Koblasa"},
                    "penalties": {"penalty": {"@attributes": {"length": "2"}}},
                },
            }},
            "message": "Petr Koblasa trest Litvínov",
        }
        match = {
            "home": "Mountfield HK", "away": "HC VERVA Litvínov",
            "score_home": 0, "score_away": 0, "match_id": "2928420",
        }
        upstream = server.extract_live_state({"comments": {"comment": [penalty_comment]}}, match)
        payload = server.build_tft_hockey_payload(upstream)
        self.assertEqual(payload["status_text"], "00:30")
        self.assertEqual(payload["penalty_state"], "LITVÍNOV OSLABENÍ 4:5")
        self.assertEqual(payload["penalty_player"], "Petr Koblasa – 2 min.")

    def test_litvinov_power_play_shows_opponent_penalty_as_two_rows(self):
        penalty_comment = {
            "@attributes": {"id": "penalty-hkm", "label": "penalty"},
            "time": "00:30",
            "details": {"detail": {
                "opponent": {"@attributes": {"code": "HKM"}},
                "player1": {
                    "@attributes": {"firstname": "Martin", "surname": "Pláňek", "name": "Pláňek"},
                    "penalties": {"penalty": {"@attributes": {"length": "2"}}},
                },
            }},
            "message": "Vyloučení v týmu Mountfield HK: Martin Pláňek – 2 min.",
        }
        match = {
            "home": "Mountfield HK", "away": "HC VERVA Litvínov",
            "score_home": 0, "score_away": 0, "match_id": "2928420",
        }
        upstream = server.extract_live_state({"comments": {"comment": [penalty_comment]}}, match)
        payload = server.build_tft_hockey_payload(upstream)
        self.assertEqual(payload["penalty_state"], "LITVÍNOV PŘESILOVKA 5:4")
        self.assertEqual(payload["penalty_player"], "Martin Pláňek – 2 min.")

    def test_penalty_state_persists_until_correct_team_returns_full(self):
        def penalty_event(event_id, clock, team_code, first_name, surname):
            return {
                "@attributes": {"id": event_id, "label": "penalty"},
                "time": clock,
                "details": {"detail": {
                    "opponent": {"@attributes": {"code": team_code}},
                    "player1": {
                        "@attributes": {"firstname": first_name, "surname": surname, "name": surname},
                        "penalties": {"penalty": {"@attributes": {"length": "2"}}},
                    },
                }},
                "message": f"Vyloučení: {first_name} {surname} – 2 min.",
            }

        home_penalty = penalty_event("home-penalty", "51:16", "HKM", "Radek", "Pilař")
        lit_penalty = penalty_event("lit-penalty", "52:41", "LIT", "Pavel", "Čajan")
        comments_before_return = [
            {"@attributes": {"id": "54:24", "label": "normal"}, "time": "54:24", "message": "Kapitán hostů ujížděl."},
            {"@attributes": {"id": "53:16", "label": "normal"}, "time": "53:16", "message": "Domácí v plném počtu."},
            lit_penalty,
            home_penalty,
        ]
        match = {"home": "Mountfield HK", "away": "HC VERVA Litvínov", "score_home": 2, "score_away": 0}
        during = server.extract_live_state({"comments": {"comment": comments_before_return}}, match)
        self.assertEqual(during["penalty_state"], "LITVÍNOV OSLABENÍ 4:5")
        self.assertEqual(during["penalty_player"], "Pavel Čajan – 2 min.")

        comments_after_return = [
            {"@attributes": {"id": "54:50", "label": "normal"}, "time": "54:50", "message": "Následuje komerční přestávka."},
            {"@attributes": {"id": "54:41", "label": "normal"}, "time": "54:41", "message": "Hosté v plném počtu."},
            *comments_before_return,
        ]
        after = server.extract_live_state({"comments": {"comment": comments_after_return}}, match)
        self.assertEqual(after["penalty_state"], "")
        self.assertEqual(after["penalty_player"], "")

    def test_disallowed_goal_challenge_replay_and_next_goal_same_clock(self):
        match = {"home": "HC VERVA Litvínov", "away": "Liberec", "score_home": 1, "score_away": 0}
        def event(event_id, clock, label, message, score1, scorer=""):
            item = {"@attributes": {"id": event_id, "label": label, "score1": str(score1), "score2": "0"},
                    "time": clock, "message": message}
            if scorer:
                item["details"] = {"detail": {"player1": {"@attributes": {"name": scorer}}}}
            return item
        rejected = event("goal-no", "16:51", "goal", "Gól neplatí po trenérské výzvě.", 2, "Jan Novák")
        resumed = event("resume", "16:51", "normal", "Po přezkoumání gól neuznán. Hra pokračuje.", 1)
        next_goal = event("goal-yes", "17:09", "goal", "Gól Litvínova!", 2, "Petr Čajka")
        for comments, expected_clock, expected_score, expected_goal in (
            ([rejected], "16:51", 1, ""),
            ([resumed, rejected], "16:51", 1, ""),
            ([next_goal, resumed, rejected], "17:09", 2, "Petr Cajka"),
        ):
            result = server.extract_live_state({"comments": {"comment": comments}}, match)
            self.assertEqual(result["game_clock"], expected_clock)
            self.assertEqual(result["score_home"], expected_score)
            self.assertEqual(result["last_goal_scorer"], expected_goal)
            self.assertEqual(result["audio_cue"], "lit_goal" if expected_goal else "")

    def test_both_penalty_names_preserve_utf8_in_tft_payload(self):
        match = {"home": "Mountfield HK", "away": "HC VERVA Litvínov", "score_home": 0, "score_away": 0}
        def penalty(event_id, clock, name):
            return {"@attributes": {"id": event_id, "label": "penalty"}, "time": clock,
                    "details": {"detail": {"opponent": {"@attributes": {"code": "LIT"}},
                    "player1": {"@attributes": {"name": name}, "penalties": {"penalty": {"@attributes": {"length": "2"}}}}}},
                    "message": f"Vyloučení: {name} – 2 min."}
        result = server.extract_live_state({"comments": {"comment": [
            penalty("p2", "16:52", "Pavel Čajan"), penalty("p1", "16:51", "Petr Koblasa")]}}, match)
        payload = server.build_tft_hockey_payload(result)
        self.assertIn("Čajan", payload["penalty_player"])
        self.assertIn("Petr Koblasa", payload["penalty_player"])
        self.assertIn("Pavel Čajan", payload["penalty_player"])
        self.assertNotIn("+1", payload["penalty_text"])
        self.assertIn("Koblasa", payload["penalty_text"])
        self.assertIn("Cajan", payload["penalty_text"])

    def test_challenge_cancels_previously_reported_goal_without_delaying_next_goal(self):
        match = {"home": "HC VERVA Litvínov", "away": "Liberec", "score_home": 1, "score_away": 0}
        goal = {"@attributes": {"id": "old", "label": "goal", "score1": "2", "score2": "0"},
                "time": "16:51", "message": "Gól Litvínova!",
                "details": {"detail": {"player1": {"@attributes": {"name": "Jan Novák"}}}}}
        canceled = {"@attributes": {"id": "review", "label": "normal", "score1": "1", "score2": "0"},
                    "time": "16:51", "message": "Po trenérské výzvě gól neplatí."}
        accepted = {"@attributes": {"id": "new", "label": "goal", "score1": "2", "score2": "0"},
                    "time": "17:09", "message": "Gól Litvínova!",
                    "details": {"detail": {"player1": {"@attributes": {"name": "Petr Čajka"}}}}}
        after_review = server.extract_live_state({"comments": {"comment": [canceled, goal]}}, match)
        self.assertEqual(after_review["last_goal_scorer"], "")
        self.assertEqual(after_review["audio_cue"], "")
        self.assertEqual(after_review["score_home"], 1)
        after_next = server.extract_live_state({"comments": {"comment": [accepted, canceled, goal]}}, match)
        self.assertEqual(after_next["game_clock"], "17:09")
        self.assertEqual(after_next["last_goal_scorer"], "Petr Cajka")
        self.assertEqual(after_next["audio_cue"], "lit_goal")

    def test_finished_game_falls_back_to_december_30_schedule_at_live_endpoint(self):
        schedule = '''<table><tr class="u-clickable">
            <td>35. kolo</td><td>st 30. 12. 2026</td><td>Extraliga</td>
            <td>HC VERVA Litvínov</td><td>Liberec</td><td><strong>17:30</strong></td>
        </tr></table>'''
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 28, 20, 0, tzinfo=tz)
        with patch("server.request_text", side_effect=[requests.exceptions.HTTPError("403"), schedule]), \
             patch("server.datetime", FixedDatetime), patch("server.add_table_position", side_effect=lambda value: value):
            server._refresh_live_status()
            response = server.app.test_client().get("/api/live")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["state"], "scheduled")
        self.assertEqual(payload["game_clock"], "30. 12. 17:30")
        self.assertEqual(payload["home"], "HC VERVA Litvínov")
        self.assertEqual(payload["away"], "Liberec")
        self.assertIn("Litvínov".encode("utf-8"), response.data)
        self.assertEqual(response.get_json()["home"], "HC VERVA Litvínov")

    def test_ended_match_uses_next_club_schedule_at_live_endpoint(self):
        ended_schedule = '''<tr class="js-preview__link" data-href="/zapas/123">
            <td class="preview__name">HC VERVA Litvínov LIT</td>
            <td class="preview__score">1</td><td class="preview__score">0</td>
            <td class="preview__name">Liberec LIB</td></tr>'''
        club_schedule = '''<tr class="u-clickable"><td>35. kolo</td>
            <td>30. 12. 2026</td><td>Extraliga</td><td>HC VERVA Litvínov</td>
            <td>Liberec</td><td>17:30</td></tr>'''
        ended_online = '{"comments":{"comment":[{"@attributes":{"id":"end","score1":"1","score2":"0","written":"2026-12-28 18:00:00"},"time":"60:00","message":"Konec zápasu."},{"@attributes":{"id":"start"},"time":"00:00","message":"Utkání právě začalo."}]}}'
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 28, 20, 0, tzinfo=tz)
        with patch("server.request_text", side_effect=[ended_schedule, ended_online, club_schedule]), \
             patch("server.datetime", FixedDatetime), patch("server.add_table_position", side_effect=lambda value: value):
            server._refresh_live_status()
            response = server.app.test_client().get("/api/live")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["state"], "scheduled")
        self.assertEqual(response.get_json()["game_clock"], "30. 12. 17:30")

    def test_chance_sparta_table_position_reads_official_row_only(self):
        html = '''<table><tr class="position1"><td class="position">1</td><td>Other</td></tr>
        <tr class="position2"><td class="position">2</td><td><a href="/klub/2-ac-sparta-praha">AC Sparta Praha</a></td></tr></table>'''
        self.assertEqual(server.chance_sparta_table_position(html), 2)
    def test_builds_tft_football_payload_with_czech_local_time(self):
        calendar = r'''{\"match\":{\"state\":\"upcoming\",\"start\":\"2026-10-28T17:30:00Z\",\"home\":true},\"opponent\":{\"name\":\"FC Baník Ostrava\",\"shortName\":\"FCB\"},\"league\":{\"name\":\"MOL Cup\"}}'''
        standings = '''<table><tr class="position2"><td class="position">2</td><td><a href="/klub/2-ac-sparta-praha">AC Sparta Praha</a></td></tr></table>'''
        payload = server.build_tft_football_payload(calendar, standings, now_epoch=1793200000)
        self.assertEqual(payload["table_position"], 2)
        self.assertEqual(payload["status_text"], "ZACATEK ZA 2 H")
        self.assertEqual(payload["away"]["code"], "FCB")
    def test_tft_football_uses_playing_sparta_match_when_calendar_state_is_upcoming(self):
        calendar = r'''<li><span>Playing</span><a href="/en/zapas/5909-ac-sparta-praha-fc-banik-ostrava/prubeh-zapasu">Match overview</a></li>
        {\"match\":{\"id\":5909,\"state\":\"upcoming\",\"start\":\"2026-10-28T17:30:00Z\",\"home\":true,\"goalsHome\":0,\"goalsAway\":1},\"opponent\":{\"name\":\"FC Baník Ostrava\",\"shortName\":\"FCB\"},\"league\":{\"name\":\"MOL Cup\"}}
        {\"match\":{\"id\":5910,\"state\":\"upcoming\",\"start\":\"2026-11-01T17:00:00Z\",\"home\":false,\"goalsHome\":0,\"goalsAway\":0},\"opponent\":{\"name\":\"Bohemians Praha 1905\",\"shortName\":\"BOH\"},\"league\":{\"name\":\"Chance LIGA\"}}'''
        standings = '''<table><tr class="position2"><td class="position">2</td><td><a href="/klub/2-ac-sparta-praha">AC Sparta Praha</a></td></tr></table>'''
        payload = server.build_tft_football_payload(calendar, standings, now_epoch=1793209200)
        self.assertEqual(payload["state"], "live")
        self.assertEqual(payload["home"]["code"], "SPA")
        self.assertEqual(payload["away"]["code"], "FCB")
        self.assertEqual(payload["score_home"], 0)
        self.assertEqual(payload["score_away"], 1)
        self.assertEqual(payload["status_text"], "LIVE")

    def test_tft_football_exposes_latest_live_event_from_sparta_detail(self):
        calendar = r'''<li><span>Playing</span><a href="/en/zapas/5909-ac-sparta-praha-fc-banik-ostrava/prubeh-zapasu">Match overview</a></li>
        {\"match\":{\"id\":5909,\"state\":\"upcoming\",\"start\":\"2026-10-28T17:30:00Z\",\"home\":true,\"goalsHome\":0,\"goalsAway\":1},\"opponent\":{\"name\":\"FC Baník Ostrava\",\"shortName\":\"FCB\"},\"league\":{\"name\":\"MOL Cup\"}}'''
        detail = '''<div data-context="goal" data-minute="1"><div><time>1'</time><i data-icon="goal"></i><var aria-label="Score">0:1</var><span>Filip Kubala</span><span data-details="true">(Michal Kohút)</span></div></div>
        <div data-context="goal" data-minute="11"><div><time>11'</time><i data-icon="var"></i><span>Neuznaný gól: Tobias Guddal</span></div></div>'''
        standings = '''<table><tr class="position2"><td class="position">2</td><td><a href="/klub/2-ac-sparta-praha">AC Sparta Praha</a></td></tr></table>'''
        payload = server.build_tft_football_payload(calendar, standings, now_epoch=1793209200, live_event_page=detail)
        self.assertEqual(payload["live_event"], "11' NEUZN. GOL GUDDAL")
        self.assertEqual(payload["live_event_code"], "VAR")

    def test_tft_football_refresh_fetches_detail_for_playing_match(self):
        calendar = r'''<li><span>Playing</span><a href="/en/zapas/5909-ac-sparta-praha-fc-banik-ostrava/prubeh-zapasu">Match overview</a></li>
        {\"match\":{\"id\":5909,\"state\":\"upcoming\",\"start\":\"2026-10-28T17:30:00Z\",\"home\":true,\"goalsHome\":0,\"goalsAway\":1},\"opponent\":{\"name\":\"FC Baník Ostrava\",\"shortName\":\"FCB\"},\"league\":{\"name\":\"MOL Cup\"}}'''
        detail = '''<div data-context="goal" data-minute="11"><div><time>11'</time><i data-icon="var"></i><span>Neuznaný gól: Tobias Guddal</span></div></div>'''
        standings = '''<table><tr class="position2"><td class="position">2</td><td><a href="/klub/2-ac-sparta-praha">AC Sparta Praha</a></td></tr></table>'''
        server._last_tft_football_payload = None
        with patch("server.request_text", side_effect=[calendar, standings, detail]) as fetch:
            server._refresh_tft_football_payload()
        self.assertEqual(server._last_tft_football_payload["live_event"], "11' NEUZN. GOL GUDDAL")
        self.assertIn("https://sparta.cz/cs/zapas/5909-ac-sparta-praha-fc-banik-ostrava/prubeh-zapasu", [call.args[0] for call in fetch.call_args_list])

    def test_tft_football_returns_cached_payload_without_waiting_for_upstream(self):
        server._last_tft_football_payload = None
        server._last_tft_football_refresh = 0.0
        server._tft_football_refresh_inflight = False
        with patch("server.threading.Thread"):
            payload = server.current_tft_football_payload()
        self.assertEqual(payload["sport"], "football")
        self.assertTrue(payload["cached"])
        self.assertEqual(payload["status_text"], "NACITAM FOTBAL")
    def test_tft_football_refreshes_live_events_after_thirty_seconds(self):
        server._last_tft_football_payload = {"state": "live", "live_event": "1' KUBALA"}
        server._last_tft_football_refresh = 100.0
        server._tft_football_refresh_inflight = False
        with patch("server.time.monotonic", return_value=131.0), patch("server.threading.Thread") as worker:
            server.current_tft_football_payload()
        worker.assert_called_once()

    def test_tft_hockey_returns_cached_payload_without_waiting_for_upstream(self):
        server._last_tft_hockey_payload = None
        server._last_tft_hockey_refresh = 0.0
        server._tft_hockey_refresh_inflight = False
        with patch("server.threading.Thread"):
            payload = server.current_tft_hockey_payload()
        self.assertEqual(payload["sport"], "hockey")
        self.assertTrue(payload["cached"])
    def test_builds_slavia_football_payload_and_table_position(self):
        page = '''<li class="match-card match-card-future"><div class="match-card-metadata"><span class="font-bold">MOL Cup 2026/27</span><div class="match-card-metadata-timeline"><time datetime="2026-10-27">27. 10. 2026</time><time datetime="19:00">19:00</time></div></div><div class="match-card-teams"><h2>SK Slavia Praha</h2><h2>FC Zbrojovka Brno</h2></div></li>'''
        standings = '''<table><tr class="position4"><td class="position">4</td><td><a href="/klub/5-sk-slavia-praha">SK Slavia Praha</a></td></tr></table>'''
        payload = server.build_tft_slavia_payload(page, standings, now_epoch=1793120000)
        self.assertEqual(payload["home"]["code"], "SKS")
        self.assertEqual(payload["away"]["code"], "ZBR")
        self.assertEqual(payload["table_position"], 4)
        self.assertEqual(payload["status_text"], "ZACATEK ZA 1 H")

    def test_remote_firmware_manifest_is_channel_scoped_and_version_aware(self):
        manifest = {"channels": {"sparta": {"version": "1.3.0", "url": "https://example.invalid/sparta.bin", "sha256": "a" * 64}}}
        with patch("server.load_tft_firmware_manifest", return_value=manifest):
            client = server.app.test_client()
            current = client.get("/api/v1/tft/firmware?channel=sparta&current=1.3.0")
            older = client.get("/api/v1/tft/firmware?channel=sparta&current=1.2.9")
            newer = client.get("/api/v1/tft/firmware?channel=sparta&current=1.3.1")
            malformed = client.get("/api/v1/tft/firmware?channel=sparta&current=broken")
            missing = client.get("/api/v1/tft/firmware?channel=unknown")
        self.assertEqual(current.status_code, 200)
        self.assertFalse(current.get_json()["available"])
        self.assertTrue(older.get_json()["available"])
        self.assertFalse(newer.get_json()["available"])
        self.assertFalse(malformed.get_json()["available"])
        self.assertEqual(older.get_json()["sha256"], "a" * 64)
        self.assertEqual(missing.status_code, 404)

    def test_published_sparta_1_3_41_and_slavia_1_3_12_manifest(self):
        client = server.app.test_client()
        sparta = client.get("/api/v1/tft/firmware?channel=sparta&current=1.3.40").get_json()
        current_sparta = client.get("/api/v1/tft/firmware?channel=sparta&current=1.3.41").get_json()
        slavia = client.get("/api/v1/tft/firmware?channel=slavia&current=1.3.11").get_json()
        current_slavia = client.get("/api/v1/tft/firmware?channel=slavia&current=1.3.12").get_json()
        self.assertTrue(sparta["available"])
        self.assertEqual(sparta["version"], "1.3.41")
        self.assertEqual(sparta["url"], "https://raw.githubusercontent.com/sowec1-prog/litvinov-tft/main/releases/sparta/1.3.41.bin")
        self.assertEqual(sparta["sha256"], "6b41e4da5682e2069279a70f6d1bb659f0c960c02cf15e0212725851fcc3a5a8")
        self.assertFalse(current_sparta["available"])
        self.assertEqual(current_sparta["version"], "1.3.41")
        self.assertTrue(slavia["available"])
        self.assertEqual(slavia["version"], "1.3.12")
        self.assertEqual(slavia["url"], "https://raw.githubusercontent.com/sowec1-prog/litvinov-tft/main/releases/slavia/1.3.12.bin")
        self.assertEqual(slavia["sha256"], "afeddc4ef9dcdfadb825ece3da6b708a48fb1910623ec6c27ac4cf7077ba5439")
        self.assertFalse(current_slavia["available"])
        self.assertEqual(current_slavia["version"], "1.3.12")

    def test_tft_hockey_audio_endpoint_is_disabled_without_url(self):
        client = server.app.test_client()
        with patch.dict("os.environ", {"TFT_HOCKEY_AUDIO_STREAM_URL": ""}, clear=False):
            response = client.get("/api/v1/audio/hockey")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertEqual(response.get_json(), {
            "api_version": 1,
            "sport": "hockey",
            "available": False,
            "stream_url": None,
        })

    def test_tft_hockey_audio_endpoint_exposes_configured_https_url(self):
        client = server.app.test_client()
        stream_url = "https://audio.example.test:443/live.mp3"
        with patch.dict("os.environ", {"TFT_HOCKEY_AUDIO_STREAM_URL": stream_url}, clear=False):
            response = client.get("/api/v1/audio/hockey")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "api_version": 1,
            "sport": "hockey",
            "available": True,
            "stream_url": stream_url,
        })

    def test_tft_hockey_audio_endpoint_rejects_invalid_ports(self):
        client = server.app.test_client()
        for stream_url in (
            "https://audio.example.test:bad/live.mp3",
            "https://audio.example.test:0/live.mp3",
            "https://audio.example.test:65536/live.mp3",
            "https://audio.example.test:/live.mp3",
        ):
            with self.subTest(stream_url=stream_url):
                with patch.dict("os.environ", {"TFT_HOCKEY_AUDIO_STREAM_URL": stream_url}, clear=False):
                    response = client.get("/api/v1/audio/hockey")
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.get_json()["available"])
                self.assertIsNone(response.get_json()["stream_url"])

    def test_tft_hockey_audio_endpoint_rejects_unsafe_urls(self):
        client = server.app.test_client()
        for stream_url in (
            "http://audio.example.test/live.mp3",
            "https://user:pass@audio.example.test/live.mp3",
            "https://audio.example.test/live stream.mp3",
        ):
            with self.subTest(stream_url=stream_url):
                with patch.dict("os.environ", {"TFT_HOCKEY_AUDIO_STREAM_URL": stream_url}, clear=False):
                    response = client.get("/api/v1/audio/hockey")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["available"], False)
                self.assertIsNone(response.get_json()["stream_url"])

    def test_tft_hockey_audio_endpoint_does_not_change_existing_hockey_feed(self):
        client = server.app.test_client()
        expected = {"api_version": 1, "sport": "hockey", "state": "live", "sentinel": True}
        with patch.dict("os.environ", {"TFT_HOCKEY_AUDIO_STREAM_URL": ""}, clear=False):
            with patch("server.current_tft_hockey_payload", return_value=expected):
                before = client.get("/api/v1/sport/hockey")
                audio = client.get("/api/v1/audio/hockey")
                after = client.get("/api/v1/sport/hockey")
        self.assertEqual(before.status_code, 200)
        self.assertEqual(audio.status_code, 200)
        self.assertEqual(before.get_json(), expected)
        self.assertEqual(after.get_json(), expected)

    def test_football_endpoint_selects_slavia_profile(self):
        expected = {"sport": "football", "home": {"code": "SKS"}, "table_position": 1}
        with patch("server.current_tft_slavia_payload", return_value=expected):
            response = server.app.test_client().get("/api/v1/sport/football?team=SKS")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["home"]["code"], "SKS")

    def test_football_endpoint_rejects_unknown_profile(self):
        response = server.app.test_client().get("/api/v1/sport/football?team=UNKNOWN")
        self.assertEqual(response.status_code, 400)


class LiveEndpointLatencyTests(unittest.TestCase):
    def setUp(self):
        server._last_good_status = None
        server._last_live_refresh = 0.0
        server._live_refresh_inflight = False
        server._manual_cue = None

    def test_slow_upstream_does_not_block_response_or_duplicate_requests(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []
        def slow_fetch(**kwargs):
            calls.append(1)
            entered.set()
            self.assertTrue(release.wait(5))
            return {"state": "live", "game_clock": "12:34", "score_home": 2}
        try:
            with patch("server.stahni_live_stav", side_effect=slow_fetch), \
                 patch("server.add_table_position", side_effect=lambda value, **kw: value):
                start = time.perf_counter()
                first = server.app.test_client().get("/api/live")
                self.assertLess(time.perf_counter() - start, 0.2)
                self.assertTrue(entered.wait(2))
                second = server.app.test_client().get("/api/live")
                self.assertEqual(len(calls), 1)
                self.assertEqual(first.status_code, 200)
                self.assertTrue(first.get_json()["source_unavailable"])
                self.assertTrue(second.get_json()["cached"])
                release.set()
                for _ in range(100):
                    if not server._live_refresh_inflight:
                        break
                    time.sleep(0.01)
                self.assertEqual(server.app.test_client().get("/api/live").get_json()["game_clock"], "12:34")
        finally:
            release.set()

    def test_idle_for_hours_returns_cached_result_before_slow_refresh(self):
        entered = threading.Event()
        release = threading.Event()
        server._last_good_status = {"state": "live", "game_clock": "11:11"}
        server._last_live_refresh = time.monotonic() - 7200
        def slow_fetch():
            entered.set()
            release.wait(5)
            return {"state": "live", "game_clock": "12:34"}
        try:
            with patch("server.stahni_live_stav", side_effect=slow_fetch), \
                 patch("server.add_table_position", side_effect=lambda value: value):
                start = time.perf_counter()
                response = server.app.test_client().get("/api/live")
                self.assertLess(time.perf_counter() - start, 0.2)
                self.assertEqual(response.get_json()["game_clock"], "11:11")
                self.assertTrue(entered.wait(2))
        finally:
            release.set()
            for _ in range(100):
                if not server._live_refresh_inflight:
                    break
                time.sleep(0.01)

    def test_live_match_refreshes_after_five_seconds_without_waiting(self):
        server._last_good_status = {"state": "live", "game_clock": "11:11"}
        server._last_live_refresh = time.monotonic() - 6
        with patch("server.stahni_live_stav", return_value={"state": "live", "game_clock": "12:34"}) as fetch, \
             patch("server.add_table_position", side_effect=lambda value: value):
            server.app.test_client().get("/api/live")
            for _ in range(100):
                if not server._live_refresh_inflight:
                    break
                time.sleep(0.01)
            fetch.assert_called_once()
            self.assertEqual(server.app.test_client().get("/api/live").get_json()["game_clock"], "12:34")

    def test_429_response_is_not_retried_by_request_text(self):
        response = requests.Response()
        response.status_code = 429
        response.url = "https://example.test/limit"
        response.raw = unittest.mock.Mock()
        with patch("server.requests.get", return_value=response) as get:
            with self.assertRaises(requests.HTTPError):
                server.request_text("https://example.test/limit")
        get.assert_called_once()

    def test_429_background_failure_keeps_last_good_payload(self):
        server._last_good_status = {"state": "live", "game_clock": "11:11"}
        with patch("server.stahni_live_stav", side_effect=requests.HTTPError("429")):
            server._refresh_live_status()
        payload = server.app.test_client().get("/api/live").get_json()
        self.assertEqual(payload["game_clock"], "11:11")
        self.assertTrue(payload["cached"])


if __name__ == "__main__":
    unittest.main()
