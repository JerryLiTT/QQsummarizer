# 群总结节奏：间隔 + 每日首次总结时间

## 背景

改造前每个群只有 `groups.summary_period_minutes`（分钟），周期按**本地零点对齐的固定网格**
计算（`00:00、00:00+N、00:00+2N…`），因此：

- 无法表达「每天几点发第一条总结」；
- 「每日第一条」只是零点那个周期的副产品；
- 全局 `default_summary_period` 仅在**新建群时抄一次**，改全局不影响已有群。

## 新语义

每个群使用两个参数：

- `summary_period_minutes` = N（分钟，1..1440）
- `daily_first_minutes` = T（当天 00:00 起的分钟数，0..1439，即「每日第一次总结时间」）

对每个**本地日**（`Settings.timezone`，默认 Asia/Shanghai）：

- 当天的总结发出时刻为 `T, T+N, T+2N, …`，**严格小于当天 24:00**（不会在半夜 0 点发总结，除非 T=0）；
- 每条总结的窗口是「上一次发出时刻 → 本次发出时刻」；
- 当天的**第一条**（时刻 T）覆盖的是**上一天最后一条发出时刻 → 当天 T**，所以夜间/傍晚的消息并入次日 T 那条，既不丢消息也不半夜打扰；
- 例：T=09:00、N=120 → 每天 09/11/13/15/17/19/21/23 各一条；23:00 → 次日 09:00 合并为次日第一条。

向后兼容：T=0 时与旧网格完全等价；旧群迁移后 `daily_first_minutes=0`，行为不变。

## 改动清单

| 文件 | 改动 |
| --- | --- |
| `app/core/timezone.py` | 新增 `hhmm_to_minutes` / `minutes_to_hhmm` / `day_boundaries` / `periods_for_day` / `window_for` / `windows_between`；旧的 `period_for` 等保留 |
| `app/scheduler/period_calculator.py` | `periods_to_enqueue()` 改为按「每日首次时间 + 间隔」计算窗口 |
| `app/summarization/summary_service.py` | 「上一次总结」上下文改用该群自己的 T |
| `app/database/models/group.py` | `Group.daily_first_minutes`（Integer，默认 0） |
| `app/database/migrations/versions/c4d5e6f7a8b9_add_group_daily_first_minutes.py` | 新增列 `daily_first_minutes INTEGER NOT NULL DEFAULT 0` |
| `app/services/config_service.py` | 新增全局配置 `default_daily_first_time`（字符串 `HH:MM`） |
| `app/web/forms.py` | 新增 `time_of_day()`（`HH:MM` → 分钟，中文错误提示） |
| `app/web/routes/groups.py` | 群列表/详情改用新窗口计算；群详情支持 `daily_first_time`；新建群抄全局默认；新增 `POST /groups/schedule/save`、`POST /groups/schedule`（一键应用到所有群） |
| `app/web/routes/settings.py` | 全局设置支持 `default_daily_first_time` 校验；表单缺省时保留已存值 |
| `app/web/templates/groups/detail.html` | 新增「每日第一次总结时间」time 输入；文案改为新语义 |
| `app/web/templates/groups/list.html` | 新增「全局总结节奏」卡片：保存全局设置 / 一键应用到所有群 |
| `app/web/templates/settings/index.html` | `default_daily_first_time` 用 time 输入框渲染 |
| `app/web/utils.py` | 新增 `minutes_time` 模板过滤器 |

## 新增路由

- `POST /groups/schedule/save` —— 保存全局「默认总结间隔」「默认每日第一次总结时间」（写 `system_config`）。
- `POST /groups/schedule` —— **一键应用到所有群**：把全局的间隔与首次时间覆盖到所有群（含已停用的群），写审计日志 `schedule_apply_all`。

## 测试

- `tests/unit/test_schedule_windows.py` —— 时间计算：边界序列、跨天窗口、夜间并入次日首条、T=0 与旧网格等价。
- `tests/integration/test_group_schedule.py` —— 一键应用到所有群、群详情表单时间校验（非法值拒绝并保持原值）。

全量：`237 passed`。

## 服务器运维注意（cloud 模式）

- 真正决定总结时间点的是 worker `/opt/qqsummarizer-lite`；面板调度器在 cloud 模式下不产任务。
- 规则协议新增可选键 `daily_first_minutes`（0..1439，= 每日第一次总结时间，分钟）。
- **控制 API 由 `snowluma-qr-viewer.service` 提供**（127.0.0.1:17789，进程里 import 了 `cloud_bridge`）：
  改了 `/opt/qqsummarizer-lite/*.py` 之后必须重启这个服务，否则它仍用旧代码校验规则，
  会把含新字段的规则拒掉并提示「需要提供开关、间隔和关注事项」。
  `qqsummarizer-lite.service` 是 timer 每分钟拉起的一次性任务，会自动读到新代码，不用重启。
- 一键重启：`sudo -n /usr/local/sbin/qqs-restart`（已包含面板、控制 API、worker 与 timer）。
