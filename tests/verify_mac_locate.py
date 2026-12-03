#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MAC 端口定位 E2E 核验（仅用标准库 urllib，通过 FastAPI HTTP 接口驱动全链路）。

覆盖：
  L1 共用 FDB：VLAN 100/110/120 共用 FDB 1，VLAN 120 查询结果合并并注明
      “无法确认终端具体在哪个 VLAN”；
  L2 不同 FDB 各报各的口：同一 MAC 在 FDB 1 / FDB 2 分别学到不同桥端口，
      页面分 FDB 各报各的端口名；
  L3 没有学习记录：陌生 MAC -> status=no_record；
  L4 设备没应答：丢包窗口内查询 -> status=device_no_response；
  L5 桥端口对不上：学习记录桥端口无 dot1dBasePortIfIndex -> port_unmapped；
  L6 查询途中改绑 VLAN（不重启，boots 不变）：结束时检测到改绑，
      受影响位置用定向 GET 复核成功并更新；
  L7 改绑后复核无应答：受影响位置标无法定位，其他已核实位置照常显示；
  L8 本次 SNMP 请求数：meta.requests 与样例代理计数增量一致（交叉核对）。

用法：
  python3 tests/verify_mac_locate.py --base-url http://127.0.0.1:8000
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

PASS = 0
FAIL = 0

SHARED_MAC = "02:11:22:33:44:55"
UNMAPPED_MAC = "02:AA:BB:CC:DD:EE"
EMPTY_MAC = "02:99:88:77:66:55"


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def http(base, method, path, body=None, timeout=60):
    url = base.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


def wait_health(base, seconds=30):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            code, data = http(base, "GET", "/api/health", timeout=3)
            if code == 200 and data.get("ok"):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def agent_state(base):
    code, data = http(base, "GET", "/api/agent/state", timeout=10)
    assert code == 200 and data.get("ok"), f"agent state failed: {code} {data}"
    return data["state"]


def reset_agent(base):
    code, data = http(base, "POST", "/api/agent/reset", {}, timeout=10)
    assert code == 200 and data.get("ok"), f"reset failed: {code} {data}"
    time.sleep(0.2)


def locate(base, mac, vlan, timeout=60):
    return http(base, "POST", "/api/locate", {"mac": mac, "vlan": vlan},
                timeout=timeout)


