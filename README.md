# pairwise-rotation-state

## 领域

应用开发

## 主题

横竖屏旋转与状态保持

## 说明

播放按状态保持、键盘按旋转抑制、方向按锁定优先。

## 目录

- `mobile/__init__.py`
- `mobile/rotation.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_rotation.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
