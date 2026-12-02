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

## 收班对账

临时供水班组交回签收联和封好退水桶时，联单上的预留号可能已无法辨认。`receive_reconciliation(batch, crew, orders, reservations, slips)` 接收一批仅属于同一班组、尚未结算且工单已完工的预留。每张 `Slip(id, kind, amount, candidates, barrel)` 记录独立联单号、`delivery`/`return` 类型、正整数水量和辨认出的候选预留号；退水联单还须有独立的封桶标识。每张联单必须整张归到一个候选预留，同一预留的原记录实交、退水加上本批归属不得超过预留量。

- 接收前会枚举整批的所有可成立归属。无解则整批拒收，原凭据、库存和结算结论不变；至少一种归属成立时才落账，已纳入的预留标记为对账中，旧的 `deliver`、`return_water` 入口会拒绝这些预留。
- `supplementary_evidence(batch, slip, candidates)` 用补交凭证缩小候选范围，只允许收窄且不能令整批失去归属，也不能推翻已确定的退水入库。
- `sign_in(batch, slip, reservation, crew)` 在退水桶的原水源和工作单确定后签收入库。本实现采用“等原工单确定”的入库策略：候选仍跨多笔预留时，`backup_available` 保持为零，新工单无法据此申请预留；补证使桶归到唯一预留后自动入库，再一次显式 `sign_in` 也不会重复增加库存。若改用“按确定水源立即签收”，桶会提前增加可用量，与这里的行为相反。
- `assign_slip` 与 `supplementary_evidence` 同为补证入口。`settle_event` 只有在某户所有仍成立的归属都得到相同的实交、退水合计时才签出确定数字，否则该行 `pending=True`、缺交为零。预留只有在所有归属下都已交代完水量时才核销。没有补录联单的旧流程保持原样。