def rows_of(data):
    out = []
    for g in data.get("groups", []):
        for r in g["rows"]:
            out.append({**r, "group_fdb": g["fdb"], "vlans": g["vlans"],
                        "shared": g["shared"], "vlan_note": g["vlan_note"],
                        "related": g["related_to_query"]})
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--control-url", default="http://127.0.0.1:19090",
                        help="样例交换机控制面（本地直跑 19090 / Compose 19090）")
    args = parser.parse_args()
    base = args.base_url

    print("=" * 78)
    print(f"MAC 端口定位 E2E 核验  base={base}")
    print("=" * 78)
    if not wait_health(base):
        print("  [FATAL] web 健康检查未通过")
        return 2

    # ------------------------------------------------------------------
    print("\n[L1/L2] 共用 FDB 合并说明 + 不同 FDB 各报各的口（VLAN 120）")
    reset_agent(base)
    ag0 = agent_state(base)
    code, resp = locate(base, SHARED_MAC, 120)
    ag1 = agent_state(base)
    check("L0 HTTP 200", code == 200, f"code={code}")
    check("L1 查询完成", resp.get("ok") is True and resp.get("status") == "located",
          f"status={resp.get('status')} text={resp.get('status_text')}")
    groups = {g["fdb"]: g for g in resp.get("groups", [])}
    check("L2 待查 VLAN 120 的 FDB 1 结果含共用 VLAN 100/110/120 并注明无法确认具体 VLAN",
          groups.get(1, {}).get("vlans") == [100, 110, 120]
          and "无法确认终端具体在哪个 VLAN" in groups.get(1, {}).get("vlan_note", ""),
          f"note={groups.get(1, {}).get('vlan_note')}")
    check("L3 共用 FDB 结果只报一个端口（无法区分 VLAN 内部归属）",
          groups.get(1, {}).get("rows") and len(groups[1]["rows"]) == 1,
          f"rows={groups.get(1, {}).get('rows')}")
    rows = rows_of(resp)
    fdb1 = [r for r in rows if r["fdb"] == 1]
    fdb2 = [r for r in rows if r["fdb"] == 2]
    check("L4 FDB 1 报桥端口 7 -> GigabitEthernet0/7",
          fdb1 and fdb1[0]["bridge_port"] == 7 and fdb1[0]["if_index"] == 7
          and fdb1[0]["if_name"] == "GigabitEthernet0/7",
          f"row={fdb1[0] if fdb1 else None}")
    check("L5 FDB 2 报桥端口 15 -> GigabitEthernet0/15（各报各的口）",
          fdb2 and fdb2[0]["bridge_port"] == 15 and fdb2[0]["if_index"] == 15
          and fdb2[0]["if_name"] == "GigabitEthernet0/15",
          f"row={fdb2[0] if fdb2 else None}")
    check("L6 FDB 2 标注为“其他 FDB”（不属于待查 VLAN 120）",
          fdb2 and fdb2[0]["related"] is False and "其他 FDB" in fdb2[0]["vlan_note"])

    # ------------------------------------------------------------------
    print("\n[L7/L8] 请求数：本次实际 SNMP 请求数 = 代理侧计数增量")
    reqs = resp.get("meta", {}).get("requests")
    agent_delta = ag1.get("snmp_requests_total", 0) - ag0.get("snmp_requests_total", 0)
    check("L7 页面显示本次请求数（≥ 40，含数百条记录分页）",
          isinstance(reqs, int) and reqs >= 40, f"requests={reqs}")
    check("L8 客户端请求数与代理计数一致", reqs == agent_delta,
          f"client={reqs} agent_delta={agent_delta}")
    phases = resp.get("meta", {}).get("phases", {})
    check("L9 明细包含 VLAN 表前后两次读取与 FDB 表翻页",
          "vlan_table_before" in phases and "vlan_table_after" in phases
          and phases.get("fdb_table", 0) >= 2,
          f"phases={phases}")

    # ------------------------------------------------------------------
    print("\n[L10] 没有学习记录")
    reset_agent(base)
    code, resp = locate(base, EMPTY_MAC, 100)
    check("L10 陌生 MAC -> no_record 并说明没有学习记录",
          resp.get("status") == "no_record" and "没有学习记录" in resp.get("status_text", ""),
          f"status={resp.get('status')} text={resp.get('status_text')}")

    # ------------------------------------------------------------------
    print("\n[L11] 设备没应答")
    reset_agent(base)
    # 丢包注入通过代理控制面直接开启（Web 侧只有盘点路径会武装一次性丢包）
    ctl = args.control_url
    try:
        req = urllib.request.Request(ctl + "/control/fault",
                                     data=json.dumps({"mode": "blackhole", "seconds": 6}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as exc:
        check("L11a 控制面可用", False, f"control={ctl} err={exc}")
        ctl_ok = False
    else:
        ctl_ok = True
        check("L11a 控制面可用并已开启丢包", True)
    if ctl_ok:
        code, resp = locate(base, SHARED_MAC, 100, timeout=30)
        check("L11 丢包窗口内查询 -> device_no_response 且注明设备没应答",
              resp.get("status") == "device_no_response"
              and "设备没应答" in resp.get("status_text", ""),
              f"status={resp.get('status')} text={resp.get('status_text')}")

    # ------------------------------------------------------------------
    print("\n[L12] 桥端口对不上")
    reset_agent(base)
    code, resp = locate(base, UNMAPPED_MAC, 100)
    rows = rows_of(resp)
    check("L12 桥端口 40 无 ifIndex -> status=port_unmapped 且不显示端口名",
          resp.get("status") == "port_unmapped"
          and rows and rows[0]["status"] == "port_unmapped"
          and rows[0]["if_index"] is None and rows[0]["if_name"] is None
          and "桥端口对不上" in rows[0]["note"],
          f"status={resp.get('status')} row={rows[0] if rows else None}")

    # ------------------------------------------------------------------
    print("\n[L13] 查询途中改绑 VLAN（不重启，复核成功）")
    reset_agent(base)
    code, _ = http(base, "POST", "/api/agent/arm-vlan-rebind",
                   {"vlan": 120, "fdb": 2, "on_bulk": 6})
    ag_before = agent_state(base)
    code, resp = locate(base, SHARED_MAC, 120)
    ag_after = agent_state(base)
    check("L13a 代理确实执行了改绑，且 boots 未变（不是重启）",
          ag_after.get("vlan_rebind_count", 0) >= 1
          and ag_after.get("boots") == ag_before.get("boots")
          and ag_after.get("vlan_fdb", {}).get("120") == 2,
          f"rebind={ag_after.get('vlan_rebind_count')} boots={ag_before.get('boots')}->{ag_after.get('boots')} "
          f"vlan_fdb={ag_after.get('vlan_fdb')}")
    check("L13b 查询结束时检测到 FDB 归属变化 1 -> 2",
          resp.get("rebind_detected") is True
          and resp.get("vlan_fdb_before") == 1 and resp.get("vlan_fdb_after") == 2,
          f"before={resp.get('vlan_fdb_before')} after={resp.get('vlan_fdb_after')}")
    rows = rows_of(resp)
    fdb2 = [r for r in rows if r["fdb"] == 2]
    fdb1 = [r for r in rows if r["fdb"] == 1]
    check("L13c 改绑后的 FDB 2 位置已重新核实并更新（桥端口 15）",
          fdb2 and fdb2[0]["rechecked"] is True and fdb2[0]["bridge_port"] == 15
          and fdb2[0]["if_name"] == "GigabitEthernet0/15",
          f"row={fdb2[0] if fdb2 else None}")
    check("L13d 原 FDB 1 位置也做了定向复核并注明改绑",
          fdb1 and fdb1[0]["rechecked"] is True and "改绑" in (fdb1[0]["recheck_note"] or ""),
          f"row={fdb1[0] if fdb1 else None}")
    check("L13e 结果仍为已定位（复核成功）", resp.get("status") == "located",
          f"status={resp.get('status')} text={resp.get('status_text')}")
    check("L13f 请求明细含定向复核 GET", resp.get("meta", {}).get("phases", {}).get("recheck_get", 0) >= 1,
          f"phases={resp.get('meta', {}).get('phases')}")

    # ------------------------------------------------------------------
    print("\n[L14] 改绑后复核无应答：无法定位 + 其他位置照常显示")
    reset_agent(base)
    http(base, "POST", "/api/agent/arm-vlan-rebind", {"vlan": 120, "fdb": 2, "on_bulk": 6})
    http(base, "POST", "/api/agent/arm-recheck-drop", {"fdb": 1})
    code, resp = locate(base, SHARED_MAC, 120, timeout=30)
    ag = agent_state(base)
    rows = rows_of(resp)
    fdb1 = [r for r in rows if r["fdb"] == 1]
    fdb2 = [r for r in rows if r["fdb"] == 2]
    check("L14a 代理记录到被丢弃的复核 GET", ag.get("recheck_dropped_total", 0) >= 1,
          f"recheck_dropped={ag.get('recheck_dropped_total')}")
    check("L14b 整体状态为 partial_unverified",
          resp.get("status") == "partial_unverified"
          and "无法定位" in resp.get("status_text", ""),
          f"status={resp.get('status')} text={resp.get('status_text')}")
    check("L14c 被波及且复核失败的 FDB 1 标无法定位",
          fdb1 and fdb1[0]["status"] == "unverifiable"
          and "无法定位" in (fdb1[0]["recheck_note"] or ""),
          f"row={fdb1[0] if fdb1 else None}")
    check("L14d 已核实的位置（FDB 2 桥端口 15）照常显示",
          fdb2 and fdb2[0]["status"] == "located"
          and fdb2[0]["if_name"] == "GigabitEthernet0/15",
          f"row={fdb2[0] if fdb2 else None}")

    # ------------------------------------------------------------------
    print("\n[L15] 待查 VLAN 的 FDB 无记录、其他 FDB 有记录")
    reset_agent(base)
    code, resp = locate(base, SHARED_MAC, 300)
    rows = rows_of(resp)
    check("L15 状态 located_other_fdb 且各 FDB 行都给出端口",
          resp.get("status") == "located_other_fdb"
          and len([r for r in rows if r["status"] == "located"]) == 2,
          f"status={resp.get('status')} rows={rows}")

    # ------------------------------------------------------------------
    print("\n[L16] 输入校验")
    code, resp = locate(base, "NOT-A-MAC", 100)
    check("L16 非法 MAC -> HTTP 422 且给出格式提示",
          code == 422 and resp.get("status") == "bad_mac"
          and "MAC 格式不正确" in resp.get("reason", ""),
          f"code={code} resp={resp}")

    reset_agent(base)
    print("\n" + "=" * 78)
    print(f"核验结果：PASS={PASS}  FAIL={FAIL}")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
