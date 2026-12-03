# -*- coding: utf-8 -*-
"""
按终端 MAC + 待查 VLAN 定位接入交换机端口（管理端，PySNMP SNMPv2c GETBULK / GET）。

读取的 MIB 对象：
  - Q-BRIDGE-MIB dot1qVlanCurrentTable / dot1qVlanFdbId：
      1.3.6.1.2.1.17.7.1.4.2.1.3.<timeMark>.<vlanIndex>
      -> VLAN 当前使用哪一张 FDB（过滤数据库）；
  - Q-BRIDGE-MIB dot1qTpFdbTable / dot1qTpFdbPort：
      1.3.6.1.2.1.17.7.1.2.2.1.2.<dot1qFdbId>.<MAC 6 字节>
      -> MAC 在某个 FDB 里学习到的桥端口号；
  - BRIDGE-MIB dot1dBasePortTable / dot1dBasePortIfIndex：
      1.3.6.1.2.1.17.1.4.1.2.<dot1dBasePort>
      -> 桥端口号对应的 ifIndex；
  - IF-MIB ifName：
      1.3.6.1.2.1.31.1.1.1.1.<ifIndex>
      -> 设备上的端口名。

定位语义：
  - 多张 VLAN 共用同一张 FDB 时，学习记录只能定位到该 FDB，无法确认终端
    具体属于哪个 VLAN；这些 VLAN 合并展示并注明。
  - 不同 FDB 各自保留独立结果，各报各的桥端口 / ifIndex / 端口名。
  - 查询结束再读一次 VLAN->FDB 归属；若待查 VLAN 在查询途中被改绑到另一张
    FDB（boots 不变，不是重启），把受影响 FDB 的结果用定向 GET 重新核实：
      * 核实成功 -> 更新并标注；
      * 核实请求无应答 / 记录消失 -> 该位置标“无法定位”；
      * 未被改绑波及的 FDB 结果保持原样照常展示。
  - 区分三类失败：没有学习记录、设备没应答（SNMP 超时）、桥端口对不上
    （dot1dBasePortIfIndex 没有对应 ifIndex）。

本轮所有 SNMP 请求（含 tooBig 重发与复核 GET）都计入 request_count。
"""

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from pysnmp.hlapi import (
    ContextData,
    ObjectIdentity,
    ObjectType,
    getCmd,
)

from snmp_poller import (
    MAX_PAGES_PER_COLUMN,
    MIN_REPETITIONS,
    PREFIX_IFNAME,
    SNMP_ERROR_TOO_BIG,
    PollError,
    SnmpSession,
    _classify_indication,
    _decode_value,
)

# Q-BRIDGE-MIB / BRIDGE-MIB 列前缀
PREFIX_DOT1Q_VLAN_FDBID = "1.3.6.1.2.1.17.7.1.4.2.1.3"
PREFIX_DOT1Q_TP_FDB_PORT = "1.3.6.1.2.1.17.7.1.2.2.1.2"
PREFIX_DOT1D_BASEPORT_IFINDEX = "1.3.6.1.2.1.17.1.4.1.2"

# dot1qVlanCurrentTable 的 timeMark 可能有多代；按 VLAN 取 timeMark 最大的一行（当前行）


# ---------------------------------------------------------------------------
# 请求计数
# ---------------------------------------------------------------------------
class RequestCounter:
    def __init__(self):
        self.requests = 0
        self.get = 0
        self.bulk = 0
        self.toobig = 0
        self.phases: Dict[str, int] = {}

    def _tick(self, key: str):
        self.requests += 1
        self.phases[key] = self.phases.get(key, 0) + 1

    def add_get(self, phase: str):
        self.get += 1
        self._tick(phase)

    def add_bulk(self, phase: str):
        self.bulk += 1
        self._tick(phase)

    def meta(self) -> dict:
        return {
            "requests": self.requests,
            "get_requests": self.get,
            "bulk_requests": self.bulk,
            "toobig_count": self.toobig,
            "phases": dict(self.phases),
        }


