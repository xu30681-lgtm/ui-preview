// 交建通差旅结构化工具 v0.1.0 — Perry 自有扩展，版本锁定。
// 红线：不存凭证、不读密码框、不对外联网、不提交。fill 只填草稿，人核对后手动点提交。
(() => {
  "use strict";
  const VERSION = "0.7.0";
  const log = [];
  const audit = (tool, ok, detail) => {
    log.push({ t: new Date().toISOString(), tool, ok, detail: String(detail || "").slice(0, 200) });
    if (log.length > 200) log.shift();
  };

  const norm = (s) => (s || "").replace(/\s+/g, "").replace(/^\*/, "");
  const visible = (el) => !!el && el.offsetParent !== null;

  // 按字段标签找所在行容器（Vue 移动端表单：标签与控件同行）
  function findFieldRow(label, nth = 0) {
    const target = norm(label);
    const nodes = document.querySelectorAll("label,span,div,p");
    let seen = 0;
    for (const n of nodes) {
      if (norm(n.textContent) === target && visible(n)) {
        if (seen++ < nth) continue;
        let row = n;
        for (let i = 0; i < 5 && row.parentElement; i++) {
          row = row.parentElement;
          if (row.querySelector("input,textarea,select") || row.children.length >= 2) return row;
        }
        return n.parentElement || n;
      }
    }
    return null;
  }

  function setNativeValue(el, value) {
    const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) setter.call(el, value); else el.value = value;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // 选择器字段：点开行 → 在弹层里点文本匹配的选项 → 等弹层关闭
  async function pickOption(row, wanted) {
    row.click();
    for (let i = 0; i < 20; i++) {
      await sleep(150);
      const opts = [...document.querySelectorAll("li,div,span,p,button")].filter(
        (e) => visible(e) && norm(e.textContent) === norm(wanted) && e.children.length <= 2
      );
      if (opts.length) {
        opts[opts.length - 1].click(); await sleep(400);
        // 真机实测：出行方式/城市弹层选完须点「确定」才生效
        const okBtn = [...document.querySelectorAll("button,div,span")].filter(
          (e) => visible(e) && norm(e.textContent) === "确定" && e.children.length <= 1).pop();
        if (okBtn) { okBtn.click(); await sleep(500); }
        return true;
      }
    }
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    return false;
  }

  async function fillField(label, value, nth = 0) {
    const row = findFieldRow(label, nth);
    if (!row) return { label, ok: false, error: "字段行未找到（页面可能已改版）" };
    const input = row.querySelector("textarea,input:not([type=file]):not([type=hidden])");
    if (input && !input.readOnly) { setNativeValue(input, value); return { label, ok: true, via: "input" }; }
    const ok = await pickOption(row, value);
    return { label, ok, via: "picker", ...(ok ? {} : { error: `选项「${value}」未找到，未乱点` }) };
  }

  const FIELDS = ["出差理由", "出差人", "出行场景", "出行目的", "项目名称", "出行方式", "单程往返",
    "出发城市", "到达城市", "开始时间", "结束时间", "备注", "申请人（报销人）", "申请部门（报销部门）"];

  // 回读字段当前值：优先控件 value，无控件时取行文本（去掉标签本身）
  function readFieldValue(label, nth = 0) {
    const row = findFieldRow(label, nth);
    if (!row) return null;
    const input = row.querySelector("textarea,input:not([type=file]):not([type=hidden])");
    if (input && typeof input.value === "string" && input.value !== "") return input.value.trim();
    const text = (row.textContent || "").replace(/\s+/g, " ").trim();
    return text.replace(new RegExp("^\\*?\\s*" + label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\s*"), "").trim();
  }

  // 在我的申请/历史列表里找某出差人最近一张单的「重新提交」按钮。
  // 列表默认按时间倒序，取第一个其卡片祖先文本含出差人姓名的按钮；找不到返回 null，绝不乱点。
  function findResubmitButton(traveler) {
    const btns = [...document.querySelectorAll("button,a,span,div")].filter(
      (e) => visible(e) && norm(e.textContent) === "重新提交" && e.children.length <= 2
    );
    for (const btn of btns) {
      let node = btn;
      for (let i = 0; i < 7 && node; i++) {
        node = node.parentElement;
        if (node && (node.textContent || "").includes(traveler)) {
          return { btn, cardText: (node.textContent || "").replace(/\s+/g, " ").trim().slice(0, 300) };
        }
      }
    }
    return null;
  }

  async function waitForApplyForm(timeoutMs = 8000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (location.hash.includes("submitApply") && findFieldRow("出差理由")) return true;
      if (findFieldRow("出差理由") && findFieldRow("出发城市")) return true;
      await sleep(250);
    }
    return false;
  }

  const tools = {
    "travel-check-page": {
      description: "报告当前交建通页面：路由、标题、可见字段清单。只读，探路用。",
      annotations: { readOnlyHint: true },
      execute: async () => ({
        version: VERSION, url: location.origin + location.pathname, hash: location.hash.split("?")[0],
        title: document.title,
        fieldsPresent: FIELDS.filter((f) => findFieldRow(f)),
        isApplyForm: location.hash.includes("submitApply"),
      }),
    },
    "travel-list-my-trips": {
      description: "读首页「我的申请」卡片的结构化字段（标题/状态/城市/时间）。只读。",
      annotations: { readOnlyHint: true },
      execute: async () => {
        const text = document.body.innerText || "";
        const idx = text.indexOf("我的申请");
        if (idx < 0) return { error: "当前页没有「我的申请」板块，请先回首页" };
        return { excerpt: text.slice(idx, idx + 1500) };
      },
    },
    "travel-fill-draft": {
      description: "按给定行程填写出差申请草稿（理由/目的/项目/城市/时间等），不提交。填完人逐项核对后手动点提交。",
      annotations: { consequentialHint: true },
      inputSchema: { type: "object", properties: Object.fromEntries(FIELDS.map((f) => [f, { type: "string" }])) },
      execute: async (input) => {
        if (!location.hash.includes("submitApply")) return { error: "不在出差申请表单页，先打开「出差申请」" };
        const results = [];
        for (const [label, value] of Object.entries(input || {})) {
          if (label === "legs" && Array.isArray(value)) {
            for (let i = 0; i < value.length; i++)
              for (const [k, v] of Object.entries(value[i]))
                if (FIELDS.includes(k) && v) results.push({ leg: i + 1, ...(await fillField(k, String(v), i)) });
            continue;
          }
          if (!FIELDS.includes(label) || !value) continue;
          results.push(await fillField(label, String(value)));
        }
        return { filled: results, note: "草稿已填，未提交。请逐项核对后手动点「提交」。" };
      },
    },

    "travel-resubmit-history": {
      description: "找某出差人最近一张历史单点「重新提交」，只改出差理由与各段出行方式/出发城市/到达城市/开始时间/结束时间，逐项回读核对，不提交。找不到单/按钮/字段返回 error 并停下。",
      annotations: { consequentialHint: true },
      inputSchema: {
        type: "object",
        required: ["traveler"],
        properties: {
          traveler: { type: "string" },
          reason: { type: "string" },
          legs: {
            type: "array",
            items: {
              type: "object",
              properties: {
                mode: { type: "string" }, from: { type: "string" }, to: { type: "string" },
                start: { type: "string" }, end: { type: "string" },
              },
            },
          },
        },
      },
      execute: async (input) => {
        const traveler = String((input && input.traveler) || "").trim();
        const reason = input && input.reason ? String(input.reason) : "";
        const legs = input && Array.isArray(input.legs) ? input.legs : [];
        if (!traveler) return { error: "缺少 traveler（出差人姓名），未做任何点击" };
        if (!reason && !legs.length) return { error: "reason 与 legs 至少给一项，未做任何点击" };
        // 已在表单页时不找历史单，避免误点；要求先回我的申请/历史列表
        let found = findResubmitButton(traveler);
        if (!found) {
          const entry = [...document.querySelectorAll("button,a,span,div,p")].filter(
            (e) => visible(e) && ["更多申请", "我的申请"].includes(norm(e.textContent)) && e.children.length <= 2)
            .sort((a, b) => norm(a.textContent) === "更多申请" ? -1 : 1).shift();
          if (entry) {
            entry.click();
            const deadline = Date.now() + 8000;
            while (Date.now() < deadline && !found) { await sleep(300); found = findResubmitButton(traveler); }
          }
        }
        if (!found) {
          const cards = [...document.querySelectorAll("div,li")].filter((e) => visible(e)
            && (e.textContent || "").includes("出行人") && (e.textContent || "").includes(traveler)
            && (e.textContent || "").length < 800);
          const inner = cards.sort((a, b) => a.textContent.length - b.textContent.length)[0];
          // 真机实测：最小匹配是卡内「出行人」行，点它无效；须爬到整卡 .applyItem-box
          const card = inner && (inner.closest(".applyItem-box") || inner.closest(".batch-apply-item-card") || inner);
          if (card) {
            card.scrollIntoView({ block: "center" });
            card.click();
            const deadline2 = Date.now() + 8000;
            while (Date.now() < deadline2 && !found) { await sleep(300); found = findResubmitButton(traveler) || findResubmitButton(""); }
          }
        }
        if (!found) return { error: `未找到「${traveler}」历史单的「重新提交」按钮（已尝试进入我的申请并打开历史单），未乱点`, excerpt: (document.body.innerText || "").slice(0, 800) };
        found.btn.click();
        if (!(await waitForApplyForm())) return { error: "点「重新提交」后表单未出现（页面可能已改版或需登录），已停下，未提交", sourceCard: found.cardText };
        const LEG_FIELDS = [["mode", "出行方式"], ["from", "出发城市"], ["to", "到达城市"], ["start", "开始时间"], ["end", "结束时间"]];
        const plan = [];
        if (reason) plan.push({ label: "出差理由", value: reason, nth: 0, leg: null });
        legs.forEach((leg, i) => {
          for (const [key, label] of LEG_FIELDS)
            if (leg && leg[key]) plan.push({ label, value: String(leg[key]), nth: i, leg: i + 1 });
        });
        const filled = [];
        for (const item of plan) {
          const r = await fillField(item.label, item.value, item.nth);
          filled.push({ leg: item.leg, ...r });
          if (!r.ok) return { error: `字段「${item.label}」${item.leg ? "（第" + item.leg + "段）" : ""}填写失败：${r.error || "选择器失效"}，已停下，未提交`, filled, sourceCard: found.cardText };
        }
        const readback = plan.map((item) => {
          const actual = readFieldValue(item.label, item.nth);
          return { leg: item.leg, label: item.label, expected: item.value, actual,
            match: actual !== null && norm(actual).includes(norm(item.value)) };
        });
        // 历史单带出的关键字段一并回读，供人核对（只读，不改）
        const carried = {};
        for (const f of ["出差人", "出行目的", "项目名称", "申请部门（报销部门）"]) carried[f] = readFieldValue(f);
        const mismatched = readback.filter((r) => !r.match);
        return {
          ok: mismatched.length === 0, traveler, sourceCard: found.cardText,
          filled, readback, carried,
          ...(mismatched.length ? { error: "回读核对有不一致项，请人工核对，未提交" } : {}),
          note: "历史单已重新提交为草稿并改好指定字段，未提交。请逐项核对后手动点「提交」。",
        };
      },
    },
  };

  // 双注册：WebMCP 标准 API（浏览器支持时）+ 扩展自有注册表（Hermes/侧栏经 postMessage 调用）
  window.__travelTools = { version: VERSION, names: Object.keys(tools), log };
  if ("modelContext" in document) {
    const controller = new AbortController();
    (async () => {
      for (const [name, t] of Object.entries(tools)) {
        try {
          await document.modelContext.registerTool({
            name, description: t.description, annotations: t.annotations,
            ...(t.inputSchema ? { inputSchema: t.inputSchema } : {}),
            execute: async (input) => {
              let r;
              try { r = await t.execute(input || {}); } catch (e) { r = { error: String((e && e.message) || e) }; }
              audit(name, !r.error, r.error);
              return r;
            },
          }, { signal: controller.signal });
        } catch (e) { audit(name, false, "register: " + e.message); }
      }
    })();
  }
  window.addEventListener("message", async (ev) => {
    if (ev.source !== window || ev.data?.type !== "travel-tool-call") return;
    const { id, name, input } = ev.data;
    const t = tools[name];
    const result = t ? await t.execute(input || {}).catch((e) => ({ error: e.message })) : { error: "未知工具 " + name };
    audit(name, !result.error, result.error);
    window.postMessage({ type: "travel-tool-result", id, result }, location.origin);
  });
  const badge=document.createElement("div");badge.id="travel-tools-badge";badge.textContent="差旅工具 v"+VERSION+" 已就绪";badge.style.cssText="position:fixed;left:8px;bottom:8px;z-index:99999;background:#111827;color:#fff;font-size:12px;padding:4px 8px;border-radius:999px;opacity:.85";document.body.appendChild(badge);

  if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (msg && msg.type === "travel-tool-call" && tools[msg.tool]) {
        tools[msg.tool].execute(msg.args || {}).then(r => sendResponse(r)).catch(e => sendResponse({ error: String(e && e.message || e) }));
        return true;
      }
    });
  }
  audit("init", true, "tools=" + Object.keys(tools).join(",") + " webmcp=" + ("modelContext" in document));
})();
