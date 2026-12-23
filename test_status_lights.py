from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import status_lights


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"HERDR_SOCKET_PATH": "/tmp/test-herdr.sock",
                    "HERDR_PLUGIN_STATE_DIR": self.tmp.name,
                    "HERDR_PLUGIN_CONFIG_DIR": self.tmp.name}
        self.spaces = []
        self.agents = []
        self.terminals = []
        self.moves = []
        self.metadata_calls = []
        self.pane_calls = []
        self.pane_reads = []
        self.pane_text = {}
        self.notifications = []
        self.focus = "pulse"
        self.mock = patch.object(status_lights, "request", self.request)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def populate(self, entries):
        # entries: (id, status) or (id, status, seq). seq is the completion_seq
        # of a finished agent, or the state_change_seq of a blocked one.
        self.spaces, self.agents = [], []
        for entry in entries:
            wid, state, seq = (entry + (None,))[:3]
            self.spaces.append({"workspace_id": wid, "label": wid, "agent_status": state})
            if state != "unknown":
                agent = {"workspace_id": wid, "pane_id": wid + ":p1", "agent_status": state,
                         "state_change_seq": seq or 0}
                if state in ("idle", "done") and seq is not None:
                    agent["completion_seq"] = seq
                self.agents.append(agent)

    def finish(self, wid, seq):
        """Agent in wid goes working -> idle at server seq number seq."""
        for space in self.spaces:
            if space["workspace_id"] == wid:
                space["agent_status"] = "done"
        for agent in self.agents:
            if agent["workspace_id"] == wid:
                agent.update(agent_status="done", state_change_seq=seq, completion_seq=seq)

    def request(self, socket_path, method, params, *, timeout=3):
        if method == "workspace.list":
            return {"workspaces": list(self.spaces)}
        if method == "agent.list":
            return {"agents": list(self.agents)}
        if method == "pane.list":
            return {"panes": self.agents + self.terminals}
        if method == "pane.read":
            self.assertLessEqual(timeout, 0.2)
            self.assertEqual(params["source"], "detection")
            self.assertEqual(params["lines"], 16)
            pane_id = params["pane_id"]
            self.pane_reads.append(pane_id)
            text = self.pane_text[pane_id]
            if isinstance(text, Exception):
                raise text
            return {"read": {"text": text, "pane_id": pane_id}}
        if method == "pane.report_metadata":
            self.pane_calls.append(params)
            pane = next(a for a in self.agents + self.terminals if a["pane_id"] == params["pane_id"])
            for key, value in params["tokens"].items():
                if value is None:
                    pane["tokens"].pop(key, None)
                else:
                    pane.setdefault("tokens", {})[key] = value
            return {}
        if method == "workspace.report_metadata":
            self.metadata_calls.append(params)
            for space in self.spaces:
                if space["workspace_id"] == params["workspace_id"]:
                    tokens = dict(space.get("tokens") or {})
                    for k, v in params["tokens"].items():
                        if v is None:
                            tokens.pop(k, None)
                        else:
                            tokens[k] = v
                    space["tokens"] = tokens
            return {}
        if method == "notification.show":
            self.notifications.append(params)
            return {}
        self.assertEqual(method, "workspace.move_block")
        self.assertIsNone(params["before_workspace_id"])
        self.moves.append(params)
        by_id = {space["workspace_id"]: space for space in self.spaces}
        self.spaces = [by_id[wid] for wid in params["workspace_ids"]]
        return {"workspaces": self.spaces}

    def event(self, name="pane_agent_status_changed", status="working"):
        self.env["HERDR_PLUGIN_EVENT_JSON"] = json.dumps({
            "event": name, "data": {"workspace_id": "pulse", "agent_status": status}})
        return status_lights.run(self.env)

    def ids(self):
        return [space["workspace_id"] for space in self.spaces]


class StatusLightsTest(Harness):
    def test_action_icons_require_opt_in(self):
        self.populate([("alert", "blocked"), ("new", "done", 11), ("busy", "working")])
        self.event()
        self.assertEqual(self.pane_calls + self.metadata_calls, [])
        self.assertEqual(status_lights.format_hud(self.spaces), "×1 ✓1 ◐1")

    def test_working_projects_above_viewed_idle_projects(self):
        # Fred's 2026-09-19 screenshot: yellow VM-control and Pulse-merge sat
        # below five idle agents. Reported wrong then and again 2026-10-08.
        self.populate([(name, "idle") for name in ("info", "spaces", "govee", "burnbar", "sonos")]
                      + [("vm", "working"), ("pulse", "working"), ("shell", "unknown")])
        self.event()
        self.assertEqual(self.ids(), ["vm", "pulse", "info", "spaces", "govee", "burnbar", "sonos", "shell"])

    def test_all_colors_in_priority_order(self):
        self.populate([("dim", "unknown"), ("hollow", "idle", 10), ("yellow", "working"),
                       ("teal", "done", 20), ("red", "blocked", 5)])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["red", "teal", "yellow", "hollow", "dim"])

    def test_viewed_completion_drops_below_working(self):
        self.populate([("seen", "idle", 10), ("yellow", "working"), ("teal", "done", 20)])
        self.event(status="idle")
        self.assertEqual(self.ids(), ["teal", "yellow", "seen"])

    def test_stale_blocked_event_uses_current_light(self):
        self.populate([("pulse", "idle"), ("yellow", "working")])
        self.event(status="blocked")
        self.assertEqual(self.ids(), ["yellow", "pulse"])

    def test_focus_preserves_same_color_order_and_does_not_move_again(self):
        self.populate([("vm", "working"), ("pulse", "working"), ("seen", "idle")])
        self.assertFalse(self.event(name="workspace_focused"))
        self.assertEqual(self.ids(), ["vm", "pulse", "seen"])
        self.assertEqual(self.moves, [])

    def test_focus_that_extinguishes_done_light_reconciles_order(self):
        self.populate([("pulse", "idle"), ("vm", "working")])
        self.event(name="tab.focused")
        self.assertEqual(self.ids(), ["vm", "pulse"])

    def test_new_shell_cannot_displace_lit_project(self):
        self.populate([("shell", "unknown"), ("pulse", "working")])
        self.event(name="workspace.created")
        self.assertEqual(self.ids(), ["pulse", "shell"])

    def test_closing_attention_pane_uses_new_workspace_light(self):
        self.populate([("pulse", "idle"), ("vm", "working")])
        self.event(name="pane_closed")
        self.assertEqual(self.ids(), ["vm", "pulse"])

    def test_reorder_event_ignored_to_avoid_feedback_loop(self):
        self.populate([("pulse", "idle"), ("vm", "working")])
        self.assertFalse(self.event(name="workspace_reordered"))
        self.assertEqual(self.moves, [])

    def test_empty_session_is_noop(self):
        self.assertFalse(status_lights.run(self.env, now=True))
        self.assertEqual(self.moves, [])

    def test_stale_done_tab_does_not_steal_seen_sibling_completion_seq(self):
        # Regression 2026-12-09: a workspace with an old unseen background tab
        # (done, cseq=675) and a newer viewed tab (idle, cseq=1726) must rank
        # by its done tab (675), below a genuinely fresh finish (done, cseq=1700).
        self.populate([("stale_pair", "done", 675), ("fresh_done", "done", 1700)])
        self.agents.append({"workspace_id": "stale_pair", "pane_id": "stale_pair:p2",
                            "agent_status": "idle", "state_change_seq": 1726,
                            "completion_seq": 1726})
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["fresh_done", "stale_pair"])


