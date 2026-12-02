# 供水停复水作业

系统使用 Python 3.10 及以上版本的标准库。示范数据包含两座水源、两个压力分区、一条联络管和三类用户。示范流程由隔离、临时供水和复水三个班组参与。

```sh
python3 -B -m waterworks.demo
python3 -B -m unittest
```

## 供水评估

`waterworks.network.Network` 接收有向管段、水源和用户。用 `state(positions, cut_zones)` 建立状态，再用 `assess(state)` 查询每户在许可水源和管段容量约束下可取得的最大流量。结果按单户分别计算，可用于检查逐户最低供水量。容量、需求和库存统一使用业务方约定的整数供水单位。阀位 `True` 表示已核定开启，`False` 表示关闭，`None` 或缺失表示未知。未知阀位不计入可用路径。压力分区切断后，其所属管段不计入可用路径。

## 工单与现场作业

通过 `waterworks.operations.Operations(network, state, stocks)` 创建事件作业实例，或使用 `waterworks.demo.build_demo()` 从示范数据开始。实例在进程内保存工单、状态和验收记录。

- `submit` 登记阀门、分区及额外待验收管段。隔离控制覆盖的管段自动纳入验收范围。影响范围包含这些管段及其下游用户，即使用户仍可通过联络管取水。`approve`、`handoff` 和 `isolate` 都会检查与生效工单的范围冲突。`isolate` 由接单班组执行，并在提交阀位和分区变更前检查新增或加重的关键用户缺水。
- `reserve` 从许可备用水库存中扣留数量，`confirm` 将预留纳入隔离前的额度核对。`dispatch` 将已确认的预留交给指定班组，`deliver` 记录该班组的实交量，`return_water` 将未使用的量退回原库存。返工造成新增缺水时，累计需求需要相应的已确认预留。
- `reopen_valve`、`reconnect_zone` 恢复隔离控制，`observe_valve` 登记外部阀位实测或失联。每段分别使用 `verify_valve`、`flush`、`report_lab` 登记证据。复水状态要求管段进水端可从水源连通、管段可通水且证据完整。`invalidate` 撤销单段证据。`rework` 使用工单内覆盖该段的隔离控制重新隔离，并撤销此次隔离直接涉及的管段证据。其他管段依据现有证据和实际连通重新判定。可通过 `acceptance` 和 `reviews` 查看逐段原因和历史记录。
- `complete` 要求工单所有段已验收。`cancel` 用于还未生效的工单。`settle_event` 汇总每张工单每户的应交、实交、退水及待核对数量，并返回与工单和受影响用户关联的后续事项。未结水量可继续录入，再次结算会按当前记录更新结果。

## 限额复核留痕

默认实例不为复核留存设限：每次成功动作仍为各活动工单管段生成一条 `Review`，`reviews(order)` 逐条返回。重复上报相同阀位、相同证据时，记录数会随上报次数增长。

传入 `RetentionPolicy(limit, preference=...)` 即可改为按工单限额运行（`Operations(..., retention=...)` 或 `build_demo(retention=...)`）。限额实例不再保存逐条复核行，也不保留可重放的动作日志；实时 `acceptance`、`complete` 的判定与无限额实例完全一致。

- 每次成功动作结算时，若某管段的 `restored` 结论相对上一次结论发生翻转，就生成一份完整翻转凭据 `FlipCredential`，记录动作序号、动作、人员、撤下/恢复类别以及该段当时的验收结果和原因。首次验收通过不算翻转；阀位和三项证据均未变、仅因上游联络阀失联导致入口失去来水的撤下，以及联络阀重新核定后沿用有效证据的恢复，都会被捕获。化验在同一验收修订内由合格改不合格、再改回合格同样产生一对凭据。未通过业务校验的动作在结算前抛错，不生成留痕，也不推进动作序号（`action_sequence`）。
- 完整凭据按工单限额留存：一次撤下或一次恢复各占一份，管段当前状态另存在每段一份的定长摘要 `RetentionSummary` 中。相同阀位、相同证据的重复上报不产生凭据，历史占用不随次数增长。超出限额时按 `preference` 淘汰：`pair`（默认）优先保住最近一次撤下及其配对恢复；`withdrawal` 优先保住各次撤下通知。每段最近一次撤下始终优先保护；被淘汰的凭据只在摘要中留下计数与覆盖范围（`covered_from_sequence`/`covered_through_sequence`），不转藏到复核表。
- 交班查询（仅限额实例提供）：`flip_credentials(order, segment=None)` 按管段和动作序号核对留存的完整凭据；`retention_summary(order, segment)` 给出累计撤下/恢复次数、淘汰数、覆盖范围和当前状态，可据 `gap` 区分历史缺档，并用 `never_flipped` 区分从未翻转的管段；`lookup_flip(order, segment, sequence, kind=None)` 返回 `retained`（附完整凭据）、`unverifiable`（越过覆盖范围或凭据已淘汰）、`no-flip`（该段从未发生过所查类别）或 `never-flipped`；`same_cycle(order, segment, withdrawal_sequence, recovery_sequence)` 判定一次撤下与一次恢复是否属于同一轮撤下到恢复过程，凭据不全返回 `unverifiable`，事后验收通过或工单完工都不会用最终状态给缺档补证。
- `waterworks.demo.handoff_drill(retention)` 用示范网络执行交班演练：V1 保持关闭、诊所支管经联络阀 V4 验收通过；V4 报未知再核定开启产生第一轮撤下与恢复，化验不合格再合格产生第二轮；随后重复上报 V4 开启、重开 V1 并完成 `north-feed` 验收和 `complete`。`default_handoff_drill()` 使用两份凭据的默认 `pair` 留法。