# ---------------------------------------------------------------------------
# MAC 解析
# ---------------------------------------------------------------------------
def parse_mac(text: str) -> Tuple[Tuple[int, ...], str]:
    """接受 AA:BB:CC:DD:EE:FF / AA-BB-... / 连续 12 位十六进制，返回 (6 字节元组, 规范文本)。"""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("MAC 不能为空")
    parts = None
    if ":" in raw or "-" in raw:
        sep = ":" if ":" in raw else "-"
        parts = raw.split(sep)
    else:
        compact = raw.replace(" ", "")
        if len(compact) == 12 and all(c in "0123456789abcdefABCDEF" for c in compact):
            parts = [compact[i:i + 2] for i in range(0, 12, 2)]
        elif len(compact) == 6 and all(c in "0123456789abcdefABCDEF" for c in compact):
            parts = list(compact)
    if parts is None or len(parts) != 6:
        raise ValueError(f"MAC 格式不正确：{text!r}（应为 6 组十六进制，如 AA:BB:CC:DD:EE:FF）")
    octets = []
    for part in parts:
        if len(part) == 0 or len(part) > 2:
            raise ValueError(f"MAC 格式不正确：{text!r}")
        try:
            value = int(part, 16)
        except ValueError:
            raise ValueError(f"MAC 格式不正确：{text!r}")
        if not 0 <= value <= 0xFF:
            raise ValueError(f"MAC 格式不正确：{text!r}")
        octets.append(value)
    return tuple(octets), ":".join(f"{b:02X}" for b in octets)


# ---------------------------------------------------------------------------
# 通用 GET / 列翻页（带 tooBig 缩尺 + 游标续读）
# ---------------------------------------------------------------------------
def snmp_get_value(session: SnmpSession, oid: str, counter: RequestCounter,
                   phase: str) -> Tuple[str, Optional[str]]:
    """
    定向 GET 一个 OID。返回 (kind, value_text)：
      kind = "value" | "absent"（noSuchName / 空绑定）| "error"
    超时 / 通信错误抛 PollError；调用方决定是否降级为“无法核实”。
    """
    counter.add_get(phase)
    gen = getCmd(
        session.engine, session.auth, session.target, ContextData(),
        ObjectType(ObjectIdentity(oid)),
        lookupMib=False,
    )
    try:
        indication, error_status, error_index, var_binds = next(gen)
    except StopIteration:
        raise PollError("network", "SNMP GET 生成器未返回任何结果")
    finally:
        gen.close()

    if indication is not None:
        kind, reason = _classify_indication(indication)
        raise PollError(kind, reason)
    if error_status is not None and int(error_status) == 2:  # noSuchName
        return "absent", None
    if error_status is not None and int(error_status) != 0:
        return "error", f"SNMP 错误码 {error_status.prettyPrint()}"
    if not var_binds:
        return "absent", None
    return "value", _decode_value(var_binds[0][1])


