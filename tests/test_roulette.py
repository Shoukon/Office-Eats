"""Lunch wheel / slot machine: server-side result, first-writer-wins, options, safety.

Fake SQLite and a fake clock only; order.py's UI is never started.
"""
import json
import re
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pandas as pd

from backup_safety import validate_backup
from test_backup_safety import IsolatedTest, fixture, load_app_functions

SOURCE = Path(__file__).resolve().parent.parent / "order.py"
TZ = ZoneInfo("Asia/Taipei")


class Clock:
    def __init__(self, text="2026-12-02 12:03:00"):
        self.now = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    def __call__(self): return self.now
    def text(self): return self.now.strftime("%Y-%m-%d %H:%M:%S")


class FakeSecrets:
    def __init__(self, picks): self.picks = list(picks)
    def randbelow(self, n): return self.picks.pop(0) % n


class SpinStoreTests(IsolatedTest):
    NAMES = ["spin_date_key", "get_db", "get_today_spin", "record_spin"]

    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.picks = FakeSecrets([1, 0, 2, 1])
        self.st = MagicMock()

    def env(self, **extra):
        env = dict(db_connect=self.guard.connect, pd=pd, st=self.st, taiwan_now=self.clock,
                   taiwan_now_str=self.clock.text, secrets=self.picks,
                   ROULETTE_MIN=2)
        env.update(extra)
        return load_app_functions(self.NAMES, **env)

    def test_schema_creates_the_table_without_touching_backup_tables(self):
        self.ready()
        with self.guard.exclusive() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("lunch_spin", tables)
        self.assertNotIn("lunch_spin", json.dumps(self.snapshot()))

    def test_server_picks_the_winner_and_everyone_reads_the_same_result(self):
        self.ready()
        e = self.env()
        status, spin = e["record_spin"](["滷肉飯", "牛肉麵", "便當"], "小昏", None)
        self.assertEqual(status, "ok")
        self.assertEqual((spin["winner"], spin["winner_index"], spin["spun_by"]), ("牛肉麵", 1, "小昏"))
        stored = e["get_today_spin"]()
        self.assertEqual(stored, spin)
        self.assertEqual(stored["options"], ["滷肉飯", "牛肉麵", "便當"])

    def test_two_people_pressing_at_once_keep_only_the_first_result(self):
        self.ready()
        e = self.env()
        first = e["record_spin"](["甲", "乙", "丙"], "A", None)
        second = e["record_spin"](["甲", "乙", "丙"], "B", None)  # B never saw A's result
        self.assertEqual(first[0], "ok")
        self.assertEqual(second, ("conflict", None))
        self.assertEqual(e["get_today_spin"]()["spun_by"], "A")
        with self.guard.exclusive() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM lunch_spin").fetchone()[0], 1)

    def test_server_refuses_to_record_a_spin_without_a_user(self):
        self.ready()
        e = self.env()
        for who in ("", "  ", None):
            self.assertEqual(e["record_spin"](["甲", "乙"], who, None)[0], "nologin")
        self.assertIsNone(e["get_today_spin"]())

    def test_respin_needs_the_current_result_id(self):
        self.ready()
        e = self.env()
        _, first = e["record_spin"](["甲", "乙", "丙"], "A", None)
        stale = e["record_spin"](["甲", "乙", "丙"], "B", None)
        self.assertEqual(stale[0], "conflict")
        status, second = e["record_spin"](["甲", "乙", "丙"], "B", first["id"])
        self.assertEqual(status, "ok")
        self.assertGreater(second["id"], first["id"])
        self.assertEqual(e["get_today_spin"]()["id"], second["id"])
        again = e["record_spin"](["甲", "乙", "丙"], "C", first["id"])  # still holding the old id
        self.assertEqual(again[0], "conflict")

    def test_result_expires_the_next_day(self):
        self.ready()
        e = self.env()
        e["record_spin"](["甲", "乙"], "A", None)
        self.clock.now = datetime(2026, 12, 3, 11, 0, 0, tzinfo=TZ)
        self.assertIsNone(e["get_today_spin"]())
        self.assertEqual(e["record_spin"](["甲", "乙"], "B", None)[0], "ok")

    def test_invalid_option_lists_write_nothing(self):
        self.ready()
        e = self.env()
        for options in ([], ["只有一個"], ["甲", "甲"], ["  ", ""]):
            self.assertEqual(e["record_spin"](options, "A", None), ("invalid", None))
        self.assertIsNone(e["get_today_spin"]())

    def test_blocked_database_reports_an_error_instead_of_crashing(self):
        self.ready()
        def blocked(write=False): raise RuntimeError("fake restore pending")
        e = self.env(db_connect=blocked)
        status, message = e["record_spin"](["甲", "乙"], "A", None)
        self.assertEqual(status, "error")
        self.assertIn("fake restore pending", message)

    def test_spinning_does_not_mark_the_backup_as_changed(self):
        self.ready()
        before = self.guard.load_state()["sync"]
        self.env()["record_spin"](["甲", "乙", "丙"], "A", None)
        self.assertEqual(self.guard.load_state()["sync"], before)

    def test_old_rows_are_pruned_but_recent_ones_stay(self):
        self.ready()
        e = self.env()
        self.picks.picks = [0] * 260
        previous = None
        for _ in range(205):
            status, spin = e["record_spin"](["甲", "乙"], "A", previous)
            self.assertEqual(status, "ok")
            previous = spin["id"]
        with self.guard.exclusive() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM lunch_spin").fetchone()[0], 200)


