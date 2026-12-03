# 接入交换机端口 / 终端 MAC 定位（FastAPI + PySNMP SNMPv2c）

两位网管的入口：

1. **按 MAC 查端口**（报修单只写了终端 MAC 时用）：输入 MAC、选待查 VLAN，
   后端通过 **PySNMP** 读取 Q-BRIDGE-MIB 的 VLAN 归属（`dot1qVlanFdbId`）和
   MAC 学习记录（`dot1qTpFdbPort`），再用 BRIDGE-MIB 的 `dot1dBasePortIfIndex`
   把桥端口换成 `ifIndex`，最后读 IF-MIB `ifName` 显示设备端口名。
2. **端口盘点**：对齐 `ifName` 与 `ifOperStatus`，按 `ifIndex` 出全表。

MAC 定位的判定规则：

- **共用一张 FDB 的 VLAN 合在一起**：学习记录只到 FDB 级，页面注明
  「无法确认终端具体在哪个 VLAN」；
- **不同 FDB 各报各的口**：同一 MAC 在不同 FDB 里学到的桥端口分别列出；
- 三类情况分开提示：**没有学习记录**、**设备没应答（SNMP 超时）**、
  **桥端口对不上（没有对应 ifIndex）**；
- 查询**结束再读一次 VLAN 归属**：若待查 VLAN 在查询途中被改绑到另一张 FDB
  （样例可在**不重启**的情况下改绑），对受影响的 FDB 用定向 GET **重新核实**；
  核实不了就把该位置标为**无法定位**，其余已核实的位置照常显示；
- 页面显示**本次实际 SNMP 请求数**（含 GETBULK 翻页、tooBig 重发与复核 GET），
  可与样例代理计数交叉核对。

盘点（第二个功能）保留原有语义：

- 收到 `tooBig` 自动把 `max-repetitions` 减半，**每一列都从上次读到的游标继续翻页**；
- 只有两列全部读完、且轮次前后 `snmpEngineBoots` 不变，才用本轮结果更新盘点；
- 遇到**中途重启换表**、**超时**、或 **max-repetitions=1 仍收到 tooBig**，
  页面报出原因，**保留上一次成功盘点并标记为「过时」**；
- 页面显示**本轮请求数**（以及 tooBig 次数、各列缩尺路径、boots 变化）；
- 页面可调**样例回包大小上限**，并可勾选**模拟翻页时重启换表**、**模拟超时丢包**；
- `docker compose up --build` 一键启动网页与样例交换机。

---

## 1. 快速开始（Docker Compose，推荐交付方式）

```bash
cd /workspace
docker compose up --build        # 后台运行可加 -d
# 浏览器打开 http://localhost:8080
```

