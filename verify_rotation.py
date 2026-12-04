"""pairwise-rotation-state 六项修复的独立行为自检（纯标准库，不依赖 pytest）。

运行：
    python3 verify_rotation.py
    python3 -I verify_rotation.py

按题面六条修复方针逐条验证返回结构与关键不变量，并与旧缺陷路径的
对照证据核对；另外覆盖脏输入健壮性、文件暂存往返与确定性 / 重放。
"""

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

import mobile.rotation as rot  # noqa: E402

ok = True
checks_run = 0


def check(name, cond, detail=""):
    global ok, checks_run
    checks_run += 1
    if not cond:
        ok = False
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}".rstrip())


# ---------------------------------------------------------------- 0. 契约
for name in rot.ENTRY_POINTS:
    r = getattr(rot, name)(1)
    check(f"{name}(1) 返回 ok 字典且可 JSON 序列化",
          isinstance(r, dict) and r.get("ok") is True,
          str(r.get("failed_checks", "")))
    json.dumps(r, ensure_ascii=False)

DIRTY = [None, "not json", '{"x":1}', [1, 2], object(), 3.5, True]
for name in rot.ENTRY_POINTS:
    for payload in DIRTY:
        try:
            r = getattr(rot, name)(payload)
            good = isinstance(r, dict) and r.get("ok") is True
            json.dumps(r, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            good = False
            r = f"{type(exc).__name__}: {exc}"
        check(f"{name} 脏输入 {type(payload).__name__} 不崩溃", good, str(r)[:80])

check("六个修复入口顺序与题面一致", rot.FIX_SLUGS == [
    "rot_playback_keep", "rot_form_stash", "rot_keyboard_suppress",
    "rot_safe_area", "rot_lock_priority", "rot_layout_resize"])
source = (REPO / "mobile" / "rotation.py").read_text(encoding="utf-8")
check("模块无 NotImplementedError/TODO 残留",
      "NotImplementedError" not in source and "TODO" not in source)

# ---------------------------------------------------------------- 1. 播放
pb = rot.rot_playback_keep(1)
check("播放: 位置保持 73.5s", pb["state_kept"]
      and abs(pb["after"]["position_s"] - 73.5) < 1e-9,
      str(pb["after"]["position_s"]))
check("播放: 播放态与全屏态保持", pb["playing_kept"] and pb["fullscreen_kept"]
      and pb["after"]["fullscreen"] is True)
check("播放: 固定路径零跳转", pb["observed_progress_jump_s"] == 0.0)
check("播放: 旧实现回到片头且退出全屏",
      pb["legacy"]["position_s"] == 0.0 and pb["legacy"]["fullscreen"] is False
      and pb["legacy"]["progress_lost_s"] == 73.5)
check("播放: 快照跨实例往返", pb["store_roundtrip"]["restored"]
      and pb["store_roundtrip"]["progress_matches"]
      and pb["store_roundtrip"]["fullscreen"] is True)
with tempfile.TemporaryDirectory() as tmp:
    store = rot.JsonStateStore(Path(tmp) / "v")
    w = rot.make_world({"store": store})
    w.set_video(position_s=200.0, duration_s=240.0, fullscreen=True)
    w.snapshot_playback()
    w2 = rot.make_world({"store": rot.JsonStateStore(Path(tmp) / "v")})
    check("播放: 文件快照往返 200s/全屏",
          w2.restore_playback()["restored"]
          and abs(w2.video["position_s"] - 200.0) < 1e-9
          and w2.video["fullscreen"] is True)
check("播放: 位置夹取", rot.clamp_position(999, 60) == 60.0
      and rot.clamp_position(-1, 60) == 0.0)

# ---------------------------------------------------------------- 2. 表单
form = rot.rot_form_stash(1)
check("表单: 四字段值逐字段恢复", form["values_restored"]
      and form["after"]["values"] == form["before"]["values"],
      str(form["after"]["values"]))
check("表单: 焦点/光标/版本恢复", form["focus_restored"]
      and form["selection_restored"] and form["versions_restored"]
      and form["after"]["focus"] == "remark"
      and form["after"]["selection"]["remark"] == [10, 10])
check("表单: 字符数守恒 28", form["chars_preserved"]
      and form["after"]["chars"] == 28, str(form["after"]["chars"]))
check("表单: 按输入暂存（写入数>=输入数）",
      form["stash_write_per_input"] and form["input_events"] == 14
      and form["stash_writes"] >= form["input_events"],
      f"events={form['input_events']} writes={form['stash_writes']}")
check("表单: 旧实现旋转后清空", form["legacy_loses_inputs"]
      and form["legacy"]["chars"] == 0)
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "f"
    w = rot.make_world({"store": rot.JsonStateStore(root)})
    w.record_input("remark", "半段输入不能丢", caret=7)
    w2 = rot.make_world({"store": rot.JsonStateStore(root)})
    out = w2.hydrate_form()
    check("表单: 文件暂存往返", out["restored"]
          and w2.draft["values"]["remark"] == "半段输入不能丢")

# ---------------------------------------------------------------- 3. 键盘
kb = rot.rot_keyboard_suppress(1)
check("键盘: 抑制后零抖动零键盘跳转",
      kb["fixed"]["churn_pairs"] == 0 and kb["fixed_page_jumps"] == 0
      and kb["fixed"]["suppressed_transitions"] == 1
      and kb["fixed"]["atomic_layout_passes"] == 1)
check("键盘: 落定后同一焦点受控恢复一次",
      kb["restore_once"] and kb["focus_preserved"]
      and kb["fixed"]["controlled_restores"] == 1)
check("键盘: 旧实现先收再弹跳两次",
      kb["legacy_page_jumps"] == 2 and kb["legacy_churn_pairs"] == 1
      and kb["legacy"]["hide_count"] == 1 and kb["legacy"]["show_count"] == 1)
check("键盘: 跳转减少两次且输入内容完好",
      kb["page_jump_reduction"] == 2 and kb["input_value_intact"]
      and kb["world_keyboard"]["churn_pairs"] == 0)
double_events = [{"type": "rotation_begin"}, {"type": "keyboard_hide"},
                {"type": "keyboard_show"}, {"type": "keyboard_hide"},
                {"type": "keyboard_show"}, {"type": "orientation_settled"}]
naive2 = rot.simulate_keyboard_rotation(double_events, policy="naive")
fixed2 = rot.simulate_keyboard_rotation(double_events, policy="suppress")
check("键盘: 连续两次抖动旧实现跳 4 次", naive2["keyboard_jumps"] == 4
      and naive2["churn_pairs"] == 2)
check("键盘: 抑制策略下连续抖动仍为 0 跳转", fixed2["keyboard_jumps"] == 0
      and fixed2["churn_pairs"] == 0)

# ---------------------------------------------------------------- 4. 安全区
safe = rot.rot_safe_area(1)
check("安全区: 固定路径三方向全部无覆盖且有净空",
      safe["fixed"]["all_clear"] and all(r["overlap_px"] == 0
                                         and r["clearance_px"] > 0
                                         for r in safe["fixed_rows"]))
land = safe["fixed"]["landscape"]
check("安全区: 横屏 inset 按方向重算（底21/左右44）",
      land["insets"] == {"top": 0, "bottom": 21, "left": 44, "right": 44}
      and land["button"] == {"x": 60, "y": 301, "width": 724, "height": 56}
      and land["clearance_px"] == 12)
check("安全区: 重算次数>=3", safe["fixed"]["recompute_count"] >= 3)
check("安全区: 旧实现横屏按钮被手势条覆盖 9px",
      safe["legacy_button_covered"]
      and safe["legacy_landscape_overlap_px"] == 9
      and safe["coverage_removed"] and safe["legacy"]["recompute_count"] == 1)
custom_btn = rot.place_bottom_action(
    {"width": 844, "height": 390},
    {"top": 0, "bottom": 48, "left": 44, "right": 44})
custom_clr = rot.gesture_clearance(custom_btn, {"width": 844, "height": 390}, 48)
check("安全区: 自定义 48px 手势 inset 下仍有 12px 净空",
      custom_clr["overlap_px"] == 0 and custom_clr["clearance_px"] == 12)

# ---------------------------------------------------------------- 5. 锁定
lock = rot.rot_lock_priority(1)
check("锁定: 锁竖屏期间四个物理事件解析全为竖屏",
      lock["locked_orientation_always_portrait"]
      and all(r["effective"] == "portrait"
              for r in lock["fixed"]["simulation"]["rows"]))
check("锁定: 锁定期间零旋转、拦截 3 次离竖屏姿态",
      lock["applied_rotations_while_locked"] == 0
      and lock["sensor_departures_blocked"] == 3)
check("锁定: 解锁后横屏事件恢复旋转",
      lock["fixed"]["unlock_restores_sensor"]
      and lock["fixed"]["after_unlock"]["rotated"] is True)
check("锁定: 旧实现无视锁定跟随传感器转 3 次",
      lock["legacy_page_follows_device"]
      and lock["legacy_applied_rotations"] == 3)
for lk, phys, eff in [("portrait", "landscape_left", "portrait"),
                      ("portrait", "portrait", "portrait"),
                      ("landscape", "portrait", "landscape"),
                      ("none", "landscape_right", "landscape")]:
    out = rot.resolve_effective_orientation(lk, phys)
    check(f"锁定: resolve({lk},{phys})={eff}", out["effective"] == eff)
w = rot.make_world({"lock": "portrait"})
w.force_orientation("portrait")
blocked = w.on_device_orientation("landscape_left")
check("锁定: 世界事件被拦截且视口保持 390 宽",
      blocked["blocked"] is True and blocked["rotated"] is False
      and w.viewport["width"] == 390)
w.set_lock("none")
allowed = w.on_device_orientation("landscape_left")
check("锁定: 解锁后世界真正旋转到横屏", allowed["rotated"] is True
      and w.orientation == "landscape" and w.viewport["width"] == 844)

# ---------------------------------------------------------------- 6. 布局
layout = rot.rot_layout_resize(1)
check("布局: 五个尺寸全部 fits", layout["all_fit"]
      and layout["fixed"]["max_overflow_pixels"] == 0
      and layout["resize_events_handled"] == 5)
check("布局: 模式序列与变化次数",
      layout["modes"] == ["compact", "landscape_split", "medium", "compact", "wide"]
      and layout["mode_changes"] == 4, str(layout["modes"]))
check("布局: 旧冻结布局横屏溢出 434px",
      layout["legacy_layout_overflows_on_rotation"]
      and layout["legacy"]["landscape_overflow_pixels"] == 434
      and layout["legacy"]["mode_changes"] == 0
      and layout["legacy"]["responsive"] is False)
for item in rot.DEFAULT_SIZE_SEQUENCE:
    ins = rot.safe_insets_for(item["profile"],
                              "landscape" if item["width"] >= item["height"]
                              else "portrait")
    lay = rot.compute_layout(item["width"], item["height"], ins)
    check(f"布局: {item['label']} 几何无溢出且视频 16:9",
          lay["fits"] and abs(lay["video"]["width"] / lay["video"]["height"]
                              - 16 / 9) < 0.02)

# ---------------------------------------------------------------- 生命周期
metrics = rot.metrics_rotation(1)
check("metrics: 六项需求全部达成且对照量化齐全",
      metrics["all_requirements_met"] and all(metrics["checks"].values())
      and metrics["naive"]["keyboard_page_jumps"] == 2
      and metrics["naive"]["safe_landscape_overlap_px"] == 9)
audit = rot.audit_rotation(1)
check("audit: 六阶段全 ok / 需求全达成 / 序号单调",
      audit["all_stages_ran"] and audit["all_requirements_met"]
      and audit["monotonic"] and audit["event_count"] > 50)
fb = rot.fallback_rotation(1)
check("fallback: 六类降级全部安全", fb["all_safe"] and fb["all_recovered"]
      and fb["case_count"] == 6 and fb["policy"] == "safe_defaults")
val_ok = rot.validate_rotation(1)
val_bad = rot.validate_rotation({"orientation": "diagonal"})
check("validate: 演示配置通过 / 非法方向结构化拒绝",
      val_ok["valid"] is True and val_bad["valid"] is False
      and any(e["code"] == "orientation_valid" for e in val_bad["errors"]))
try:
    rot.validate_rotation({"lock": "weird"}, strict=True)
    strict_raises = False
except rot.RotationError:
    strict_raises = True
check("validate: strict 模式抛结构化 RotationError", strict_raises)
det_a = rot.determinism_rotation(1)
det_b = rot.determinism_rotation(1)
check("determinism: 双跑指纹一致", det_a["deterministic"]
      and det_a["fingerprint"] == det_b["fingerprint"])
rep = rot.replay_rotation(1)
check("replay: 内置脚本 12 步指纹匹配",
      rep["fingerprint_match"] and rep["events_replayed"] == 12)
world = rot.make_world()
rot.rot_form_stash(world)
rot.rot_playback_keep(world)
rep_w = rot.replay_rotation(world)
check("replay: 世界 journal 重放指纹匹配", rep_w["fingerprint_match"])
load = rot.load_rotation(1)
check("load: 模拟上次会话后冷启动水合成功",
      load["simulated_prior_session"] and load["form_restored"]
      and load["playback_restored"]
      and load["form_values"]["remark"] == "横屏看片时进度别丢，"
      and load["playback"]["position_s"] == 73.5
      and load["playback"]["fullscreen"] is True)
render = rot.render_rotation(1)
check("render: 视图模型含六大子系统",
      all(k in render for k in ("safe_area", "layout", "video", "form",
                                 "keyboard", "lock"))
      and len(render["form"]["fields"]) == 4)
build = rot.build_rotation(1)
check("build: 能力清单即六个修复入口", build["capabilities"] == rot.FIX_SLUGS)

print(f"\n{checks_run} checks, {'ALL PASS' if ok else 'FAILURES PRESENT'}")
sys.exit(0 if ok else 1)