class RouletteOptionsInBackupTests(IsolatedTest):
    def test_roulette_is_a_backed_up_option_category(self):
        data = fixture()
        data["options"]["roulette"] = [{"value": "滷肉飯", "is_default": 0}, {"value": "牛肉麵", "is_default": 0}]
        cleaned = validate_backup(data)
        self.assertEqual([o["value"] for o in cleaned["options"]["roulette"]], ["滷肉飯", "牛肉麵"])

    def test_options_survive_export_and_restore(self):
        self.ready()
        conn = self.guard.connect(write=True)
        try:
            for index, name in enumerate(["滷肉飯", "牛肉麵", "便當"]):
                conn.execute("INSERT INTO order_options(category,option_value,sort_order,is_default) VALUES('roulette',?,?,0)",
                             (name, index))
            conn.commit()
        finally:
            conn.close()
        exported = self.snapshot()
        self.assertEqual([o["value"] for o in exported["options"]["roulette"]], ["滷肉飯", "牛肉麵", "便當"])
        self.assertEqual(validate_backup(exported)["options"]["roulette"][2]["value"], "便當")


class RouletteOptionEditTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.ready()
        env = load_app_functions(["add_roulette_options", "remove_roulette_option", "rename_roulette_option"],
                                 db_connect=self.guard.connect, ROULETTE_MAX=50, ROULETTE_NAME_MAX=20)
        self.add, self.remove = env["add_roulette_options"], env["remove_roulette_option"]
        self.rename = env["rename_roulette_option"]

    def stored(self):
        return [o["value"] for o in self.snapshot()["options"].get("roulette", [])]

    def test_anyone_can_add_several_lines_at_once_trimmed_and_in_order(self):
        added, error = self.add("  滷肉飯 \n\n牛肉麵\n滷肉飯\n便當")
        self.assertEqual((added, error), (["滷肉飯", "牛肉麵", "便當"], ""))
        self.assertEqual(self.stored(), ["滷肉飯", "牛肉麵", "便當"])

    def test_existing_names_are_skipped_and_new_ones_appended(self):
        self.add("甲\n乙")
        self.assertEqual(self.add("乙\n丙"), (["丙"], ""))
        self.assertEqual(self.stored(), ["甲", "乙", "丙"])
        added, error = self.add("甲\n乙")
        self.assertEqual(added, [])
        self.assertIn("已經在名單裡", error)

    def test_two_people_adding_in_turn_never_overwrite_each_other(self):
        self.add("甲")
        self.add("乙")  # a second person who opened the dialog before 甲 existed
        self.assertEqual(self.stored(), ["甲", "乙"])

    def test_blank_and_too_long_input_add_nothing(self):
        self.assertIn("請輸入", self.add("  \n ")[1])
        self.assertIn("最多 20", self.add("好\n" + "長" * 21)[1])
        self.assertEqual(self.stored(), [])

    def test_fifty_options_fit_and_the_fifty_first_is_refused_without_partial_writes(self):
        self.assertEqual(self.add("\n".join(f"店{i}" for i in range(50)))[1], "")
        added, error = self.add("多一個")
        self.assertEqual(added, [])
        self.assertIn("最多 50", error)
        self.assertEqual(len(self.stored()), 50)
        self.remove("店0")
        self.assertEqual(self.add("多一個\n再多一個")[1][:3], "拉霸名")  # 49 + 2 > 50: all or nothing
        self.assertEqual(len(self.stored()), 49)

    def test_remove_deletes_one_and_reports_when_it_is_already_gone(self):
        self.add("甲\n乙\n丙")
        self.assertEqual(self.remove("乙"), (True, ""))
        self.assertEqual(self.stored(), ["甲", "丙"])
        removed, error = self.remove("乙")
        self.assertFalse(removed)
        self.assertIn("已經不在", error)

    def test_rename_keeps_the_position_and_is_part_of_the_backup(self):
        self.add("甲\n乙\n丙")
        self.assertEqual(self.rename("乙", "乙乙"), (True, ""))
        self.assertEqual(self.stored(), ["甲", "乙乙", "丙"])
        self.assertEqual(validate_backup(self.snapshot())["options"]["roulette"][1]["value"], "乙乙")

    def test_rename_rejects_bad_names_without_changing_anything(self):
        self.add("甲\n乙")
        self.assertIn("請輸入", self.rename("甲", "  ")[1])
        self.assertIn("最多 20", self.rename("甲", "長" * 21)[1])
        self.assertIn("沒有變更", self.rename("甲", "甲")[1])
        self.assertIn("已經有這家店", self.rename("甲", "乙")[1])
        self.assertIn("已經不在", self.rename("不存在", "新")[1])
        self.assertEqual(self.stored(), ["甲", "乙"])

    def test_rename_trims_spaces(self):
        self.add("甲")
        self.assertEqual(self.rename("甲", "  新店  "), (True, ""))
        self.assertEqual(self.stored(), ["新店"])

    def test_blocked_database_reports_errors_for_add_and_remove(self):
        def blocked(write=False): raise RuntimeError("fake restore pending")
        env = load_app_functions(["add_roulette_options", "remove_roulette_option"], db_connect=blocked,
                                 ROULETTE_MAX=50, ROULETTE_NAME_MAX=20)
        self.assertIn("fake restore pending", env["add_roulette_options"]("甲")[1])
        self.assertIn("fake restore pending", env["remove_roulette_option"]("甲")[1])
        env = load_app_functions(["rename_roulette_option"], db_connect=blocked, ROULETTE_NAME_MAX=20)
        self.assertIn("fake restore pending", env["rename_roulette_option"]("甲", "乙")[1])

    def test_edits_are_part_of_the_backup(self):
        self.add("甲\n乙")
        self.assertEqual(validate_backup(self.snapshot())["options"]["roulette"][1]["value"], "乙")


