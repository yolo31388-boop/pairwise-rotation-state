# pairwise-rotation-state

## 领域

应用开发

## 主题

横竖屏旋转与状态保持

## 说明

播放按状态保持、表单按输入暂存、键盘按旋转抑制、安全区按方向重算、
方向按锁定优先、布局按尺寸变更。

`mobile/rotation.py` 是一个纯标准库的确定性旋转协调仿真：设备旋转被建模为
一次“方向/尺寸变更 + 视图重建”的连续管线，题面的六类线上事故各对应一个
修复原语，每个入口都同时给出修复版证据与一套由有缺陷旧逻辑现算的对照值
（不是写死的通过断言）。所有演示数据固定，重复运行指纹一致。

| 线上症状 | 修复入口 | 关键机制 |
| --- | --- | --- |
| 横屏看视频进度回片头、全屏丢失 | `rot_playback_keep` | 播放会话（位置/时长/播放态/全屏/音量/清晰度）由协调器长期持有，旋转只走配置变更不新建播放器；旋转前写校验快照，旋转后按状态恢复，并可跨存储实例往返 |
| 竖屏表单填一半，旋转后内容清空 | `rot_form_stash` | 每次输入即把字段值、焦点、光标选区、字段版本以 `form_id` 为键写入可插拔暂存（内存 / 本地 JSON，原子替换 + 校验和 + 损坏隔离）；视图销毁后从暂存整体水合 |
| 旋转中键盘先收起再弹出、页面跳两次 | `rot_keyboard_suppress` | 旋转窗口内抑制 hide/show 抖动，键盘位移并入单次原子布局；落定后同一焦点最多受控恢复一次；纯函数 `simulate_keyboard_rotation(policy=...)` 可对比两种反应器 |
| 横屏底部按钮被手势条盖住 | `rot_safe_area` | 安全区按当前方向从设备画像重算（竖屏底部手势 inset；横屏底部手势条 + 左右挖孔 inset），按钮按 `safe-inset + 间距` 落位并对照物理手势区计算净空 |
| 锁定竖屏后旋转设备页面仍转 | `rot_lock_priority` | `resolve_effective_orientation(lock, physical)` 中锁定模式优先于传感器；锁竖屏时任意物理姿态都解析为竖屏且不触发旋转，解锁后传感器恢复 |
| 布局不随尺寸变更 | `rot_layout_resize` | 每次尺寸变化（旋转/分屏/窗口拉伸）按宽高与安全区重算 `landscape_split / compact / medium / wide` 模式、列数与全部矩形，并做四边溢出校验 |

九个生命周期入口：`load_rotation`（模拟上次会话落盘后冷启动水合）、
`build_rotation`（构建世界与六项能力清单）、`render_rotation`（包含方向锁、
视口、安全区、布局、视频、表单、键盘的视图模型）、`validate_rotation`
（方向/锁/时长/位置/音量/键盘高度/inset/字段/尺寸序列校验，`strict=True`
抛带错误码的 `RotationError`）、`metrics_rotation`（六项需求达成指标 +
修复版/旧实现量化对照）、`audit_rotation`（同一世界顺序跑六管线，追加式
事件序号单调审计）、`fallback_rotation`（缺暂存/损坏记录/非法方向/非法锁/
位置越界/负 inset 六类安全降级，策略 `safe_defaults`）、
`determinism_rotation`（同脚本双世界规范状态指纹一致）、
`replay_rotation`（操作日志 / 脚本重放并比对指纹）。

调用约定：15 个入口都接受仓库契约调用 `fn(1)`，返回带 `ok: True` 的富
字典且可 `json.dumps`；也接受配置字典或 `RotationWorld` 的有状态调用，
对 `None`、字符串、列表、任意对象等脏输入均不抛异常。辅助 API：
`make_world / create_world / reset_worlds`、`RotationWorld`、
`MemoryStateStore / JsonStateStore`、`compute_layout`、
`place_bottom_action`、`gesture_clearance`、`resolve_effective_orientation`、
`simulate_lock_sequence`、`simulate_keyboard_rotation`、
`safe_insets_for`、`clamp_position`、`canonical_state`、`run_self_checks`、
`ENTRY_POINTS`、`FIX_SLUGS`。

## 目录

- `mobile/__init__.py`
- `mobile/rotation.py`：核心模块（15 个入口全部实现，含 `python3 mobile/rotation.py` 自检）
- `tests/test_rotation.py`：15 个参数化契约用例（保持原样，未改动）
- `tests/test_rotation_fixes.py`：六项修复 + 生命周期 + 脏输入的行为回归（187 个用例）
- `verify_rotation.py`：不依赖 pytest 的独立行为自检（175 项检查，`python3 -I verify_rotation.py`）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q          # 202 passed（15 契约 + 187 行为/参数化）
python3 mobile/rotation.py   # 36 checks, ALL PASS，15/15 entries ok，退出码 0
python3 -I verify_rotation.py # 175 checks, ALL PASS，退出码 0
python3 -m compileall -q mobile
```

初始状态：15 个契约用例全部因 `NotImplementedError` 失败；实现后上述
命令全部通过。模块与测试只依赖 Python 标准库与已安装的 pytest。