class LockedContractTest(Harness):
    """Fred, 2026-10-08: "projects that need attn OR just finished running should
    sort to the top. Attn needed at the top and just finished sort just under
    attn needed. Lock that in, we have had to fix this several times." Then,
    same night: "The green should be above the idle projects correct?"
    The list reads in light order: red, teal, green, hollow, dim.
    Each test is one rule of that contract. A failure here is a regression."""

    def test_screenshot_2026_10_08_green_above_hollow(self):
        # Second screenshot: eight hollow idle rings sat above green
        # omaspotify and clarity. Green belongs above every hollow ring.
        self.populate([("Daniel", "idle", 233), ("herdr", "idle", 220), ("Larry", "idle", 210),
                       ("infomarchy", "idle", 187), ("districts", "idle", 140),
                       ("harness", "idle", 130), ("pulse", "idle", 106), ("blip", "idle"),
                       ("omaspotify", "working"), ("clarity", "working"),
                       ("flea", "unknown"), ("atmos", "unknown")])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["omaspotify", "clarity", "Daniel", "herdr", "Larry",
                                      "infomarchy", "districts", "harness", "pulse", "blip",
                                      "flea", "atmos"])

    def test_just_finished_lands_directly_under_attention(self):
        # First 2026-10-08 bug: a stable sort left a fresh finish below every
        # older finish. Now it jumps over working and old idle projects.
        self.populate([("old1", "idle", 10), ("old2", "idle", 20), ("red", "blocked", 5),
                       ("busy", "working"), ("clarity", "working"), ("shell", "unknown")])
        status_lights.run(self.env, now=True)
        self.finish("clarity", 40)
        self.event(status="idle")
        self.assertEqual(self.ids(), ["red", "clarity", "busy", "old2", "old1", "shell"])

    def test_attention_always_above_a_newer_finish(self):
        self.populate([("fresh", "done", 99), ("waiting", "blocked", 1)])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["waiting", "fresh"])

    def test_newest_attention_first(self):
        self.populate([("asked_earlier", "blocked", 10), ("asked_now", "blocked", 50)])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["asked_now", "asked_earlier"])

    def test_newest_unseen_finish_first(self):
        self.populate([("done_earlier", "done", 10), ("done_now", "done", 50)])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["done_now", "done_earlier"])

    def test_unseen_finish_above_working_above_viewed_finish(self):
        self.populate([("viewed_new", "idle", 40), ("busy", "working"), ("unseen_old", "done", 10)])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["unseen_old", "busy", "viewed_new"])

    def test_looking_at_a_finished_project_drops_it_below_working(self):
        self.populate([("a", "done", 30), ("b", "done", 20), ("c", "working")])
        status_lights.run(self.env, now=True)
        self.spaces[1]["agent_status"] = "idle"      # Fred opens b: teal -> hollow
        self.event(name="workspace_focused")
        self.assertEqual(self.ids(), ["a", "c", "b"])

    def test_hollow_rings_newest_finish_first_no_number_last(self):
        self.populate([("ready", "idle"), ("old", "idle", 5), ("new", "idle", 50)])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["new", "old", "ready"])

    def test_multi_agent_workspace_uses_its_latest_finish(self):
        self.populate([("solo", "idle", 30), ("pair", "idle", 10)])
        self.agents.append({"workspace_id": "pair", "pane_id": "pair:p2", "agent_status": "idle",
                            "state_change_seq": 45, "completion_seq": 45})
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["pair", "solo"])

    def test_working_and_unknown_keep_their_order(self):
        self.populate([("w2", "working"), ("u1", "unknown"), ("w1", "working"), ("u2", "unknown")])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["w2", "w1", "u1", "u2"])


