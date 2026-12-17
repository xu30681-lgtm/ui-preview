// 后台桥：轮询 dell 中继的工具调用，转发到交建通标签页执行，结构化返回。
// 中继只在 Tailscale 私网，带 token；不存凭证、不外联公网。
const RELAY = "http://100.124.23.101:18765";
const TOKEN = "afacb25cde7afcc445694d94d945613f";
async function poll() {
  try {
    const r = await fetch(RELAY + "/next", { headers: { "X-Token": TOKEN } });
    if (r.ok) {
      const call = await r.json();
      if (call && call.tool) {
        const tabs = await chrome.tabs.query({ url: "https://newtravel.iccec.cn/*" });
        let result;
        if (!tabs.length) result = { error: "no travel tab open" };
        else {
          try { result = await chrome.tabs.sendMessage(tabs[0].id, { type: "travel-tool-call", tool: call.tool, args: call.args || {} }); }
          catch (e) { result = { error: String(e && e.message || e) }; }
        }
        await fetch(RELAY + "/result", { method: "POST", headers: { "X-Token": TOKEN, "Content-Type": "application/json" }, body: JSON.stringify({ id: call.id, result }) });
      }
    }
  } catch (e) { /* dell 关机/中继未起，静默重试 */ }
  setTimeout(poll, 300);
}
poll();