class StyleAndHtmlTests(unittest.TestCase):
    def setUp(self):
        env = load_app_functions(["roulette_html"], json=json)
        self.html = env["roulette_html"]

    def test_only_the_slot_machine_exists(self):
        page = self.html(["甲", "乙", "丙"], 1)
        self.assertIn("lv", page)           # the lever
        self.assertNotIn("<canvas", page)   # no wheel any more
        self.assertIn("選擇困難救星", page)

    def test_options_are_data_never_markup_in_both_styles(self):
        evil = ['</script><img src=x onerror=alert(1)>', "A&B", "甲"]
        page = self.html(evil, 2)
        self.assertEqual(page.count("</script>"), 1)
        self.assertNotIn("<img", page)
        self.assertIn("\\u003c/script\\u003e", page)
        self.assertIn("A\\u0026B", page)
        self.assertNotIn("__PAYLOAD__", page)

    def test_winner_index_is_embedded_and_thirty_names_fit(self):
        names = [f"店家{i}" for i in range(30)]
        page = self.html(names, 17)
        self.assertEqual(json.loads(re.search(r"const P=(\{.*?\});", page).group(1))["winner"], 17)
        self.assertIn("cycles", page)  # slot machine chosen automatically


class AdoptTests(unittest.TestCase):
    def build(self, save_ok=True, sync_ok=True):
        calls = []
        env = load_app_functions(["adopt_spin_as_main"],
            get_current_shop_names=lambda: {"main": "舊店", "drink": "清心"},
            save_shop_names=lambda main, drink: (calls.append((main, drink)) or (save_ok, "" if save_ok else "寫入失敗")),
            save_and_sync=lambda: sync_ok)
        return env["adopt_spin_as_main"], calls

    def test_sets_main_only_and_keeps_the_drink_shop(self):
        adopt, calls = self.build()
        self.assertEqual(adopt("牛肉麵"), (True, ""))
        self.assertEqual(calls, [("牛肉麵", "清心")])

    def test_failed_write_is_reported_and_not_synced(self):
        adopt, _ = self.build(save_ok=False)
        self.assertEqual(adopt("牛肉麵"), (False, "寫入失敗"))

    def test_unconfirmed_backup_is_a_warning_not_a_failure(self):
        adopt, _ = self.build(sync_ok=False)
        ok, warning = adopt("牛肉麵")
        self.assertTrue(ok)
        self.assertIn("GitHub", warning)


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.text = SOURCE.read_text(encoding="utf-8")

    def test_sidebar_is_open_on_desktop_and_collapsed_on_phones(self):
        self.assertIn('initial_sidebar_state="auto"', self.text)

    def test_admin_section_comes_after_the_roulette_in_the_sidebar(self):
        block = self.text[self.text.index("with st.sidebar:"):]
        self.assertLess(block.index("render_roulette_sidebar()"), block.index("管理員登入"))
        self.assertNotIn("管理轉盤選項", block)  # not an admin-only feature any more

    def test_sidebar_buttons_are_centred_by_css(self):
        self.assertIn('[data-testid="stSidebar"] button {', self.text)
        self.assertIn("justify-content: center !important", self.text)

    def test_sidebar_expander_headers_are_centred_too(self):
        self.assertIn('[data-testid="stSidebar"] [data-testid="stExpander"] summary', self.text)

    def test_result_banner_is_on_the_main_page_above_the_tabs(self):
        self.assertLess(self.text.index("render_spin_banner()\nif st.session_state.pop"),
                        self.text.index('tab1, tab2, tab3 = st.tabs('))

    def test_only_the_main_shop_is_ever_changed_by_the_wheel(self):
        body = self.text[self.text.index("def adopt_spin_as_main"):self.text.index("def roulette_html")]
        self.assertIn('shops["drink"]', body)
        self.assertNotIn("set_shop_name(\"drink\"", body)

    def test_roulette_settings_do_not_require_admin(self):
        body = self.text[self.text.index("def manage_roulette_dialog"):self.text.index("def render_roulette_sidebar")]
        self.assertNotIn("admin_logged_in", body)


