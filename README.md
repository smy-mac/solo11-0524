# 铁路道床、钢轨与道岔实绩簿

Python 3.11+、SQLite 和标准库。全库使用本地合成回执和虚构判据。账簿记录一次离散实作、具名量测和接班时的证据边界。

```sh
work=$(mktemp -d)
python3 -B -m track_ledger --help
python3 -B -m track_ledger --db "$work/line.sqlite" init
python3 -B -m track_ledger --db "$work/demo.sqlite" demo
python3 -B -m track_ledger --db "$work/demo.sqlite" audit
python3 -B -m track_ledger --db "$work/bed.sqlite" fixture bed-recovered
python3 -B -m unittest
```

`fixture` 接受 `bed-normal|denied|recovered`、`rail-normal|denied|recovered` 和 `turnout-normal|denied|recovered`。每个名字用一份新库。`demo` 在同一固定拓扑中用 `1/`、`2/`、`3/` 区分三案对象，各案包含无联动的对照单元。结果含全部正式请求和回执。全局 `--db` 位于子命令前。

## 提交、查询和回执

`bed`、`rail`、`turnout` 均接受 `register --input FILE`、`execute --input FILE`、`query ID [--seq N] [--entity TABLE]`。输入是 UTF-8 JSON。提交信封中的 `object` 是主业务对象，`key` 是请求键，`time` 是固定原点的秒，`expected` 的键为 `实体表/对象ID`，值为整数版本。首次建新对象时可省略该对象的零版本。已存在的受影响对象与依赖证据应给当前版本，可从查询的 `version` 和回执的 `versions` 读取。拓扑、规则和单元登记不可变。成功事实带 `fact_id` 和 `source`，两者同 payload 一起识别物理事实。观察来源需要填写有身份的本地标识。

下面的请求适用于已经启账、建好作业并写入示例版本的道床。`expected` 应按目标库现状替换。

```json
{
  "kind": "pass", "object": "work", "key": "shift-18", "time": 18,
  "expected": {"bed_jobs/work": 1, "sleeper_cells/u": 2, "ballast_bins/bin": 1},
  "fact_id": "pass-1", "source": "synthetic-bed",
  "payload": {"no": 1, "side": "left", "bin": "bin", "h": 8, "force": 50}
}
```

`--seq` 使用提交序号截断证据。`--entity` 可定位单笔实作，例如 `rail query weld --entity weld_receipts`。`rail query` 还可通过 `--temperature FILE` 传入 `id`、`source`、`device`、`temperature`、`capability`，历史查询同时要求观测 `time`。缺项显示为未知或 `null`，尤其是缺少当前温度时的合成施力。开口下各自的候选长度评估在 `open_candidates`。

长度、高程、行程为 mm，温度为 m°C，砟量为 mL，力为 N，功率为 W，时长为 s，能量为 J。输入量用 JSON 整数或有符号十进制字符串，绝对值至多 `10^12`，小数至多九位。正系数可用 `{"numerator":3,"denominator":2}`。量值以约分的整数 `numerator` 和正整数 `denominator` 输出。片段终点由信封 `time` 给出，和载荷的 `start` 构成 `[start,time)`。

| 状态 | 退出码 | 含义 |
| --- | --- | --- |
| `query`、`success`、`verified` | 0 | 查询、动作、审计成功 |
| `blocked` | 0 | 已保存事实和 `reasons`，业务受阻 |
| `denied` | 2 | 拒绝，带 `code`、`detail` |
| `database_error` | 3 | 数据库操作失败，未完成事务回滚 |
| `difference` | 4 | 审计发现差异，带表及证据标识 |

动作回执还包括 `seq`、`evidence_id`、`affected`、`versions`。请求键同文重放返回原回执，异文返回 `request_conflict`。已成功事实换键仍返回首次回执，异文返回 `fact_conflict`。`audit` 只读原库，重放时使用临时空库，再对比请求回执、证据、历史和各持久化投影。

## 登记载荷

同一条线路先登记 `topology` 和 `rules`，三个子系统的 `register` 均支持。初始化 `init` 只建立版本化数据库。

| `kind` | `object` 与 `payload` |
| --- | --- |
| `topology` | 版本名。`units` 每项含 `id,km,tracks`，可含 `prev,next`，相邻关系双向。`rails` 为钢轨 ID 到 `{单元ID:抬升系数}` 的映射，`turnouts` 为道岔 ID 到 `{units,bases}` 的映射。 |
| `rules` | 规则版本名。空对象使用合成默认值。可设置 `max_lift,force_min,force_max,cross,slope,slope_change,neutral_min,neutral_max,thrust,segment_energy,total_energy,gap`。 |
| `bed cell` | 单元 ID。`state` 为 `ready` 或 `unknown`，`heights` 为左右高程数组或 `null`。 |
| `bed bin` | 料仓 ID。`units,capacity,balance,state`，状态为 `available`。 |
| `bed job` | 作业 ID。`unit,l,w,f,target_no`。 |
| `rail run` | 钢轨段 ID。`units,L0,T0,a,k,length,state`，状态为 `continuous_locked`、`continuous` 或 `unknown`。 |
| `rail job` | 释放作业 ID。`run`。 |
| `rail shift` | 交班续办条件登记 ID（信封 object）。载荷含 `topology,rules,observation`、`zone=[低温,高温]`（本班可能用来锁定的温度闭区间，m°C，端点精确）、`capability`（保证可用的锁定设备能力，N）和 `tickets`：有限张拉伸工法票，每张为 `{id,gap_from,gap_to,delta:[增量下限,增量上限]}`，分别是要求的入程间隙、完成后的间隙和允许选择的有符号长度增量闭区间；票 ID 班内唯一，每张最多实用一次。实物登记同样需要信封 `fact_id` 与 `source`。 |
| `turnout turnout` | 道岔 ID。`units,travel,state,baseline_ready,baseline_rail`。`travel` 为两尖轨行程数组，`state` 为 `A`、`B` 或 `unknown`，最后两项为具名期初就绪和既有可信钢轨的布尔声明。 |