def walk_prefix(session: SnmpSession, prefix: str, counter: RequestCounter,
                initial_reps: int, phase: str) -> List[Tuple[Tuple[int, ...], str]]:
    """翻页读取 prefix 子树，返回 [(OID 后缀 arc 元组, 值文本), ...]。"""
    rows: List[Tuple[Tuple[int, ...], str]] = []
    cursor = prefix
    reps = initial_reps
    pages = 0
    plen = len(prefix.split("."))
    while True:
        pages += 1
        if pages > MAX_PAGES_PER_COLUMN:
            raise PollError(
                "walk_limit",
                f"{phase} 列翻页超过 {MAX_PAGES_PER_COLUMN} 页仍未结束",
            )
        counter.add_bulk(phase)
        status, vbs = session.bulk(cursor, reps)
        if status == SNMP_ERROR_TOO_BIG:
            counter.toobig += 1
            if reps <= MIN_REPETITIONS:
                raise PollError(
                    "toobig_min",
                    f"{phase} 列在 max-repetitions=1 时仍收到 tooBig，无法继续读取。",
                )
            reps = max(MIN_REPETITIONS, reps // 2)
            continue
        if status != 0:
            raise PollError(
                "snmp_error", f"{phase} 列 GETBULK(base={cursor}) 返回错误码 {status}"
            )
        if not vbs:
            break
        last = None
        crossed = False
        for oid_str, value in vbs:
            if oid_str.startswith(prefix + "."):
                suffix = oid_str.split(".")
                if len(suffix) <= plen:
                    continue
                try:
                    arcs = tuple(int(x) for x in suffix[plen:])
                except ValueError:
                    continue
                rows.append((arcs, _decode_value(value)))
                last = oid_str
            else:
                crossed = True
        if crossed or last is None:
            break
        if last == cursor:
            raise PollError("walk_stuck",
                            f"{phase} 列翻页游标未推进（{cursor}）")
        cursor = last
    return rows


def _as_int(text: str) -> Optional[int]:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 表解析
# ---------------------------------------------------------------------------
def parse_vlan_fdb(rows: List[Tuple[Tuple[int, ...], str]]) -> Dict[int, int]:
    """dot1qVlanFdbId：索引 (timeMark, vlan) -> 取每个 VLAN 最新 timeMark 的 FDB。"""
    latest: Dict[int, Tuple[int, int]] = {}
    for key, value in rows:
        if len(key) != 2:
            continue
        time_mark, vlan = key[0], key[1]
        fdb = _as_int(value)
        if fdb is None or not 1 <= vlan <= 4094:
            continue
        if vlan not in latest or time_mark > latest[vlan][0]:
            latest[vlan] = (time_mark, fdb)
    return {vlan: pair[1] for vlan, pair in latest.items()}


def parse_fdb_records(rows: List[Tuple[Tuple[int, ...], str]]) -> Dict[Tuple[int, Tuple[int, ...]], int]:
    """dot1qTpFdbPort：索引 (fdbId, MAC 6 字节) -> 桥端口号。"""
    records: Dict[Tuple[int, Tuple[int, ...]], int] = {}
    for key, value in rows:
        if len(key) != 7:
            continue
        fdb = key[0]
        mac = tuple(int(b) & 0xFF for b in key[1:])
        port = _as_int(value)
        if port is None or port <= 0:
            # 端口 0 表示“未学习/无转发信息”，按没有该记录处理
            continue
        records[(fdb, mac)] = port
    return records


def parse_port_ifindex(rows: List[Tuple[Tuple[int, ...], str]]) -> Dict[int, int]:
    """dot1dBasePortIfIndex：索引 (桥端口,) -> ifIndex。"""
    result: Dict[int, int] = {}
    for key, value in rows:
        if len(key) != 1:
            continue
        ifindex = _as_int(value)
        if ifindex is None:
            continue
        result[key[0]] = ifindex
    return result


def parse_ifname(rows: List[Tuple[Tuple[int, ...], str]]) -> Dict[int, str]:
    result: Dict[int, str] = {}
    for key, value in rows:
        if len(key) != 1:
            continue
        result[key[0]] = value
    return result


# ---------------------------------------------------------------------------
# 结果模型
# ---------------------------------------------------------------------------
@dataclass
class LocationRow:
    fdb: int
    bridge_port: Optional[int]
    if_index: Optional[int] = None
    if_name: Optional[str] = None
    status: str = "located"          # located | port_unmapped | unverifiable
    rechecked: bool = False
    recheck_note: Optional[str] = None
    note: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "fdb": self.fdb,
            "bridge_port": self.bridge_port,
            "if_index": self.if_index,
            "if_name": self.if_name,
            "status": self.status,
            "rechecked": self.rechecked,
            "recheck_note": self.recheck_note,
            "note": self.note,
        }


