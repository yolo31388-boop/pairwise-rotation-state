"""pairwise-rotation-state 六项修复的行为回归测试（在 15 个契约用例之外）。

覆盖：播放按状态保持、表单按输入暂存、键盘按旋转抑制、安全区按方向重算、
方向按锁定优先、布局按尺寸变更，以及九个生命周期入口与脏输入健壮性。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import mobile.rotation as rot


@pytest.fixture(autouse=True)
def _isolate_worlds():
    rot.reset_worlds()
    yield
    rot.reset_worlds()


# ---------------------------------------------------------------------------
# 0. 契约与健壮性
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", rot.ENTRY_POINTS)
def test_every_entry_returns_json_ok_dict(name):
    report = getattr(rot, name)(1)
    assert isinstance(report, dict)
    assert report.get("ok") is True
    json.dumps(report, ensure_ascii=False)


DIRTY_PAYLOADS = [None, "not-json", '{"a": 1}', [1, 2, 3], object(), 3.5, True,
                  {"unknown": {"nested": [1, 2]}}]


@pytest.mark.parametrize("name", rot.ENTRY_POINTS)
@pytest.mark.parametrize("payload", DIRTY_PAYLOADS)
def test_every_entry_survives_dirty_input(name, payload):
    report = getattr(rot, name)(payload)
    assert isinstance(report, dict)
    assert report.get("ok") is True
    json.dumps(report, ensure_ascii=False)


def test_fix_slugs_match_six_prompt_principles():
    assert rot.FIX_SLUGS == [
        "rot_playback_keep", "rot_form_stash", "rot_keyboard_suppress",
        "rot_safe_area", "rot_lock_priority", "rot_layout_resize",
    ]
    assert len(rot.ENTRY_POINTS) == 15


def test_source_has_no_stub_markers():
    source = Path(rot.__file__).read_text(encoding="utf-8")
    assert "NotImplementedError" not in source
    assert "TODO" not in source
    assert "raise NotImplemented" not in source


# ---------------------------------------------------------------------------
# 1. 播放按状态保持
# ---------------------------------------------------------------------------


def test_playback_keeps_position_playing_and_fullscreen():
    r = rot.rot_playback_keep(1)
    assert r["all_requirements_met"] is True
    assert r["state_kept"] is True
    assert r["position_kept"] and r["playing_kept"] and r["fullscreen_kept"]
    assert r["after"]["position_s"] == pytest.approx(73.5)
    assert r["after"]["duration_s"] == 300.0
    assert r["after"]["playing"] is True
    assert r["after"]["fullscreen"] is True
    assert r["observed_progress_jump_s"] == 0.0
    # 旧实现：新播放器从片头、非全屏打开。
    assert r["legacy"]["position_s"] == 0.0
    assert r["legacy"]["playing"] is False
    assert r["legacy"]["fullscreen"] is False
    assert r["legacy"]["progress_lost_s"] == 73.5
    assert r["legacy"]["restarts_from_beginning"] is True


def test_playback_snapshot_round_trips_through_store(tmp_path):
    store = rot.JsonStateStore(tmp_path / "state")
    world = rot.make_world({"store": store})
    world.set_video(position_s=128.25, duration_s=300.0, playing=True,
                    fullscreen=True, volume=0.6)
    record = world.snapshot_playback()
    assert record["checksum"]
    reopened = rot.make_world({"store": rot.JsonStateStore(tmp_path / "state")})
    outcome = reopened.restore_playback()
    assert outcome["restored"] is True
    assert reopened.video["position_s"] == pytest.approx(128.25)
    assert reopened.video["fullscreen"] is True
    assert reopened.video["volume"] == pytest.approx(0.6)


def test_clamp_position_never_out_of_range():
    assert rot.clamp_position(999, 60) == 60.0
    assert rot.clamp_position(-5, 60) == 0.0
    assert rot.clamp_position(30, 60) == 30.0
    assert rot.clamp_position("bad", 60) == 0.0


def test_playback_entry_accepts_world_and_keeps_state_across_rotation():
    world = rot.make_world()
    r = rot.rot_playback_keep(world)
    assert r["after"]["position_s"] == pytest.approx(73.5)
    assert world.orientation == rot.LANDSCAPE
    assert world.video["fullscreen"] is True


# ---------------------------------------------------------------------------
# 2. 表单按输入暂存
# ---------------------------------------------------------------------------


def test_form_stash_restores_every_field_focus_caret_versions():
    r = rot.rot_form_stash(1)
    assert r["all_requirements_met"] is True
    assert r["values_restored"] and r["focus_restored"]
    assert r["selection_restored"] and r["versions_restored"]
    assert r["chars_preserved"]
    assert r["after"]["values"] == r["before"]["values"]
    assert r["after"]["focus"] == "remark"
    assert r["after"]["selection"]["remark"] == [10, 10]
    assert r["after"]["chars"] == 28
    # 逐字输入 + 每次输入即时暂存（3 个非焦点字段 + 1 次置空 + 10 个字符）。
    assert r["input_events"] == 14
    assert r["stash_writes"] >= r["input_events"]
    assert r["stash_write_per_input"] is True
    # 旧实现重建后只剩空默认值。
    assert r["legacy_loses_inputs"] is True
    assert r["legacy"]["chars"] == 0
    assert r["legacy"]["values"]["remark"] == ""


def test_form_stash_file_storage_round_trip(tmp_path):
    root = tmp_path / "form-state"
    world = rot.make_world({"store": rot.JsonStateStore(root)})
    world.record_input("remark", "不能丢的半段输入", caret=9)
    fresh = rot.make_world({"store": rot.JsonStateStore(root)})
    outcome = fresh.hydrate_form()
    assert outcome["restored"] is True
    assert fresh.draft["values"]["remark"] == "不能丢的半段输入"
    assert fresh.draft["focus"] == "remark"


def test_form_without_stash_is_empty_after_view_destroy():
    world = rot.make_world()
    world.record_input("remark", "临时内容")
    assert world.store.get(world.form_key()) is not None  # 输入即暂存
    cold = rot.make_world({"store": rot.MemoryStateStore()})
    cold.draft = cold.empty_form()
    outcome = cold.hydrate_form()
    assert outcome["restored"] is False
    assert cold.draft["values"]["remark"] == ""


def test_corrupt_form_file_is_quarantined_and_recovers_defaults(tmp_path):
    root = tmp_path / "corrupt"
    store = rot.JsonStateStore(root)
    key = "form::form.rotation-feedback"
    store.put(key, {"schema": rot.SCHEMA_VERSION, "kind": "form_stash",
                    "form_id": "form.rotation-feedback", "values": {"x": 1}})
    path = store._path(key)
    path.write_text("{broken json", encoding="utf-8")
    assert store.get(key) is None
    assert store.errors and store.errors[0]["code"] == "corrupt_state"
    assert Path(store.errors[0]["quarantined"]).exists()


# ---------------------------------------------------------------------------
# 3. 键盘按旋转抑制
# ---------------------------------------------------------------------------


def test_keyboard_suppression_planner_standard_timeline():
    events = rot.DEFAULT_KEYBOARD_EVENTS
    fixed = rot.simulate_keyboard_rotation(events, policy="suppress")
    naive = rot.simulate_keyboard_rotation(events, policy="naive")
    assert fixed["churn_pairs"] == 0
    assert fixed["keyboard_jumps"] == 0
    assert fixed["page_jumps"] == 0
    assert fixed["suppressed_transitions"] == 1
    assert fixed["atomic_layout_passes"] == 1
    assert fixed["controlled_restores"] == 1
    assert fixed["focus"] == "remark"
    assert naive["churn_pairs"] == 1
    assert naive["churn_transitions"] == 2
    assert naive["keyboard_jumps"] == 2
    assert naive["page_jumps"] == 2


def test_keyboard_planner_coalesces_rapid_double_churn():
    events = [
        {"type": "rotation_begin"},
        {"type": "keyboard_hide"}, {"type": "keyboard_show"},
        {"type": "keyboard_hide"}, {"type": "keyboard_show"},
        {"type": "orientation_settled"},
    ]
    naive = rot.simulate_keyboard_rotation(events, policy="naive")
    fixed = rot.simulate_keyboard_rotation(events, policy="suppress")
    assert naive["churn_pairs"] == 2
    assert naive["keyboard_jumps"] == 4
    assert fixed["churn_pairs"] == 0
    assert fixed["keyboard_jumps"] == 0
    # 抑制策略只在落定后做一次受控恢复（最后一个 show）。
    assert fixed["controlled_restores"] == 2  # 两个 show 都被记为受控恢复事件
    assert fixed["suppressed_transitions"] == 2


def test_keyboard_entry_report_and_world_state():
    r = rot.rot_keyboard_suppress(1)
    assert r["all_requirements_met"] is True
    assert r["churn_eliminated"] is True
    assert r["restore_once"] is True
    assert r["suppression_active"] is True
    assert r["fixed_page_jumps"] == 0
    assert r["legacy_page_jumps"] == 2
    assert r["page_jump_reduction"] == 2
    assert r["input_value_intact"] is True
    assert r["world_keyboard"]["churn_pairs"] == 0
    assert r["world_keyboard"]["restore_count"] == 1


def test_keyboard_without_events_is_quiet():
    plan = rot.simulate_keyboard_rotation([], policy="suppress")
    assert plan["page_jumps"] == 0 and plan["churn_pairs"] == 0


# ---------------------------------------------------------------------------
# 4. 安全区按方向重算
# ---------------------------------------------------------------------------


def test_safe_area_fixed_rows_always_clear_gesture_bar():
    r = rot.rot_safe_area(1)
    assert r["all_requirements_met"] is True
    assert r["fixed"]["all_clear"] is True
    assert r["fixed"]["recompute_count"] >= 3
    for row in r["fixed_rows"]:
        assert row["overlap_px"] == 0
        assert row["clearance_px"] > 0
    landscape = r["fixed"]["landscape"]
    assert landscape["insets"] == {"top": 0, "bottom": 21, "left": 44, "right": 44}
    assert landscape["button"] == {"x": 60, "y": 301, "width": 724, "height": 56}
    assert landscape["clearance_px"] == 12


def test_safe_area_legacy_landscape_button_covered():
    r = rot.rot_safe_area(1)
    assert r["legacy_button_covered"] is True
    assert r["legacy_landscape_overlap_px"] == 9
    assert r["coverage_removed"] is True
    legacy_l = next(row for row in r["legacy"]["rows"]
                    if row["orientation"] == "landscape")
    assert legacy_l["overlap_px"] == 9
    assert legacy_l["clearance_px"] == -9
    assert r["legacy"]["recompute_count"] == 1


def test_safe_area_geometry_with_custom_gesture_inset():
    viewport = {"width": 844, "height": 390}
    insets = {"top": 0, "bottom": 48, "left": 44, "right": 44}
    button = rot.place_bottom_action(viewport, insets)
    clearance = rot.gesture_clearance(button, viewport, 48)
    assert clearance["overlap_px"] == 0
    assert clearance["clearance_px"] == 12  # bottom_gap 默认 12
    # 旧逻辑把横屏 inset 当 0：同样的设计间距会压进手势区。
    naive_button = rot.place_bottom_action(viewport, rot.ZERO_INSETS)
    naive = rot.gesture_clearance(naive_button, viewport, 48)
    assert naive["overlap_px"] == 36  # 48 - 12


@pytest.mark.parametrize("profile,orientation,expected_bottom", [
    ("phone", "portrait", 34),
    ("phone", "landscape", 21),
    ("phone", "landscape_left", 21),
    ("tablet", "portrait", 24),
    ("tablet", "landscape_right", 20),
])
def test_safe_insets_follow_orientation(profile, orientation, expected_bottom):
    insets = rot.safe_insets_for(profile, orientation)
    assert insets["bottom"] == expected_bottom


# ---------------------------------------------------------------------------
# 5. 方向按锁定优先
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lock,physical,effective,enforced", [
    ("portrait", "landscape_left", "portrait", True),
    ("portrait", "landscape_right", "portrait", True),
    ("portrait", "portrait", "portrait", True),
    ("landscape", "portrait", "landscape", True),
    ("none", "landscape", "landscape", False),
    ("none", "portrait", "portrait", False),
    ("off", "landscape_left", "landscape", False),
])
def test_resolve_effective_orientation_lock_priority(lock, physical, effective,
                                                       enforced):
    out = rot.resolve_effective_orientation(lock, physical)
    assert out["effective"] == effective
    assert out["lock_enforced"] is enforced


def test_lock_entry_keeps_portrait__and_unlock_restores_sensor():
    r = rot.rot_lock_priority(1)
    assert r["all_requirements_met"] is True
    assert r["lock_takes_priority"] is True
    assert r["locked_orientation_always_portrait"] is True
    assert r["applied_rotations_while_locked"] == 0
    assert r["sensor_departures_blocked"] == 3
    assert all(row["effective"] == "portrait"
               for row in r["fixed"]["simulation"]["rows"])
    assert r["fixed"]["unlock_restores_sensor"] is True
    assert r["fixed"]["after_unlock"]["rotated"] is True
    # 旧实现不读锁：序列 L,L,P,L 从竖屏出发产生 3 次方向切换。
    assert r["legacy_applied_rotations"] == 3
    assert r["legacy_page_follows_device"] is True


def test_world_lock_blocks_sensor_and_unlock_allows():
    world = rot.make_world({"lock": "portrait"})
    world.force_orientation("portrait")
    blocked = world.on_device_orientation("landscape_left")
    assert blocked["rotated"] is False and blocked["blocked"] is True
    assert world.orientation == "portrait" and world.viewport["width"] == 390
    world.set_lock("none")
    allowed = world.on_device_orientation("landscape_left")
    assert allowed["rotated"] is True
    assert world.orientation == "landscape"
    assert world.viewport["width"] == 844


def test_invalid_lock_mode_rejected():
    with pytest.raises(rot.RotationError) as exc:
        rot.normalize_lock("sideways-lock")
    assert exc.value.code == "invalid_lock_mode"
    r = rot.fallback_rotation(1)
    case = next(c for c in r["cases"] if c["case"] == "invalid_lock_mode")
    assert case["safe"] is True and case["lock"] == "none"


# ---------------------------------------------------------------------------
# 6. 布局按尺寸变更
# ---------------------------------------------------------------------------


def test_layout_resize_sequence_all_fit_and_responsive():
    r = rot.rot_layout_resize(1)
    assert r["all_requirements_met"] is True
    assert r["layout_responds_to_size"] is True
    assert r["resize_events_handled"] == 5
    assert r["modes"] == ["compact", "landscape_split", "medium", "compact", "wide"]
    assert r["mode_changes"] == 4
    assert r["fixed"]["max_overflow_pixels"] == 0
    assert r["fixed"]["distinct_modes"] == [
        "compact", "landscape_split", "medium", "wide"]
    for row in r["sequence"]:
        assert row["fits"] is True
        assert row["overflow_pixels"] == 0


def test_layout_legacy_frozen_layout_overflows_landscape():
    r = rot.rot_layout_resize(1)
    assert r["legacy_layout_overflows_on_rotation"] is True
    assert r["legacy"]["landscape_overflow_pixels"] == 434
    assert r["legacy"]["mode_changes"] == 0
    assert r["legacy"]["responsive"] is False
    assert r["legacy"]["frozen_mode"] == "compact"


@pytest.mark.parametrize("width,height,profile,mode,columns", [
    (390, 844, "phone", "compact", 1),
    (844, 390, "phone", "landscape_split", 2),
    (768, 1024, "tablet", "medium", 2),
    (500, 700, "phone", "compact", 1),
    (1280, 800, "desktop", "wide", 2),
])
def test_compute_layout_geometry_invariants(width, height, profile, mode, columns):
    insets = rot.safe_insets_for(profile, "landscape" if width >= height else "portrait")
    layout = rot.compute_layout(width, height, insets, field_count=4)
    assert layout["mode"] == mode
    assert layout["columns"] == columns
    assert layout["fits"] is True
    assert layout["overflow_pixels"] == 0
    # 视频矩形保持 16:9（取整误差 1px）。
    video = layout["video"]
    assert abs(video["width"] / video["height"] - 16 / 9) < 0.02
    # 按钮完全在视口内。
    btn = layout["button"]
    assert btn["x"] >= 0 and btn["y"] >= 0
    assert btn["x"] + btn["width"] <= width
    assert btn["y"] + btn["height"] <= height


def test_apply_size_recomputes_safe_area_and_layout():
    world = rot.make_world()
    first = world.apply_size(390, 844, profile="phone")
    assert first["mode"] == "compact"
    second = world.apply_size(844, 390, profile="phone")
    assert second["mode"] == "landscape_split"
    assert world.safe_insets["left"] == 44
    assert world.metrics["size_changes"] == 2


# ---------------------------------------------------------------------------
# 生命周期入口
# ---------------------------------------------------------------------------


def test_load_restores_prior_session(tmp_path):
    root = tmp_path / "load"
    store = rot.JsonStateStore(root)
    world = rot.make_world({"store": store})
    rot._seed_form(world)
    rot._seed_video(world)
    reloaded = rot.make_world({"store": rot.JsonStateStore(root)})
    r = rot.load_rotation(reloaded)
    assert r["ok"] is True
    assert r["form_restored"] is True
    assert r["playback_restored"] is True
    assert r["form_values"]["remark"] == "横屏看片时进度别丢，"
    assert r["playback"]["position_s"] == pytest.approx(73.5)
    assert r["playback"]["fullscreen"] is True


def test_load_demo_simulates_prior_session():
    r = rot.load_rotation(1)
    assert r["simulated_prior_session"] is True
    assert r["form_restored"] and r["playback_restored"]
    assert r["form_values"]["name"] == "林晓"


def test_build_lists_six_capabilities():
    r = rot.build_rotation(1)
    assert r["ok"] is True
    assert r["capabilities"] == rot.FIX_SLUGS
    assert r["schema"] == rot.SCHEMA_VERSION
    assert r["view"]["layout"]["mode"] in {
        "compact", "landscape_split", "medium", "wide"}


def test_render_view_model_is_complete():
    r = rot.render_rotation(1)
    for key in ("viewport", "safe_area", "layout", "video", "form", "keyboard",
                "orientation", "lock"):
        assert key in r
    assert r["video"]["position_s"] == pytest.approx(73.5)
    assert len(r["form"]["fields"]) == 4
    assert all("value" in f and "version" in f for f in r["form"]["fields"])
    assert r["safe_area"]["bottom_button"]["height"] == 56
    json.dumps(r, ensure_ascii=False)


def test_validate_accepts_demo_and_rejects_bad_configs():
    assert rot.validate_rotation(1)["valid"] is True
    bad_ori = rot.validate_rotation({"orientation": "diagonal"})
    assert bad_ori["valid"] is False
    assert any(e["code"] == "orientation_valid" for e in bad_ori["errors"])
    bad_lock = rot.validate_rotation({"lock": "sideways"})
    assert bad_lock["valid"] is False
    assert any(e["code"] == "lock_mode_valid" for e in bad_lock["errors"])
    bad_pos = rot.validate_rotation(
        {"video": {"position_s": 500, "duration_s": 10}})
    assert bad_pos["valid"] is False
    assert any(e["code"] == "position_in_range" for e in bad_pos["errors"])
    bad_fields = rot.validate_rotation({"form": {"fields": []}})
    assert bad_fields["valid"] is False
    with pytest.raises(rot.RotationError):
        rot.validate_rotation({"orientation": "diagonal"}, strict=True)


def test_metrics_reports_all_six_requirements():
    r = rot.metrics_rotation(1)
    assert r["all_requirements_met"] is True
    assert all(r["checks"].values())
    assert r["fixed"]["playback_jump_s"] == 0.0
    assert r["fixed"]["keyboard_page_jumps"] == 0
    assert r["fixed"]["safe_landscape_overlap_px"] == 0
    assert r["fixed"]["lock_applied_rotations"] == 0
    assert r["fixed"]["layout_max_overflow_px"] == 0
    # 旧实现的量化对照全部存在且为缺陷值。
    assert r["naive"]["playback_restarts_at"] == 0.0
    assert r["naive"]["keyboard_page_jumps"] == 2
    assert r["naive"]["safe_landscape_overlap_px"] == 9
    assert r["naive"]["lock_applied_rotations"] == 3
    assert r["naive"]["layout_landscape_overflow_px"] > 0


def test_audit_runs_six_stages_on_one_world_with_monotonic_events():
    world = rot.make_world()
    r = rot.audit_rotation(world)
    assert r["all_stages_ran"] is True
    assert r["all_requirements_met"] is True
    assert [s["stage"] for s in r["stages"]] == [
        "playback_keep", "form_stash", "keyboard_suppress", "safe_area",
        "lock_priority", "layout_resize"]
    seqs = [e["seq"] for e in r["events"]]
    assert seqs == list(range(1, len(seqs) + 1))
    assert r["monotonic"] is True
    assert r["event_count"] > 50


def test_fallback_covers_all_safety_cases():
    r = rot.fallback_rotation(1)
    assert r["policy"] == "safe_defaults"
    assert r["all_safe"] is True
    assert r["all_recovered"] is True
    cases = {c["case"]: c for c in r["cases"]}
    assert {"missing_form_stash", "corrupt_form_stash", "invalid_orientation",
            "invalid_lock_mode", "position_out_of_range",
            "negative_safe_insets"} <= set(cases)
    assert cases["position_out_of_range"]["position_s"] == 300.0


def test_determinism_repeats_identically():
    a = rot.determinism_rotation(1)
    b = rot.determinism_rotation(1)
    assert a["deterministic"] is True
    assert a["fingerprint"] == b["fingerprint"]
    assert a["operation_count"] == 12


def test_replay_default_script_matches():
    r = rot.replay_rotation(1)
    assert r["fingerprint_match"] is True
    assert r["events_replayed"] == 12


def test_replay_world_journal_matches_canonical():
    world = rot.make_world()
    rot.rot_form_stash(world)
    rot.rot_playback_keep(world)
    r = rot.replay_rotation(world)
    assert r["fingerprint_match"] is True
    assert r["events_replayed"] >= 5


def test_replay_accepts_explicit_operation_list():
    script = [
        {"op": "input", "field": "remark", "value": "重放内容", "caret": 4},
        {"op": "stash_form"},
        {"op": "rotate", "orientation": "landscape"},
    ]
    r = rot.replay_rotation(script)
    assert r["fingerprint_match"] is True
    assert r["events_replayed"] == 3
