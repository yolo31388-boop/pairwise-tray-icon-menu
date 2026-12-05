# pairwise-tray-icon-menu

## 领域

应用开发

## 主题

托盘图标与菜单

## 说明

图标按真实状态、位置按当前屏幕、实例按单例复用。

## 目录

- `desktop/__init__.py`
- `desktop/traymenu.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_traymenu.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