@dataclass
class LookupResult:
    ok: bool = True
    status: str = "located"
    status_text: str = ""
    error_kind: Optional[str] = None
    reason: Optional[str] = None
    mac: str = ""
    vlan: Optional[int] = None
    vlan_fdb_before: Optional[int] = None
    vlan_fdb_after: Optional[int] = None
    rebind_detected: bool = False
    affected_fdbs: List[int] = field(default_factory=list)
    shared_vlans: List[int] = field(default_factory=list)
    groups: List[dict] = field(default_factory=list)
    counter: Optional[RequestCounter] = None
    elapsed_ms: int = 0

    def meta(self) -> dict:
        meta = self.counter.meta() if self.counter else {}
        meta.update({
            "elapsed_ms": self.elapsed_ms,
            "mac": self.mac,
            "vlan": self.vlan,
            "vlan_fdb_before": self.vlan_fdb_before,
            "vlan_fdb_after": self.vlan_fdb_after,
            "rebind_detected": self.rebind_detected,
            "affected_fdbs": list(self.affected_fdbs),
            "shared_vlans": list(self.shared_vlans),
        })
        return meta


# ---------------------------------------------------------------------------
# VLAN -> FDB 归属分组
# ---------------------------------------------------------------------------
def group_vlans_by_fdb(vlan_fdb: Dict[int, int]) -> Dict[int, List[int]]:
    groups: Dict[int, List[int]] = {}
    for vlan, fdb in sorted(vlan_fdb.items()):
        groups.setdefault(fdb, []).append(vlan)
    return groups


