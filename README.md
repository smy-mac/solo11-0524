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
| `rail spare` | 备轨 ID。`T0,a,k,length,observation`。初始料段为原备轨坐标上的半开区间 `[0,length)`，后续按装入实绩劈成余段。 |
| `turnout turnout` | 道岔 ID。`units,travel,state,baseline_ready,baseline_rail`。`travel` 为两尖轨行程数组，`state` 为 `A`、`B` 或 `unknown`，最后两项为具名期初就绪和既有可信钢轨的布尔声明。 |

实物期初 `cell`、`bin`、`run`、`turnout` 载荷都需要 `topology,rules,observation`，信封需要事实身份。`topology`、`rules`、`job` 为计划或登记命令。

## 执行载荷

### 道床

- `pass` 用作业 ID 和 `no,side,bin,h,force`。`exception_pass` 另外填写 `confirmed:true,unit,height,amount,verified_amount`。声明实耗与可核实借记之间的差额单独待对账。
- `pause`、`cancel`、`resume` 用作业 ID。异常恢复还需在 `resume` 载荷填 `review`。`reconcile` 用料仓 ID，填写 `pending`（待对账实作 ID）、`amount,observation,method`。`method` 为合成补料 `replenishment` 或库存重新核实 `verified_stock`。
- `survey` 用单元 ID，`points` 各项含 `unit,generation,heights`。平面结果保存在 `level_surveys`，逐点横差、逐对有符号坡度与相邻坡差附在结果中。完整有效轮允许更新工作高程，已借记砟量继续保留。

### 钢轨

- `cut` 用钢轨段 ID 和 `job,cut,units,unit,position,gap`。`exception_cut` 另需 `confirmed:true`。`cancel` 用释放作业 ID，已发生的开口保持。计划换料的切口在 `cut` 载荷另填 `replacement:true`，未报装入实绩前普通焊接一律受阻。
- `pull` 用钢轨段 ID 和 `cut,previous,no,delta,gap,temperature,device,peak,capability`。`previous` 指当前切口的最后实作。超力后用 `remeasure`，填写 `cut,previous,length,gap,observation`，再提交新合格实拉。
- `replace` 用钢轨段 ID 和 `cut,previous,spare,start,end,removed,length,remnants`。`spare` 为备轨或余段编号，`[start,end)` 是装入段在原备轨坐标上的半开区间，区间长度必须等于 `length`（装入段参考自由长度）；`removed` 是拆下段在参考温度下的自由长度；`remnants` 逐项给出劈开余段的 `id,start,end`，须与实际边界完全一致。备轨的 `T0,a,k` 必须与钢轨段相同。一次结清区间：占用料段转 `superseded`、装入区间以实绩号记为 `installed` 并追溯原轨坐标，余段当场按 `remnant_issued` 发出，钢轨段参考长度按 `L0-removed+length` 更新，切口须重新取得合格拉伸。同文重放返回原回执，不重复占料或调整长度。
- `stockin` 用备轨 ID 和 `spare,start,end` 报送独立余料入库实测。安装回执已结清的坐标再报入库返回 `spare_interval_unavailable`，不会生成第二份可用料；与既有区间均不相交的坐标才立为新料段。
- `weld` 用钢轨段 ID 和 `cut,previous,gap,completed,length`。`exception_weld` 另需 `confirmed:true`，闭口事实与待核质量分列。`review_weld` 另填 `observation`，引用当前焊接实绩。
- `lock` 用钢轨段 ID 和 `weld,temperature`，其中 `temperature` 为 `{id,source,device,temperature,capability,time}`。锁定前核对焊缝、开口状态、几何代次、中性温度和合成设备力。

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
- 钢轨预核包括 `cut_interlock`、`cut_state`、`remeasure_required`、`good_pull_required`、`replacement_required`、`replacement_not_planned`、`spare_interval_unavailable`、`weld_not_closed`、`weld_length_mismatch`、`weld_review_required`、`current_weld_required`、`temperature_not_current`、`neutral_limit`、`thermal_force_limit`。成功保留的异常可标 `exception_cut`、`peak_force_limit`、`exception_weld`。
- 道岔预核包括 `rail_unlocked`、`rail_unknown`、`base_not_ready`、`position_unknown`、`not_at_origin`、`active_conversion`、`conversion_not_active`、`conversion_state`、`validation_required`、`arrival_required`、`witness_time`。已保存的受阻原因可包含 `nonmonotone`、`thrust_limit`、`segment_energy_limit`、`total_energy_limit`、`gap_limit`、`witness_direction`、`witness_not_independent`。
