// jsdom 页面冒烟：加载真实 app/static/index.html，fetch 代理到本机 FastAPI，
// 真实点击 MAC 查询 / 勾选改绑模拟，断言定位结果 DOM。
const { JSDOM } = require(process.env.JSDOM_PATH || "jsdom");
const fs = require("fs");

const BASE = process.env.BASE_URL || "http://127.0.0.1:8000";
let failures = 0;
function check(name, cond, detail) {
  if (cond) console.log(`  [PASS] ${name} ${detail === undefined ? "" : ":: " + detail}`);
  else { failures += 1; console.log(`  [FAIL] ${name} ${detail === undefined ? "" : ":: " + detail}`); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
  const html = fs.readFileSync(process.env.PAGE_PATH || "/workspace/app/static/index.html", "utf8");
  const dom = new JSDOM(html, { runScripts: "dangerously", url: BASE + "/", pretendToBeVisual: true,
    beforeParse(window) {
      window.fetch = (path, options) => fetch(BASE + path, options);
      window.alert = () => {};
    }
  });
  const { window } = dom;

  // 等待页面初始化（refreshState + loadVlans 两次异步）
  for (let i = 0; i < 50; i++) {
    await sleep(50);
    if (window.document.getElementById("vlanSelect").options.length > 1) break;
  }
  const d = (id) => window.document.getElementById(id);
  const waitDone = async () => {
    for (let i = 0; i < 30; i++) {
      await sleep(50);
      if (d("locateBtn").disabled) break;
    }
    for (let i = 0; i < 150; i++) {
      await sleep(100);
      if (!d("locateBtn").disabled && d("locateBtn").textContent === "查询端口") return;
    }
  };
  const clickAndWait = async () => {
    d("locateBtn").click();
    await waitDone();
    await sleep(300);
  };
  const mark = () => { const b = d("locateBanner"); b.dataset.seen = b.textContent; };

  const opts = [...d("vlanSelect").options].map(o => o.textContent);
  check("初始：VLAN 下拉包含 5 个 VLAN", opts.length === 5, opts.join(" | "));
  check("初始：共用 VLAN 标注“共用”", opts.some(t => t.includes("VLAN 100") && t.includes("共用")),
        opts.find(t => t.includes("VLAN 100")));
  check("初始：独占 VLAN 标注“独占”", opts.some(t => t.includes("VLAN 200") && t.includes("独占")));

  // 共用 FDB + 不同 FDB：VLAN 120
  d("macInput").value = "02:11:22:33:44:55";
  d("vlanSelect").value = "120";
  await clickAndWait();
  const body = d("locateBody").textContent;
  check("共用：显示共用 FDB 提示且注明无法确认具体 VLAN",
        body.includes("共用一张 FDB") && body.includes("无法确认终端具体在哪个 VLAN"));
  check("共用：FDB 1 端口 GigabitEthernet0/7", body.includes("GigabitEthernet0/7"));
  check("共用：FDB 2 端口 GigabitEthernet0/15（各报各的口）", body.includes("GigabitEthernet0/15"));
  check("共用：FDB 2 标注“其他 FDB”", body.includes("其他 FDB"));
  const reqs = d("lcRequests").textContent;
  check("共用：显示本次 SNMP 请求数（≥40）", Number(reqs) >= 40, reqs);
  check("共用：FDB 统计显示 1", d("lcFdb").textContent === "1", d("lcFdb").textContent);
  check("共用：成功横幅", d("locateBanner").className.includes("success"), d("locateBanner").textContent.slice(0, 80));

  // 中途改绑（不重启）+ 复核成功
  await fetch(BASE + "/api/agent/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  d("simRebind").checked = true;
  d("simRebind").dispatchEvent(new window.Event("change"));
  check("改绑：勾选后卡片高亮", d("rebindCheckWrap").classList.contains("armed"));
  d("macInput").value = "02:11:22:33:44:55";
  d("vlanSelect").value = "120";
  await clickAndWait();
  const banner2 = d("locateBanner").textContent;
  check("改绑：横幅报告 FDB 归属变化", banner2.includes("FDB 归属由 FDB 1 改为 FDB 2"), banner2.slice(0, 140));
  check("改绑：统计显示改绑 FDB 1 → FDB 2", d("lcFdbChange").textContent.includes("FDB 1 → FDB 2"), d("lcFdbChange").textContent);
  check("改绑：受影响位置显示复核说明", d("locateBody").textContent.includes("复核："));
  check("改绑：复选框自动取消", !d("simRebind").checked);
  check("改绑：卡片高亮移除", !d("rebindCheckWrap").classList.contains("armed"));

  // 复核无应答 -> 无法定位 + 其他位置照常显示
  await fetch(BASE + "/api/agent/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  d("simRebind").checked = true;
  d("simRebind").dispatchEvent(new window.Event("change"));
  d("simRecheckDrop").checked = true;
  d("simRecheckDrop").dispatchEvent(new window.Event("change"));
  d("vlanSelect").value = "120";
  await clickAndWait();
  check("复核失败：横幅为部分无法定位", d("locateBanner").textContent.includes("部分无法定位"),
        d("locateBanner").textContent.slice(0, 120));
  check("复核失败：存在“无法定位”行", d("locateBody").textContent.includes("无法定位"));
  check("复核失败：已核实的 GigabitEthernet0/15 仍显示", d("locateBody").textContent.includes("GigabitEthernet0/15"));
  check("复核失败：两个复选框都自动取消", !d("simRebind").checked && !d("simRecheckDrop").checked);

  // 共用 FDB 检查：不同 VLAN 查询
  d("macInput").value = "02:11:22:33:44:55";
  d("vlanSelect").value = "100";
  await clickAndWait();
  check("VLAN 100：仍显示共用 FDB 提示", d("locateBody").textContent.includes("无法确认终端具体在哪个 VLAN"));

  // 原有盘点页仍可用（回归）
  d("runBtn").click();
  for (let i = 0; i < 120; i++) {
    await sleep(100);
    if (d("runBtn").textContent === "开始盘点" && d("stRequests").textContent !== "–") break;
  }
  const invRows = d("tbody").querySelectorAll("tr").length;
  check("回归：盘点页表格 25 行", invRows === 25, String(invRows));
  check("回归：本轮请求数已显示", Number(d("stRequests").textContent) > 0, d("stRequests").textContent);

  // 非法 MAC -> 前端弹窗（alert 会阻塞 jsdom？用 mock）
  let alertMsg = null;
  window.alert = (m) => { alertMsg = m; };
  d("macInput").value = "";
  d("locateBtn").click();
  await sleep(200);
  check("输入校验：空 MAC 弹出提示", alertMsg && alertMsg.includes("MAC"), String(alertMsg));

  console.log(`\nJS-DOM SMOKE (MAC locate): failures=${failures}`);
  process.exit(failures ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(2); });
