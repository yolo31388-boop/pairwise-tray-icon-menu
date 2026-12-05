"""托盘图标与菜单六个修复点的行为回归测试。

对应题目描述的真实故障链：最小化后图标变灰但进程仍在跑、菜单文字被截断
且「退出」只显示一半、托盘恢复窗口出现在屏幕外、切深色主题后黑色图标看
不见、最小化到托盘出现两个图标、退出后资源残留。

全部只依赖标准库与 ``desktop.traymenu``，确定性、可重复。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import desktop.traymenu as tm
from desktop.traymenu import (
    APP_ID,
    CANONICAL_EVENTS,
    MENU_ITEMS,
    RESOURCE_ORDER,
    SCREENS,
    SCREENS_PRIMARY_ONLY,
    SAVED_WINDOW,
    TEARDOWN_ORDER,
    THEME_TOKENS,
    IconRegistry,
    SingleInstanceLock,
    TrayApplication,
    contrast_ratio,
    layout_menu,
    legacy_layout_menu,
    legacy_restore_window,
    normalize_config,
    render_icon,
    replay_events,
    restore_window,
    theme_icon_spec,
)

ENTRY_NAMES = [
    "trm_real_state", "trm_menu_width", "trm_screen_position",
    "trm_theme_icon", "trm_singleton", "trm_exit_release",
    "load_traymenu", "build_traymenu", "render_traymenu",
    "validate_traymenu", "metrics_traymenu", "audit_traymenu",
    "fallback_traymenu", "determinism_traymenu", "replay_traymenu",
]


# ---------------------------------------------------------------------------
# 0. 契约用法与容错
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_every_entry_f1_returns_ok_dict(name):
    result = getattr(tm, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, result.get("error")


@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_every_entry_tolerates_junk(name):
    fn = getattr(tm, name)
    for args in [(), (None,), ("garbage",), (object(),), ([1, 2],),
                 ({"x": object(), "value": [None, 1, "s"]},)]:
        result = fn(*args)
        assert isinstance(result, dict)


def test_cli_subcommands_return_json_and_rc0():
    cli = Path(tm.__file__)
    for command in ("check", "audit", "replay", "load"):
        proc = subprocess.run([sys.executable, str(cli), command],
                              capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True


def test_unknown_cli_command_is_structured_error():
    cli = Path(tm.__file__)
    proc = subprocess.run([sys.executable, str(cli), "bogus"],
                          capture_output=True, text=True, timeout=60)
    payload = json.loads(proc.stdout)
    assert proc.returncode == 1
    assert payload["ok"] is False and "unknown command" in payload["error"]


# ---------------------------------------------------------------------------
# 1. 图标按真实状态：最小化 ≠ 停止
# ---------------------------------------------------------------------------


def test_minimized_window_keeps_icon_active():
    app = TrayApplication()
    app.window_minimize()
    state = app.real_state()
    assert state["window_minimized"] is True
    assert state["state"] == "active"
    assert state["icon_color"] == "normal"
    assert state["dimmed"] is False
    assert state["minimized_is_not_stopped"] is True
    assert state["relies_on_visibility"] is False


def test_hidden_to_tray_keeps_icon_active():
    app = TrayApplication()
    app.start()
    app.hide_to_tray()
    assert app.real_state()["state"] == "active"
    assert len(app.icons.active()) == 1


def test_explicit_pause_turns_icon_gray_and_resume_restores():
    app = TrayApplication()
    paused = app.set_paused(True)
    assert paused["state"] == "paused"
    assert paused["icon_color"] == "gray" and paused["dimmed"] is True
    resumed = app.set_paused(False)
    assert resumed["state"] == "active" and resumed["icon_color"] == "normal"


def test_error_state_is_red_and_clears():
    app = TrayApplication()
    app.report_error("认证过期")
    assert app.real_state()["state"] == "error"
    assert app.real_state()["icon_color"] == "red"
    app.clear_error()
    assert app.real_state()["state"] == "active"


def test_stale_heartbeat_marks_paused_but_fresh_restores():
    app = TrayApplication()
    app.set_heartbeat(120.0)
    assert app.real_state()["state"] == "stale"
    assert app.real_state()["dimmed"] is True
    app.set_heartbeat(1.0)
    assert app.real_state()["state"] == "active"


def test_dead_process_is_not_dimmed_paused():
    app = TrayApplication()
    app.process_alive = False
    state = app.real_state()
    assert state["state"] == "terminated"
    assert state["dimmed"] is False


def test_legacy_model_reproduces_gray_minimize_bug():
    rep = tm.trm_real_state(1)
    assert rep["fix_verified"] is True
    legacy = rep["legacy"]
    assert legacy["state"] == "stopped"
    assert legacy["icon_color"] == "gray" and legacy["dimmed"] is True
    assert legacy["based_on"] == "visibility"


# -------------------------------------------------------------------
# 2. 菜单按可用宽度：不截断、最后一项完整
# -------------------------------------------------------------------


def test_menu_width_follows_longest_label_and_available_width():
    config = normalize_config((1,), {})
    layout = layout_menu(MENU_ITEMS, config)
    assert layout["width"] <= layout["available_width"]
    assert layout["width"] > tm.LEGACY_MENU_WIDTH
    assert layout["all_labels_complete"] is True
    assert all(row["truncated"] is False for row in layout["rows"])
    assert layout["last_item_fully_visible"] is True
    assert layout["rows"][-1]["label"] == "退出"
    assert layout["rows"][-1]["lines"] == ["退出"]
    assert "wrap" in layout["stages"] or "compact" in layout["stages"]


def test_legacy_menu_truncates_and_cuts_quit_in_half():
    config = normalize_config((1,), {})
    legacy = legacy_layout_menu(MENU_ITEMS, config)
    assert legacy["truncated_count"] >= 1
    assert legacy["last_item_visible_fraction"] == pytest.approx(0.5)
    assert legacy["last_item_fully_visible"] is False
    assert legacy["all_labels_complete"] is False


def test_narrow_screen_wraps_labels_without_losing_text():
    narrow = normalize_config((1,), {"available": {"width": 120, "height": 400}})
    layout = layout_menu(MENU_ITEMS, narrow)
    assert layout["wrapped"] is True
    assert layout["width"] <= 120
    assert layout["all_labels_complete"] is True
    assert layout["max_lines"] >= 2


def test_short_screen_reaches_last_item_by_scroll():
    short = normalize_config((1,), {"available": {"width": 220, "height": 120}})
    layout = layout_menu(MENU_ITEMS, short)
    assert layout["scrollable"] is True
    assert layout["last_item_requires_scroll"] is True
    assert layout["content_height"] > layout["available_height"]


def test_custom_items_are_measured_too():
    config = normalize_config((1,), {"items": [
        {"id": "a", "label": "一个非常非常长的菜单项名称需要换行显示"},
        {"id": "z", "label": "退出"},
    ]})
    layout = layout_menu(config["menu_items"], config)
    assert layout["width"] <= layout["available_width"]
    assert layout["all_labels_complete"] is True
    assert layout["rows"][-1]["label"] == "退出"
    assert layout["last_item_fully_visible"] is True


def test_menu_entry_reads_custom_items():
    rep = tm.trm_menu_width({"items": [{"label": "退出"}, {"label": "x"}]})
    assert rep["fix_verified"] is True
    assert rep["fixed"]["rows"][-1]["label"] == "x"


# -------------------------------------------------------------------
# 3. 位置按当前屏幕：多显示器断开后仍在可视区
# -------------------------------------------------------------------


def test_offscreen_saved_window_is_restored_on_current_screen():
    fixed = restore_window(SAVED_WINDOW, SCREENS)
    assert fixed["fully_visible"] is True
    assert fixed["visible_fraction"] >= 1.0 - 1e-9
    work = fixed["work_area"]
    rect = fixed["rect"]
    assert rect["x"] >= work["x"] - 1e-9
    assert rect["y"] >= work["y"] - 1e-9
    assert rect["x"] + rect["width"] <= work["x"] + work["width"] + 1e-9
    assert rect["y"] + rect["height"] <= work["y"] + work["height"] + 1e-9
    assert fixed["screen"] in {screen["name"] for screen in SCREENS}


def test_legacy_restore_is_fully_offscreen():
    legacy = legacy_restore_window(SAVED_WINDOW, SCREENS)
    assert legacy["fully_visible"] is False
    assert legacy["visible_fraction"] == 0.0
    assert legacy["saved_screen_exists"] is False
    assert legacy["offscreen"] is True


def test_single_screen_topology_still_visible():
    fixed = restore_window(SAVED_WINDOW, SCREENS_PRIMARY_ONLY)
    assert fixed["fully_visible"] is True
    assert fixed["clamped"] is True
    legacy = legacy_restore_window(SAVED_WINDOW, SCREENS_PRIMARY_ONLY)
    assert legacy["fully_visible"] is False


def test_oversized_window_is_shrunk_to_work_area():
    huge = dict(SAVED_WINDOW, x=100, y=50, width=2600, height=1600)
    fixed = restore_window(huge, SCREENS_PRIMARY_ONLY)
    assert fixed["scaled"] is True
    assert fixed["fully_visible"] is True
    assert fixed["rect"]["width"] <= fixed["work_area"]["width"] + 1e-9
    assert fixed["rect"]["height"] <= fixed["work_area"]["height"] + 1e-9


def test_in_bounds_window_restores_unchanged():
    onscreen = dict(SAVED_WINDOW, x=120, y=80, width=900, height=620, screen="primary")
    fixed = restore_window(onscreen, SCREENS)
    assert fixed["clamped"] is False and fixed["scaled"] is False
    assert fixed["rect"] == {"x": 120.0, "y": 80.0, "width": 900.0, "height": 620.0}
    assert fixed["same_screen_as_saved"] is True


def test_window_is_clamped_above_the_taskbar():
    fixed = restore_window(dict(SAVED_WINDOW, x=100, y=1000), SCREENS)
    assert fixed["rect"]["y"] + fixed["rect"]["height"] <= 1032.0 + 1e-9


def test_screen_position_entry_reports_fixed_and_legacy():
    rep = tm.trm_screen_position(1)
    assert rep["fix_verified"] is True
    assert rep["fixed"]["fully_visible"] is True
    assert rep["legacy"]["visible_fraction"] == 0.0


# -------------------------------------------------------------------
# 4. 图标按主题切换：深色主题下仍有足够对比度
# -------------------------------------------------------------------


@pytest.mark.parametrize("theme", sorted(THEME_TOKENS))
def test_all_theme_tokens_meet_contrast_threshold(theme):
    spec = theme_icon_spec(theme)
    assert spec["meets_threshold"] is True
    assert spec["contrast_ratio"] >= tm.DEFAULT_CONTRAST_THRESHOLD


def test_dark_theme_uses_light_foreground():
    spec = theme_icon_spec("dark")
    assert spec["foreground"] != "#000000"
    assert spec["foreground"] in ("#F5F5F5", "#FFFFFF")


def test_light_theme_uses_dark_foreground():
    spec = theme_icon_spec("light")
    assert spec["foreground"] in ("#1F1F1F", "#000000")


def test_high_contrast_theme_uses_gold():
    spec = theme_icon_spec("high_contrast")
    assert spec["foreground"] == "#FFD700"
    assert spec["taskbar_bg"] == "#000000"


def test_icon_fingerprint_depends_on_theme():
    fingerprints = {
        theme: render_icon("app", theme_icon_spec(theme)["foreground"], theme,
                           1.0, THEME_TOKENS[theme]["taskbar_bg"])["fingerprint"]
        for theme in THEME_TOKENS
    }
    assert len(set(fingerprints.values())) == len(THEME_TOKENS)


def test_cache_key_includes_theme_but_legacy_key_does_not():
    assert tm.cache_key("light", "app", 1.0) != tm.cache_key("dark", "app", 1.0)
    assert tm.legacy_icon_cache_key("app", 1.0) == tm.legacy_icon_cache_key("app", 1.0)


def test_legacy_black_icon_unreadable_on_dark_taskbar():
    legacy_dark = contrast_ratio("#000000", THEME_TOKENS["dark"]["taskbar_bg"])
    assert legacy_dark < 4.5
    assert contrast_ratio("#000000", THEME_TOKENS["light"]["taskbar_bg"]) >= 4.5


def test_theme_switch_updates_same_icon_instance():
    app = TrayApplication()
    app.start()
    app.hide_to_tray()
    icon_id = app.icons.get(APP_ID).icon_id
    fingerprint = app.icons.get(APP_ID).fingerprint
    result = app.switch_theme("dark")
    assert result["changed"] is True
    assert app.icons.get(APP_ID).icon_id == icon_id
    assert len(app.icons.active()) == 1
    assert app.icons.get(APP_ID).fingerprint != fingerprint
    assert contrast_ratio(app.icons.get(APP_ID).fg,
                          THEME_TOKENS["dark"]["taskbar_bg"]) >= 4.5


def test_theme_icon_entry_reports_per_theme_evidence():
    rep = tm.trm_theme_icon(1)
    assert rep["fix_verified"] is True
    for theme in THEME_TOKENS:
        assert rep["themes"][theme]["meets_threshold"] is True
    assert rep["legacy"]["dark_icon_visible"] is False


# -------------------------------------------------------------------
# 5. 实例按单例复用：最小化不新建图标
# -------------------------------------------------------------------


def test_registry_ensure_reuses_single_icon():
    registry = IconRegistry()
    first = registry.ensure(APP_ID, theme="light", fg="#1F1F1F")
    second = registry.ensure(APP_ID, theme="light", fg="#1F1F1F")
    assert first["created"] is True
    assert second["reused"] is True and second["created"] is False
    assert len(registry.active()) == 1
    assert registry.created_total == 1 and registry.reused_total == 1


def test_repeated_hide_to_tray_keeps_one_icon():
    app = TrayApplication()
    app.start()
    counts = []
    for _ in range(3):
        counts.append(app.hide_to_tray()["icon_count"])
    assert counts == [1, 1, 1]
    assert app.icons.created_total == 1


def test_second_launch_forwards_without_creating_icon():
    app = TrayApplication()
    app.start()
    app.hide_to_tray()
    result = app.launch_second()
    assert result["created"] is False and result["reused"] is True
    assert result["forwarded"] is True
    assert result["icon_count"] == 1
    assert app.window.visible is True


def test_single_instance_lock_rejects_second_owner():
    lock = SingleInstanceLock()
    assert lock.acquire(APP_ID, "primary") is True
    assert lock.acquire(APP_ID, "secondary") is False
    assert lock.is_held(APP_ID) and lock.holder(APP_ID) == "primary"
    assert lock.release(APP_ID, "secondary") is False
    assert lock.release(APP_ID, "primary") is True
    assert lock.is_held(APP_ID) is False


def test_singleton_entry_contrasts_with_legacy_orphan():
    rep = tm.trm_singleton(1)
    assert rep["fix_verified"] is True
    assert rep["fixed"]["icons_after"] == 1
    assert rep["legacy"]["active_icon_count"] >= 2
    assert rep["legacy"]["orphan_count"] >= 1


# -------------------------------------------------------------------
# 6. 退出按资源释放：逆序拆除、先停任务再毁窗口
# -------------------------------------------------------------------


def test_quit_tears_down_in_reverse_start_order():
    app = TrayApplication()
    app.start()
    app.hide_to_tray()
    report = app.quit()
    assert report["order"] == TEARDOWN_ORDER
    assert report["order"] == list(reversed(RESOURCE_ORDER))
    assert report["leaks"] == []


def test_background_tasks_stopped_before_window_destroyed():
    app = TrayApplication()
    app.start()
    app.tasks.tick(3)
    report = app.quit()
    assert report["tasks_stopped_before_window"] is True
    order = report["order"]
    assert order.index("background_tasks") < order.index("window")


def test_quit_removes_icon_and_releases_lock():
    app = TrayApplication()
    app.start()
    app.hide_to_tray()
    report = app.quit()
    assert report["icon_count"] == 0
    assert len(app.icons.active()) == 0
    assert report["lock_released"] is True
    assert app.lock.is_held(APP_ID) is False


def test_pending_callbacks_are_dropped_after_window_death():
    app = TrayApplication()
    app.start()
    app.dispatcher.post("update_badge", lambda: None)
    report = app.quit()
    assert app.dispatcher.delivered == 0
    assert report["dispatcher_dropped_dead"] >= 1
    assert app.dispatcher.pending == []


def test_second_quit_is_a_noop():
    app = TrayApplication()
    app.start()
    first = app.quit()
    second = app.quit()
    assert first["already"] is False
    assert second["already"] is True and second["order"] == []
    assert second["leaks"] == []


def test_legacy_quit_destroys_window_before_tasks():
    rep = tm.trm_exit_release(1)
    assert rep["fix_verified"] is True
    assert rep["legacy"]["window_destroyed_before_tasks"] is True
    assert rep["legacy"]["leaks"] != []
    assert rep["legacy"]["callbacks_delivered_to_dead_window"] >= 1


def test_replay_ends_with_everything_released():
    replay = replay_events()
    final = replay["final"]
    assert replay["ok"] is True
    assert final["icon_count"] == 0
    assert final["lock_held"] is False
    assert final["tasks_state"] == "stopped"
    assert final["window_alive"] is False
    assert final["resources_alive"] == []


# -------------------------------------------------------------------
# 7. 生命周期入口
# -------------------------------------------------------------------


def test_load_reports_canonical_plan():
    loaded = tm.load_traymenu(1)
    assert loaded["ok"] is True
    assert loaded["event_count"] == len(CANONICAL_EVENTS)
    assert loaded["item_count"] == len(MENU_ITEMS)
    assert loaded["screen_count"] == len(SCREENS)
    assert [e for e in loaded["event_plan"]][:3] == ["config_load", "app_start", "window_show"]


def test_load_reads_json_file(tmp_path):
    feed = tmp_path / "feed.json"
    feed.write_text(json.dumps({"theme": "dark", "items": [{"label": "退出"}]}),
                    encoding="utf-8")
    loaded = tm.load_traymenu({"path": str(feed)})
    assert loaded["ok"] is True and loaded["source"] == str(feed)
    assert loaded["item_count"] == 1


def test_load_missing_file_is_structured_error():
    loaded = tm.load_traymenu({"path": "/nonexistent/traymenu-demo.json"})
    assert loaded["ok"] is False and loaded["error"]


def test_build_verifies_all_six_requirements():
    built = tm.build_traymenu(1)
    assert built["all_requirements_met"] is True
    assert built["summary"]["requirements_met"] == 6
    assert built["summary"]["transitions"] == len(CANONICAL_EVENTS)
    assert all(item["met"] for item in built["requirements"])


def test_render_covers_icon_states_and_themes():
    rendered = tm.render_traymenu(1)
    assert rendered["frame_count"] == len(CANONICAL_EVENTS)
    assert rendered["icon_state_coverage"]["active"] is True
    assert rendered["icon_state_coverage"]["paused"] is True
    assert rendered["icon_state_coverage"]["error"] is True
    assert rendered["theme_coverage"]["light"] is True
    assert rendered["theme_coverage"]["dark"] is True
    assert rendered["theme_coverage"]["high_contrast"] is True
    assert rendered["menu_width_max"] <= 220.0


def test_validate_rejects_all_bad_probes():
    validated = tm.validate_traymenu(1)
    assert validated["valid_config"] is True
    assert validated["checks_passed"] == validated["checks_total"]
    assert validated["bad_config_rejected"] is True
    assert validated["bad_probe_count"] == len(tm.BAD_CONFIG_PROBES)


def test_validate_custom_bad_config():
    bad = tm.validate_traymenu({"theme": "purple", "available": {"width": 0}})
    assert bad["ok"] is False and bad["valid_config"] is False
    assert bad["issues"]


def test_metrics_counts_fixed_and_legacy():
    metrics = tm.metrics_traymenu(1)
    assert metrics["all_requirements_met"] is True
    assert metrics["requirements_met"] == 6
    counters = metrics["counters"]
    assert counters["minimized_not_gray"] is True
    assert counters["menu_labels_truncated_fixed"] == 0
    assert counters["legacy_menu_truncated"] >= 1
    assert counters["legacy_quit_visible_fraction"] == pytest.approx(0.5)
    assert counters["window_fully_visible_fixed"] is True
    assert counters["legacy_window_visible_fraction"] == 0.0
    assert counters["dark_icon_contrast"] >= 4.5
    assert counters["legacy_dark_contrast"] < 4.5
    assert counters["icon_count_after_hides"] == 1
    assert counters["legacy_icon_count"] >= 2
    assert counters["resource_leaks_fixed"] == 0
    assert counters["legacy_destroyed_window_first"] is True


def test_audit_runs_all_stages_without_violations():
    audit = tm.audit_traymenu(1)
    assert audit["all_fixes_verified"] is True
    assert audit["violations"] == []
    assert audit["stages"][:2] == ["load", "validate"]
    assert set(audit["stages"]) >= {
        "load", "validate", "real_state", "menu_width", "screen_position",
        "theme_icon", "singleton", "exit_release", "replay", "build"}


def test_fallback_all_entries_safe_and_structured_errors():
    fallback = tm.fallback_traymenu(1)
    assert fallback["all_safe"] is True
    assert fallback["probes_ok"] == fallback["probes_total"]
    assert fallback["raised_probes"] == []
    assert fallback["all_errors_structured"] is True
    assert fallback["fallback_state"]["window_fully_visible"] is True
    assert fallback["fallback_state"]["recoverable"] is True


def test_determinism_is_stable_across_runs():
    det = tm.determinism_traymenu(1)
    assert det["deterministic"] is True
    assert len(set(det["hashes"])) == 1
    assert det["hash"] == tm.determinism_traymenu(1)["hash"]


def test_custom_replay_script_and_lifecycle_end_state():
    script = [
        {"op": "app_start"},
        {"op": "hide_to_tray"},
        {"op": "second_launch"},
        {"op": "quit"},
    ]
    replay = tm.replay_traymenu({"events": script})
    assert replay["events"] == 4
    assert replay["canonical"] is False
    assert replay["final"]["icon_count"] == 0
    assert replay["final"]["lock_held"] is False


def test_all_entry_results_are_json_serializable():
    for name in ENTRY_NAMES:
        json.dumps(getattr(tm, name)(1), ensure_ascii=False, default=str)