实物期初 `cell`、`bin`、`run`、`turnout` 载荷都需要 `topology,rules,observation`，信封需要事实身份。`topology`、`rules`、`job` 为计划或登记命令。

## 执行载荷

### 道床

- `pass` 用作业 ID 和 `no,side,bin,h,force`。`exception_pass` 另外填写 `confirmed:true,unit,height,amount,verified_amount`。声明实耗与可核实借记之间的差额单独待对账。
- `pause`、`cancel`、`resume` 用作业 ID。异常恢复还需在 `resume` 载荷填 `review`。`reconcile` 用料仓 ID，填写 `pending`（待对账实作 ID）、`amount,observation,method`。`method` 为合成补料 `replenishment` 或库存重新核实 `verified_stock`。
- `survey` 用单元 ID，`points` 各项含 `unit,generation,heights`。平面结果保存在 `level_surveys`，逐点横差、逐对有符号坡度与相邻坡差附在结果中。完整有效轮允许更新工作高程，已借记砟量继续保留。

### 钢轨

- `cut` 用钢轨段 ID 和 `job,cut,units,unit,position,gap`。`exception_cut` 另需 `confirmed:true`。`cancel` 用释放作业 ID，已发生的开口保持。
- `pull` 用钢轨段 ID 和 `cut,previous,no,delta,gap,temperature,device,peak,capability`。`previous` 指当前切口的最后实作。超力后用 `remeasure`，填写 `cut,previous,length,gap,observation`，再提交新合格实拉。已启用焊前续办核定的切口，`pull` 还须带 `ticket`（本次实际办理的工法票 ID）：入口按当前实位、已用票、实际报送的增量与结束间隙核对它是否正是获准路线上下一张可办的票，并保证这一遍之后沿同一条路线仍走得到温区内的闭口终点；核对拒绝时不消耗票、不追加拉伸实绩。
- `certify`（焊前续办核定）用钢轨段 ID 作信封 object，载荷 `cert`（核定记录 ID）、`cut`、`plan`（`shift` 登记 ID）和可选 `policy`。只对一个钢轨段只有一个开口的普通作业受理。`policy` 取 `fast`（默认：先保最少实遍，再在同样遍数里取交班温区两端最小力限余量最大的长度）或 `margin`（先保最大的最小余量，再用最少遍数达到）。回执含 `reachable_union`（沿某条票链能到零间隙、且在整个 `zone` 闭区间内都通过原有中性温度与力限判断的长度并集，端点按分数精确语义，闭区间含端点）、`zone_lockable`、`first_steps`（从当前实位可签发的首步票及其增量范围）、`choices`（两种策略各自的遍数、目标长度、最小余量与路线）和 `issuance`（本次获准执行的路线，后续 `pull`/`weld` 只认这条路线）。没有可达闭口终点时返回 `no_issuable_method`，开口与已记实绩不变、不写核定行。
- `weld` 用钢轨段 ID 和 `cut,previous,gap,completed,length`。`exception_weld` 另需 `confirmed:true`，闭口事实与待核质量分列。`review_weld` 另填 `observation`，引用当前焊接实绩。存在有效核定时，焊接入口独立核对获准路线的票是否已按序报齐、当前实位与报送长度是否落在获准终点区间并仍覆盖整个交班温区；已有合格拉伸不等于核定完成，未走完路线的 `weld` 以 `continuation_route_open` 拒绝且不落焊接实绩。
- `lock` 用钢轨段 ID 和 `weld,temperature`，其中 `temperature` 为 `{id,source,device,temperature,capability,time}`。锁定前核对焊缝、开口状态、几何代次、中性温度和合成设备力。交班温区只用于 `certify` 焊前核定；焊后锁定仍凭当时具名测温走这套原判断，不因核定温区而改变。

#### 焊前续办核定

流程为：登记 `shift`（温区闭区间、保证能力、工法票）→ 从开口切口 `certify` 取得并集与获准路线 → 沿同一路线用带 `ticket` 的普通 `pull` 逐票实报（可在任意一步结束，但只有票链走到间隙 0 且终点覆盖整个温区才是可签发终点）→ 按实际终点普通 `weld` → 用焊后具名温度与能力 `lock`。核定是焊前规划与路线授权，不替代任何既有实作门槛；未登记 `shift` 或未 `certify` 的切、拉、焊、锁与原来完全一致。