def _vlan_scope_text(fdb: int, vlans: List[int], queried_vlan: int) -> str:
    if not vlans:
        return f"FDB {fdb}"
    vlan_text = "、".join(str(v) for v in vlans)
    if len(vlans) == 1:
        note = f"仅 VLAN {vlans[0]} 使用 FDB {fdb}，可确认终端在 VLAN {vlans[0]}"
    else:
        note = (f"VLAN {vlan_text} 共用 FDB {fdb}，学习记录无法确认终端具体在哪个 VLAN")
        if queried_vlan in vlans:
            note += f"（待查 VLAN {queried_vlan} 属于这张共用 FDB）"
    return note


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def lookup_mac(*, host: str, port: int, community: str, timeout: float,
               initial_reps: int, mac_text: str,
               vlan: int) -> LookupResult:
    started = time.monotonic()
    counter = RequestCounter()
    result = LookupResult(counter=counter, vlan=vlan)

    octets, mac_norm = parse_mac(mac_text)
    result.mac = mac_norm
    mac_key = tuple(octets)

    session = SnmpSession(host, port, community, timeout)

    def finish() -> LookupResult:
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result

    def fail(exc: PollError) -> LookupResult:
        result.ok = False
        result.error_kind = exc.kind
        result.reason = exc.reason
        if exc.kind in ("timeout", "network"):
            result.status = "device_no_response"
            result.error_kind = "device_no_response"
            result.status_text = f"设备没应答：{exc.reason}"
        else:
            result.status = exc.kind
            result.status_text = exc.reason
        return finish()

    # 1) 查询开始时的 VLAN -> FDB 归属
    try:
        vlan_rows_before = walk_prefix(
            session, PREFIX_DOT1Q_VLAN_FDBID, counter, initial_reps, "vlan_table_before"
        )
    except PollError as exc:
        return fail(exc)
    vlan_fdb_before = parse_vlan_fdb(vlan_rows_before)
    result.vlan_fdb_before = vlan_fdb_before.get(vlan)
    if vlan not in vlan_fdb_before:
        result.ok = False
        result.status = "vlan_not_found"
        result.error_kind = "vlan_not_found"
        result.status_text = (
            f"待查 VLAN {vlan} 不在 dot1qVlanCurrentTable 中，"
            "无法确定它使用哪张 FDB；请从 VLAN 列表中选择。"
        )
        result.reason = result.status_text
        return finish()

    # 2) MAC 学习记录（整列读取，样例含数百条无关记录）
    try:
        fdb_rows = walk_prefix(
            session, PREFIX_DOT1Q_TP_FDB_PORT, counter, initial_reps, "fdb_table"
        )
    except PollError as exc:
        return fail(exc)
    records = parse_fdb_records(fdb_rows)

    # 3) 桥端口 -> ifIndex
    try:
        port_rows = walk_prefix(
            session, PREFIX_DOT1D_BASEPORT_IFINDEX, counter, initial_reps, "port_map"
        )
    except PollError as exc:
        return fail(exc)
    port_map = parse_port_ifindex(port_rows)

    # 4) ifName（仅当有学习记录时才值得读；没有记录则不需要端口名）
    mac_hits: List[Tuple[int, int]] = sorted(
        (fdb, p) for (fdb, m), p in records.items() if m == mac_key
    )
    names: Dict[int, str] = {}
    if mac_hits:
        try:
            name_rows = walk_prefix(
                session, PREFIX_IFNAME, counter, initial_reps, "ifname"
            )
        except PollError as exc:
            return fail(exc)
        names = parse_ifname(name_rows)

    # 5) 逐条 FDB 命中 -> 桥端口 -> ifIndex -> 端口名
    rows: List[LocationRow] = []
    for fdb, bridge_port in mac_hits:
        if_index = port_map.get(bridge_port)
        row = LocationRow(fdb=fdb, bridge_port=bridge_port)
        if if_index is None:
            row.status = "port_unmapped"
            row.note = (
                f"桥端口 {bridge_port} 在 dot1dBasePortIfIndex 中没有对应 ifIndex，"
                "桥端口对不上，无法显示设备端口名"
            )
        else:
            row.if_index = if_index
            row.if_name = names.get(if_index)
            if row.if_name is None:
                row.note = "ifIndex 已找到，但 ifName 缺项，端口名未知"
            row.status = "located"
        rows.append(row)

    # 6) 查询结束再读一次 VLAN 归属，检测查询途中的改绑
    try:
        vlan_rows_after = walk_prefix(
            session, PREFIX_DOT1Q_VLAN_FDBID, counter, initial_reps, "vlan_table_after"
        )
    except PollError as exc:
        return fail(exc)
    vlan_fdb_after = parse_vlan_fdb(vlan_rows_after)
    result.vlan_fdb_after = vlan_fdb_after.get(vlan)

    fdb_before = result.vlan_fdb_before
    fdb_after = result.vlan_fdb_after
    if fdb_after is not None and fdb_before != fdb_after:
        result.rebind_detected = True
        result.affected_fdbs = sorted({f for f in (fdb_before, fdb_after) if f is not None})
        rows = _recheck_affected(
            session, counter, result, rows, fdb_before, fdb_after, mac_key, port_map, names
        )

    # 7) 分组（FDB 为键；共用 FDB 的 VLAN 合在一起并注明）
    groups_map = group_vlans_by_fdb(vlan_fdb_after or vlan_fdb_before)
    result.groups = _build_groups(rows, groups_map, vlan, fdb_after or fdb_before)
    result.shared_vlans = [v for v in groups_map.get(fdb_before, []) if v != vlan]

    # 8) 总体状态与文案
    _finalize_status(result, rows, mac_norm, vlan, fdb_before, fdb_after)
    return finish()


