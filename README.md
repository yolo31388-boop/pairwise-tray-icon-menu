# pairwise-tray-icon-menu

## 领域

应用开发

## 主题

托盘图标与菜单

## 说明

图标按真实状态、位置按当前屏幕、实例按单例复用。

## 目录

- `desktop/__init__.py`
- `desktop/traymenu.py`：15 个入口全部实现；六个域入口对应六条修复纲领，
  九个生命周期入口（load / build / render / validate / metrics / audit /
  fallback / determinism / replay）串起端到端流水线
- `tests/test_traymenu.py`：15 个参数化契约用例（未改动）
- `tests/test_traymenu_behavior.py`：六项修复的行为回归（含 legacy 对照、
  自定义配置属性检验、CLI 子进程与 JSON 可序列化）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 实现与验证

`desktop/traymenu.py` 是纯标准库的确定性参考实现：文本度量、菜单排版、
WCAG 对比度、屏幕拓扑夹取、图标单例注册表、逆序资源拆除都在无头环境可跑。
每个入口既支持契约用法 `fn(1)`（返回 `ok=True` 的证据字典），也接受配置
dict 覆盖场景参数；任何意外都由 `safe_entry` 转成结构化结果，15 个入口永不抛出。

| 工单现象 | 修复纲领 | 入口 | 机制 |
| --- | --- | --- | --- |
| 最小化后图标变灰，应用其实还在跑 | 图标按真实状态 | `trm_real_state` | 状态取自进程事实（存活/显式暂停/错误/心跳/退出），窗口最小化不参与判定；旧实现按可见性把最小化当停止 |
| 菜单文字截断，「退出」只显示一半 | 菜单按可用宽度 | `trm_menu_width` | 宽度取最长标签实测值并夹取到可用宽度；放不下先换行、再压缩、最后滚动；旧实现写死 150 DIP / 40 DIP 行高，截断 2 项且「退出」只露一半 |
| 托盘恢复窗口跑到屏幕外 | 位置按当前屏幕 | `trm_screen_position` | 按当前拓扑选重叠最大的屏幕并夹取到工作区，超大窗口等比缩小；旧实现沿用断开显示器的绝对坐标，可见比例 0 |
| 深色主题下黑色图标看不见 | 图标按主题切换 | `trm_theme_icon` | 主题令牌 + WCAG 对比度 ≥ 4.5，缓存键含主题，切主题原地重绘；旧实现前景写死黑色且缓存键不含主题 |
| 最小化到托盘出现两个图标 | 实例按单例复用 | `trm_singleton` | 图标注册表按 `app_id` 单例复用，二次启动只转发激活不建图标；旧实现每次最小化新建、退出留孤儿 |
| 退出后图标/锁/任务残留 | 退出按资源释放 | `trm_exit_release` | 按启动逆序拆除，后台任务先停并等待再销毁窗口，死窗口回调丢弃，退出幂等；旧实现先毁窗口再停任务、泄漏三项资源 |

运行验证：

```bash
python3 -m pytest -q                  # 15 契约 + 88 行为用例，共 103 passed
python3 desktop/traymenu.py check     # 65 项六修复自检，退出码 0
python3 desktop/traymenu.py audit     # 10 阶段审计，violations 为空
python3 desktop/traymenu.py replay    # 回放 canonical 事件脚本，终态全部释放
python3 desktop/traymenu.py load      # 加载演示配置/事件计划
```
