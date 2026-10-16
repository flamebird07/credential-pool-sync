# 运行时状态显示修复说明

## 问题

凭证池表格曾出现：运行时配置仍指向的凭证记录被写成裸健康状态
（如"⛔ 限流"），丢失"使用中"标记，表格无法看出谁在使用该凭证；
迟到的主模型失败事件还会在切换发生后给旧记录重加标记。

## 最终行为

- `reconcile_agent_status`：健康结果为失败、但该凭证仍是运行时配置
  指向的路由时，保留本 agent 使用标记并叠加健康后缀
  （`🔄 <agent>使用中 ⛔ 限流`）。这只反映配置指向，不证明当前有请求
  或凭证健康。
- 切换成功后（sync 自动切换 / switch_next / mark_runtime_active），
  旧记录的使用中标记被剥除，健康后缀与其他 agent 的标记保留。
- `mark_runtime_failure`：判定与写入全程持有生产 workflow 锁，锁内
  重读配置与全表记录后按三元组精确定位；0 条或多条命中一律 fail
  closed。迟到失败（配置已切到新路由）只剥旧记录标记，绝不触碰
  新路由记录。仍为当前路由时用排他 helper：先剥其它记录的本 agent
  标记，再写目标，且只回写实际发生变化的记录——完全未变的行零写入。
- `status_remove`：剥除标记时保留健康后缀（无论是否仍有其他 agent）。

## 离线验证

`tests/test_runtime_failure_status.py`（全离线，网络入口 mock 且
被调用即失败，workflow 锁为记录型 mock，不触碰真实锁/飞书/上游）：

- reconcile / status_remove 语义（限流保留标记+后缀、他人标记与
  健康后缀保留、非活跃剥除）。
- mark_runtime_failure：锁路径为生产脚本同级锁；排他+后缀；迟到失败
  不触新路由；三元组 0/多条命中 fail closed 零写入；最小写入
  （只写目标与确实被剥标记的行，先剥后写目标）。
- sync 自动切换成功后旧记录标记被清、健康后缀保留。

注：`tests/test_sync_credential_pool.py` 中
`test_active_tier_stops_before_unneeded_balance_limited_tier`
为本修复之前即存在的基线失败，与本修复无关，未在本次处理。
