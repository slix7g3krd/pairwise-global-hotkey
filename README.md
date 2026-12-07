# pairwise-global-hotkey

## 领域

应用开发

## 主题

全局快捷键注册与冲突

## 说明

注册按提示、输入态按屏蔽、修改按注销、后台按全局、触发按去重。

## 目录

- `desktop/__init__.py`
- `desktop/hotkey.py`：15 个对外函数 + `Hotkey` / `HotkeyBackend` / `HotkeyManager` 领域模型
- `tests/test_hotkey.py`：15 个参数化契约用例
- `tests/test_hotkey_behavior.py`：六类缺陷的端到端行为用例 + 配套能力用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 问题与修复

| 用户可感知的问题 | 修复入口 | 行为 |
| --- | --- | --- |
| 快捷键被输入法占用，按下没反应 | `hky_register_notice` / `HotkeyManager.register` | 注册失败返回结构化原因、明确占用方的错误提示，以及未被占用的兜底推荐 |
| 输入框打字时触发全局功能、输入被吞 | `hky_input_mute` | 输入框聚焦时屏蔽全局触发，按键 `pass_through=True` 透传给输入框，`swallow=False` |
| 快捷键与其他应用冲突却没有提示 | `hky_conflict_detect` | 检测 OS/输入法占用与应用内重复注册，明确占用方 |
| 改键后旧热键仍然生效，两个都能触发 | `hky_unregister_old` / `change_hotkey` | 先注销旧键再注册新键；旧键触发被 `release_check` 拦截；新键失败自动回滚 |
| 最小化到托盘后快捷键失效 | `hky_background_register` | 注册关系挂在 OS 后端（与窗口生命周期无关），托盘态可重新断言全局注册 |
| 同一次按键重复触发 | `hky_dedupe` | 0.5s 防抖窗口内的重复触发折叠为一次，只放行首次；不同热键各自计时 |

其余函数：`load_hotkey`（配置加载与默认回退）、`build_hotkey` / `render_hotkey` /
`validate_hotkey`（热键构建、渲染、校验）、`metrics_hotkey`（指标）、
`audit_hotkey`（审计事件流）、`fallback_hotkey`（兜底推荐）、
`determinism_hotkey`（跨进程稳定指纹）、`replay_hotkey`（事件重放重建状态）。

## 运行

```bash
python -m pytest -q
```

当前状态：32 个用例全部通过。