class AttrState(dict):
    __getattr__ = dict.get
    def __setattr__(self, key, value): self[key] = value


def ui_env(buttons=(), spin=None, options=("甲", "乙", "丙"), record=None, shops=None, session=None):
    """Run the real UI functions against a fake Streamlit; buttons = keys that get clicked."""
    st = MagicMock()
    st.session_state = AttrState(session or {})
    st.dialog = lambda *a, **k: (lambda f: f)
    st.fragment = lambda *a, **k: (lambda f: f)
    st.button.side_effect = lambda label, key=None, **k: key in buttons
    st.empty.return_value = MagicMock()
    # Column objects forward to the same fake st, so c.button(...) honours `buttons` too.
    st.columns.side_effect = lambda spec, **k: [st for _ in range(spec if isinstance(spec, int) else len(spec))]
    shop_state = dict(shops or {"main": "舊店", "drink": "清心"})
    calls = SimpleNamespace(dialogs=[], adopted=[], waves=[])
    env = load_app_functions(
        ["show_roulette", "render_adopt_button", "roulette_dialog", "spin_replay_dialog",
         "render_roulette_sidebar", "render_spin_banner", "manage_roulette_dialog", "_roulette_dismissed",
         "_roulette_done", "roulette_add_cb", "roulette_edit_cb", "roulette_cancel_cb",
         "roulette_save_cb", "roulette_delete_cb"],
        st=st, html=__import__("html"), ROULETTE_MIN=2, ROULETTE_MAX=50, ROULETTE_NAME_MAX=20,
        components=SimpleNamespace(html=lambda page, height=0: calls.waves.append((page, height))),
        roulette_html=lambda opts, idx: f"<slot:{idx}>",
        get_options=lambda cat: list(options), get_today_spin=lambda: spin,
        record_spin=record or (lambda *a: ("ok", {"id": 7, "options": list(options), "winner_index": 1,
                                                   "winner": options[1], "spun_by": "小昏", "spun_at": "2026-12-02 12:03:00"})),
        get_current_shop_names=lambda: dict(shop_state),
        adopt_spin_as_main=lambda winner: (calls.adopted.append(winner) or (True, "")),
        add_roulette_options=lambda text: ([v for v in text.splitlines() if v], ""),
        remove_roulette_option=lambda name: (True, ""),
        rename_roulette_option=lambda old, new: (True, ""),
        save_and_sync=lambda: True, show_save_feedback=lambda *a: None)
    env["_calls"], env["_st"] = calls, st
    return env