def _recheck_affected(session: SnmpSession, counter: RequestCounter,
                      result: LookupResult, rows: List[LocationRow],
                      fdb_before: Optional[int], fdb_after: Optional[int],
                      mac_key: Tuple[int, ...], port_map: Dict[int, int],
                      names: Dict[int, str]) -> List[LocationRow]:
    """
    待查 VLAN 在查询途中改绑了 FDB：对受影响的两张 FDB 用定向 GET 重新核实。
    核实不到（超时 / 无应答）-> 该 FDB 位置标“无法定位”；
    复核成功 -> 以复核到的端口为准更新结果；未被波及的 FDB 行不动。
    """
    affected = [f for f in (fdb_before, fdb_after) if f is not None]

    for fdb in affected:
        oid = f"{PREFIX_DOT1Q_TP_FDB_PORT}.{fdb}." + ".".join(str(b) for b in mac_key)
        row = next((r for r in rows if r.fdb == fdb), None)
        try:
            kind, value = snmp_get_value(session, oid, counter, "recheck_get")
        except PollError as exc:
            if row is None:
                row = LocationRow(fdb=fdb, bridge_port=None)
                rows.append(row)
            row.status = "unverifiable"
            row.rechecked = True
            row.recheck_note = f"复核请求未应答（{exc.reason}），无法定位"
            continue

        if kind == "value":
            port = _as_int(value)
            if port is not None and port > 0:
                if row is None:
                    row = LocationRow(fdb=fdb, bridge_port=port)
                    rows.append(row)
                old_port = row.bridge_port
                row.bridge_port = port
                if_index = port_map.get(port)
                if if_index is None:
                    row.status = "port_unmapped"
                    row.if_index = None
                    row.if_name = None
                    row.note = (
                        f"复核后桥端口 {port} 在 dot1dBasePortIfIndex 中仍无对应 ifIndex，"
                        "桥端口对不上"
                    )
                else:
                    row.status = "located"
                    row.if_index = if_index
                    row.if_name = names.get(if_index)
                row.rechecked = True
                changed = "" if old_port == port else f"（端口由 {old_port} 变为 {port}）"
                row.recheck_note = (
                    f"VLAN {result.vlan} 查询途中由 FDB {fdb_before} 改绑到 FDB {fdb_after}，"
                    f"已用定向 GET 复核 FDB {fdb} 的记录{changed}"
                )
            else:
                # 返回了非端口值：按核实不了处理
                if row is not None:
                    row.status = "unverifiable"
                    row.rechecked = True
                    row.recheck_note = "复核返回值无法解析为桥端口，无法定位"
                continue
        elif kind == "absent":
            if row is not None:
                row.status = "unverifiable"
                row.rechecked = True
                row.recheck_note = f"复核时 FDB {fdb} 已无此 MAC 的学习记录，无法定位"
        else:  # error
            if row is not None:
                row.status = "unverifiable"
                row.rechecked = True
                row.recheck_note = f"复核 GET 返回异常（{value}），无法定位"

    # 如果新的 FDB 在复核中找到了记录，但其行此前不存在，已在上面的逻辑中补入
    return rows


def _build_groups(rows: List[LocationRow], groups_map: Dict[int, List[int]],
                  queried_vlan: int, queried_fdb: Optional[int]) -> List[dict]:
    by_fdb: Dict[int, List[LocationRow]] = {}
    for row in rows:
        by_fdb.setdefault(row.fdb, []).append(row)
    groups = []
    for fdb in sorted(by_fdb, key=lambda f: (f != queried_fdb, f)):
        vlans = groups_map.get(fdb, [])
        note = _vlan_scope_text(fdb, vlans, queried_vlan)
        related = fdb == queried_fdb
        if not related:
            note = (f"其他 FDB：不在待查 VLAN {queried_vlan} 使用的 FDB {queried_fdb} 中，"
                    + note)
        groups.append({
            "fdb": fdb,
            "vlans": vlans,
            "shared": len(vlans) > 1,
            "related_to_query": related,
            "vlan_note": note,
            "rows": [r.to_dict() for r in by_fdb[fdb]],
        })
    return groups