合成验收账：参考自由长度 `L0=1000`、参考温度 `T0=20000`、膨胀系数 `a=1/1000`、刚度 `k=1000`、中性温度限值 `[19000,23000]`；本班温区 `[20900,21100]`、保证能力 `1100`；切口候选长度 `998`、间隙 `3`。三张票为快票 `3→0`、增量 `[2,2.25]`，慢票甲 `3→2`、`[1,1.25]`，慢票乙 `2→0`、`[1.75,2]`。核定并集恰为 `[1000,1000.25] ∪ [1000.75,1001.25]`（端点包含，`1000.5` 不可达）；默认 `fast` 签快票、目标 `1000.25`、温区两端最小余量 `250`、一遍；`margin` 签慢票两遍、目标 `1001`、最小余量 `1000`。若某票把间隙保持为 3，或固定增量只能到 `999`（无法覆盖温区），核定拒绝签发。

沿获准路线的拉伸若 `peak > capability`，仍按原受阻拉伸保存实际长度、间隙与回执（`reasons:['peak_force_limit']`），证书随即置 `blocked` 停止续办，原签发不复活。经原 `remeasure` 复尺后须重新 `certify` 从新实位核定；已实际出现在拉伸回执里的票不会再列入新路线，仍须走完新的合格拉伸才能焊。核定记录与班别可用 `rail query --id CERT --entity continuation_certs`、`rail query --id SHIFT --entity continuation_shifts` 查看；验收工况见 `test_preweld_continuation.py`（临时 SQLite，经 `apply`/`query` 入口与 `unittest` 运行）。

### 道岔

- `start` 用道岔 ID 和 `conversion,target`。`purpose` 默认为 `normal`，整改往返使用 `validation`。
- `segment` 和 `return_segment` 用道岔 ID 和 `conversion,generation,no,start,from,to,power,thrust`。`from`、`to` 都是双轨数组。`exception_stroke` 另需 `confirmed:true`，回退异常填 `returning:true`。
- `cancel`、`resume`、`begin_return` 用道岔 ID 和 `conversion`。`confirm_return` 再提供 `generation,positions,observation`。
- `rectify` 用道岔 ID 和 `generation,method,affects_bed`，方式为 `rod_replacement` 或 `base_move`。`observe` 用 `generation,positions,observation` 重新确认双轨实位。
- `witness` 用道岔 ID，填写 `generation,arrival,gaps,mechanical,contact`。`gaps` 是依两根尖轨顺序的两条独立观测，附各自 `gap`，锁和接点附各自 `direction`。四条观测都含 `id,source,time,generation,arrival`，机械锁和接点来源必须不同。

## 决策代码

- 输入或关系错误包括 `invalid_input`、`invalid_number`、`number_out_of_range`、`invalid_identity`、`invalid_relationship`、`duplicate_relationship`、`invalid_neighbor`、`unknown_object`、`unknown_action`、`unconfirmed_fact`、`physical_identity_conflict`、`duplicate_identity`。
- 并发、顺序与证据拒绝包括 `missing_version`、`stale_version`、`invalid_versions`、`time_conflict`、`stale_fact_reference`、`old_generation`、`future_observation`、`pass_sequence`、`pull_sequence`、`segment_sequence`。
- 道床预核包括 `open_cut`、`lift_limit`、`insufficient_ballast`、`unreconciled_ballast`、`unverified_ballast`、`height_unknown`、`job_not_active`、`base_not_ready`。已保存事实或观测可标 `force_limit`、`exception_pass`、`missing_point`、`conflicting_point`、`stale_or_unknown_point`、`cross`、`slope`、`slope_change`。
- 钢轨预核包括 `cut_interlock`、`cut_state`、`remeasure_required`、`good_pull_required`、`weld_not_closed`、`weld_length_mismatch`、`weld_review_required`、`current_weld_required`、`temperature_not_current`、`neutral_limit`、`thermal_force_limit`。成功保留的异常可标 `exception_cut`、`peak_force_limit`、`exception_weld`。
- 焊前续办核定包括 `invalid_pair`、`invalid_range`、`continuation_single_open`、`continuation_already_active`、`no_issuable_method`、`certified_route_required`、`continuation_not_active`、`continuation_ticket_mismatch`、`continuation_gap_mismatch`、`continuation_end_gap_mismatch`、`continuation_delta_out_of_range`、`continuation_route_complete`、`continuation_route_stranded`、`continuation_route_open`、`continuation_gap_open`、`continuation_endpoint_unauthorized`、`continuation_zone_failed`。
- 道岔预核包括 `rail_unlocked`、`rail_unknown`、`base_not_ready`、`position_unknown`、`not_at_origin`、`active_conversion`、`conversion_not_active`、`conversion_state`、`validation_required`、`arrival_required`、`witness_time`。已保存的受阻原因可包含 `nonmonotone`、`thrust_limit`、`segment_energy_limit`、`total_energy_limit`、`gap_limit`、`witness_direction`、`witness_not_independent`。