| 服务 | 容器内 | 宿主机映射 | 说明 |
|---|---|---|---|
| `web`（FastAPI + PySNMP） | tcp/8000 | **http://localhost:8080** | 盘点页与 API |
| `snmp-agent`（样例交换机） | udp/161 | udp/**16101** | SNMPv2c，community=`public`，可用宿主机 snmpwalk 排障 |
| `snmp-agent` 控制面 | tcp/9090 | http://**localhost:19090** | 调回包上限 / 武装故障 / 复位 |

数据卷 `switch-inventory-web-data` 挂载到 Web 容器 `/data`，持久化最近一次成功盘点快照。

Compose 起来后，也可以在宿主机直接跑端到端核验脚本（仅用 Python 标准库）：

```bash
python3 tests/verify_mac_locate.py --base-url http://localhost:8080 --control-url http://localhost:19090
# 预期：核验结果 PASS=26  FAIL=0（共用 FDB / 各报各口 / 无记录 / 没应答 / 端口对不上 /
#       中途改绑复核 / 复核失败 / 请求数 等 16 组断言）
python3 tests/verify_scenarios.py --base-url http://localhost:8080
# 预期：核验结果 PASS=28  FAIL=0（脚本会自动复位样例代理并跑完 A/B/C/D 四场景）
```

**MAC 定位试跑路径（页面左栏「按 MAC 查端口」）：**

1. 「刷新 VLAN」后下拉框出现 VLAN 100/110/120（FDB 1 共用）、VLAN 200（FDB 2）、
   VLAN 300（FDB 3）；
2. 输 `02:11:22:33:44:55`、选 VLAN 120 → 点「查询端口」：
   结果按 FDB 分组——FDB 1（VLAN 100/110/120 共用）报 `GigabitEthernet0/7`
   并注明无法确认具体 VLAN；FDB 2（其他 FDB）报 `GigabitEthernet0/15`，
   两类端口各报各的；「本次 SNMP 请求数」约 51（数百条无关学习记录全部翻读）；
3. 勾选「模拟查询途中改绑 VLAN（不重启）」再查 VLAN 120：
   横幅显示 `FDB 1 → FDB 2`，受影响位置注「复核」，两个 FDB 都重新核实后照常给出端口；
4. 再勾选「模拟复核时设备没应答」：原 FDB 1 位置标**无法定位**，
   FDB 2 已核实的位置（`GigabitEthernet0/15`）仍然显示，横幅为「部分无法定位」；
5. 输 `02:99:88:77:66:55` → 「没有学习记录」；
   `02:AA:BB:CC:DD:EE` → 「桥端口对不上」（桥端口 40 无 ifIndex）；
6. 取消勾选、把样例控制面开丢包（或在盘点页勾选超时模拟）再查询 → 「设备没应答」。

**盘点页试跑路径：**

1. 打开 http://localhost:8080 ，右上状态 pill 应为「样例交换机在线 · boots=1」；
2. 把「样例回包大小上限」改成 **200**，点「应用上限」（或直接点「开始盘点」，输入框的值会随盘点一起下发）；
   → 盘点成功，「本轮请求数」约 23、tooBig=3，`ifName` 列缩尺路径 `10→5→2`、`ifOperStatus` 列 `10→5`；
   表格 25 个 ifIndex，其中 `ifIndex 24` 状态为「未知」、`ifIndex 25` 端口名为「未知」（样例表故意保留的缺项）；
3. 勾选「模拟翻页时重启换表」（上限保持 1400），再点「开始盘点」；
   → 红色/琥珀色横幅报告 `snmpEngineBoots 由 1 变为 2`，页面保留上一轮 25 行快照并打上
   「当前展示：上次成功盘点（已过时）」标签；右侧代理状态可见 boots=2、表代际=1、端口表换成 16 行的
   `TenGigabitEthernet1/0/*`；
4. 把上限改成 **58** 再盘点 → 报「最小请求仍收到 tooBig」（缩尺路径 `10→5→2→1`），旧快照仍保留；
5. 勾选「模拟样例超时（丢包）」盘点 → 约 2 秒后报超时，旧快照仍保留；
6. 点左侧「恢复样例基线（复位）」可把代理恢复为 boots=1、25 行基线表、上限 1400。

---

## 2. 无 Docker 环境的本地直跑（本仓库实测方式）

本交付环境没有安装/运行 Docker（无 `docker` CLI、无 daemon），因此实测是用与容器
**完全相同的代码和启动命令**、以本机 Python 3.11 直接跑两个进程完成的；Compose YAML
已通过解析校验，两个 Dockerfile 的启动命令与本地直跑一致。

```bash
# 1) 安装依赖（或用 venv）
python3 -m pip install --user -r app/requirements.txt

# 2) 启动样例代理(udp/1161, 控制面 tcp/19090) + FastAPI(127.0.0.1:8000)
scripts/run_local.sh

# 3) 端到端核验（28 条断言，约 10 秒）
python3 tests/verify_scenarios.py --base-url http://127.0.0.1:8000

# 4) 停止
scripts/stop_local.sh
```

本地模式与 Compose 的差异仅在端口/地址：Web 经 `127.0.0.1:1161` 访问 SNMP、
经 `http://127.0.0.1:19090` 访问控制面，`SNMP_TIMEOUT=1.5`。

---

## 3. 目录结构

```
/workspace
├── docker-compose.yml              # 网页 + 样例交换机 一键编排（健康检查/数据卷/端口映射）
├── README.md                       # 本文件：功能、实测结果、遗留事项
├── app/                            # ===== FastAPI 网管盘点页 =====
│   ├── Dockerfile
│   ├── requirements.txt            # pysnmp 4.4.12 / pyasn1 0.5.1 / fastapi / uvicorn（与实测同版本）
│   ├── main.py                     # FastAPI：页面、/api/inventory/run、/api/locate、/api/vlans、状态保留、控制面代理
│   ├── snmp_poller.py              # PySNMP 客户端：GETBULK 翻页、tooBig 缩尺续读、boots 闸门、ifIndex 对齐
│   ├── mac_locator.py              # MAC 定位：Q-BRIDGE VLAN/FDB + BRIDGE-MIB 端口映射 + ifName + 改绑复核
│   └── static/index.html           # 页面（原生 JS，无构建步骤）：MAC 查询、定位结果、盘点控制、明细表、状态横幅
├── snmp-agent/                     # ===== 本地样例交换机 =====
│   ├── Dockerfile                  # python:3.11-slim，仅用标准库
│   └── sample_switch.py            # 手写 BER 的 SNMPv2c GET/GETBULK 代理 + HTTP 故障/改绑注入控制面
├── tests/
│   ├── verify_mac_locate.py        # MAC 定位 E2E（16 组、26 条断言，标准库 urllib）
│   ├── verify_scenarios.py         # 盘点四场景 E2E（28 条断言）
│   ├── jsdom_mac_locate_smoke.js   # 页面 DOM 冒烟（jsdom，真实点击 MAC 查询/改绑模拟）
│   └── results/                    # 实测日志（verify-mac-locate / verify-scenarios / jsdom-mac-locate）
└── scripts/
    ├── run_local.sh                # 无 Docker 时本地起两个进程并等待就绪
    └── stop_local.sh
```

---

## 4. 关键实现说明

### 4.0 MAC 定位（`app/mac_locator.py` + `POST /api/locate`）

1. **读 VLAN 归属**（查询开始）：GETBULK 翻 `dot1qVlanCurrentTable`
   的 `dot1qVlanFdbId`（`1.3.6.1.2.1.17.7.1.4.2.1.3.<timeMark>.<vlan>`），
   按每个 VLAN 取**最新 timeMark** 的那一行；待查 VLAN 不在表里直接报
   「待查 VLAN 不存在」；
2. **读 MAC 学习记录**：GETBULK 翻 `dot1qTpFdbTable` 的 `dot1qTpFdbPort`
   （索引 `dot1qFdbId + MAC 6 字节`），样例里有 423 条记录（其中 420 条无关），
   真实走分页；端口值 0 视为「未学习」；
3. **桥端口 -> ifIndex**：GETBULK 翻 `dot1dBasePortIfIndex`（BRIDGE-MIB）；
4. 只有 MAC 有命中时才再翻 `ifName`，避免无谓请求；
5. **查询结束再读一次 VLAN 归属**并对比：
   - 前后一致 -> 直接出结果；
   - 前后变化（样例的改绑是 **boots 不变**的信令，不是重启）-> 标记
     `rebind_detected=true`，对**受影响的两张 FDB**（改绑前/后）各发一个
     **定向 GET** `dot1qTpFdbPort.<fdb>.<MAC>` 复核：
     * GET 成功 -> 用复核到的端口重算 ifIndex/端口名，标注 `rechecked`；
     * GET 超时/无应答、或记录已消失 -> 该位置 `status=unverifiable`（无法定位）；
     * 未被波及的 FDB 行完全不重新查询，照常展示。
6. **分组**：按 FDB 输出 `groups[]`，`related_to_query` 标出待查 VLAN 当前使用的 FDB；
   同一 FDB 被多个 VLAN 共用时附 `vlans` 与「无法确认终端具体在哪个 VLAN」文案；
   FDB 不同则各自一条，各自桥端口/ifIndex/端口名。

**状态枚举**（页面横幅按此渲染）：

| status | 含义 |
|---|---|
| `located` | 已定位（可能同时有共用 FDB 说明） |
| `located_other_fdb` | 待查 VLAN 的 FDB 无记录，但其他 FDB 有记录（分 FDB 列出） |
| `partial_unverified` | 改绑后部分位置复核失败 -> 无法定位，其余照常显示 |
| `unlocated` | 改绑后所有命中位置都无法核实 |
| `no_record` | 没有学习记录 |
| `port_unmapped` | 桥端口对不上（无 ifIndex），不显示端口名 |
| `device_no_response` | 设备没应答（超时/通信错误） |
| `vlan_not_found` / `bad_mac` | 输入/VLAN 校验失败 |

**请求计数**：`RequestCounter` 按阶段计（`vlan_table_before` / `fdb_table` /
`port_map` / `ifname` / `vlan_table_after` / `recheck_get`），并汇总为页面上的
「本次 SNMP 请求数」。实测与样例代理 `snmp_requests_total` 增量一致（51=51）。

### 4.1 一轮盘点的状态机（`app/snmp_poller.py`）

### 4.1 一轮盘点的状态机（`app/snmp_poller.py`）

1. 建一个 `SnmpSession`（整轮复用一个 `SnmpEngine` 与 `UdpTransportTarget`，
   `timeout` 由 `SNMP_TIMEOUT` 配置、`retries=0`，保证每个请求只发一次、计数精确）；
2. `GET snmpEngineBoots.0` → `boots_start`（计入请求数）；
3. 翻 `ifName` 列、再翻 `ifOperStatus` 列（每列独立维护游标与 `max-repetitions`）；
4. 两列完成后再 `GET snmpEngineBoots.0` → `boots_end`；
5. `boots_end == boots_start` 才返回 `ok=True` 与对齐后的行；否则返回
   `error_kind="restart"`，整轮数据作废。

**请求计数**：每发出一个 SNMP 请求（两次 boots GET + 每个 GETBULK，包括 tooBig 后的
重发）都累加；失败的请求在发出前即计数。实测客户端计数与样例代理侧
`snmp_requests_total` 完全一致（场景 A 两边都是 23）。

> PySNMP 4.4 的 `hlapi.bulkCmd` 是「漫游生成器」：一个响应里的多个 varbind 会被拆成
> 多次 `yield`，继续 `next` 还会自动翻下一页。代码用 `maxCalls=1` 限定每个生成器只处理
> 一个网络响应并排空全部绑定，因此一次 `session.bulk()` 严格对应一个 GETBULK 请求，
> 游标、缩尺、计数全部可控。

### 4.2 tooBig 缩尺与断点续读

- 初始 `max-repetitions=10`（`SNMP_INITIAL_REPS` 可调）；
- 收到 `error-status=1 (tooBig)`：`reps = max(1, reps // 2)`（10→5→2→1），
  **游标 `cursor` 不变**，用缩小后的请求从上次成功读到的 OID 之后继续；
- `reps==1` 仍收到 tooBig → 抛 `toobig_min`，原因明确提示「回包上限过低，单个变量绑定
  都装不下」；
- 翻页终止条件：本页出现列前缀之外的 OID（GETBULK 一次取多个后继、越过列尾）、
  空绑定、或游标不推进（防御死循环，上限 2000 页）。

### 4.3 对齐与「未知」

以 OID 末段 `ifIndex` 为键取两列并集：样例基线表含 1..25 个索引，其中
`ifIndex 24` 只有 `ifName`（缺 `ifOperStatus`）、`ifIndex 25` 只有 `ifOperStatus`
（缺 `ifName`），用于真实走通「缺项标未知」。页面用灰色「未知」徽标渲染，
「异常/未知」过滤器可筛出 4 行（7/12 为 down、24/25 缺项）。

### 4.4 失败保留与过时标记（`app/main.py`）

- `Store.last_good` 只在 `result.ok` 时替换，并原子写入 `/data/inventory_snapshot.json`
  （本地为 `.runtime-data/inventory_snapshot.json`）；
- 任何失败（`restart` / `timeout` / `toobig_min` / `snmp_error` / 控制面不可达）
  都不动 `last_good`，最近一轮尝试写入 `last_run`；`GET /api/state` 据此返回
  `status = fresh | stale | empty`；
- 页面在 stale 时显示琥珀色横幅与「当前展示：上次成功盘点（已过时）」标签，表格继续
  展示旧快照，并注明旧快照时间与 run_id；
- 同一时刻只允许一轮盘点（`threading.Lock` 非阻塞获取，并发返回 409）；
- 每轮结束的 `finally`  best-effort 清理代理侧一次性故障武装/丢包，避免影响下一轮。

### 4.5 样例交换机与故障注入（`snmp-agent/sample_switch.py`）

MAC 定位数据（基线）：

- VLAN 100/110/120 -> FDB 1（共用）；VLAN 200 -> FDB 2；VLAN 300 -> FDB 3；
- MAC `02:11:22:33:44:55` 在 FDB 1 学到桥端口 7、在 FDB 2 学到桥端口 15 ->
  分别换成 `GigabitEthernet0/7` / `GigabitEthernet0/15`；
- MAC `02:AA:BB:CC:DD:EE` 在 FDB 1 学到桥端口 40（`dot1dBasePortIfIndex` 故意没有 40）；
- 另 420 条无关学习记录（FDB 1/2/3 各 140 条），其中含 3 条固定记录；
- `POST /control/arm-vlan-rebind {"vlan":120,"fdb":2,"on_bulk":6}`：
  第 6 个 GETBULK 到达时把 VLAN 120 改绑到 FDB 2，**boots 不变**（不是重启）；
- `POST /control/arm-recheck-drop {"fdb":1}`：丢弃一次该 FDB 的定向复核 GET，
  模拟「核实不了」；两项武装都会在每轮结束的 `/control/disarm` 清除。

盘点与故障注入（原有）：

纯 Python 标准库实现 BER/SNMPv2c（GET / GETBULK，含 GETNEXT 兜底），维护有序 OID 视图：

- 基线表：boots=1、generation=0、25 个 ifIndex（`GigabitEthernet0/1..24`，
  7/12 为 `down`；24 缺 oper、25 缺 name）；
- **回包上限** `max_response_bytes`（默认 1400，控制面可改 32..65535）：
  编码后的完整响应超长即回 `tooBig`（空 varbind），模拟交换机自身的回包大小限制；
- **重启换表武装** `POST /control/arm-restart {"on_bulk": 2}`：第 N 个 GETBULK
  到达时、构造回包之前执行 `boots += 1`、`generation += 1`、整表换成 16 行
  `TenGigabitEthernet1/0/*`（本页即来自新表，形成真实的跨代际混读）；
- **超时注入** `POST /control/fault {"mode":"blackhole","seconds":N}`：窗口期内
  丢弃所有 SNMP 报文并计数；
- `POST /control/reset` 恢复基线；`GET /control/state` 输出 boots/代际/计数/最近事件，
  页面左下「样例代理」卡片直接展示。

---

## 5. 实测结果（真实运行记录）

测试时间：2026-12-03；环境：Linux x86_64、Python 3.11.2、PySNMP 4.4.12、
FastAPI 0.165.1、Uvicorn 0.55.0。所有测试均经过 **浏览器同构的 HTTP API →
FastAPI → PySNMP → UDP 样例代理** 全链路。

### 5.1 MAC 定位 E2E：`tests/verify_mac_locate.py`（PASS=26 FAIL=0）

完整日志：[`tests/results/verify-mac-locate.log`](tests/results/verify-mac-locate.log)
（在停止/重启服务后的干净进程上跑，针对最终代码；同一套脚本在开发中也跑过多次）。

| 组 | 操作 | 实测结果 |
|---|---|---|
| **L1–L6 共用 FDB / 各报各口** | MAC `02:11:22:33:44:55`，VLAN 120 | 21ms~0.8s；FDB 1（VLAN 100/110/120 共用）报 `GigabitEthernet0/7`，文案含「无法确认终端具体在哪个 VLAN」；FDB 2（VLAN 200 独占）报 `GigabitEthernet0/15`，标「其他 FDB」。两组端口各自不同 |
| **L7–L9 请求数** | 同上 | 本次 **51 个请求**（GETBULK 50 / GET 0）；阶段明细 `vlan_table_before=1、fdb_table=43、port_map=3、ifname=3、vlan_table_after=1`；客户端 51 = 代理 `snmp_requests_total` 增量 51 |
| **L10 没有学习记录** | 陌生 MAC，VLAN 100 | `status=no_record`，文案「没有学习记录…（待查 VLAN 100 使用 FDB 1）」 |
| **L11 设备没应答** | 控制面 `blackhole` 6s 内查询 | `status=device_no_response`，文案「设备没应答：SNMP 超时…」，约 1 个超时周期返回 |
| **L12 桥端口对不上** | `02:AA:BB:CC:DD:EE`，VLAN 100 | `status=port_unmapped`；桥端口 40 无 ifIndex，不给端口名，注「桥端口对不上」 |
| **L13 中途改绑（复核成功）** | 武装 `VLAN 120 -> FDB 2 @ bulk #6` 后查 VLAN 120 | 代理 `vlan_rebind_count=1`、**boots 1→1（未重启）**；`rebind_detected=true`、`vlan_fdb_before=1`/`after=2`；新增 2 个 `recheck_get`；FDB 2 复核后报桥端口 15，FDB 1 复核后报桥端口 7，两条都标 `rechecked`；整体 `located` |
| **L14 复核无应答** | 同上 + `arm-recheck-drop fdb=1` | 代理 `recheck_dropped_total=1`；整体 `partial_unverified`；FDB 1 标 `unverifiable`（无法定位，注「复核请求未应答…」）；FDB 2 已核实的 `GigabitEthernet0/15` 照常显示 |
| **L15 待查 FDB 无记录、其他 FDB 有** | VLAN 300 | `status=located_other_fdb`，FDB 1 / FDB 2 各给端口 |
| **L16 输入校验** | MAC `NOT-A-MAC` | HTTP 422，`status=bad_mac`，文案「MAC 格式不正确…」 |

### 5.2 盘点四场景 E2E：`tests/verify_scenarios.py`

完整日志：[`tests/results/verify-scenarios.log`](tests/results/verify-scenarios.log)
（同一套脚本在开发过程中与最终代码上共跑 4 次，每次均 `PASS=28 FAIL=0`；
归档日志为最后一次、针对最终代码的运行）。最终一次关键数据：

| 场景 | 操作 | 结果 |
|---|---|---|
| **A 限长续读** | `cap_bytes=200` | ✅ 成功，耗时 0.50s；**本轮 23 个请求**（2 GET + 21 GETBULK），tooBig=3；ifName 15 个 GETBULK、2 次 tooBig、缩尺 `10→5→2`、读到 24 个名称；ifOper 6 个 GETBULK、1 次 tooBig、缩尺 `10→5`、读到 24 个状态；对齐 25 个 ifIndex；7/12=down；24 缺状态、25 缺名称均标未知；boots 1→1。客户端请求数与代理计数 **23=23** |
| **B 中途重启换表** | 先成功基线，再 `simulate_restart=true`（第 2 个 GETBULK 触发） | ✅ 正确失败：`error_kind=restart`，原因含 `snmpEngineBoots 由 1 变为 2`；本轮 6 请求、boots 1→2；代理侧确认 boots=2、generation=1、表规模 16、restart_count=1；`/api/state` 为 `stale`，保留的快照 run_id 与基线一致（25 行） |
| **C 最小请求仍 tooBig** | `cap_bytes=58` | ✅ 正确失败：`error_kind=toobig_min`；ifName 4 个 GETBULK **全部 tooBig**，缩尺路径 `10→5→2→1`；全轮 5 请求；旧快照仍保留且状态 stale |
| **D 超时** | `simulate_timeout=true`（代理丢包 8s，客户端 timeout=1.5s、retries=0） | ✅ 正确失败：`error_kind=timeout`，2.02s 返回；代理 `dropped_total=1`；旧快照保留 |

脚本断言覆盖 HTTP 状态、成功/失败语义、错误类别与文案、请求数下限、缩尺路径、
对齐数据正确性、缺项标记、stale 状态、保留快照 run_id、代理侧状态交叉核对，共 28 条。

### 5.3 页面交互 DOM 冒烟（jsdom 执行真实 `index.html` 脚本）

MAC 定位页面冒烟：`tests/jsdom_mac_locate_smoke.js`（jsdom 依赖装在 `/tmp`，不属于交付物）。
日志：[`tests/results/jsdom-mac-locate.log`](tests/results/jsdom-mac-locate.log)。
加载真实页面、`fetch` 代理到运行中的 FastAPI，真实点击「查询端口」、勾选改绑/复核丢包，
**24 项断言全部通过**：VLAN 下拉 5 项与「共用/独占」标注、共用 FDB 提示、
`GigabitEthernet0/7` 与 `/15` 各报各口、「其他 FDB」标注、`本次请求数=51`、
改绑横幅 `FDB 1 → FDB 2` + 复核说明 + 复选框自动取消、
复核失败时「部分无法定位」+ `GigabitEthernet0/15` 仍显示、
原有盘点页 25 行与请求数回归、空 MAC 弹窗提示。

盘点页面旧冒烟日志保留在
[`tests/results/jsdom-smoke.log`](tests/results/jsdom-smoke.log)（21 项断言全通过：
代理 pill 在线、25 行渲染、24/25 的「未知」徽标、cap=200 盘点后
`本轮请求数=23 / tooBig=3 / 缩尺路径 10→5、5→2`、重启横幅（stale + boots 1→2 + 保留提示）、
过滤器「异常/未知=4 行」「仅 up=22 行」）。两个页面的内嵌 JS 均经 `node --check` 校验。

### 5.4 交付前核对

- `python3 -m py_compile` 全部 Python 文件通过；`docker-compose.yml` YAML 解析通过，
  含 `snmp-agent`、`web` 两服务与 `web-data` 卷；
- 前端内嵌脚本 `node --check` 通过；
- MAC 定位 E2E 26/26、盘点 E2E 28/28（均在重启后的干净进程上复跑一次）；
- 页面 DOM 冒烟：MAC 定位 24/24、盘点 21/21（均针对最终页面/接口）；
- 改动核对：`git status` 显示新增 `app/mac_locator.py`、`tests/verify_mac_locate.py`、
  `tests/jsdom_mac_locate_smoke.js`，修改 `app/main.py`、`app/static/index.html`、
  `snmp-agent/sample_switch.py`、`app/Dockerfile`、`README.md`、`.gitignore`；
  `snmp_poller.py` / 盘点接口语义未改动（回归 28/28）；
- 另用一个指向不存在控制面（端口 19999）的临时 Web 实例验证装配失败路径：
  `POST /api/inventory/run` 返回 HTTP 502 与 `error_kind=control_unreachable` 的
  结构化 JSON（不会因错误响应包装产生 500）；
- 服务日志无 `Traceback`/清理失败；测试后已复位代理并跑过一次干净盘点（status=fresh）。

---

## 6. 遗留事项与已知限制

1. **本沙箱无 Docker**（无 `docker`/`dockerd`，且无 root/sudo 安装），因此没有在本机
   真正执行 `docker compose up --build`；Compose 与 Dockerfile 已做 YAML/语法核对，
   且容器内执行的命令（`python /app/sample_switch.py`、`uvicorn main:app`）与本地
   实测进程一致。**在有 Docker 的环境请先跑 `docker compose up --build` 做最终验收**，
   预期页面 `http://localhost:8080`、代理健康检查通过。
2. 样例交换机是**手写标准库 SNMPv2c 代理**而非 PySNMP agent——这是为了确定性地实现
   「回包字节上限→tooBig」「第 N 个 GETBULK 中途重启换表」「丢包超时」三类注入；
   管理端客户端严格使用 PySNMP。代理仅实现 GET/GETBULK（GETNEXT 兜底）与本场景 OID，
   不含完整 MIB、SET、Trap 与 SNMPv3。
3. 固定 community `public`、无认证加密，仅用于本地样例与教学/验收。
4. 盘点状态为单进程内存 + 单文件 JSON 快照；`uvicorn` 单 worker、进程内互斥锁，
   不适合多副本/多 worker 部署（如需可把锁与存储换成 Redis/DB）。
5. 超时与初始批大小可经环境变量 `SNMP_TIMEOUT`（Compose 默认 2.0s）、
   `SNMP_INITIAL_REPS`（默认 10）调整；真实交换机上建议按 MTU/名字长度调小初始 reps。
6. 重启/改绑/复核丢包都是**确定性夹具**（第 N 个 GETBULK 触发、按 FDB 丢一次 GET），
   不等同真实设备的时序；改绑夹具不改动 MAC 学习记录本身（只改 VLAN->FDB 归属），
   因此「复核后端口变化」的场景需真实设备才会出现，样例覆盖了复核成功与复核失败两条路径。
7. MAC 定位每轮翻读整张 `dot1qTpFdbPort` 表（样例 423 条）。真实交换机上 FDB 更大时，
   可按 `dot1qFdbId` 只翻待查 VLAN 所属的 FDB 子树以降低请求量（当前为全表读，
   便于「其他 FDB 也有记录」与改绑复核的完整展示）。
8. 页面未做真实浏览器截图/视觉回归，交互逻辑由 jsdom 全量执行验证。
9. 按约定未执行 git commit；全部交付改动保留在工作区，可用 `git status` /
   `git diff` 核对。