def _finalize_status(result: LookupResult, rows: List[LocationRow], mac: str,
                     vlan: int, fdb_before: Optional[int], fdb_after: Optional[int]):
    result.ok = True
    primary_fdb = fdb_after or fdb_before
    in_primary = [r for r in rows if r.fdb == primary_fdb]
    located = [r for r in rows if r.status == "located"]
    unmapped = [r for r in rows if r.status == "port_unmapped"]
    unverifiable = [r for r in rows if r.status == "unverifiable"]

    if not in_primary and primary_fdb is not None and rows:
        # 待查 VLAN 的 FDB 没有记录，但在其他 FDB 找到了
        result.status = "located_other_fdb"
        result.status_text = (
            f"待查 VLAN {vlan} 使用的 FDB {primary_fdb} 中没有 MAC {mac} 的学习记录，"
            "但在其他 FDB 中找到了学习记录（下方分 FDB 列出，各自端口不同）。"
        )
        return

    if not rows:
        result.status = "no_record"
        result.status_text = (
            f"没有学习记录：在 dot1qTpFdbTable 的所有 FDB 中都没有找到 MAC {mac} 的学习记录。"
            + (f"（待查 VLAN {vlan} 使用 FDB {fdb_before}）" if fdb_before else "")
        )
        return

    if located and unverifiable:
        result.status = "partial_unverified"
        result.status_text = (
            f"部分无法定位：查询途中待查 VLAN {vlan} 的 FDB 归属"
            f"（FDB {fdb_before} → FDB {fdb_after}）发生变化，"
            f"{len(unverifiable)} 条受影响的位置未能重新核实并标记为“无法定位”；"
            f"其余 {len(located)} 条已核实的位置照常显示。"
        )
        return

    if located:
        result.status = "located"
        results_note = "已定位。"
        if result.rebind_detected:
            results_note = (
                f"已定位；查询途中待查 VLAN {vlan} 的 FDB 归属由 FDB {fdb_before} 改为 "
                f"FDB {fdb_after}，受影响的位置已重新核实。"
            )
        if unmapped:
            results_note += f"另有 {len(unmapped)} 条学习记录的桥端口对不上，未显示端口名。"
        result.status_text = results_note
        return

    if unmapped:
        result.status = "port_unmapped"
        result.status_text = (
            f"桥端口对不上：找到 MAC {mac} 的学习记录，但对应桥端口在 "
            "dot1dBasePortIfIndex 中没有 ifIndex，无法换成设备端口名。"
        )
        return

    # 只有 unverifiable
    result.status = "unlocated"
    result.status_text = (
        f"无法定位：查询途中待查 VLAN {vlan} 的 FDB 归属（FDB {fdb_before} → "
        f"FDB {fdb_after}）发生变化，受影响的位置复核请求未成功，无法确认端口。"
        if result.rebind_detected else
        f"无法定位：MAC {mac} 的命中位置均未能核实。"
    )


# ---------------------------------------------------------------------------
# VLAN 列表（供页面下拉框）
# ---------------------------------------------------------------------------
def list_vlans(*, host: str, port: int, community: str, timeout: float,
               initial_reps: int) -> dict:
    counter = RequestCounter()
    session = SnmpSession(host, port, community, timeout)
    started = time.monotonic()
    try:
        rows = walk_prefix(session, PREFIX_DOT1Q_VLAN_FDBID, counter, initial_reps,
                           "vlan_table")
    except PollError as exc:
        return {
            "ok": False,
            "error_kind": "device_no_response" if exc.kind in ("timeout", "network") else exc.kind,
            "reason": exc.reason,
            "vlans": [],
            "meta": {**counter.meta(),
                     "elapsed_ms": int((time.monotonic() - started) * 1000)},
        }
    vlan_fdb = parse_vlan_fdb(rows)
    groups = group_vlans_by_fdb(vlan_fdb)
    vlans = []
    for vlan, fdb in sorted(vlan_fdb.items()):
        peers = groups.get(fdb, [])
        vlans.append({
            "vlan": vlan,
            "fdb": fdb,
            "shared": len(peers) > 1,
            "peer_vlans": [v for v in peers if v != vlan],
        })
    return {
        "ok": True,
        "vlans": vlans,
        "meta": {**counter.meta(),
                 "elapsed_ms": int((time.monotonic() - started) * 1000)},
    }