class ActionIconTest(Harness):
    def setUp(self):
        super().setUp()
        (Path(self.tmp.name) / "pinned.json").write_text(json.dumps({
            "action_icons": True, "pinned": ["Zulu", "Alpha"], "pin_marker": "1",
        }))

    def icons(self):
        return {s["workspace_id"]: s["tokens"]["action_icon"] for s in self.spaces}

    def test_project_titles_follow_renames_without_changing_labels_or_pins(self):
        self.populate([("project", "idle", 4)])
        space = self.spaces[0]
        space["label"] = "Zulu"
        self.event()
        self.assertEqual(space["tokens"]["project_title"], "✅Zulu")
        space["label"] = "My..app · Web-v2"
        self.event(name="workspace.renamed")
        self.assertEqual(space["label"], "My..app · Web-v2")
        self.assertIn("My..app · Web-v2", status_lights.load_config(self.env)["pinned"])
        self.assertEqual(space["tokens"]["pin"], "1")
        for row in (space, self.agents[0]):
            self.assertEqual(row["tokens"]["project_title"], "✅My app Web-v2")

    def test_project_titles_share_a_two_column_icon_prefix(self):
        for state, prefix in (("working", "⏳"), ("sleeping", "💤"), ("blocked", "🆘"), ("done", "🆕"), ("viewed", "✅"),
                              ("idle", "‖ "), ("unknown", "> "), ("unavailable", "🚫")):
            icon = status_lights.ACTION_ICONS[state]
            self.assertEqual(status_lights.project_title(icon, "Repo.UI"), prefix + "Repo UI")

    def test_long_titles_respect_metadata_limit_and_do_not_repeat(self):
        self.populate([("project", "working")])
        self.spaces[0]["label"] = "x" * 79 + ".service"
        self.event()
        self.assertEqual(self.spaces[0]["tokens"]["project_title"], "⏳" + "x" * 79)
        self.metadata_calls.clear()
        self.pane_calls.clear()
        self.assertFalse(self.event())
        self.assertEqual(self.metadata_calls + self.pane_calls, [])

    def test_both_lists_switch_new_to_check_on_view_then_clear_on_new_work(self):
        self.populate([("project", "working"), ("other", "working")])
        self.event()
        self.assertEqual(self.icons()["project"], "⏳")
        self.finish("project", 42)
        self.event(status="idle")
        self.assertEqual(self.icons()["project"], "🆕")
        self.assertEqual(self.agents[0]["tokens"]["action_icon"], "🆕")
        self.assertEqual(self.spaces[0]["tokens"]["project_title"], "🆕project")
        self.assertEqual(self.agents[0]["tokens"]["project_title"], "🆕project")
        self.spaces[0]["agent_status"] = "idle"
        self.agents[0]["agent_status"] = "idle"
        self.event(name="workspace.focused")
        self.assertEqual(self.ids(), ["other", "project"])
        self.assertEqual(self.icons()["project"], "✅")
        self.assertEqual(self.agents[0]["tokens"]["action_icon"], "✅")
        self.assertEqual(self.spaces[1]["tokens"]["project_title"], "✅project")
        self.assertEqual(self.agents[0]["tokens"]["project_title"], "✅project")
        for status, icon in (("working", "⏳"), ("blocked", "🆘"), ("idle", "▍▍")):
            next(s for s in self.spaces if s["workspace_id"] == "project")["agent_status"] = status
            self.agents[0].update(agent_status=status, state_change_seq=43)
            self.event(status=status)
            self.assertEqual(self.icons()["project"], icon)
            self.assertEqual(self.agents[0]["tokens"]["action_icon"], icon)

    def test_idle_without_completion_and_shell_do_not_show_done(self):
        self.populate([("fresh", "idle"), ("shell", "unknown"), ("done", "done", 7)])
        self.event()
        self.assertEqual(self.icons(), {"done": "🆕", "fresh": "▍▍", "shell": ">_"})
        self.assertEqual(self.agents[0]["tokens"]["action_icon"], "▍▍")

    def test_shell_tab_does_not_inherit_background_results_or_activity(self):
        for state, seq, icon, hud in (("done", 12, "🆕", "🆕1"), ("idle", 12, "✅", "○"),
                                      ("idle", None, "▍▍", "○"), ("blocked", 15, "🆘", "🆘1"),
                                      ("working", None, "⏳", "⏳1")):
            with self.subTest(state=state, seq=seq):
                self.populate([("pair", state, seq)])
                self.agents[0]["tab_id"] = "pair:t1"
                self.terminals = [dict(workspace_id="pair", tab_id="pair:t2", pane_id="pair:p2",
                                       agent_status="unknown")]
                space = self.spaces[0]
                space["active_tab_id"] = "pair:t2"
                self.event(name="tab.focused")
                self.assertEqual(space["tokens"]["project_title"], "> pair")
                self.assertEqual(self.agents[0]["tokens"]["action_icon"], icon)
                self.assertEqual(status_lights.format_hud(self.spaces, action_icons=True), hud)
                space["active_tab_id"] = "pair:t1"
                self.event(name="tab.focused")
                self.assertEqual(self.icons()["pair"], icon)
                space["active_tab_id"] = "pair:t2"
                status_lights.hud_workspaces("test", Path(self.tmp.name), True)
                self.assertEqual(self.icons()["pair"], ">_")
                self.assertEqual(space["agent_status"], state)

    def test_exit_clears_only_plugin_badges_and_restore_failure_is_not_a_shell(self):
        self.populate([("repo", "idle", 42)])
        self.spaces[0]["active_tab_id"] = self.agents[0]["tab_id"] = "repo:t1"
        self.event()
        pane = self.agents.pop()
        pane["tokens"]["other"] = "keep"
        pane["agent_status"] = self.spaces[0]["agent_status"] = "unknown"
        self.terminals = [pane]
        self.event()
        self.assertEqual(pane["tokens"], {"other": "keep"})
        self.assertEqual(self.icons()["repo"], ">_")
        pane["restore_error"] = "directory unavailable"
        self.event()
        self.assertEqual(self.icons()["repo"], "🚫")
        self.assertFalse(self.event())

    def test_active_split_priorities_exclude_agents_in_other_tabs(self):
        self.populate([("repo", "blocked", 8)])
        self.agents[0]["tab_id"] = "repo:t1"
        self.spaces[0]["active_tab_id"] = "repo:t2"
        self.agents.extend([dict(workspace_id="repo", pane_id="repo:p2", tab_id="repo:t2",
                                 agent_status="idle", state_change_seq=2, completion_seq=2),
                            dict(workspace_id="repo", pane_id="repo:p3", tab_id="repo:t2",
                                 agent_status="done", state_change_seq=4, completion_seq=4)])
        self.event()
        self.assertEqual(self.icons()["repo"], "🆕")
        self.agents[1]["agent_status"] = "working"
        self.event()
        self.assertEqual(self.icons()["repo"], "⏳")
        self.agents[2]["agent_status"] = "blocked"
        self.event()
        self.assertEqual(self.icons()["repo"], "🆘")

    def test_unseen_tab_keeps_new_badge_until_last_finish_is_viewed(self):
        self.populate([("pair", "done", 10)])
        self.agents.append({"workspace_id": "pair", "pane_id": "pair:p2", "agent_status": "idle",
                            "completion_seq": 11, "state_change_seq": 11})
        self.event(name="tab.focused")
        self.assertEqual(self.icons()["pair"], "🆕")
        self.assertEqual([a["tokens"]["action_icon"] for a in self.agents], ["🆕", "✅"])
        self.spaces[0]["agent_status"] = self.agents[0]["agent_status"] = "idle"
        self.event(name="tab.focused")
        self.assertEqual(self.icons()["pair"], "✅")
        self.assertEqual(status_lights.format_hud(self.spaces, action_icons=True), "○")

    def test_help_and_progress_win_over_a_finished_sibling(self):
        self.populate([("pair", "blocked", 22)])
        self.agents.append({"workspace_id": "pair", "pane_id": "pair:p2", "agent_status": "idle",
                            "completion_seq": 21, "state_change_seq": 21})
        self.event()
        self.assertEqual(self.icons()["pair"], "🆘")
        self.assertEqual([a["tokens"]["action_icon"] for a in self.agents], ["🆘", "✅"])
        self.assertEqual([a["tokens"]["project_title"] for a in self.agents], ["🆘pair", "✅pair"])
        self.spaces[0]["agent_status"] = self.agents[0]["agent_status"] = "working"
        self.event()
        self.assertEqual(self.icons()["pair"], "⏳")
        self.assertEqual([a["tokens"]["action_icon"] for a in self.agents], ["⏳", "✅"])
        self.assertEqual(self.spaces[0]["tokens"]["project_title"], "⏳pair")

    def test_hidden_pins_stay_protected_and_repeat_updates_are_noops(self):
        self.populate([("help", "blocked"), ("Zulu", "idle", 3), ("Alpha", "unknown")])
        self.event()
        self.assertEqual(self.ids(), ["Alpha", "Zulu", "help"])
        self.assertEqual(self.spaces[0]["tokens"]["pin"], "1")
        self.assertIn("pin_break", self.spaces[1]["tokens"])
        self.assertNotIn("★", str(self.spaces))
        self.metadata_calls.clear()
        self.pane_calls.clear()
        self.assertFalse(self.event())
        self.assertEqual(self.metadata_calls + self.pane_calls, [])

    def test_hud_recovers_missed_events_without_counting_seen_finishes(self):
        self.populate([("old", "idle", 4), ("new", "done", 5), ("help", "blocked"), ("run", "working")])
        with patch.object(status_lights, "check_and_notify_stale_client", return_value=False), \
                patch.object(status_lights, "read_subscription_pace", return_value=""):
            hud = status_lights.run_hud(self.env)
        self.assertEqual(hud, "🆘1 🆕1 ⏳1")
        self.assertEqual(self.icons(), {"old": "✅", "new": "🆕", "help": "🆘", "run": "⏳"})
        self.assertEqual(self.moves, [])

    def test_wide_icons_fit_the_hud_budget(self):
        self.populate([("new", "done", 5), ("help", "blocked"), ("run", "working")])
        self.spaces.append({"workspace_id": "wait", "agent_status": "working", "tokens": {"action_icon": "💤"}})
        hud = status_lights.format_hud(
            self.spaces, {"car_online": True, "active_label": "A long project name",
                          "core_pulse": {"score": 90, "grade": "B+"}},
            stale_client=True, sub_pace="SUB Codex ~-50% · Grok ~-50% · Claude ~-50%", action_icons=True)
        self.assertTrue(hud.startswith("🆘1 🆕1 ⏳1 💤1"))
        self.assertTrue(hud.endswith("Claude ~-50%"))
        self.assertLessEqual(len(hud) + 4, status_lights.MAX_HUD_CHARS)

    def test_hud_reads_counts_without_racing_a_busy_sort(self):
        self.populate([("alert", "blocked")])
        with patch.object(status_lights.fcntl, "flock", side_effect=BlockingIOError):
            result = status_lights.hud_workspaces(self.env["HERDR_SOCKET_PATH"], Path(self.tmp.name), True)
        self.assertEqual(result, self.spaces)
        self.assertEqual(self.pane_calls + self.metadata_calls, [])