SPIN = {"id": 5, "options": ["甲", "乙", "丙"], "winner_index": 2, "winner": "丙",
        "spun_by": "小華", "spun_at": "2026-12-02 11:30:00"}


class RouletteUiTests(unittest.TestCase):
    def test_sidebar_without_options_points_to_the_settings_button(self):
        env = ui_env(options=())
        env["render_roulette_sidebar"]()
        env["_st"].caption.assert_any_call("還沒有拉霸名單，按下面的「設定拉霸名單」新增。")

    def test_sidebar_start_button_opens_the_dialog_with_no_previous_result(self):
        env = ui_env(buttons=("roulette_open",), session={"user_name": "小昏", "_roulette_spin": {"id": 1}})
        opened = []
        env["roulette_dialog"] = lambda *a: opened.append(a)
        env["render_roulette_sidebar"]()
        self.assertEqual(opened, [(None, ["甲", "乙", "丙"], "小昏")])
        self.assertNotIn("_roulette_spin", env["_st"].session_state)

    def test_sidebar_with_a_result_shows_it_and_asks_before_respinning(self):
        env = ui_env(buttons=("roulette_open",), spin=SPIN, session={"user_name": "小昏"})
        opened = []
        env["roulette_dialog"] = lambda *a: opened.append(a)
        env["render_roulette_sidebar"]()
        self.assertIn("丙", env["_st"].success.call_args.args[0])
        self.assertEqual(opened[0][0], 5)  # re-spin is tied to the result being shown

    def test_spinning_requires_a_selected_user(self):
        env = ui_env(buttons=("roulette_open",), session={})
        opened = []
        env["roulette_dialog"] = lambda *a: opened.append(a)
        env["render_roulette_sidebar"]()
        self.assertEqual(opened, [])
        env["_st"].caption.assert_not_called()  # no hint text; the start button just isn't offered

    def test_sidebar_replay_button_opens_the_replay(self):
        env = ui_env(buttons=("roulette_replay",), spin=SPIN)
        shown = []
        env["spin_replay_dialog"] = lambda spin: shown.append(spin["id"])
        env["render_roulette_sidebar"]()
        self.assertEqual(shown, [5])

    def test_dialog_start_stores_the_result_and_plays_it(self):
        env = ui_env(buttons=("roulette_go",))
        env["roulette_dialog"](None, ["甲", "乙", "丙"], "小昏")
        st = env["_st"]
        self.assertEqual(st.session_state["_roulette_spin"]["winner"], "乙")
        self.assertEqual(env["_calls"].waves, [("<slot:1>", 470)])
        st.empty.return_value.empty.assert_called_once()

    def test_dialog_conflict_shows_the_existing_result_instead(self):
        env = ui_env(buttons=("roulette_go",), spin=SPIN, record=lambda *a: ("conflict", None))
        env["roulette_dialog"](None, ["甲", "乙", "丙"], "小昏")
        st = env["_st"]
        self.assertEqual(st.session_state["_roulette_spin"]["id"], 5)
        st.info.assert_any_call("剛剛已經有人拉過了，以下是目前的結果。")

    def test_dialog_error_is_shown_and_nothing_is_played(self):
        env = ui_env(buttons=("roulette_go",), record=lambda *a: ("error", "⚠️ 拉霸結果儲存失敗：x"))
        env["roulette_dialog"](None, ["甲", "乙"], "小昏")
        env["_st"].error.assert_called_once()
        self.assertEqual(env["_calls"].waves, [])

    def test_dialog_adopt_sets_the_main_shop_and_closes(self):
        env = ui_env(buttons=("roulette_adopt",), session={"_roulette_spin": SPIN})
        env["roulette_dialog"](5, ["甲", "乙", "丙"], "小昏")
        self.assertEqual(env["_calls"].adopted, ["丙"])
        env["_st"].rerun.assert_called_once()

    def test_adopt_button_is_replaced_by_a_note_when_already_set(self):
        env = ui_env(shops={"main": "丙", "drink": "清心"})
        env["render_adopt_button"]("丙", "k")
        env["_st"].caption.assert_called_with("✓ 今日主餐已經是這一家")
        self.assertEqual(env["_calls"].adopted, [])

    def test_more_than_twelve_options_skip_the_style_choice_and_use_the_slot_machine(self):
        env = ui_env()
        names = [f"店{i}" for i in range(30)]
        env["show_roulette"](names, 4)
        env["_st"].radio.assert_not_called()
        self.assertEqual(env["_calls"].waves[0][0], "<slot:4>")

    def test_failed_component_falls_back_to_plain_text(self):
        env = ui_env()
        env["components"].html = MagicMock(side_effect=RuntimeError("no component"))
        env["show_roulette"](["甲", "乙", "丙"], 1)
        self.assertIn("乙", env["_st"].info.call_args.args[0])

    def test_banner_is_silent_before_anyone_spins(self):
        env = ui_env()
        env["render_spin_banner"]()
        st = env["_st"]
        self.assertEqual(st.session_state["seen_spin_id"], 0)
        st.container.assert_not_called()

    def test_banner_announces_a_new_result_once_and_shows_the_line(self):
        env = ui_env(spin=SPIN, session={"seen_spin_id": 0})
        env["render_spin_banner"]()
        st = env["_st"]
        self.assertIn("小華 決定了今天吃：丙", st.toast.call_args.args[0])
        self.assertEqual(st.session_state["seen_spin_id"], 5)
        st.toast.reset_mock()
        env["render_spin_banner"]()
        st.toast.assert_not_called()

    def test_banner_does_not_announce_your_own_spin_back_to_you(self):
        env = ui_env(spin=SPIN, session={"seen_spin_id": 0, "_roulette_spin": {"id": 5}})
        env["render_spin_banner"]()
        env["_st"].toast.assert_not_called()

    def test_banner_replay_button_asks_the_main_flow_to_open_the_dialog(self):
        env = ui_env(buttons=("banner_replay",), spin=SPIN, session={"seen_spin_id": 5})
        env["render_spin_banner"]()
        self.assertTrue(env["_st"].session_state["_open_spin_replay"])
        env["_st"].rerun.assert_called_once()

    def test_banner_adopt_button_sets_the_main_shop(self):
        env = ui_env(buttons=("banner_adopt",), spin=SPIN, session={"seen_spin_id": 5})
        env["render_spin_banner"]()
        self.assertEqual(env["_calls"].adopted, ["丙"])

    def test_banner_escapes_option_text_in_html(self):
        evil = dict(SPIN, winner="<b>x</b>")
        env = ui_env(spin=evil, session={"seen_spin_id": 5})
        env["render_spin_banner"]()
        rendered = env["_st"].markdown.call_args.args[0]
        self.assertNotIn("<b>x</b>", rendered)
        self.assertIn("&lt;b&gt;", rendered)

    def test_settings_button_is_in_the_sidebar_for_everyone_and_opens_the_dialog(self):
        env = ui_env(buttons=("roulette_settings",), options=())
        opened = []
        env["manage_roulette_dialog"] = lambda: opened.append(True)
        env["render_roulette_sidebar"]()
        self.assertEqual(opened, [True])

    def test_dialog_actions_use_callbacks_so_nothing_closes_or_scrolls_away(self):
        env = ui_env()
        env["manage_roulette_dialog"]()
        st = env["_st"]
        st.rerun.assert_not_called()
        callbacks = {c.kwargs.get("key"): c.kwargs.get("on_click") for c in st.button.call_args_list}
        self.assertIs(callbacks["roulette_add_btn"], env["roulette_add_cb"])
        self.assertIs(callbacks["roulette_edit_1"], env["roulette_edit_cb"])
        self.assertIs(callbacks["roulette_del_1"], env["roulette_delete_cb"])
        self.assertEqual(st.button.call_args_list[[c.kwargs.get("key") for c in st.button.call_args_list]
                                                   .index("roulette_edit_1")].kwargs["args"], ("乙",))

    def test_row_in_edit_mode_shows_input_save_and_cancel(self):
        env = ui_env(session={"roulette_editing": "乙"})
        env["manage_roulette_dialog"]()
        keys = [c.kwargs.get("key") for c in env["_st"].button.call_args_list]
        self.assertIn("roulette_edit_ok_1", keys)
        self.assertIn("roulette_edit_no_1", keys)
        self.assertNotIn("roulette_edit_1", keys)  # that row swaps its pencil for save/cancel
        self.assertIn("roulette_edit_0", keys)     # other rows are untouched
        env["_st"].text_input.assert_called_once()

    def test_dialog_shows_a_stored_error_once(self):
        env = ui_env(session={"_roulette_msg": "名單裡已經有這家店了。"})
        env["manage_roulette_dialog"]()
        env["_st"].error.assert_called_once_with("名單裡已經有這家店了。")
        self.assertNotIn("_roulette_msg", env["_st"].session_state)

    def test_add_callback_adds_clears_the_box_and_reports(self):
        added = []
        env = ui_env(session={"roulette_add_text_0": "甲\n乙"})
        env["add_roulette_options"] = lambda text: (added.append(text) or (["甲", "乙"], ""))
        env["roulette_add_cb"]()
        st = env["_st"]
        self.assertEqual(added, ["甲\n乙"])
        self.assertEqual(st.session_state["roulette_add_n"], 1)
        st.toast.assert_called_once_with("✅ 已新增 2 家")

    def test_add_callback_error_is_kept_for_the_dialog(self):
        env = ui_env(session={"roulette_add_text_0": "甲"})
        env["add_roulette_options"] = lambda text: ([], "這些店家已經在名單裡了。")
        env["roulette_add_cb"]()
        self.assertEqual(env["_st"].session_state["_roulette_msg"], "這些店家已經在名單裡了。")
        self.assertNotIn("roulette_add_n", env["_st"].session_state)

    def test_edit_and_cancel_callbacks_toggle_edit_mode(self):
        env = ui_env()
        env["roulette_edit_cb"]("乙")
        self.assertEqual(env["_st"].session_state["roulette_editing"], "乙")
        env["roulette_cancel_cb"]()
        self.assertNotIn("roulette_editing", env["_st"].session_state)

    def test_save_callback_renames_and_leaves_edit_mode(self):
        renamed = []
        env = ui_env(session={"roulette_editing": "乙", "roulette_edit_text_1": "  新乙 "})
        env["rename_roulette_option"] = lambda old, new: (renamed.append((old, new)) or (True, ""))
        env["roulette_save_cb"]("乙", 1)
        self.assertEqual(renamed, [("乙", "  新乙 ")])
        self.assertNotIn("roulette_editing", env["_st"].session_state)
        env["_st"].toast.assert_called_once_with("✏️ 已改成：新乙")

    def test_save_callback_error_stays_in_edit_mode(self):
        env = ui_env(session={"roulette_editing": "乙", "roulette_edit_text_1": "甲"})
        env["rename_roulette_option"] = lambda old, new: (False, "名單裡已經有這家店了。")
        env["roulette_save_cb"]("乙", 1)
        self.assertEqual(env["_st"].session_state["roulette_editing"], "乙")
        self.assertEqual(env["_st"].session_state["_roulette_msg"], "名單裡已經有這家店了。")

    def test_delete_callback_removes_and_reports(self):
        removed = []
        env = ui_env(session={"roulette_editing": "乙"})
        env["remove_roulette_option"] = lambda name: (removed.append(name) or (True, ""))
        env["roulette_delete_cb"]("乙")
        self.assertEqual(removed, ["乙"])
        self.assertNotIn("roulette_editing", env["_st"].session_state)
        env["_st"].toast.assert_called_once_with("🗑️ 已移除：乙")

    def test_delete_callback_error_is_kept_for_the_dialog(self):
        env = ui_env()
        env["remove_roulette_option"] = lambda name: (False, "這家店已經不在名單裡了。")
        env["roulette_delete_cb"]("乙")
        self.assertEqual(env["_st"].session_state["_roulette_msg"], "這家店已經不在名單裡了。")

    def test_closing_the_dialog_leaves_edit_mode(self):
        env = ui_env(buttons=("close_roulette_settings",), session={"roulette_editing": "乙"})
        env["manage_roulette_dialog"]()
        self.assertNotIn("roulette_editing", env["_st"].session_state)
        env["_st"].rerun.assert_called_once()

    def test_options_are_not_shown_on_the_main_screen(self):
        env = ui_env()
        env["render_roulette_sidebar"]()
        shown = " ".join(str(c) for c in env["_st"].mock_calls)
        for name in ("甲", "乙", "丙"):
            self.assertNotIn(name, shown)

if __name__ == "__main__":
    unittest.main()