class ScheduledWaitTest(Harness):
    timer = "• Waiting for next check (3h 01m 26s • esc to interrupt)"
    footer = "\n  └ Tip: Press f3 to search this conversation.\n\n\n› Ask Codex to do anything\n\n  context"

    def setUp(self):
        super().setUp()
        self.config = Path(self.tmp.name) / "pinned.json"
        self.config.write_text('{"action_icons":true,"codex_wait_icon":true}')
        self.populate([("repo", "working")])
        self.agents[0]["agent"] = "codex"
        self.pane_text["repo:p1"] = self.timer + self.footer

    def hud(self):
        with patch.object(status_lights, "check_and_notify_stale_client", return_value=False), \
                patch.object(status_lights, "read_subscription_pace", return_value=""):
            return status_lights.run_hud(self.env)

    def test_background_timer_stays_in_hud_while_project_shows_shell(self):
        self.spaces[0]["active_tab_id"] = "repo:t2"
        self.agents[0]["tab_id"] = "repo:t1"
        self.terminals = [dict(workspace_id="repo", tab_id="repo:t2", pane_id="repo:p2",
                               agent_status="unknown")]
        self.assertEqual(self.hud(), "💤1")
        self.assertEqual(self.spaces[0]["tokens"]["project_title"], "> repo")
        self.assertEqual(self.agents[0]["tokens"]["project_title"], "💤repo")

    def test_wait_wake_finish_and_review_without_reordering(self):
        # The server stays working through sleep and wake, so neither emits an event.
        self.assertEqual(self.hud(), "💤1")
        for row in self.agents + self.spaces:
            self.assertEqual(row["agent_status"], "working")
            self.assertEqual(row["tokens"]["project_title"], "💤repo")
        self.assertEqual(status_lights.format_hud(self.spaces), "◐1")
        self.metadata_calls.clear()
        self.pane_calls.clear()
        self.assertEqual(self.hud(), "💤1")
        self.assertEqual(self.metadata_calls + self.pane_calls, [])
        self.pane_text["repo:p1"] = self.timer + "\n• Working (3h 01m 27s • esc to interrupt)" + self.footer
        self.assertEqual(self.hud(), "⏳1")
        for row in self.agents + self.spaces:
            self.assertEqual(row["tokens"]["project_title"], "⏳repo")
        self.finish("repo", 23)
        self.assertEqual(self.hud(), "🆕1")
        self.spaces[0]["agent_status"] = self.agents[0]["agent_status"] = "idle"
        self.assertEqual(self.hud(), "○")
        self.assertEqual(self.agents[0]["tokens"]["action_icon"], "✅")
        self.assertEqual(self.spaces[0]["tokens"]["action_icon"], "✅")
        self.assertEqual(self.moves, [])
        self.assertEqual(self.pane_reads, ["repo:p1"] * 3)

    def test_wait_with_viewed_active_and_blocked_siblings(self):
        sibling = {"workspace_id": "repo", "pane_id": "repo:p2", "agent": "other",
                   "agent_status": "idle", "completion_seq": 7, "state_change_seq": 7}
        self.agents.append(sibling)
        self.event()
        self.assertEqual([a["tokens"]["action_icon"] for a in self.agents], ["💤", "✅"])
        self.assertEqual(self.spaces[0]["tokens"]["action_icon"], "💤")
        sibling["agent_status"] = "working"
        self.assertEqual(self.hud(), "⏳1")
        self.assertEqual(self.spaces[0]["tokens"]["action_icon"], "⏳")
        sibling["agent_status"] = self.spaces[0]["agent_status"] = "blocked"
        self.assertEqual(self.hud(), "🆘1")
        self.assertEqual(self.spaces[0]["tokens"]["action_icon"], "🆘")
        self.assertEqual(self.pane_reads, ["repo:p1"] * 3)

    def test_sleeping_tabs_count_once_and_busy_sort_uses_published_icon(self):
        self.agents.append(dict(self.agents[0], pane_id="repo:p2"))
        self.pane_text["repo:p2"] = "◦ Waiting for next check (8s)\n──────\n› "
        self.assertEqual(self.hud(), "💤1")
        self.assertEqual([a["tokens"]["action_icon"] for a in self.agents], ["💤", "💤"])
        with patch.object(status_lights.fcntl, "flock", side_effect=BlockingIOError):
            self.assertEqual(self.hud(), "💤1")
        self.assertEqual(self.pane_reads, ["repo:p1", "repo:p2"])

    def test_no_match_for_history_typed_text_or_unreadable_snapshot(self):
        for text in (self.timer, self.timer + "\n  Finished checking." + self.footer,
                     self.timer + "\n› previous\n\n› another prompt", "› " + self.timer,
                     "• Waiting for next check" + self.footer, "• Waiting for input (8s)" + self.footer,
                     "• Running checks (3m 05s • esc to interrupt)" + self.footer, None,
                     TimeoutError(), RuntimeError("pane closed")):
            with self.subTest(text=text):
                self.pane_text["repo:p1"] = text
                self.assertEqual(self.hud(), "⏳1")

    def test_reads_require_both_settings_and_working_codex(self):
        self.config.write_text('{"action_icons":true}')
        self.assertEqual(self.hud(), "⏳1")
        self.config.write_text('{"codex_wait_icon":true}')
        self.assertEqual(self.hud(), "◐1")
        self.config.write_text('{"action_icons":true,"codex_wait_icon":true}')
        self.agents[0]["agent"] = "other"
        self.assertEqual(self.hud(), "⏳1")
        self.assertEqual(self.pane_reads, [])


class PinnedTopTest(Harness):
    def write_pins(self, payload):
        (Path(self.tmp.name) / "pinned.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_pinned_stay_locked_above_blocked_and_done_in_alphabetical_order(self):
        self.write_pins({"pinned": ["PinC", "PinA", "PinB"], "break_text": "----"})
        self.populate([
            ("alert", "blocked", 90),
            ("fresh", "done", 80),
            ("PinC", "unknown"),
            ("busy", "working"),
            ("PinA", "idle", 10),
            ("PinB", "done", 20),
            ("old", "idle", 5),
            ("shell", "unknown"),
        ])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["PinA", "PinB", "PinC", "alert", "fresh", "busy", "old", "shell"])
        # Divider token set only on the alphabetically last pinned workspace (PinC)
        tokens_by_id = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens_by_id["PinC"].get("pin_break"), "----")
        self.assertNotIn("pin_break", tokens_by_id["PinA"])
        self.assertNotIn("pin_break", tokens_by_id["PinB"])
        self.assertNotIn("pin_break", tokens_by_id["alert"])

    def test_missing_pins_skipped_and_case_insensitive_match(self):
        self.write_pins({"pinned": ["PINB", "NotPresent", "pina"]})
        self.populate([("other", "blocked", 50), ("PinB", "unknown"), ("PinA", "idle")])
        status_lights.run(self.env, now=True)
        self.assertEqual(self.ids(), ["PinA", "PinB", "other"])
        self.assertEqual(self.spaces[1].get("tokens", {}).get("pin_break"), status_lights.DEFAULT_BREAK_TEXT)

    def test_toggle_pin_auto_sorts_new_star_alphabetically_case_insensitive(self):
        self.write_pins({"pinned": ["Zebra", "GammaUI", "Bravo-Core"], "break_text": "----", "pin_marker": "★"})
        self.populate([
            ("Zebra", "idle", 10),
            ("GammaUI", "working"),
            ("Bravo-Core", "unknown"),
            ("alpha.service", "idle", 5),
            ("herdr", "done", 20),
            ("zulu", "idle", 1),
            ("alert", "blocked", 99),
        ])
        status_lights.run(self.env, now=True)
        self.assertEqual(
            self.ids(),
            ["Bravo-Core", "GammaUI", "Zebra", "alert", "herdr", "alpha.service", "zulu"],
        )

        # Star a lowercase project that belongs at the very top (A)
        self.assertEqual(
            status_lights.toggle_pin(dict(self.env, HERDR_WORKSPACE_ID="alpha.service")),
            "Pinned",
        )
        saved = json.loads((Path(self.tmp.name) / "pinned.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["pinned"], ["alpha.service", "Bravo-Core", "GammaUI", "Zebra"])
        self.assertEqual(
            self.ids()[:4],
            ["alpha.service", "Bravo-Core", "GammaUI", "Zebra"],
        )

        # Star a middle project (h) and a tail project (z) -> divider moves to zulu
        self.assertEqual(status_lights.toggle_pin(dict(self.env, HERDR_WORKSPACE_ID="herdr")), "Pinned")
        self.assertEqual(status_lights.toggle_pin(dict(self.env, HERDR_WORKSPACE_ID="zulu")), "Pinned")
        saved = json.loads((Path(self.tmp.name) / "pinned.json").read_text(encoding="utf-8"))
        self.assertEqual(
            saved["pinned"],
            ["alpha.service", "Bravo-Core", "GammaUI", "herdr", "Zebra", "zulu"],
        )
        self.assertEqual(
            self.ids(),
            ["alpha.service", "Bravo-Core", "GammaUI", "herdr", "Zebra", "zulu", "alert"],
        )
        tokens_by_id = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens_by_id["zulu"].get("pin_break"), "----")
        self.assertNotIn("pin_break", tokens_by_id["Zebra"])

    def test_renaming_starred_workspace_keeps_star_updates_json_and_resorts_realtime(self):
        self.write_pins({"pinned": ["Bravo", "Delta", "Zebra"], "break_text": "----", "pin_marker": "★"})
        self.populate([
            ("ws_b", "idle", 10),
            ("ws_d", "working"),
            ("ws_z", "unknown"),
            ("ws_u", "blocked", 99),
        ])
        self.spaces[0]["label"] = "Bravo"
        self.spaces[1]["label"] = "Delta"
        self.spaces[2]["label"] = "Zebra"
        self.spaces[3]["label"] = "Urgent"

        # Initial sweep seeds pin_map and places Zebra at the end of pinned block
        status_lights.run(self.env, now=True)
        self.assertEqual([s["label"] for s in self.spaces], ["Bravo", "Delta", "Zebra", "Urgent"])
        tokens_by_id = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens_by_id["ws_z"].get("pin_break"), "----")

        # Rename Zebra -> Alpha: workspace.renamed fires -> keeps star, moves to #1, divider shifts to Delta
        for s in self.spaces:
            if s["workspace_id"] == "ws_z":
                s["label"] = "Alpha"
        self.env["HERDR_PLUGIN_EVENT_JSON"] = json.dumps({
            "event": "workspace_renamed",
            "data": {"workspace_id": "ws_z", "label": "Alpha"},
        })
        self.assertTrue(status_lights.run(self.env))
        self.assertEqual([s["label"] for s in self.spaces], ["Alpha", "Bravo", "Delta", "Urgent"])
        saved = json.loads((Path(self.tmp.name) / "pinned.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["pinned"], ["Alpha", "Bravo", "Delta"])
        tokens_by_id = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens_by_id["ws_z"].get("pin"), "★")
        self.assertNotIn("pin_break", tokens_by_id["ws_z"])
        self.assertEqual(tokens_by_id["ws_d"].get("pin_break"), "----")

        # Unpin Alpha via toggle_pin, then rename Alpha -> Omega -> stays unpinned!
        self.assertEqual(status_lights.toggle_pin(dict(self.env, HERDR_WORKSPACE_ID="ws_z")), "Unpinned")
        for s in self.spaces:
            if s["workspace_id"] == "ws_z":
                s["label"] = "Omega"
        self.env["HERDR_PLUGIN_EVENT_JSON"] = json.dumps({
            "event": "workspace_renamed",
            "data": {"workspace_id": "ws_z", "label": "Omega"},
        })
        status_lights.run(self.env)
        saved = json.loads((Path(self.tmp.name) / "pinned.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["pinned"], ["Bravo", "Delta"])
        tokens_by_id = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertNotIn("pin", tokens_by_id["ws_z"])

    def test_git_sync_tokens_cached_and_reported(self):
        self.write_pins({"pinned": []})
        self.populate([("ws_a", "idle"), ("ws_b", "unknown")])
        self.spaces[0]["cwd"] = self.tmp.name
        self.spaces[1]["cwd"] = "/nonexistent/path/xyz"
        calls = []

        def fake_git(cwd):
            calls.append(cwd)
            return "↑2" if cwd == self.tmp.name else ""

        with patch.object(status_lights, "read_git_sync_counts", side_effect=fake_git):
            status_lights.run(self.env, now=True)
            tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
            self.assertEqual(tokens["ws_a"].get("git_sync"), "↑2")
            self.assertNotIn("git_sync", tokens["ws_b"])
            # Second sweep within TTL uses cache instead of spawning git again
            status_lights.run(self.env, now=True)
            self.assertEqual(len(calls), 2)

    def test_stale_client_detection_adds_hud_badge_and_notifies_once(self):
        fake_proc = Path(self.tmp.name) / "proc"
        (fake_proc / "101").mkdir(parents=True)
        (fake_proc / "101" / "cmdline").write_bytes(b"herdr\x00")
        (fake_proc / "101" / "exe").symlink_to("/usr/bin/herdr (deleted)")
        (fake_proc / "102").mkdir(parents=True)
        (fake_proc / "102" / "cmdline").write_bytes(b"/usr/bin/herdr\x00server\x00")
        (fake_proc / "102" / "exe").symlink_to("/usr/bin/herdr (deleted)")

        fake_bin = Path(self.tmp.name) / "herdr-bin"
        fake_bin.write_text("x", encoding="utf-8")

        stale = status_lights.detect_stale_herdr_clients(proc_root=str(fake_proc), bin_path=str(fake_bin))
        self.assertEqual(stale, [101])

        state_dir = Path(self.tmp.name) / "state"
        self.assertTrue(
            status_lights.check_and_notify_stale_client(
                self.env["HERDR_SOCKET_PATH"], state_dir, proc_root=str(fake_proc), bin_path=str(fake_bin)
            )
        )
        self.assertEqual(len(self.notifications), 1)
        self.assertEqual(self.notifications[0]["title"], "Herdr client outdated")
        # Calling again for same PID + binary signature does not spam
        status_lights.check_and_notify_stale_client(
            self.env["HERDR_SOCKET_PATH"], state_dir, proc_root=str(fake_proc), bin_path=str(fake_bin)
        )
        self.assertEqual(len(self.notifications), 1)

        hud = status_lights.format_hud([{"agent_status": "working"}], stale_client=True)
        self.assertIn("↻CLI", hud)

    def test_git_overlap_signal_and_sticky_notes_publish_tokens(self):
        self.write_pins({"pinned": []})
        self.populate([("ws_1", "working"), ("ws_2", "idle")])
        self.spaces[0]["cwd"] = "/tmp/repo-wt1"
        self.spaces[1]["cwd"] = "/tmp/repo-wt2"

        def fake_dirty(cwd):
            if cwd == "/tmp/repo-wt1":
                return "/tmp/repo/.git", {"src/auth.ts", "README.md"}
            if cwd == "/tmp/repo-wt2":
                return "/tmp/repo/.git", {"src/auth.ts"}
            return None, set()

        with patch.object(status_lights, "read_git_dirty_files", side_effect=fake_dirty):
            status_lights.set_note(dict(self.env, HERDR_WORKSPACE_ID="ws_1"), wid="ws_1", note_text="ship auth fix")
            tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
            self.assertEqual(tokens["ws_1"].get("conflict"), "⚠1")
            self.assertEqual(tokens["ws_2"].get("conflict"), "⚠1")
            self.assertEqual(tokens["ws_1"].get("note"), "✎ ship auth fix")
            self.assertNotIn("note", tokens["ws_2"])

    def test_agent_wall_call_scoring(self):
        self.assertEqual(status_lights.score_agent_call("working", 20, 5), "RUN")
        self.assertEqual(status_lights.score_agent_call("working", 78, 12), "COMPACT")
        self.assertEqual(status_lights.score_agent_call("working", 92, 30), "HAND OFF")
        self.assertEqual(status_lights.score_agent_call("blocked", 40, 8), "WATCH")
        self.assertEqual(status_lights.score_agent_call("blocked", 85, 25), "HAND OFF")
        self.assertEqual(status_lights.score_agent_call("done", 30, 6), "STOP")

    def test_pin_break_moves_and_is_idempotent(self):
        self.write_pins({"pinned": ["PinA", "PinB"], "break_text": "===="})
        self.populate([("PinA", "idle"), ("PinB", "unknown"), ("other", "working")])
        self.assertTrue(status_lights.run(self.env, now=True))
        self.assertEqual(len(self.metadata_calls), 1)
        # Second sweep with nothing changed performs zero API writes
        self.assertFalse(status_lights.run(self.env, now=True))
        self.assertEqual(len(self.metadata_calls), 1)
        # Updating pinned.json moves divider from PinB to PinA and clears PinB
        self.write_pins({"pinned": ["PinA"], "break_text": "===="})
        self.assertTrue(status_lights.run(self.env, now=True))
        tokens_by_id = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens_by_id["PinA"].get("pin_break"), "====")
        self.assertNotIn("pin_break", tokens_by_id["PinB"])

    def test_pin_marker_and_toggle_pin_preserve_extra_config(self):
        self.write_pins({
            "pinned": ["PinA"],
            "break_text": "----",
            "pin_marker": "★",
            "viewer_status_socket": "/tmp/fake-viewer.sock",
            "viewer_badge": "CAR",
        })
        self.populate([("PinA", "idle", 10), ("WorkB", "working"), ("IdleC", "idle", 5)])
        with patch.object(status_lights, "read_viewer_status", return_value=None):
            status_lights.run(self.env, now=True)
            tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
            self.assertEqual(tokens["PinA"].get("pin"), "★")
            self.assertNotIn("pin", tokens["WorkB"])

            # Pin WorkB via toggle_pin
            env_b = dict(self.env, HERDR_WORKSPACE_ID="WorkB")
            self.assertEqual(status_lights.toggle_pin(env_b), "Pinned")
            self.assertEqual(self.ids(), ["PinA", "WorkB", "IdleC"])
            saved = json.loads((Path(self.tmp.name) / "pinned.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["pinned"], ["PinA", "WorkB"])
            self.assertEqual(saved["viewer_status_socket"], "/tmp/fake-viewer.sock")
            self.assertEqual(saved["pin_marker"], "★")
            self.assertEqual(self.notifications[-1]["title"], "Pinned: WorkB")
            self.assertEqual(self.notifications[-1]["sound"], "none")
            tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
            self.assertEqual(tokens["WorkB"].get("pin"), "★")
            self.assertEqual(tokens["WorkB"].get("pin_break"), "----")
            self.assertNotIn("pin_break", tokens["PinA"])

            # Unpin WorkB via toggle_pin
            self.assertEqual(status_lights.toggle_pin(env_b), "Unpinned")
            tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
            self.assertNotIn("pin", tokens["WorkB"])
            self.assertEqual(tokens["PinA"].get("pin_break"), "----")
            self.assertEqual(self.notifications[-1]["title"], "Unpinned: WorkB")

    def test_viewer_badge_tracks_active_pane_and_clears_on_core_screen(self):
        self.write_pins({
            "pinned": ["PinA"],
            "viewer_status_socket": "/tmp/fake-viewer.sock",
            "viewer_badge": "CAR",
        })
        self.populate([("PinA", "idle", 10), ("WorkB", "working")])
        viewer_on_b = {"car_online": True, "screen": "panes", "active_pane": "WorkB:p1", "active_label": "WorkB"}
        with patch.object(status_lights, "read_viewer_status", return_value=viewer_on_b):
            status_lights.run(self.env, now=True)
        tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens["WorkB"].get("car"), "CAR")
        self.assertNotIn("car", tokens["PinA"])

        # When viewer switches to core screen, $car badge clears
        viewer_core = {"car_online": True, "screen": "core", "active_pane": "WorkB:p1"}
        with patch.object(status_lights, "read_viewer_status", return_value=viewer_core):
            status_lights.run(self.env, now=True)
        tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertNotIn("car", tokens["WorkB"])

    def test_format_hud_compact_and_bounded(self):
        self.populate([("a", "blocked", 5), ("b", "done", 4), ("c", "working"), ("d", "idle", 1)])
        hud = status_lights.format_hud(
            self.spaces,
            {
                "car_online": True,
                "screen": "panes",
                "active_label": "SuperLongProjectNameHere",
                "core_pulse": {"score": 84, "grade": "B", "red": 0, "amber": 1},
            },
            viewer_badge="CAR",
        )
        self.assertIn("×1 ✓1 ◐1", hud)
        self.assertIn("CAR SuperLongProjec…", hud)
        self.assertIn("CORE 84% A1", hud)
        self.assertLessEqual(len(hud), status_lights.MAX_HUD_CHARS)

    def test_push_viewer_selects_pane_and_updates_badge(self):
        self.write_pins({
            "pinned": ["PinA"],
            "viewer_status_socket": "/tmp/fake-viewer.sock",
            "viewer_badge": "CAR",
        })
        self.populate([("PinA", "idle", 10), ("WorkB", "working")])
        calls = []

        def fake_http(sock, method, path, payload=None, timeout=0.5):
            calls.append((method, path, payload))
            return {"status": 200, "body": {"ok": True}}

        with patch.object(status_lights, "unix_http_json", side_effect=fake_http):
            ok = status_lights.push_viewer(dict(self.env, HERDR_ACTIVE_WORKSPACE_ID="WorkB", HERDR_ACTIVE_PANE_ID="WorkB:p1"))
        self.assertTrue(ok)
        self.assertEqual(calls, [("POST", "/select", {"pane": "WorkB:p1"}), ("POST", "/screen", {"screen": "panes"})])
        tokens = {s["workspace_id"]: s.get("tokens", {}) for s in self.spaces}
        self.assertEqual(tokens["WorkB"].get("car"), "CAR")
        self.assertEqual(self.notifications[-1]["title"], "Sent to CAR: WorkB")

class SubscriptionPaceTest(unittest.TestCase):
    now = 1_800_000_000
    reset = now + 302400  # halfway through a seven-day window

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        day = datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y/%m/%d")
        self.rollouts = self.home / ".codex/sessions" / day
        self.log = self.home / ".grok/logs/unified.jsonl"
        self.status = self.home / ".claude/MEMORY/State/statusline-input.json"
        self.samples = self.home / ".local/state/shepr/usage-samples.jsonl"

    def write(self, path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        os.utime(path, (self.now, self.now))

    def pace(self):
        return status_lights.read_subscription_pace(now_s=self.now, home=self.home)

    def sample(self, provider, used, age=0, reset=None):
        return {"key": provider + "|Weekly (7-day)", "pct": used,
                "ts": (self.now - age) * 1000, "resets": (reset or self.reset) * 1000}

    def codex(self, used, slot="primary", age=0, limit_id="codex"):
        timestamp = datetime.fromtimestamp(self.now - age, timezone.utc).isoformat()
        limits = {"limit_id": limit_id, "primary": {"window_minutes": 300, "used_percent": 99,
                   "resets_at": self.now + 600}, slot: {"used_percent": used,
                   "window_minutes": 10080, "resets_at": self.reset}}
        return {"timestamp": timestamp, "payload": {"type": "token_count", "rate_limits": limits}}

    def grok(self, used, kind="WEEKLY"):
        end = datetime.fromtimestamp(self.reset, timezone.utc).isoformat().replace("+00:00", "Z")
        return {"msg": "billing: fetched credits config", "ts": self.now,
                "ctx": {"config": {"creditUsagePercent": used,
                        "currentPeriod": {"type": kind, "end": end}}}}

    def test_each_provider_uses_its_own_weekly_pace(self):
        self.write(self.rollouts / "rollout-one.jsonl", self.codex(10, "secondary"))
        self.write(self.log, self.grok(75))
        self.write(self.status, {"rate_limits": {"seven_day": {
            "used_percentage": 50, "resets_at": self.reset}}})
        self.assertEqual(self.pace(), "SUB Codex +40% · Grok -25% · Claude 0%")

    def test_codex_weekly_in_primary_across_sessions(self):
        self.write(self.rollouts / "rollout-a.jsonl", self.codex(10), self.codex(99, limit_id="other"))
        self.write(self.rollouts / "rollout-z.jsonl", self.codex(90, age=60))
        self.assertEqual(self.pace(), "SUB Codex +40% · Grok ? · Claude ?")

    def test_latest_measurement_per_provider_not_file_order(self):
        self.write(self.samples, self.sample("codex", .60), self.sample("grok", .05, age=60),
                   self.sample("claude", .75), self.sample("claude", .10, age=120))
        self.write(self.rollouts / "rollout-one.jsonl", self.codex(2, age=10))
        self.write(self.log, self.grok(0))
        self.assertEqual(self.pace(), "SUB Codex -10% · Grok +50% · Claude -25%")

    def test_incomplete_newer_entries_preserve_valid_numbers(self):
        self.write(self.rollouts / "rollout-one.jsonl", self.codex(58), self.codex(None))
        self.write(self.log, self.grok(13), self.grok("unknown"))
        self.write(self.samples, self.sample("grok", .50, age=3600),
                   self.sample("claude", .50, age=3600))
        self.write(self.status, {"rate_limits": {"seven_day": {
            "used_percentage": 75, "resets_at": self.reset}}})
        self.assertEqual(self.pace(), "SUB Codex -8% · Grok +37% · Claude -25%")

    def test_old_snapshots_marked_and_expired_windows_skipped(self):
        self.write(self.samples, self.sample("codex", .05, age=90000),
                   self.sample("grok", .27, reset=self.now),
                   self.sample("claude", .80, age=90000))
        self.write(self.log, self.grok(75, "MONTHLY"))
        self.assertEqual(self.pace(), "SUB Codex ~+45% · Grok ? · Claude ~-30%")

    def test_missing_invalid_or_partial_never_looks_like_zero(self):
        empty = "SUB Codex ? · Grok ? · Claude ?"
        self.assertEqual(self.pace(), empty)
        self.write(self.status, {"rate_limits": None})
        self.write(self.samples, None, self.sample("claude", float("nan")), self.sample("grok", False))
        self.write(self.log, self.grok(None))
        self.write(self.rollouts / "rollout-one.jsonl", self.codex(-3), self.codex(101))
        with self.log.open("a") as stream:
            stream.write('{"msg":"billing: fetched credits config",')
        self.assertEqual(self.pace(), empty)

    def test_long_project_and_counts_preserve_all_providers(self):
        self.write(self.samples, *(self.sample(name, 1, age=90000)
                                  for name in ("codex", "grok", "claude")))
        hud = status_lights.format_hud(
            [{"agent_status": state} for state in ("working", "blocked", "done")] * 12,
            {"car_online": True, "active_label": "Long active workspace",
             "core_pulse": {"score": 87, "grade": "B+"}},
            stale_client=True, sub_pace=self.pace())
        for token in ("×12", "✓12", "◐12", "↻CLI", "CAR", "CORE 87%", "Codex ~-50%",
                      "Grok ~-50%", "Claude ~-50%"):
            self.assertIn(token, hud)
        self.assertLessEqual(len(hud), status_lights.MAX_HUD_CHARS)


if __name__ == "__main__":
    unittest.main()
