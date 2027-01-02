let activeView = "split";
let inputFiles = [];
let selectedInputPaths = new Set();
let managerMods = [];
let selectedComparePaths = new Set();
let savedSelectedInputPaths = null;
let savedSelectedComparePaths = null;
let inputListLoaded = false;
let modListLoaded = false;
let listSourceDir = "";
let inspectData = null;
let lastCleanFiles = [];
let pollTimer = null;
let activeJobAction = "";

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtMB(bytes) {
  const b = Number(bytes || 0);
  if (b >= 1024 * 1024 * 1024) return (b / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  return (b / (1024 * 1024)).toFixed(2) + " MB";
}
function updateLogLatest(text) {
  const el = document.getElementById("log_latest_line");
  if (!el) return;
  const parts = String(text || "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  el.textContent = parts.length ? parts[parts.length - 1] : "就绪。";
}
function logMsg(s) {
  const box = document.getElementById("log_box");
  box.textContent += (box.textContent === "就绪。" ? "" : "\n") + s;
  box.scrollTop = box.scrollHeight;
  updateLogLatest(box.textContent);
}
function clearLogBox() {
  const box = document.getElementById("log_box");
  if (box) box.textContent = "就绪。";
  updateLogLatest("就绪。");
}
function toggleLogDrawer(forceOpen) {
  const drawer = document.getElementById("log_drawer");
  const icon = document.getElementById("log_toggle_icon");
  if (!drawer) return;
  const willOpen = typeof forceOpen === "boolean" ? forceOpen : drawer.classList.contains("hidden");
  drawer.classList.toggle("hidden", !willOpen);
  if (icon) icon.textContent = willOpen ? "▾" : "▸";
}
function openEnvModal() {
  const el = document.getElementById("env_modal");
  if (el) el.classList.remove("hidden");
}
function closeEnvModal() {
  const el = document.getElementById("env_modal");
  if (el) el.classList.add("hidden");
}
function openGuideModal() {
  const el = document.getElementById("guide_modal");
  if (el) el.classList.remove("hidden");
}
function closeGuideModal() {
  const el = document.getElementById("guide_modal");
  if (el) el.classList.add("hidden");
}
let qaLoading = false;
async function refreshQaDoc(showFeedback = false) {
  if (qaLoading) return;
  qaLoading = true;
  const btn = document.getElementById("btn_refresh_qa");
  if (btn) { btn.disabled = true; btn.textContent = "刷新中..."; }
  try {
    const data = await api("/api/qa");
    const metaBar = document.getElementById("qa_meta_bar");
    const listEl = document.getElementById("qa_list");
    const pathEl = document.getElementById("qa_path_hint");
    if (metaBar) {
      metaBar.innerHTML = data.intro_html || "支持编辑独立 <code>QA.md</code> 后点击右上角「热刷新」立即生效。";
    }
    if (pathEl) {
      pathEl.textContent = data.mtime_str
        ? `文档：${data.path}（更新于 ${data.mtime_str}）`
        : `文档：${data.path || "QA.md"}`;
      pathEl.title = data.path || "";
    }
    if (listEl) {
      if (!data.items || !data.items.length) {
        listEl.innerHTML = `<div class="empty-state">暂无 QA 条目，请检查 <code>QA.md</code> 内容格式（使用 <code>## Q1 | 问题标题</code> 分节）。</div>`;
      } else {
        listEl.innerHTML = data.items.map(it => `
          <details class="qa-card"${it.default_open ? " open" : ""}>
            <summary><span class="qa-q"><span class="qa-num">${esc(it.num)}</span><span>${esc(it.question)}</span></span></summary>
            <div class="qa-body">${it.body_html || ""}</div>
          </details>
        `).join("");
      }
    }
    if (showFeedback) {
      logMsg(`已热刷新 QA 文档（${(data.items || []).length} 条，更新时间 ${data.mtime_str || "未知"}）。`);
    }
  } catch (e) {
    const metaBar = document.getElementById("qa_meta_bar");
    if (metaBar) metaBar.textContent = "读取 QA.md 失败：" + e.message;
  } finally {
    qaLoading = false;
    if (btn) { btn.disabled = false; btn.textContent = "🔄 热刷新"; }
  }
}
function openQaModal() {
  const el = document.getElementById("qa_modal");
  if (el) el.classList.remove("hidden");
  refreshQaDoc(false);
}
function closeQaModal() {
  const el = document.getElementById("qa_modal");
  if (el) el.classList.add("hidden");
}

async function api(url, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(url, opts);
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

const PREF_KEYS = ["manager_dir","mods_dir","moddata_dir","input_dir","input_mod","base_dir","out_dir","compare_dir","frosty_dir","game_dir","fuse_name","vehicle_mod_path","skin_mod_path"];
let saveTimer = null;
let activeTool = "vehicle";
let pickersCollapsed = false;

function scheduleSavePrefs() {
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(savePrefs, 350);
}

function getActiveInputs() {
  if (selectedInputPaths.size > 0) return Array.from(selectedInputPaths);
  const single = document.getElementById("input_mod").value.trim();
  return single ? [single] : [];
}

function getFuseScope() {
  const pending = getActiveInputs();
  const existing = Array.from(selectedComparePaths);
  const seen = new Set();
  const combined = [];
  [...pending, ...existing].forEach(p => {
    const key = String(p || "").trim().replace(/\//g, "\\").toLowerCase();
    if (!key || seen.has(key)) return;
    seen.add(key);
    combined.push(p);
  });
  return { pending, existing, combined };
}

function getModeTargetInputs() {
  return activeView === "fuse" ? getFuseScope().combined : getActiveInputs();
}

function togglePickersCollapsed(forceState) {
  pickersCollapsed = typeof forceState === "boolean" ? forceState : !pickersCollapsed;
  updateViewUI();
}

let fuseModulesExpanded = false;

function toggleFuseModulesPanel(forceState) {
  fuseModulesExpanded = (typeof forceState === "boolean") ? forceState : !fuseModulesExpanded;
  updateViewUI();
}

function quickInspectInFuse() {
  fuseModulesExpanded = true;
  updateViewUI();
  inspectMod();
}

function updateFuseAdvSummary() {
  const el = document.getElementById("fuse_adv_summary");
  if (!el) return;
  const splitCats = !!(document.getElementById("fuse_split_categories") || {}).checked;
  const mb = parseInt((document.getElementById("max_part_mb") || {}).value || "0", 10) || 0;
  const dec = ((document.getElementById("decisions_path") || {}).value || "").trim();
  const parts = [
    splitCats ? "按 7 类分包" : "直合总包",
    mb > 0 ? `单包上限 ${mb >= 1024 ? (mb / 1024) + "GB" : mb + "MB"}` : "不限体积",
  ];
  if (dec) parts.push("已指定决策表");
  el.textContent = parts.join(" · ");
}

function switchView(view, skipSave = false) {
  if (!["check", "split", "fuse", "tools"].includes(view)) view = "split";
  activeView = view;
  const modeEl = document.getElementById("output_mode");
  if (view === "split" || view === "fuse") {
    if (modeEl) modeEl.value = view;
  }
  if (!skipSave) savePrefs();
  updateViewUI();
  if (view === "tools") {
    switchTool(activeTool, true);
  }
}

function switchTool(tool, skipSave = false) {
  if (!["tuner", "weapon", "vehicle", "skin", "decisions", "env"].includes(tool)) tool = "tuner";
  activeTool = tool;
  ["tuner", "weapon", "vehicle", "skin", "decisions", "env"].forEach(t => {
    const tab = document.getElementById("tool_tab_" + t);
    const pane = document.getElementById("tool_pane_" + t);
    if (tab) tab.classList.toggle("active", t === tool);
    if (pane) pane.classList.toggle("hidden", t !== tool);
  });
  if (tool === "tuner") refreshTunerQuickPick();
  if (tool === "weapon") refreshWeaponQuickPick();
  if (tool === "vehicle") refreshVehicleQuickPick();
  if (tool === "skin") refreshSkinQuickPick();
  if (tool === "decisions") updateDecisionsHint();
  if (tool === "env") renderToolEnvCards();
  if (!skipSave) savePrefs();
  updateViewUI();
}

function runPrimaryAction() {
  if (activeView === "check") checkConflicts();
  else if (activeView === "tools") {
    if (activeTool === "tuner") scanTunerMod();
    else if (activeTool === "weapon") runWeaponRelocate();
    else if (activeTool === "vehicle") runVehicleRelocate();
    else if (activeTool === "skin") runSkinRelocate();
    else if (activeTool === "decisions") openDecisionsModal(false);
    else openEnvModal();
  }
  else startSplit();
}

function updateViewUI() {
  const isCheck = activeView === "check";
  const isSplit = activeView === "split";
  const isFuse = activeView === "fuse";
  const isTools = activeView === "tools";

  ["check", "split", "fuse", "tools"].forEach(v => {
    const btn = document.getElementById("nav_" + v);
    if (btn) btn.classList.toggle("active", activeView === v);
  });

  const collapseBar = document.getElementById("picker_collapse_bar");
  const grid = document.getElementById("picker_grid");
  const toolbox = document.getElementById("panel_toolbox");
  if (collapseBar) collapseBar.classList.toggle("hidden", isTools);
  if (grid) {
    grid.classList.toggle("dual", isCheck || isFuse);
    grid.classList.toggle("hidden", isTools || pickersCollapsed);
  }
  if (toolbox) toolbox.classList.toggle("hidden", !isTools);

  document.getElementById("panel_enabled").classList.toggle("hidden", isSplit || isTools);
  document.getElementById("panel_conflict_result").classList.toggle("hidden", !isCheck);
  document.getElementById("panel_fuse_opts").classList.toggle("hidden", !isFuse);

  const splitCats = !!(document.getElementById("fuse_split_categories") || {}).checked;
  const showModulesPanel = isSplit || (isFuse && (splitCats || fuseModulesExpanded));
  document.getElementById("panel_modules").classList.toggle("hidden", !showModulesPanel);
  const resPanel = document.getElementById("panel_split_results");
  if (resPanel) resPanel.classList.toggle("hidden", isCheck || isTools);
  document.getElementById("footer_split_opts").classList.toggle("hidden", isCheck || isTools || (isFuse && !splitCats));

  const fuseModBadge = document.getElementById("fuse_modules_badge");
  const fuseModToggleBtn = document.getElementById("btn_toggle_fuse_modules");
  if (fuseModBadge) {
    fuseModBadge.classList.toggle("hidden", !isFuse);
    fuseModBadge.textContent = splitCats ? "已开启按 7 类分包输出" : "内容预览与按类筛选（可选）";
  }
  if (fuseModToggleBtn) {
    fuseModToggleBtn.classList.toggle("hidden", !isFuse || splitCats);
  }

  const hintEl = document.getElementById("enabled_panel_hint");
  if (hintEl) hintEl.textContent = isFuse ? "勾选后会与左侧待处理 Mod 一并融合" : "用于与左侧待处理 Mod 比对冲突";

  const scope = getFuseScope();
  const pendingCnt = scope.pending.length;
  const enabledCnt = scope.existing.length;
  const totalFuseCnt = scope.combined.length;

  const navPending = document.getElementById("nav_cnt_pending");
  const navEnabled = document.getElementById("nav_cnt_enabled");
  if (navPending) navPending.textContent = String(pendingCnt);
  if (navEnabled) navEnabled.textContent = String(enabledCnt);

  const pickerSum = document.getElementById("picker_summary_text");
  const toggleBtn = document.getElementById("btn_toggle_pickers");
  if (pickerSum) {
    pickerSum.innerHTML = isSplit
      ? `<strong>Mod 选择区：</strong>已选待处理 Mod <strong>${pendingCnt}</strong> 个`
      : `<strong>Mod 选择区：</strong>已选待处理 <strong>${pendingCnt}</strong> 个 · 已启用 <strong>${enabledCnt}</strong> 个`;
  }
  if (toggleBtn) {
    toggleBtn.textContent = pickersCollapsed ? "▸ 展开 Mod 选择区" : "▾ 收起 Mod 选择区";
  }

  const titleEl = document.getElementById("view_title");
  const descEl = document.getElementById("view_desc");
  const modPanelTitle = document.getElementById("modules_panel_title");
  const modHintLine = document.getElementById("modules_hint_line");
  const footerScope = document.getElementById("footer_scope_text");
  const fuseBadge = document.getElementById("fuse_scope_badge");
  const btn = document.getElementById("btn_primary_action");

  if (isCheck) {
    if (titleEl) titleEl.textContent = "冲突检查";
    if (descEl) descEl.textContent = "比对「待处理 Mod」和「已启用 Mod」有没有互相覆盖的资源；无冲突可直接放入 Mod Manager，有冲突再切去拆分或融合。";
    if (footerScope) footerScope.textContent = `待检查 ${pendingCnt} 个 · 比对 ${enabledCnt} 个已启用`;
    if (btn && !btn.disabled) btn.textContent = "检查是否冲突";
  } else if (isSplit) {
    if (titleEl) titleEl.textContent = "Mod 拆分";
    if (descEl) descEl.textContent = "按勾选的分类把待处理 Mod 拆成带对应后缀的独立包，方便只保留或剔除其中某几项。";
    if (modPanelTitle) modPanelTitle.textContent = "包含内容与模块勾选（0~7 分类）";
    if (modHintLine) modHintLine.textContent = "先点「分析包含内容」查看分类：勾选大项（如 [3]）导出合并包（-3_Characters）；改勾下方子项（如 3a / 3b）则单独拆出 -3a_CharactersNew / -3b_CharactersModified，其余内容自动归入 -7_Features。";
    if (footerScope) footerScope.textContent = `仅拆分待处理 Mod：${pendingCnt} 个`;
    if (btn && !btn.disabled) btn.textContent = "开始 Mod 拆分";
  } else if (isFuse) {
    if (titleEl) titleEl.textContent = "Mod 融合";
    if (descEl) descEl.textContent = "把「待处理 Mod + 已启用 Mod」合并为融合包；可自动合并共享表，遇到同字段冲突可用决策表自由挑选。";
    if (modPanelTitle) modPanelTitle.textContent = splitCats ? "按 7 类分包勾选（0~7 分类）" : "按 0~7 分类筛选融合内容（可选）";
    if (modHintLine) modHintLine.textContent = splitCats
      ? "已开启「按 7 类分包输出」：可先点「分析包含内容」查看各分类体积，按需勾选要独立分出的分类（其余自动汇总进 7_Features）。"
      : "默认直接融合所选 Mod 的全部内容为单个总包；仅当你只想挑出其中某几类（如只合武器、不合地图）时，才需要点「分析包含内容」并勾选。";
    if (fuseBadge) fuseBadge.textContent = `待处理 ${pendingCnt} + 已启用 ${enabledCnt} = 去重 ${totalFuseCnt} 个`;
    if (footerScope) footerScope.textContent = `融合范围：去重后共 ${totalFuseCnt} 个 Mod`;
    if (btn && !btn.disabled) btn.textContent = "开始 Mod 融合";
  } else {
    if (titleEl) titleEl.textContent = "实用工具箱";
    if (descEl) descEl.textContent = "专项辅助小工具集中入口，不影响主线「冲突检查 / 拆分 / 融合」流程。";
    if (activeTool === "weapon") {
      const checkedWep = document.querySelectorAll(".wep-check:checked").length;
      if (footerScope) footerScope.textContent = checkedWep ? `已勾选 ${checkedWep} 把待转为新增武器 Mod 的武器` : "转为新增武器 Mod：请先扫描武器 Mod";
      if (btn && !btn.disabled) btn.textContent = "生成新增武器 Mod";
    } else if (activeTool === "vehicle") {
      const checkedVeh = document.querySelectorAll(".veh-check:checked").length;
      if (footerScope) footerScope.textContent = checkedVeh ? `已勾选 ${checkedVeh} 辆待转为新增载具 Mod 的载具` : "转为新增载具 Mod：请先扫描载具 Mod";
      if (btn && !btn.disabled) btn.textContent = "生成新增载具 Mod";
    } else if (activeTool === "skin") {
      const checkedSkin = document.querySelectorAll(".skin-check:checked").length;
      if (footerScope) footerScope.textContent = checkedSkin ? `已勾选 ${checkedSkin} 把待转为新增皮肤 Mod 的武器` : "转为新增皮肤 Mod：请先扫描武器贴图 Mod";
      if (btn && !btn.disabled) btn.textContent = "生成新增皮肤 Mod";
    } else if (activeTool === "tuner") {
      if (footerScope) footerScope.textContent = "BF1 参数调校工坊";
      if (btn && !btn.disabled) btn.textContent = "加载可调资产";
    } else if (activeTool === "decisions") {
      if (footerScope) footerScope.textContent = "冲突决策表管理";
      if (btn && !btn.disabled) btn.textContent = "打开决策表";
    } else {
      if (footerScope) footerScope.textContent = "原版资产缓存与目录管理";
      if (btn && !btn.disabled) btn.textContent = "打开环境设置";
    }
  }
  updateFuseAdvSummary();
  if (inspectData && (isSplit || isFuse)) renderModuleCards(true);
  updateSplitPreview();
  renderDupVersionWarn();
}

// ---- Multi-Version / Duplicate Mod Detection (live client mirror of split_mod.detect_mod_version_duplicates) ----
const MOD_BRACKET_VER_RE = /[\[\(（【]\s*(?:v|ver|version|rev|r|u|update|build)?\d+(?:[._-]\d+)*[a-z0-9._-]*\s*[\]\)）】]/gi;
const MOD_TRAILING_VER_RE = /[-_.\s]+(?:v|ver|version|rev|r|u|update|build)?\d+(?:[._-]\d+)*[a-z]?$/i;
const MOD_TRAILING_TAG_RE = /[-_.\s]+(?:u\d+|prototype|beta|alpha|test|final|full|lite|fix|hotfix|4k|2k|1k|hd|sd|repack|new|old)$/i;

function normalizeModFamilyKey(filename) {
  let stem = String(filename || "").trim().replace(/\.(?:fbmod|fbproject)$/i, "");
  stem = stem.replace(MOD_BRACKET_VER_RE, " ").trim();
  for (let i = 0; i < 6; i++) {
    let nxt = stem.replace(MOD_TRAILING_VER_RE, "").replace(MOD_TRAILING_TAG_RE, "").replace(/^[\s\-_.]+|[\s\-_.]+$/g, "");
    if (nxt === stem) break;
    stem = nxt;
  }
  const key = stem.replace(/[\s\-_.]+/g, "_").replace(/^_+|_+$/g, "").toLowerCase();
  return key.length >= 3 ? key : "";
}

function normalizeModTitleKey(title) {
  let txt = String(title || "").trim().replace(MOD_BRACKET_VER_RE, " ").trim();
  for (let i = 0; i < 6; i++) {
    let nxt = txt.replace(MOD_TRAILING_VER_RE, "").replace(MOD_TRAILING_TAG_RE, "").replace(/^[\s\-_./|]+|[\s\-_./|]+$/g, "");
    if (nxt === txt) break;
    txt = nxt;
  }
  const key = txt.replace(/[\s\-_./|]+/g, "_").replace(/^_+|_+$/g, "").toLowerCase();
  return key.length >= 4 ? key : "";
}

function pathBasename(p) {
  const parts = String(p || "").split(/[\\/]/);
  return parts[parts.length - 1] || "";
}

function detectDuplicateVersionsClient() {
  const inputByPath = new Map();
  inputFiles.forEach(f => inputByPath.set(String(f.path || "").replace(/\//g, "\\").toLowerCase(), f));
  const mgrByPath = new Map();
  managerMods.forEach(m => mgrByPath.set(String(m.path || "").replace(/\//g, "\\").toLowerCase(), m));

  const combined = [];
  const seenPaths = new Set();
  const pushItem = (p, source, lookup) => {
    const cleanP = String(p || "").trim();
    if (!cleanP) return;
    const normP = cleanP.replace(/\//g, "\\").toLowerCase();
    if (seenPaths.has(normP)) return;
    seenPaths.add(normP);
    const meta = lookup.get(normP) || {};
    const filename = meta.filename || pathBasename(cleanP);
    if (!filename) return;
    const title = meta.title || "";
    const display = meta.display || (title ? `${filename} (${title})` : filename);
    combined.push({
      path: cleanP,
      filename,
      title,
      display,
      source,
      source_label: source === "pending" ? "待处理" : "已启用",
      family_key: normalizeModFamilyKey(filename),
      title_key: normalizeModTitleKey(title),
    });
  };

  getActiveInputs().forEach(p => pushItem(p, "pending", inputByPath));
  if (activeView !== "split") {
    Array.from(selectedComparePaths).forEach(p => pushItem(p, "existing", mgrByPath));
  }
  if (combined.length < 2) return [];

  const parent = combined.map((_, i) => i);
  const find = x => { while (parent[x] !== x) { parent[x] = parent[parent[x]]; x = parent[x]; } return x; };
  const union = (a, b) => { const ra = find(a), rb = find(b); if (ra !== rb) parent[rb] = ra; };
  const byKey = new Map();
  combined.forEach((it, i) => {
    if (it.family_key) {
      const k = "fn:" + it.family_key;
      if (byKey.has(k)) union(i, byKey.get(k)); else byKey.set(k, i);
    }
    if (it.title_key) {
      const k = "tt:" + it.title_key;
      if (byKey.has(k)) union(i, byKey.get(k)); else byKey.set(k, i);
    }
  });
  const map = new Map();
  combined.forEach((it, i) => {
    const r = find(i);
    if (!map.has(r)) map.set(r, []);
    map.get(r).push(it);
  });
  const groups = [];
  map.forEach(members => {
    if (members.length < 2) return;
    const srcs = new Set(members.map(m => m.source));
    let scope = "existing_only", scope_label = "已启用内部";
    if (srcs.has("pending") && srcs.has("existing")) { scope = "cross"; scope_label = "待处理 ↔ 已启用"; }
    else if (srcs.has("pending")) { scope = "pending_only"; scope_label = "待处理内部"; }
    groups.push({ family: members[0].family_key || members[0].filename, scope, scope_label, items: members });
  });
  const rank = { cross: 0, pending_only: 1, existing_only: 2 };
  groups.sort((a, b) => (rank[a.scope] - rank[b.scope]) || a.family.localeCompare(b.family));
  return groups;
}

function buildDupGroupsHtml(groups) {
  if (!groups || !groups.length) return "";
  const itemsHtml = groups.slice(0, 12).map(g => {
    const listTxt = (g.items || []).map(it => {
      const label = it.display || (it.title ? `${it.filename} (${it.title})` : it.filename);
      return `<code>[${esc(it.source_label || (it.source === "pending" ? "待处理" : "已启用"))}] ${esc(label)}</code>`;
    }).join(" ↔ ");
    return `<li style="margin:3px 0;"><span class="tag-warn">${esc(g.scope_label || "")}</span> ${listTxt}</li>`;
  }).join("");
  const more = groups.length > 12 ? `<div class="muted" style="margin-top:4px;">另有 ${groups.length - 12} 组多版本重复项。</div>` : "";
  return `
    <div class="banner banner-warn" style="margin-top:0;">
      <strong>⚠ 检测到同一 Mod 存在多个版本（共 ${groups.length} 组）：</strong>
      <div class="muted" style="margin-top:2px;">同一 Mod 同时勾选多个版本会导致重复加载或大面积冲突，建议取消勾选旧版本后再继续。</div>
      <ul style="margin:6px 0 0 18px; padding:0; list-style:disc;">${itemsHtml}</ul>
      ${more}
    </div>
  `;
}

function renderDupVersionWarn() {
  const el = document.getElementById("dup_version_warn");
  if (!el) return;
  el.innerHTML = buildDupGroupsHtml(detectDuplicateVersionsClient());
}

function updateSharedPolicyHint() {
  const el = document.getElementById("shared_policy_hint");
  const bar = document.getElementById("footer_split_opts");
  const chk = document.getElementById("use_shared_base");
  const useShared = !!(chk && chk.checked);
  if (bar) bar.classList.toggle("is-active", useShared);
  if (!el) return;
  el.classList.toggle("hidden", !useShared);
  if (useShared) {
    el.innerHTML = `共用新增资产将抽离到 <code>0_Shared.fbmod</code>，启用任意子包时<strong>必须同时勾选</strong>它`;
  }
}

function updateEnvSummary() {
  const items = [
    { label: "Mod Manager", ok: !!document.getElementById("manager_dir").value.trim() },
    { label: "原版缓存", ok: !!document.getElementById("base_dir").value.trim() },
    { label: "保存目录", ok: !!document.getElementById("out_dir").value.trim() },
  ];
  const el = document.getElementById("env_summary_chips");
  if (el) {
    el.innerHTML = items.map(it =>
      `<span class="env-chip${it.ok ? " ok" : ""}" onclick="openEnvModal()">${it.ok ? "✓" : "○"} ${esc(it.label)}</span>`
    ).join("");
  }
  const allOk = items.every(it => it.ok);
  const missingLabels = items.filter(it => !it.ok).map(it => it.label);
  const navEnv = document.getElementById("nav_env");
  const navEnvSub = document.getElementById("nav_env_sub");
  if (navEnv) {
    navEnv.classList.toggle("nav-env-ok", allOk);
    navEnv.classList.toggle("nav-env-warn", !allOk);
  }
  if (navEnvSub) {
    navEnvSub.textContent = allOk
      ? "✓ 路径与原版资产已就绪"
      : `⚠ 待配置：${missingLabels.join(" / ")}`;
  }
}

document.querySelectorAll('input[name="cmp_mode"]').forEach(el => {
  el.addEventListener("change", () => {
    savePrefs();
    syncCompareMode(el.value);
  });
});
document.getElementById("manager_dir").addEventListener("change", () => {
  const md = document.getElementById("manager_dir").value.trim();
  const modsEl = document.getElementById("mods_dir");
  if (md && !modsEl.value.trim()) {
    modsEl.value = md.replace(/[\\/]+$/, "") + "\\Mods\\bf1";
  }
  savePrefs();
  refreshPacks(true);
});
document.getElementById("moddata_dir").addEventListener("change", () => {
  const mdd = document.getElementById("moddata_dir").value.trim();
  const gameEl = document.getElementById("game_dir");
  if (mdd && !gameEl.value.trim() && /[\\/]ModData[\\/]?$/i.test(mdd)) {
    gameEl.value = mdd.replace(/[\\/]ModData[\\/]?$/i, "");
  }
  savePrefs();
  refreshPacks(true);
});
document.getElementById("game_dir").addEventListener("change", () => {
  const gd = document.getElementById("game_dir").value.trim();
  const mddEl = document.getElementById("moddata_dir");
  if (gd && !mddEl.value.trim()) {
    mddEl.value = gd.replace(/[\\/]+$/, "") + "\\ModData";
  }
  savePrefs();
  refreshPacks(true);
});
document.getElementById("compare_dir").addEventListener("change", () => {
  savePrefs();
  const mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  if (mode === "custom" && document.getElementById("compare_dir").value.trim()) {
    refreshModList(true);
  }
});
document.getElementById("input_dir").addEventListener("change", () => {
  savedSelectedInputPaths = null;
  savePrefs();
  if (document.getElementById("input_dir").value.trim()) refreshInputList(true);
});
document.getElementById("input_recursive").addEventListener("change", () => {
  savePrefs();
  if (document.getElementById("input_dir").value.trim()) refreshInputList(true);
});
document.getElementById("use_shared_base").addEventListener("change", () => {
  updateSharedPolicyHint();
  savePrefs();
});
document.getElementById("fuse_split_categories").addEventListener("change", () => {
  const checked = !!document.getElementById("fuse_split_categories").checked;
  fuseModulesExpanded = checked;
  updateViewUI();
  savePrefs();
});
const _autoSkinChk = document.getElementById("fuse_auto_convert_skins");
if (_autoSkinChk) _autoSkinChk.addEventListener("change", () => { savePrefs(); });
document.getElementById("fuse_conflict_policy").addEventListener("change", () => { updateFusePolicyHint(); savePrefs(); });
function updateFusePolicyHint() {
  const el = document.getElementById("fuse_conflict_policy");
  const hint = document.getElementById("fuse_conflict_policy_hint");
  if (!el || !hint) return;
  if (el.value === "whole_mod") {
    hint.innerHTML = "<strong>整包隔离（最稳妥）：</strong>仅对未在上方决策表裁决的剩余硬冲突生效——若某个 Mod 仍残留未决硬冲突，该 Mod <strong>整包不进总包</strong>，原封不动输出为「冲突独立包」，零半截拆包风险。";
  } else {
    hint.innerHTML = "<strong>仅隔离未决冲突资产：</strong>若跳过决策表或仍有未裁决冲突，不冲突部分全部并入总包，仅将剩余硬冲突资产单独输出为「冲突独立包」；若已在上方决策表全部裁决，此项不会触发。";
  }
}
document.getElementById("max_part_mb").addEventListener("change", () => { updateFuseAdvSummary(); savePrefs(); });
["mods_dir","input_mod","base_dir","out_dir","frosty_dir","fuse_name","vehicle_mod_path","skin_mod_path"].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener("change", () => {
    if (id === "input_mod") updateViewUI();
    if (id === "fuse_name" || id === "out_dir") syncDecisionsPathWithFuseName();
    savePrefs();
  });
});
PREF_KEYS.forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener("input", () => {
    if (id === "fuse_name" || id === "out_dir") syncDecisionsPathWithFuseName();
    scheduleSavePrefs();
  });
});

let prefsLoaded = false;

async function loadPrefs() {
  try {
    const p = await api("/api/prefs");
    PREF_KEYS.forEach(k => { if (p[k]) document.getElementById(k).value = p[k]; });
    if (!document.getElementById("fuse_name").value.trim()) document.getElementById("fuse_name").value = "Fused";
    document.getElementById("input_recursive").checked = !!p.input_recursive;
    document.getElementById("use_shared_base").checked = (p.shared_policy === "shared");
    document.getElementById("fuse_split_categories").checked = !!p.split_categories;
    const autoSkinEl = document.getElementById("fuse_auto_convert_skins");
    if (autoSkinEl) autoSkinEl.checked = (p.auto_convert_texture_skins !== false);
    const polEl = document.getElementById("fuse_conflict_policy");
    if (polEl) polEl.value = (p.conflict_policy === "whole_mod") ? "whole_mod" : "asset";
    const decEl = document.getElementById("decisions_path");
    if (decEl && p.decisions_path) decEl.value = p.decisions_path;
    syncDecisionsPathWithFuseName();
    updateFusePolicyHint();
    updateDecisionsHint();
    savedSelectedInputPaths = Array.isArray(p.selected_input_paths) ? p.selected_input_paths : null;
    savedSelectedComparePaths = Array.isArray(p.selected_compare_paths) ? p.selected_compare_paths : null;
    const initMode = p.output_mode === "fuse" ? "fuse" : "split";
    const initView = ["check", "split", "fuse", "tools"].includes(p.active_view) ? p.active_view : initMode;
    activeTool = ["tuner", "weapon", "vehicle", "skin", "decisions", "env"].includes(p.active_tool) ? p.active_tool : "tuner";
    document.getElementById("output_mode").value = initMode;
    if (p.max_part_mb !== undefined && p.max_part_mb !== null) document.getElementById("max_part_mb").value = String(p.max_part_mb);
    if (p.input_sort) document.getElementById("input_sort").value = p.input_sort;
    if (p.mod_sort) document.getElementById("mod_sort").value = p.mod_sort;
    const savedMode = p.cmp_mode || "all";
    const radio = document.querySelector(`input[name="cmp_mode"][value="${savedMode}"]`);
    if (radio) radio.checked = true;
    document.getElementById("custom_dir_row").classList.toggle("hidden", savedMode !== "custom");
    updateEnvSummary();
    updateSharedPolicyHint();
    switchView(initView, true);
    refreshQaDoc(false);
    const coreFilled = !!(p.manager_dir && p.base_dir && p.out_dir);
    if (!coreFilled) openEnvModal();
    if (p.manager_dir || p.moddata_dir) refreshPacks(true);
    if (p.input_dir) refreshInputList(true);
    if (p.mods_dir || p.manager_dir || (savedMode === "custom" && p.compare_dir)) {
      syncCompareMode(savedMode);
    }
  } catch (e) {
    updateEnvSummary();
    updateSharedPolicyHint();
    switchView("split", true);
  } finally {
    prefsLoaded = true;
  }
}

async function savePrefs() {
  if (!prefsLoaded) return;
  updateEnvSummary();
  updateViewUI();
  const body = {};
  PREF_KEYS.forEach(k => { body[k] = document.getElementById(k).value.trim(); });
  body.input_recursive = document.getElementById("input_recursive").checked;
  body.shared_policy = document.getElementById("use_shared_base").checked ? "shared" : "duplicate";
  body.split_categories = document.getElementById("fuse_split_categories").checked;
  const autoSkinEl = document.getElementById("fuse_auto_convert_skins");
  body.auto_convert_texture_skins = autoSkinEl ? autoSkinEl.checked : true;
  const polEl = document.getElementById("fuse_conflict_policy");
  body.conflict_policy = polEl ? polEl.value : "asset";
  const decEl = document.getElementById("decisions_path");
  body.decisions_path = decEl ? decEl.value.trim() : "";
  body.output_mode = document.getElementById("output_mode").value;
  body.active_view = activeView;
  body.active_tool = activeTool;
  body.max_part_mb = document.getElementById("max_part_mb").value;
  body.input_sort = document.getElementById("input_sort").value;
  body.mod_sort = document.getElementById("mod_sort").value;
  if (inputListLoaded) {
    body.selected_input_paths = Array.from(selectedInputPaths);
    savedSelectedInputPaths = body.selected_input_paths;
  }
  if (modListLoaded) {
    body.selected_compare_paths = Array.from(selectedComparePaths);
    savedSelectedComparePaths = body.selected_compare_paths;
  }
  const checkedMode = document.querySelector('input[name="cmp_mode"]:checked');
  body.cmp_mode = checkedMode ? checkedMode.value : "all";
  try { await api("/api/prefs", "POST", body); } catch (e) {}
}

async function browse(kind, targetId) {
  let initial = document.getElementById(targetId).value.trim();
  if (targetId === "compare_dir" && !initial) {
    initial = document.getElementById("moddata_dir").value.trim();
  } else if (targetId === "decisions_path" && !initial) {
    initial = document.getElementById("out_dir").value.trim();
  }
  const titleMap = {
    manager_dir: "选择 Frosty Mod Manager 安装目录",
    moddata_dir: "选择《战地 1》ModData 目录",
    mods_dir: "选择 Mod Manager 的 .fbmod 目录",
    input_dir: "选择包含 .fbmod / .fbproject 的文件夹",
    input_mod: "选择单个 .fbmod 或 .fbproject 文件",
    base_dir: "选择原版资产对照缓存目录",
    out_dir: "选择输出保存目录",
    frosty_dir: "选择 Frosty Editor 安装目录",
    game_dir: "选择《战地 1》游戏根目录",
    compare_dir: "选择 ModData 预设子目录或自定义 .fbmod 目录",
    vehicle_mod_path: "选择原版覆盖型载具 .fbmod 文件",
    skin_mod_path: "选择武器贴图/外观 .fbmod 文件",
    decisions_path: "选择冲突决策表 (.json) 文件",
  };
  const chosen = await openFsPicker(kind, initial, titleMap[targetId] || (kind === "dir" ? "选择目录" : "选择文件"));
  if (!chosen) return;
  document.getElementById(targetId).value = chosen;
  if (targetId === "manager_dir" && !document.getElementById("mods_dir").value.trim()) {
    document.getElementById("mods_dir").value = chosen.replace(/[\\/]+$/, "") + "\\Mods\\bf1";
  } else if (targetId === "game_dir" && !document.getElementById("moddata_dir").value.trim()) {
    document.getElementById("moddata_dir").value = chosen.replace(/[\\/]+$/, "") + "\\ModData";
  } else if (targetId === "moddata_dir" && !document.getElementById("game_dir").value.trim() && /[\\/]ModData[\\/]?$/i.test(chosen)) {
    document.getElementById("game_dir").value = chosen.replace(/[\\/]ModData[\\/]?$/i, "");
  }
  if (targetId === "decisions_path") updateDecisionsHint();
  savePrefs();
  if (targetId === "compare_dir") {
    const mode = document.querySelector('input[name="cmp_mode"]:checked').value;
    if (mode === "custom") refreshModList(true);
  } else if (targetId === "moddata_dir" || targetId === "manager_dir" || targetId === "game_dir") {
    refreshPacks(true);
  } else if (targetId === "input_dir") {
    savedSelectedInputPaths = null;
    refreshInputList(true);
  }
}

// ---- Built-in pure-Chinese File/Folder Picker Modal ----
let fsState = { kind: "dir", curPath: "", parent: "", selectedFile: "", dirs: [], files: [], resolve: null };

function _isFsFileKind(kind) {
  return kind === "file" || kind === "json";
}

function openFsPicker(kind, initial, title) {
  return new Promise(resolve => {
    const isFile = _isFsFileKind(kind);
    fsState = { kind, curPath: "", parent: "", selectedFile: "", dirs: [], files: [], resolve };
    document.getElementById("fs_modal_title").textContent = title || (isFile ? "选择文件" : "选择目录");
    document.getElementById("fs_btn_mkdir").classList.toggle("hidden", isFile);
    document.getElementById("fs_btn_ok").textContent = isFile ? "确定选择" : "选择当前目录";
    document.getElementById("fs_filter").value = "";
    document.getElementById("fs_modal").classList.remove("hidden");
    fsLoadDir(initial || "");
  });
}

function closeFsPicker(result = "") {
  document.getElementById("fs_modal").classList.add("hidden");
  const cb = fsState.resolve;
  fsState.resolve = null;
  if (cb) cb(result || "");
}

const FS_ICON_DRIVE = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="12" x2="2" y2="12"></line><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"></path><line x1="6" y1="16" x2="6.01" y2="16"></line><line x1="10" y1="16" x2="10.01" y2="16"></line></svg>`;

function fsRenderBreadcrumbs(rawPath) {
  const el = document.getElementById("fs_breadcrumbs");
  if (!el) return;
  const clean = (rawPath || "").trim();
  if (!clean) { el.innerHTML = ""; return; }
  const isWin = /^[A-Za-z]:/.test(clean);
  const parts = [];
  if (isWin) {
    const m = clean.match(/^([A-Za-z]:\\?)(.*)$/);
    const root = m[1].endsWith("\\") ? m[1] : m[1] + "\\";
    const rest = (m[2] || "").split(/[\\/]+/).filter(Boolean);
    let acc = root;
    parts.push({ label: root, path: root });
    rest.forEach(seg => {
      acc = acc.endsWith("\\") ? (acc + seg) : (acc + "\\" + seg);
      parts.push({ label: seg, path: acc });
    });
  } else {
    const rest = clean.split("/").filter(Boolean);
    let acc = "/";
    parts.push({ label: "/", path: "/" });
    rest.forEach(seg => {
      acc = acc === "/" ? ("/" + seg) : (acc + "/" + seg);
      parts.push({ label: seg, path: acc });
    });
  }
  el.innerHTML = parts.map((seg, i) => {
    const isLast = i === parts.length - 1;
    const sep = i > 0 ? `<span class="fs-crumb-sep">›</span>` : "";
    if (isLast) return `${sep}<span class="fs-crumb current">${esc(seg.label)}</span>`;
    const enc = encodeURIComponent(seg.path);
    return `${sep}<button class="fs-crumb" onclick="fsLoadDir(decodeURIComponent('${enc}'))">${esc(seg.label)}</button>`;
  }).join("");
}

async function fsLoadDir(path) {
  try {
    const res = await api("/api/fs_list", "POST", { path, kind: fsState.kind });
    fsState.curPath = res.path || "";
    fsState.parent = res.parent || "";
    fsState.dirs = res.dirs || [];
    fsState.files = res.files || [];
    fsState.selectedFile = "";
    document.getElementById("fs_path_input").value = fsState.curPath;
    document.getElementById("fs_btn_up").disabled = !fsState.parent;
    const curUpper = fsState.curPath.toUpperCase();
    document.getElementById("fs_drives").innerHTML = (res.drives || []).map(d => {
      const active = curUpper.startsWith(d.toUpperCase()) ? " active" : "";
      const enc = encodeURIComponent(d);
      return `<button class="fs-drive-btn${active}" onclick="fsLoadDir(decodeURIComponent('${enc}'))">${FS_ICON_DRIVE}<span>${esc(d)}</span></button>`;
    }).join("");
    fsRenderBreadcrumbs(fsState.curPath);
    fsRenderList();
    fsUpdateSelectionText();
  } catch (e) {
    alert("读取目录失败：" + e.message);
  }
}

function fsUpdateSelectionText() {
  const el = document.getElementById("fs_selected_label");
  if (_isFsFileKind(fsState.kind)) {
    const defaultPrompt = fsState.kind === "json" ? "请点击选择一个 .json 决策表文件" : "请点击选择一个 .fbmod 或 .fbproject 文件";
    const txt = fsState.selectedFile || defaultPrompt;
    el.textContent = txt;
    el.title = txt;
    document.getElementById("fs_btn_ok").disabled = !fsState.selectedFile;
  } else {
    const txt = fsState.curPath || "";
    el.textContent = txt;
    el.title = txt;
    document.getElementById("fs_btn_ok").disabled = !fsState.curPath;
  }
}

function fsRenderList() {
  const q = document.getElementById("fs_filter").value.trim().toLowerCase();
  const box = document.getElementById("fs_list");
  const badge = document.getElementById("fs_count_badge");
  const isFile = _isFsFileKind(fsState.kind);
  const dirs = fsState.dirs.filter(d => !q || d.name.toLowerCase().includes(q));
  const files = isFile ? fsState.files.filter(f => !q || f.name.toLowerCase().includes(q)) : [];
  if (badge) {
    badge.textContent = isFile
      ? `${dirs.length} 个文件夹 · ${files.length} 个文件`
      : `${dirs.length} 个文件夹`;
  }
  if (!dirs.length && !files.length) {
    const emptyFileTip = fsState.kind === "json" ? "此目录下暂无子文件夹或 .json 决策表文件" : "此目录下暂无子文件夹或 .fbmod / .fbproject 文件";
    const tip = q ? "没有匹配当前筛选条件的项目" : (isFile ? emptyFileTip : "此目录下没有子文件夹");
    box.innerHTML = `<div class="fs-empty"><svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" style="opacity:.45;"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path></svg><div>${tip}</div></div>`;
    return;
  }
  const dHtml = dirs.map(d => {
    const enc = encodeURIComponent(d.path);
    return `<div class="fs-row" onclick="fsLoadDir(decodeURIComponent('${enc}'))"><span class="fs-row-name"><span class="fs-row-icon dir"></span><span>${esc(d.name)}</span></span><span class="fs-row-meta"><span>文件夹</span><span class="fs-chevron">›</span></span></div>`;
  }).join("");
  const fHtml = files.map(f => {
    const enc = encodeURIComponent(f.path);
    const sel = fsState.selectedFile === f.path ? " selected" : "";
    const isProj = f.ext === ".fbproject";
    const isJson = f.ext === ".json";
    const badgeHtml = isJson ? `<span class="tag-fbproj">json</span>` : (isProj ? `<span class="tag-fbproj">fbproject</span>` : `<span class="tag-fbmod">fbmod</span>`);
    return `<div class="fs-row${sel}" onclick="fsPickFile(decodeURIComponent('${enc}'))" ondblclick="fsPickFile(decodeURIComponent('${enc}')); fsConfirm();"><span class="fs-row-name"><span class="fs-row-icon ${isProj ? "proj" : "file"}"></span><span>${esc(f.name)}</span></span><span class="fs-row-meta">${badgeHtml}<span>${fmtMB(f.size)}</span></span></div>`;
  }).join("");
  box.innerHTML = dHtml + fHtml;
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    const fsModal = document.getElementById("fs_modal");
    if (fsModal && !fsModal.classList.contains("hidden")) { closeFsPicker(""); return; }
    const guideModal = document.getElementById("guide_modal");
    if (guideModal && !guideModal.classList.contains("hidden")) { closeGuideModal(); return; }
    const qaModal = document.getElementById("qa_modal");
    if (qaModal && !qaModal.classList.contains("hidden")) { closeQaModal(); return; }
    const decModal = document.getElementById("decisions_modal");
    if (decModal && !decModal.classList.contains("hidden")) { closeDecisionsModal(); return; }
    const envModal = document.getElementById("env_modal");
    if (envModal && !envModal.classList.contains("hidden")) { closeEnvModal(); return; }
  }
});

function fsPickFile(path) {
  fsState.selectedFile = path;
  fsRenderList();
  fsUpdateSelectionText();
}

function fsGoUp() {
  if (fsState.parent) fsLoadDir(fsState.parent);
}

function fsGoTyped() {
  const p = document.getElementById("fs_path_input").value.trim();
  if (p) fsLoadDir(p);
}

async function fsMakeDir() {
  const name = prompt("请输入新文件夹名称：", "");
  if (!name || !name.trim()) return;
  try {
    const res = await api("/api/fs_mkdir", "POST", { parent: fsState.curPath, name: name.trim() });
    await fsLoadDir(res.path);
  } catch (e) {
    alert("新建文件夹失败：" + e.message);
  }
}

function fsConfirm() {
  if (_isFsFileKind(fsState.kind)) {
    if (!fsState.selectedFile) return;
    closeFsPicker(fsState.selectedFile);
  } else {
    if (!fsState.curPath) return;
    closeFsPicker(fsState.curPath);
  }
}


async function refreshPacks(silent = false) {
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const moddata_dir = document.getElementById("moddata_dir").value.trim();
  if (!manager_dir && !moddata_dir) return;
  try {
    const res = await api("/api/list_packs", "POST", { manager_dir, moddata_dir });
    const packs = res.packs || [];
    const sel = document.getElementById("moddata_pack_select");
    const prev = sel.value;
    sel.innerHTML = `<option value="">（选择 ModData 预设子目录）</option>` +
      packs.map(pk => `<option value="${esc(pk)}">${esc(pk)}</option>`).join("");
    if (prev && packs.includes(prev)) sel.value = prev;
  } catch (e) {
    if (!silent) alert("刷新预设列表失败：" + e.message);
  }
}

function onPackSelectChange() {
  const pk = document.getElementById("moddata_pack_select").value;
  if (!pk) return;
  const mdd = document.getElementById("moddata_dir").value.trim();
  document.getElementById("compare_dir").value = mdd ? (mdd.replace(/[\\/]+$/, "") + "\\" + pk) : pk;
  savePrefs();
  refreshModList(true);
}

// ---- Pending Mods ----
function updateInputListInfo() {
  let nMod = 0, nProj = 0;
  selectedInputPaths.forEach(p => {
    if (p.toLowerCase().endsWith(".fbproject")) nProj++; else nMod++;
  });
  document.getElementById("input_list_info").textContent =
    `共扫描到 ${inputFiles.length} 个文件，已勾选 ${nMod} 个 .fbmod、${nProj} 个 .fbproject`;
  updateViewUI();
}

async function refreshInputList(silent = false) {
  const input_dir = document.getElementById("input_dir").value.trim();
  const recursive = document.getElementById("input_recursive").checked;
  if (!input_dir) {
    if (!silent) alert("请先选择「Mod 文件夹（批量）」");
    return;
  }
  await savePrefs();
  try {
    const res = await api("/api/list_inputs", "POST", { input_dir, recursive });
    inputFiles = res.files || [];
    if (silent && savedSelectedInputPaths !== null) {
      const savedSet = new Set(savedSelectedInputPaths.map(p => String(p || "").replace(/\//g, "\\").toLowerCase()));
      selectedInputPaths = new Set(
        inputFiles.filter(f => savedSet.has(String(f.path || "").replace(/\//g, "\\").toLowerCase())).map(f => f.path)
      );
    } else {
      selectedInputPaths = new Set(inputFiles.map(f => f.path));
    }
    inputListLoaded = true;
    document.getElementById("input_list").classList.remove("hidden");
    renderInputList();
    updateInputListInfo();
    if (!silent) savePrefs();
  } catch (e) {
    if (!silent) alert("扫描 Mod 文件夹失败：" + e.message);
  }
}

function toggleInputItem(path, checked) {
  if (checked) selectedInputPaths.add(path);
  else selectedInputPaths.delete(path);
  updateInputListInfo();
  savePrefs();
}

function selectAllInputs(checked) {
  if (!inputFiles.length) return;
  if (checked) inputFiles.forEach(f => selectedInputPaths.add(f.path));
  else selectedInputPaths.clear();
  renderInputList();
  updateInputListInfo();
  savePrefs();
}

function sortModItems(items, sortMode) {
  const arr = items.slice();
  const cmpName = (a, b) => String(a.display || "").localeCompare(String(b.display || ""), undefined, { numeric: true, sensitivity: "base" });
  if (sortMode === "name_desc") {
    arr.sort((a, b) => cmpName(b, a));
  } else if (sortMode === "size_desc") {
    arr.sort((a, b) => ((b.bytes || 0) - (a.bytes || 0)) || cmpName(a, b));
  } else if (sortMode === "size_asc") {
    arr.sort((a, b) => ((a.bytes || 0) - (b.bytes || 0)) || cmpName(a, b));
  } else {
    arr.sort(cmpName);
  }
  return arr;
}

function renderInputList() {
  const box = document.getElementById("input_list");
  const q = document.getElementById("input_filter").value.trim().toLowerCase();
  const sortMode = (document.getElementById("input_sort") || {}).value || "name_asc";
  const items = sortModItems(inputFiles.filter(f => !q || f.display.toLowerCase().includes(q)), sortMode);
  if (!items.length) {
    box.innerHTML = `<div class="muted" style="padding:8px;">没有匹配的 .fbmod 或 .fbproject 文件。</div>`;
    return;
  }
  box.innerHTML = items.map(f => {
    const checked = selectedInputPaths.has(f.path);
    const enc = encodeURIComponent(f.path);
    const isProj = f.file_type === "fbproject";
    const mainTitle = (f.title || "").trim() || f.rel_path || f.filename || f.display;
    const subFile = (f.title || "").trim() ? (f.rel_path || f.filename || "") : "";
    const tip = `${f.display || mainTitle}\n${f.path || ""}`;
    return `
      <label class="mod-item" title="${esc(tip)}">
        <input type="checkbox" ${checked ? "checked" : ""} onchange="toggleInputItem(decodeURIComponent('${enc}'), this.checked)" />
        <span class="mod-item-text">
          <span class="mod-item-title">${esc(mainTitle)}</span>
          ${subFile ? `<span class="mod-item-file">${esc(subFile)}</span>` : ""}
        </span>
        <span class="mod-item-side">
          <span class="${isProj ? "tag-fbproj" : "tag-fbmod"}">${isProj ? "fbproject" : "fbmod"}</span>
          <span class="mod-item-size">${fmtMB(f.bytes)}</span>
        </span>
      </label>
    `;
  }).join("");
}

// ---- Enabled Mods (Mod Manager) ----
let currentPackLabel = "Default";

function applySelectionForMode(mode) {
  selectedComparePaths = new Set();
  if (mode === "all") {
    managerMods.forEach(m => selectedComparePaths.add(m.path));
  } else if (mode === "selected") {
    if (savedSelectedComparePaths !== null) {
      const savedSet = new Set(savedSelectedComparePaths.map(p => String(p || "").replace(/\//g, "\\").toLowerCase()));
      managerMods.forEach(m => {
        if (savedSet.has(String(m.path || "").replace(/\//g, "\\").toLowerCase())) {
          selectedComparePaths.add(m.path);
        }
      });
    } else {
      managerMods.forEach(m => selectedComparePaths.add(m.path));
    }
  } else if (mode === "default" || mode === "custom") {
    managerMods.forEach(m => {
      if (m.enabled_pack || (mode === "default" && m.enabled_default)) selectedComparePaths.add(m.path);
    });
    if (mode === "custom" && selectedComparePaths.size === 0 && managerMods.length && listSourceDir === document.getElementById("compare_dir").value.trim()) {
      managerMods.forEach(m => selectedComparePaths.add(m.path));
    }
  }
}

function updateModListInfo() {
  const enabledCnt = managerMods.filter(m => m.enabled_pack || m.enabled_default).length;
  const srcLabel = listSourceDir ? ` · ${listSourceDir}` : "";
  document.getElementById("mod_list_info").textContent =
    `共 ${managerMods.length} 个 .fbmod（${currentPackLabel} 启用 ${enabledCnt} 个，已勾选 ${selectedComparePaths.size} 个）${srcLabel}`;
  updateViewUI();
}

async function syncCompareMode(mode) {
  document.getElementById("custom_dir_row").classList.toggle("hidden", mode !== "custom");
  if (mode === "selected") {
    if (managerMods.length === 0 && document.getElementById("mods_dir").value.trim()) {
      await refreshModList(true);
      return;
    }
    updateModListInfo();
    return;
  }
  if (mode === "custom") {
    refreshPacks(true);
    await refreshModList(true);
    return;
  }
  currentPackLabel = "Default";
  const targetDir = document.getElementById("mods_dir").value.trim();
  if (!targetDir) {
    managerMods = [];
    selectedComparePaths = new Set();
    listSourceDir = "";
    renderModList();
    updateModListInfo();
    return;
  }
  await refreshModList(true);
}

async function refreshModList(silent = false) {
  const mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  const baseModsDir = document.getElementById("mods_dir").value.trim();
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const compare_dir = document.getElementById("compare_dir").value.trim();
  let reqModsDir = baseModsDir;
  let pack = "Default";
  if (mode === "custom" && compare_dir) {
    const parts = compare_dir.replace(/[\\/]+$/, "").split(/[\\/]/);
    pack = parts[parts.length - 1] || "Default";
    currentPackLabel = pack;
    try {
      const direct = await api("/api/list_mods", "POST", { mods_dir: compare_dir, manager_dir, pack });
      if ((direct.mods || []).length > 0) {
        managerMods = direct.mods;
        listSourceDir = compare_dir;
        selectedComparePaths = new Set(managerMods.map(m => m.path));
        document.getElementById("mod_list").classList.remove("hidden");
        renderModList();
        updateModListInfo();
        return;
      }
    } catch (e) {}
  } else {
    currentPackLabel = "Default";
  }
  if (!reqModsDir) {
    if (!silent) { openEnvModal(); alert("请先填写「Mod Manager 安装目录」或「Mod Manager .fbmod 目录」"); }
    return;
  }
  await savePrefs();
  try {
    const res = await api("/api/list_mods", "POST", { mods_dir: reqModsDir, manager_dir, pack });
    managerMods = res.mods || [];
    listSourceDir = mode === "custom" && compare_dir ? compare_dir : reqModsDir;
    applySelectionForMode(mode);
    modListLoaded = true;
    document.getElementById("mod_list").classList.remove("hidden");
    renderModList();
    updateModListInfo();
    if (!silent) savePrefs();
  } catch (e) {
    if (!silent) alert("读取 Mod 列表失败：" + e.message);
  }
}

function toggleCompareItem(path, checked) {
  if (checked) selectedComparePaths.add(path);
  else selectedComparePaths.delete(path);
  const selRadio = document.querySelector('input[name="cmp_mode"][value="selected"]');
  if (selRadio) selRadio.checked = true;
  updateModListInfo();
  savePrefs();
}

function selectAllCompareMods(checked) {
  if (!managerMods.length) return;
  if (checked) managerMods.forEach(m => selectedComparePaths.add(m.path));
  else selectedComparePaths.clear();
  const selRadio = document.querySelector('input[name="cmp_mode"][value="selected"]');
  if (selRadio) selRadio.checked = true;
  renderModList();
  updateModListInfo();
  savePrefs();
}

function renderModList() {
  const box = document.getElementById("mod_list");
  const q = document.getElementById("mod_filter").value.trim().toLowerCase();
  const sortMode = (document.getElementById("mod_sort") || {}).value || "name_asc";
  const items = sortModItems(managerMods.filter(m => !q || m.display.toLowerCase().includes(q)), sortMode);
  if (!items.length) {
    box.innerHTML = `<div class="muted" style="padding:8px;">没有匹配的 .fbmod 文件。</div>`;
    return;
  }
  box.innerHTML = items.map(m => {
    const isChecked = selectedComparePaths.has(m.path);
    const encPath = encodeURIComponent(m.path);
    const mainTitle = (m.title || "").trim() || m.filename || m.display;
    const subFile = (m.title || "").trim() ? (m.filename || "") : "";
    const tip = `${m.display || mainTitle}\n${m.path || ""}`;
    return `
      <label class="mod-item" title="${esc(tip)}">
        <input type="checkbox" class="cmp-check" ${isChecked ? "checked" : ""} onchange="toggleCompareItem(decodeURIComponent('${encPath}'), this.checked)" />
        <span class="mod-item-text">
          <span class="mod-item-title">${esc(mainTitle)}</span>
          ${subFile ? `<span class="mod-item-file">${esc(subFile)}</span>` : ""}
        </span>
        <span class="mod-item-side">
          <span class="${m.enabled_default ? "tag-on" : "tag-off"}">${m.enabled_default ? "已启用" : "未启用"}</span>
          <span class="mod-item-size">${fmtMB(m.bytes)}</span>
        </span>
      </label>
    `;
  }).join("");
}

// ---- Conflict Check ----
let lastConflictResults = [];
let lastDupGroups = [];
let conflictFilter = "all";

function conflictLevel(r) {
  if (r.is_clean) return "clean";
  if ((r.direct_overlap_count || 0) === 0 && (r.convertible_overlap_count || 0) > 0) return "auto";
  return "direct";
}

function formatModCounts(mapObj) {
  const entries = Object.entries(mapObj || {});
  if (!entries.length) return "";
  return entries.map(([k, v]) => `${k} ${v}`).join("、");
}

function _detectStandaloneHint(r) {
  const list = r.direct_overlaps || [];
  let vehMesh = 0, vehGp = 0;
  let wepMesh = 0, wepGp = 0, wepTex = 0;
  for (const it of list) {
    const asp = String(it.aspect || "");
    const isMesh = asp === "mesh";
    const isTex = asp === "texture";
    const isGp = String(it.kind || "").toLowerCase() === "ebx" && (!asp || asp === "gameplay");
    if (!isMesh && !isGp && !isTex) continue;
    const p = String(it.name || "").toLowerCase();
    if (p.includes("gameplay/vehicles/")) {
      if (isMesh) vehMesh += 1;
      else if (isGp) vehGp += 1;
    } else if (p.includes("gameplay/weapons/")) {
      if (isMesh) wepMesh += 1;
      else if (isGp) wepGp += 1;
      else if (isTex) wepTex += 1;
    }
  }
  const inputWepMesh = Number(r.input_weapon_mesh_count || 0);
  const hasVeh = vehMesh >= 2 || vehGp >= 2 || (vehMesh >= 1 && vehGp >= 1);
  const hasWep = wepMesh >= 2 || wepGp >= 2 || (wepMesh >= 1 && wepGp >= 1) || (wepTex >= 1 && inputWepMesh > 0);
  const hasSkin = wepTex >= 1 && !hasWep && inputWepMesh === 0;
  return { hasVeh, hasWep, hasSkin };
}

function jumpToStandaloneRelocator(kind, modPath) {
  const targetTool = kind === "weapon" ? "weapon" : (kind === "skin" ? "skin" : "vehicle");
  switchView("tools");
  switchTool(targetTool);
  const p = String(modPath || "").trim();
  if (p && p.toLowerCase().endsWith(".fbmod")) {
    const inpId = targetTool === "weapon" ? "weapon_mod_path" : (targetTool === "skin" ? "skin_mod_path" : "vehicle_mod_path");
    const inp = document.getElementById(inpId);
    if (inp) {
      inp.value = p;
      savePrefs();
    }
    if (targetTool === "weapon") scanWeaponMod();
    else if (targetTool === "skin") scanSkinMod();
    else scanVehicleMod();
  }
}

function renderConflictBrief(r) {
  const lvl = conflictLevel(r);
  if (lvl === "clean") return `<span class="muted">无覆盖重叠</span>`;
  const parts = [];
  const mods = (r.conflicting_mods || []).slice(0, 2).map(m => m.filename);
  const moreMods = (r.conflicting_mods || []).length > 2 ? ` 等 ${r.conflicting_mods.length} 个` : "";
  if (mods.length) parts.push(`涉及：${esc(mods.join("、"))}${moreMods}`);
  if ((r.direct_overlap_count || 0) > 0) {
    const impact = r.conflict_impact || {};
    const da = formatModCounts(r.direct_by_aspect);
    const dm = formatModCounts(r.direct_by_module);
    const detailTxt = da || dm;
    if (impact.badge) {
      const cls = impact.level === "cosmetic" ? "tag-warn" : "tag-err";
      parts.push(`<span class="${cls}" style="font-size:10.5px;">${esc(impact.badge)}</span>`);
    }
    parts.push(`${detailTxt ? esc(detailTxt) : `直接冲突 ${r.direct_overlap_count} 处`}`);
  }
  if ((r.ebx_needs_base_count || 0) > 0) {
    parts.push(`缺原版 EBX ${r.ebx_needs_base_count} 处`);
  }
  if ((r.ebx_mergeable_count || 0) > 0) {
    parts.push(`EBX 可三方合并 ${r.ebx_mergeable_count} 处`);
  }
  if ((r.convertible_overlap_count || 0) > 0) {
    const tableConv = Math.max(0, (r.convertible_overlap_count || 0) - (r.ebx_mergeable_count || 0));
    if (tableConv > 0) parts.push(`共享表可自动合并 ${tableConv} 处`);
  }
  if ((r.direct_overlap_count || 0) > 0) {
    const { hasVeh, hasWep, hasSkin } = _detectStandaloneHint(r);
    if (hasVeh || hasWep) {
      const lbl = hasVeh && hasWep ? "可尝试转为新增武器/载具 Mod" : (hasVeh ? "可尝试转为新增载具 Mod" : "可尝试转为新增武器 Mod");
      parts.push(`<span class="tag-auto" style="font-size:10.5px;">💡 ${lbl}</span>`);
    } else if (hasSkin) {
      parts.push(`<span class="tag-auto" style="font-size:10.5px;">🎨 可尝试转为新增皮肤 Mod</span>`);
    }
  }
  return parts.join(" · ");
}

function renderConflictDetailHtml(r) {
  const directCnt = r.direct_overlap_count || 0;
  const convCnt = r.convertible_overlap_count || 0;
  const ebxMergeCnt = r.ebx_mergeable_count || 0;
  const ebxNeedBaseCnt = r.ebx_needs_base_count || 0;
  const tableConvCnt = Math.max(0, convCnt - ebxMergeCnt);
  const dm = formatModCounts(r.direct_by_module);
  const cm = formatModCounts(r.convertible_by_module);
  const explains = [];
  if (directCnt > 0) {
    const impact = r.conflict_impact || {};
    const da = formatModCounts(r.direct_by_aspect);
    const isCosmetic = impact.level === "cosmetic";
    const tagCls = isCosmetic ? "tag-warn" : "tag-err";
    const badgeTxt = impact.badge || "真冲突";
    const summaryTxt = impact.summary || "双方改到了同一份目前无法自动合并的文件，同时开启会互相覆盖，需自行二选一、拆掉冲突模块，或先导出原版基准后走融合。";
    explains.push(
      `<div><span class="${tagCls}">${esc(badgeTxt)}</span> <strong>直接覆盖冲突 ${directCnt} 处</strong>${da ? `（${esc(da)}）` : (dm ? `（主要在：${esc(dm)}）` : "")}：${esc(summaryTxt)}</div>`
    );
    const { hasVeh, hasWep, hasSkin } = _detectStandaloneHint(r);
    if (hasVeh || hasWep) {
      const targetNames = hasVeh && hasWep ? "武器与载具" : (hasVeh ? "载具" : "武器");
      const btns = [];
      if (hasVeh) {
        btns.push(`<button type="button" class="btn-ghost" style="padding:2px 8px;font-size:11.5px;" onclick="jumpToStandaloneRelocator('vehicle', ${esc(JSON.stringify(r.input_path || ""))})">🚗 尝试「转为新增载具 Mod」→</button>`);
      }
      if (hasWep) {
        btns.push(`<button type="button" class="btn-ghost" style="padding:2px 8px;font-size:11.5px;" onclick="jumpToStandaloneRelocator('weapon', ${esc(JSON.stringify(r.input_path || ""))})">🔫 尝试「转为新增武器 Mod」→</button>`);
      }
      explains.push(
        `<div style="margin-top:4px;padding:6px 9px;border-radius:6px;background:#eff6ff;border:1px solid #bfdbfe;color:#1e3a8a;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <span>💡 <strong>可尝试转为新增 ${targetNames} Mod：</strong>此类${targetNames}覆盖冲突可尝试将其中一方转为<strong>新增${targetNames} Mod</strong>来共存（实验性功能，不保证所有复杂 Mod 均能一键成功；如遇特殊结构可自行使用 AI Agent 进一步探索与调整）。</span>
          <span style="display:flex;gap:6px;flex-wrap:wrap;">${btns.join("")}</span>
        </div>`
      );
    } else if (hasSkin) {
      explains.push(
        `<div style="margin-top:4px;padding:6px 9px;border-radius:6px;background:#f0fdf4;border:1px solid #bbf7d0;color:#166534;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <span>🎨 <strong>可尝试转为新增皮肤 Mod：</strong>此类武器贴图外观冲突可将贴图转为原版武器「外观」菜单下的<strong>新增皮肤 Mod</strong>来共存；若为纯武器贴图 Mod，直接走「Mod 融合」时也会自动转为新增皮肤。</span>
          <span style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn-ghost" style="padding:2px 8px;font-size:11.5px;" onclick="jumpToStandaloneRelocator('skin', ${esc(JSON.stringify(r.input_path || ""))})">🎨 尝试「转为新增皮肤 Mod」→</button>
          </span>
        </div>`
      );
    }
  }
  if (ebxNeedBaseCnt > 0) {
    explains.push(
      `<div><span class="tag-warn">待预判</span> 其中 <strong>${ebxNeedBaseCnt} 处普通 EBX 缺少原版基准</strong>，暂时无法判定字段是否重叠；点「一键导出原版资产」补齐后重新检查，或直接走「Mod 融合」即可自动尝试三方合并。</div>`
    );
  }
  if (ebxMergeCnt > 0) {
    explains.push(
      `<div><span class="tag-auto">EBX 三方合并</span> <strong>${ebxMergeCnt} 处普通 EBX 可自动合并</strong>：已对照原版基准确认双方修改的字段互不重叠，走「Mod 融合」后会自动合入同一份文件并共存。</div>`
    );
  }
  if (tableConvCnt > 0) {
    explains.push(
      `<div><span class="tag-auto">可自动合并</span> <strong>共享表重叠 ${tableConvCnt} 处</strong>${cm ? `（${esc(cm)}）` : ""}：属于兵种表、武器菜单、本地化、材质变体或动画库等公共表，原 Mod 未拆成增量补丁才会报重叠；<strong>这不是真冲突</strong>，走一遍「Mod 拆分」或「Mod 融合」后会自动转为增量合并补丁并共存。</div>`
    );
  }
  if (r.parse_warning) {
    explains.push(`<div class="muted">解析提示：${esc(r.parse_warning)}</div>`);
  }

  const cMods = r.conflicting_mods || [];
  const modRows = cMods.slice(0, 20).map(m =>
    `<tr><td>${esc(m.display)}</td><td>${m.convertible_count > 0 ? `<span class="tag-auto">${m.convertible_count}</span>` : "0"}</td><td>${m.direct_count > 0 ? `<span class="tag-err">${m.direct_count}</span>` : "0"}</td></tr>`
  ).join("");
  const modTableHtml = cMods.length ? `
    <div class="conflict-subhead">涉及的冲突 Mod（共 ${cMods.length} 个，含已启用与待处理互检）</div>
    <table>
      <thead><tr><th>冲突对象 Mod（文件名 + 标题）</th><th>可自动合并共享表</th><th>直接覆盖冲突</th></tr></thead>
      <tbody>${modRows}</tbody>
    </table>
    ${cMods.length > 20 ? `<div class="muted">仅显示前 20 个涉及的 Mod。</div>` : ""}
  ` : "";

  const directList = r.direct_overlaps || [];
  const directRows = directList.slice(0, 30).map(it =>
    `<tr><td>${esc(it.aspect_label || it.module_label || "其它")}</td><td><code>${esc(it.kind)}</code></td><td><code>${esc(it.name)}</code></td><td>${esc(it.other_display || it.other_mod || "")}</td></tr>`
  ).join("");
  const directTableHtml = directList.length ? `
    <div class="conflict-subhead">直接覆盖冲突明细（${directCnt > directList.slice(0, 30).length ? `显示前 30 条，共 ${directCnt} 条` : `共 ${directList.length} 条`}）</div>
    <table>
      <thead><tr><th>冲突类型</th><th>格式</th><th>冲突资源路径</th><th>冲突对象 Mod</th></tr></thead>
      <tbody>${directRows}</tbody>
    </table>
  ` : "";

  const convList = r.convertible_overlaps || [];
  const convRows = convList.slice(0, 15).map(it =>
    `<tr><td>${esc(it.module_label || "共享表")}</td><td><code>${esc(it.kind)}</code></td><td><code>${esc(it.name)}</code></td><td>${esc(it.other_display || it.other_mod || "")}</td></tr>`
  ).join("");
  const convDetailsHtml = convList.length ? `
    <details style="margin-top:2px;">
      <summary style="cursor:pointer; color:var(--accent-2); font-size:12px; font-weight:600;">▸ 查看可自动合并共享表示例（前 ${Math.min(15, convList.length)} 条，共 ${convCnt} 条）</summary>
      <table>
        <thead><tr><th>所属分类</th><th>类型</th><th>共享表路径</th><th>涉及 Mod</th></tr></thead>
        <tbody>${convRows}</tbody>
      </table>
    </details>
  ` : "";

  return `
    <div class="conflict-detail-box">
      <div class="conflict-explain">${explains.join("")}</div>
      ${modTableHtml}
      ${directTableHtml}
      ${convDetailsHtml}
    </div>
  `;
}

function toggleConflictDetail(idx) {
  const row = document.getElementById("conflict_detail_" + idx);
  const btn = document.getElementById("conflict_toggle_" + idx);
  if (!row) return;
  const open = row.classList.contains("hidden");
  row.classList.toggle("hidden", !open);
  if (btn) btn.textContent = open ? "▾ 收起明细" : "▸ 展开明细";
}

function filterConflictRows(kind) {
  conflictFilter = kind || "all";
  renderConflictBatchReport();
}

function renderConflictBatchReport() {
  const el = document.getElementById("conflict_result");
  const results = lastConflictResults || [];
  const directItems = results.filter(r => conflictLevel(r) === "direct");
  const autoItems = results.filter(r => conflictLevel(r) === "auto");
  const cleanItems = results.filter(r => conflictLevel(r) === "clean");

  const sorted = [...directItems, ...autoItems, ...cleanItems];
  const filtered = conflictFilter === "all" ? sorted : sorted.filter(r => conflictLevel(r) === conflictFilter);

  const rowsHtml = filtered.map((r, idx) => {
    const lvl = conflictLevel(r);
    const typ = r.file_type === "fbproject" ? `<span class="tag-fbproj">fbproject</span>` : `<span class="tag-fbmod">fbmod</span>`;
    let badge = `<span class="tag-on">✓ 无冲突</span>`;
    if (lvl === "auto") badge = `<span class="tag-auto">⚡ 可自动合并(${r.convertible_overlap_count})</span>`;
    else if (lvl === "direct") badge = `<span class="tag-err">⚠ 直接冲突(${r.direct_overlap_count})</span>`;
    const toggleBtn = lvl === "clean"
      ? `<span class="muted">—</span>`
      : `<button type="button" id="conflict_toggle_${idx}" class="btn-ghost" style="padding:3px 8px; font-size:11.5px;" onclick="toggleConflictDetail(${idx})">▸ 展开明细</button>`;
    const detailRow = lvl === "clean" ? "" : `<tr id="conflict_detail_${idx}" class="conflict-detail-row hidden"><td colspan="4">${renderConflictDetailHtml(r)}</td></tr>`;
    return `
      <tr>
        <td>${typ} ${esc(r.input_display)}</td>
        <td>${badge}</td>
        <td style="font-size:11.5px;">${renderConflictBrief(r)}</td>
        <td style="white-space:nowrap;">${toggleBtn}</td>
      </tr>
      ${detailRow}
    `;
  }).join("");

  const hasNonClean = directItems.length > 0 || autoItems.length > 0;
  const anyVehDirect = directItems.some(r => _detectStandaloneHint(r).hasVeh);
  const anyWepDirect = directItems.some(r => _detectStandaloneHint(r).hasWep);
  const activeCls = k => conflictFilter === k ? " active" : "";
  const dupBanner = buildDupGroupsHtml(lastDupGroups);
  let standaloneBanner = "";
  if (anyVehDirect || anyWepDirect) {
    const kindTxt = anyVehDirect && anyWepDirect ? "武器与载具" : (anyVehDirect ? "载具" : "武器");
    const firstVeh = anyVehDirect ? (directItems.find(r => _detectStandaloneHint(r).hasVeh)?.input_path || "") : "";
    const firstWep = anyWepDirect ? (directItems.find(r => _detectStandaloneHint(r).hasWep)?.input_path || "") : "";
    const ctaBtns = [
      anyVehDirect ? `<button type="button" class="btn-primary" style="padding:4px 10px;font-size:12px;" onclick="jumpToStandaloneRelocator('vehicle', ${esc(JSON.stringify(firstVeh))})">🚗 转为新增载具 Mod →</button>` : "",
      anyWepDirect ? `<button type="button" class="btn-primary" style="padding:4px 10px;font-size:12px;" onclick="jumpToStandaloneRelocator('weapon', ${esc(JSON.stringify(firstWep))})">🔫 转为新增武器 Mod →</button>` : "",
    ].filter(Boolean).join("");
    standaloneBanner = `
      <div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-top:8px;">
        <span>💡 <strong>检测到${kindTxt}直接覆盖冲突：</strong>可以尝试将其中一方转为<strong>新增${kindTxt} Mod</strong>来共存（实验性自动转换，不保证所有复杂 Mod 均能成功；如需深度适配可自行使用 AI Agent 探索）。</span>
        <span style="display:flex;gap:6px;flex-wrap:wrap;">${ctaBtns}</span>
      </div>`;
  }

  el.innerHTML = `
    ${dupBanner}
    <div class="conflict-summary-grid">
      <div class="conflict-stat ok"><strong>✓ ${cleanItems.length} 个无冲突</strong>可直接放入 Mod Manager</div>
      <div class="conflict-stat auto"><strong>⚡ ${autoItems.length} 个仅共享表重叠</strong>无真冲突，拆分/融合后自动合并</div>
      <div class="conflict-stat err"><strong>⚠ ${directItems.length} 个有直接覆盖冲突</strong>点「展开明细」看具体哪个 Mod/文件</div>
    </div>
    ${standaloneBanner}
    <div class="conflict-filter-bar">
      <button type="button" class="conflict-filter-pill${activeCls("all")}" onclick="filterConflictRows('all')">全部 (${results.length})</button>
      <button type="button" class="conflict-filter-pill${activeCls("direct")}" onclick="filterConflictRows('direct')">⚠ 直接冲突 (${directItems.length})</button>
      <button type="button" class="conflict-filter-pill${activeCls("auto")}" onclick="filterConflictRows('auto')">⚡ 可自动合并 (${autoItems.length})</button>
      <button type="button" class="conflict-filter-pill${activeCls("clean")}" onclick="filterConflictRows('clean')">✓ 无冲突 (${cleanItems.length})</button>
      <span class="muted" style="margin-left:auto;">共 ${results.length} 个待处理 Mod</span>
    </div>
    <table>
      <thead><tr><th>待处理 Mod</th><th>结论</th><th>摘要（涉及 Mod / 分类）</th><th>详情</th></tr></thead>
      <tbody>${rowsHtml || `<tr><td colspan="4" class="muted" style="text-align:center; padding:14px;">当前筛选下没有项目。</td></tr>`}</tbody>
    </table>
    <div class="row-actions">
      ${cleanItems.length ? `<button type="button" class="btn-ok" onclick="copyCleanToManager()">复制全部 ${cleanItems.length} 个无冲突项到 Mod Manager 目录</button>` : ""}
      ${hasNonClean ? `<button type="button" class="btn-primary" onclick="switchView('split'); inspectMod();">去 Mod 拆分 →</button><button type="button" onclick="switchView('fuse'); inspectMod();">去 Mod 融合 →</button>` : ""}
      ${anyVehDirect ? `<button type="button" class="btn-ghost" onclick="jumpToStandaloneRelocator('vehicle')">🚗 转为新增载具 Mod →</button>` : ""}
      ${anyWepDirect ? `<button type="button" class="btn-ghost" onclick="jumpToStandaloneRelocator('weapon')">🔫 转为新增武器 Mod →</button>` : ""}
    </div>
  `;
}

async function checkConflicts() {
  const inputs = getActiveInputs();
  const mods_dir = document.getElementById("mods_dir").value.trim();
  const moddata_dir = document.getElementById("moddata_dir").value.trim();
  const manager_dir = document.getElementById("manager_dir").value.trim();
  const compare_mode = document.querySelector('input[name="cmp_mode"]:checked').value;
  const base_dir = document.getElementById("base_dir").value.trim();
  const compare_dir = document.getElementById("compare_dir").value.trim();
  const compare_files = Array.from(selectedComparePaths);
  if (!inputs.length) { alert("请先在「待处理 Mod」中选择文件夹并勾选，或选择单个文件。"); return; }
  if ((compare_mode === "all" || compare_mode === "default" || compare_mode === "selected") && !mods_dir && !manager_dir && inputs.length < 2) {
    openEnvModal();
    alert("请先填写「Mod Manager 安装目录」或「Mod Manager .fbmod 目录」，或至少勾选 2 个待处理 Mod 进行互检。");
    return;
  }
  const el = document.getElementById("conflict_result");
  el.innerHTML = `<div class="banner banner-info">正在检查 ${inputs.length} 个待处理 Mod 之间以及与已启用 Mod 的冲突...</div>`;
  setFooterDockState("running", "正在检测冲突...");
  updateLogLatest(`正在检查 ${inputs.length} 个待处理 Mod 是否与已启用 Mod 冲突...`);
  try {
    const res = await api("/api/check_conflicts", "POST", {
      inputs, mods_dir, moddata_dir, manager_dir, base_dir, compare_mode, compare_dir, compare_files
    });
    lastCleanFiles = res.clean_files || [];
    const results = res.results || [res];
    lastConflictResults = results;
    lastDupGroups = res.duplicate_version_groups || [];
    conflictFilter = "all";
    const dupBannerSingle = buildDupGroupsHtml(lastDupGroups);
    if (results.length === 1) {
      const r = results[0];
      const lvl = conflictLevel(r);
      if (lvl === "clean") {
        const isProj = r.file_type === "fbproject";
        const warnNote = r.parse_warning ? `<div class="muted" style="margin-top:4px;">注意：${esc(r.parse_warning)}</div>` : "";
        el.innerHTML = `
          ${dupBannerSingle}
          <div class="banner banner-ok">
            <strong>✓ 无冲突：</strong>${esc(r.input_display)}（${isProj ? "fbproject 工程" : "fbmod"}）与已比对的 ${r.checked_mod_count} 个 Mod 无冲突。
            ${isProj ? "配置 Frosty Editor 与游戏目录后可一键导出放入 Mod Manager。" : "你可以不拆分，直接放入 Mod Manager 目录！"}
            ${warnNote}
            <div class="row-actions">
              <button type="button" class="btn-ok" onclick="copyCleanToManager()">${isProj ? "导出并复制到 Mod Manager 目录" : "直接复制到 Mod Manager 目录"}</button>
              <button type="button" onclick="switchView('split')">仍要去 Mod 拆分 →</button>
            </div>
          </div>
        `;
      } else {
        const head = lvl === "auto"
          ? `<div class="banner banner-info"><strong>⚡ 无真冲突（仅共享表重叠 ${r.convertible_overlap_count} 处）：</strong>${esc(r.input_display)} 与已比对的 ${r.checked_mod_count} 个 Mod 只有公共共享表重叠，拆分或融合后会自动合并。</div>`
          : `<div class="banner banner-warn"><strong>⚠ 发现直接覆盖冲突 ${r.direct_overlap_count} 处${r.convertible_overlap_count ? `（另有可自动合并共享表 ${r.convertible_overlap_count} 处）` : ""}：</strong>请查看下方明细决定拆分、融合或二选一。</div>`;
        el.innerHTML = `
          ${dupBannerSingle}
          ${head}
          <div style="margin-top:8px;">${renderConflictDetailHtml(r)}</div>
          <div class="row-actions">
            <button type="button" class="btn-primary" onclick="switchView('split'); inspectMod();">去 Mod 拆分 →</button>
            <button type="button" onclick="switchView('fuse'); inspectMod();">去 Mod 融合 →</button>
          </div>
        `;
      }
    } else {
      renderConflictBatchReport();
    }
    const directCnt = results.filter(r => conflictLevel(r) === "direct").length;
    const autoCnt = results.filter(r => conflictLevel(r) === "auto").length;
    logMsg(`冲突检查完成：共 ${results.length} 个待处理 Mod（无冲突 ${lastCleanFiles.length}、可自动合并 ${autoCnt}、直接冲突 ${directCnt}）。`);
    setFooterDockState("done");
    flashAndScrollResult("conflict_result");
  } catch (e) {
    el.innerHTML = `<div class="banner banner-err">冲突检查失败：${esc(e.message)}</div>`;
    setFooterDockState("error");
    flashAndScrollResult("conflict_result");
  }
}

async function copyCleanToManager() {
  const inputs = lastCleanFiles.length ? lastCleanFiles : getActiveInputs();
  const mods_dir = document.getElementById("mods_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  try {
    const res = await api("/api/copy_to_manager", "POST", { inputs, mods_dir, frosty_dir, game_dir });
    const copied = res.copied || [];
    const skipped = res.skipped_projects || [];
    copied.forEach(p => logMsg("已放入 Mod Manager：" + p));
    skipped.forEach(s => logMsg("跳过工程（需配置 Frosty Editor 与游戏目录）：" + s));
    let msg = `已放入 ${copied.length} 个文件到 Mod Manager 目录。`;
    if (skipped.length) msg += `\n另有 ${skipped.length} 个 .fbproject 因未配置 Frosty Editor / 游戏目录被跳过。`;
    alert(msg);
    if (managerMods.length) refreshModList(true);
  } catch (e) {
    alert("放入失败：" + e.message);
  }
}

// ---- Content Analysis (Inspect) & Module Selection ----
let inspectBusy = false;
async function inspectMod() {
  if (inspectBusy) return;
  const inputs = getModeTargetInputs();
  if (!inputs.length) {
    alert(activeView === "fuse"
      ? "请先选择要融合的 Mod（在「待处理 Mod」或「已启用 Mod」中至少勾选 1 个）。"
      : "请先在「待处理 Mod」中选择文件夹并勾选，或选择单个 Mod。");
    return;
  }
  inspectBusy = true;
  const btn = document.getElementById("btn_inspect");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "分析中...";
  }
  const grid = document.getElementById("modules_grid");
  const prevGridH = grid ? grid.offsetHeight : 0;
  if (grid && prevGridH > 0) grid.style.minHeight = prevGridH + "px";
  if (grid) {
    grid.classList.add("is-loading");
    const emptyEl = grid.querySelector(".empty-state");
    if (emptyEl && grid.children.length === 1) {
      emptyEl.textContent = `正在分析 ${inputs.length} 个 Mod 的包含内容...`;
    }
  }
  document.getElementById("inspect_summary").textContent = `正在分析 ${inputs.length} 个 Mod 的包含内容...`;
  try {
    inspectData = await api("/api/inspect", "POST", { inputs });
    const ct = inspectData.convertible_tables;
    const countLabel = inspectData.item_count && inspectData.item_count > 1
      ? `已汇总分析 ${inspectData.item_count} 个 Mod`
      : `已分析：${inspectData.filename} (${inspectData.title || ""})`;
    document.getElementById("inspect_summary").textContent =
      `${countLabel} | 总记录 ${inspectData.total_records} | ${fmtMB(inspectData.total_bytes)} | ` +
      `可自动合并表：兵种/网表/队伍=${ct.kits_netreg}、菜单=${ct.uiweaponmetadata}、材质变体=${ct.mvdb}、关卡=${ct.level}、本地化=${ct.loc}、动画库=${ct.ant}`;

    const warns = [];
    if (inspectData.hard_coupled_dependencies && inspectData.hard_coupled_dependencies.length) {
      warns.push(inspectData.hard_coupled_dependencies
        .map(h => `<li>${esc(h.from_label)} → ${esc(h.to_label)}（${h.count} 条新建依赖）</li>`).join(""));
    }
    if (warns.length) {
      document.getElementById("coupling_warn").innerHTML = `
        <div class="banner banner-warn">
          <strong>跨模块依赖提示：</strong>单独勾选以下分类时，工具会自动带上必需的新建资源以防进图闪退/静音（不会混入对原版内容的修改；点顶栏左上角「0~7 分类与依赖说明」可看例子）：
          <ul style="margin:6px 0 0 18px; padding:0;">${warns.join("")}</ul>
        </div>
      `;
    } else {
      document.getElementById("coupling_warn").innerHTML = "";
    }
    renderModuleCards();
    logMsg(`包含内容分析完成：${countLabel}（${inspectData.total_records} 条记录）。`);
  } catch (e) {
    document.getElementById("inspect_summary").textContent = "";
    if (grid && !inspectData) {
      const emptyEl = grid.querySelector(".empty-state");
      if (emptyEl) {
        emptyEl.innerHTML = '点击上方 <strong>「分析包含内容」</strong>，此处会列出每个分类包含的记录数与体积，供你自由勾选。';
      }
    }
    alert("分析失败：" + e.message);
  } finally {
    inspectBusy = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "分析包含内容";
    }
    if (grid) {
      grid.style.minHeight = "";
      grid.classList.remove("is-loading");
    }
  }
}

function renderModuleCards(preserveChecks = false) {
  if (!inspectData) return;
  const prevMods = new Set();
  const prevSubs = new Set();
  if (preserveChecks) {
    document.querySelectorAll(".mod-check:checked").forEach(el => prevMods.add(el.value));
    document.querySelectorAll(".sub-check:checked").forEach(el => prevSubs.add(el.value));
  }
  const isSplit = activeView === "split";
  const nonEmptyPrimary = inspectData.modules.filter(m => m.key !== "features" && Number(m.count || 0) > 0);
  const featMod = inspectData.modules.find(m => m.key === "features");
  const featEmpty = !featMod || Number(featMod.count || 0) === 0;
  const soleAutoKey = (isSplit && !preserveChecks && nonEmptyPrimary.length === 1 && featEmpty)
    ? nonEmptyPrimary[0].key : "";
  const grid = document.getElementById("modules_grid");
  grid.innerHTML = inspectData.modules.map(m => {
    const isFallback = m.key === "features";
    const hasItems = Number(m.count || 0) > 0;
    const subKeys = Object.keys(m.subtags || {});
    const showSubs = !isFallback && subKeys.length > 1;
    const subHtml = showSubs ? `<div class="subtags">` + subKeys.map(sk => {
      const st = m.subtags[sk];
      const subChecked = preserveChecks && prevSubs.has(st.key) ? "checked" : "";
      const subCls = Number(st.count || 0) > 0 ? "subtag-has" : "subtag-empty";
      const subCode = (st.suffix || "").split("_")[0] || st.key;
      return `<label class="${subCls}" title="单独拆出 -${esc(st.suffix)}（标题 [${esc(st.suffix)}]）"><input type="checkbox" class="sub-check" data-parent="${esc(m.key)}" value="${esc(st.key)}" ${subChecked} onchange="onSubToggle('${esc(m.key)}')" /> <span class="sub-code">${esc(subCode)}</span> ${esc(st.label)} (${st.count})</label>`;
    }).join("") + `</div>` : "";
    const extra = ["weapons","characters","vehicles"].includes(m.key)
      ? ` · 新增 ${m.new_count} / 已有改造 ${m.modified_count}` : "";

    const stateCls = hasItems ? "has-items" : "is-empty";
    const cardCls = `mod-card ${stateCls}`;
    const badgeCls = hasItems ? "badge-has" : "badge-empty";
    const badgeText = isFallback
      ? (hasItems ? "待汇总" : "无其余内容")
      : (hasItems ? "含资源" : "无资源");
    const metaText = isSplit && isFallback
      ? "未勾选的其余内容会自动归入 -7_Features。"
      : `${esc(m.desc)}${extra}`;
    const isChecked = preserveChecks
      ? prevMods.has(m.key)
      : (isSplit ? (soleAutoKey === m.key) : (m.count > 0));
    return `
      <div class="${cardCls}">
        <div class="mod-card-head">
          <label style="display:flex;align-items:center;gap:6px;cursor:${isFallback ? "default" : "pointer"};min-width:0;">
            ${isFallback ? "" : `<input type="checkbox" class="mod-check" data-key="${esc(m.key)}" value="${esc(m.key)}" ${isChecked ? "checked" : ""} onchange="onParentToggle('${esc(m.key)}')" />`}
            <span>[${esc(m.num)}] ${esc(m.label)}</span>
            <span class="${badgeCls}">${badgeText}</span>
          </label>
          <span class="mod-stat ${stateCls}">${m.count} 条 / ${fmtMB(m.stored_bytes)}</span>
        </div>
        <div class="mod-card-meta">${metaText}</div>
        ${subHtml}
      </div>
    `;
  }).join("");
  updateSplitPreview();
}

function getSelectedModuleLabels() {
  if (!inspectData) return [];
  const labelMap = new Map();
  inspectData.modules.forEach(m => {
    labelMap.set(m.key, `[${m.num}] ${m.label} (-${m.suffix})`);
    Object.values(m.subtags || {}).forEach(st => {
      const code = (st.suffix || "").split("_")[0] || m.num;
      labelMap.set(st.key, `[${code}] ${st.label} (-${st.suffix})`);
    });
  });
  return collectSelectedModules().map(k => labelMap.get(k) || k);
}

function updateSplitPreview() {
  const el = document.getElementById("split_preview_line");
  if (!el) return;
  if (activeView !== "split" || !inspectData) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  const labels = getSelectedModuleLabels();
  el.classList.remove("hidden");
  if (!labels.length) {
    el.innerHTML = "当前尚未勾选：请勾选至少 1 个需要单独拆出的分类。";
    return;
  }
  const selectedKeys = new Set(collectSelectedModules());
  const hasLeftover = (inspectData.modules || []).some(m => {
    const cnt = Number(m.count || 0);
    if (cnt <= 0) return false;
    if (m.key === "features") return true;
    if (selectedKeys.has(m.key)) return false;
    const subEntries = Object.values(m.subtags || {}).filter(st => Number(st.count || 0) > 0);
    if (subEntries.length > 0) {
      return subEntries.some(st => !selectedKeys.has(st.key));
    }
    return true;
  });
  const listTxt = esc(labels.join("、"));
  if (!hasLeftover) {
    el.innerHTML = `<strong>导出预览：</strong>将直接输出：<strong>${listTxt}</strong>（无其余内容，不会生成 <code>-7_Features</code>）。`;
  } else {
    el.innerHTML = `<strong>导出预览：</strong>按勾选生成带后缀的独立包：<strong>${listTxt}</strong>，其余内容自动汇总到 <code>-7_Features</code>。`;
  }
}

function onParentToggle(key) {
  const checked = document.querySelector(`.mod-check[data-key="${key}"]`).checked;
  if (checked) document.querySelectorAll(`.sub-check[data-parent="${key}"]`).forEach(el => { el.checked = false; });
  updateSplitPreview();
}
function onSubToggle(parent) {
  const anySub = Array.from(document.querySelectorAll(`.sub-check[data-parent="${parent}"]`)).some(el => el.checked);
  if (anySub) {
    const pEl = document.querySelector(`.mod-check[data-key="${parent}"]`);
    if (pEl) pEl.checked = false;
  }
  updateSplitPreview();
}
function selectAllPrimary(val) {
  document.querySelectorAll(".mod-check").forEach(el => { el.checked = val; });
  if (val) document.querySelectorAll(".sub-check").forEach(el => { el.checked = false; });
  updateSplitPreview();
}
function collectSelectedModules() {
  const mods = [];
  document.querySelectorAll(".mod-check:checked").forEach(el => mods.push(el.value));
  document.querySelectorAll(".sub-check:checked").forEach(el => mods.push(el.value));
  return mods;
}

// ---- Export Base Assets & Run Split / Fuse ----
async function exportBaseAssets() {
  openEnvModal();
  const statusEl = document.getElementById("export_base_status");
  const inputs = getModeTargetInputs();
  let base_dir = document.getElementById("base_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  if (!inputs.length) {
    const msg = "请先在主界面勾选至少一个 Mod（用于分析需要导出哪些原版资产）。";
    if (statusEl) statusEl.innerHTML = `<div class="banner banner-warn">${msg}</div>`;
    alert(msg);
    return;
  }
  if (!base_dir) {
    const picked = await openFsPicker("dir", "", "选择原版资产保存目录");
    if (!picked) return;
    base_dir = picked.trim();
    document.getElementById("base_dir").value = base_dir;
  }
  await savePrefs();
  setJobRunningUi(true, "export_base");
  document.getElementById("log_box").textContent = "正在启动原版资产检查与导出...";
  updateLogLatest("正在启动原版资产检查与导出...");
  if (statusEl) {
    statusEl.innerHTML = `<div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"><span>正在分析 ${inputs.length} 个 Mod 并检查原版资产缓存...</span><button type="button" class="btn-ghost" onclick="toggleLogDrawer(true)">展开日志</button></div>`;
  }
  try {
    const manager_dir = document.getElementById("manager_dir").value.trim();
    const mods_dir = document.getElementById("mods_dir").value.trim();
    const moddata_dir = document.getElementById("moddata_dir").value.trim();
    const compare_mode = (document.querySelector('input[name="cmp_mode"]:checked') || {}).value || "all";
    const compare_dir = document.getElementById("compare_dir").value.trim();
    const compare_files = Array.from(selectedComparePaths);
    await api("/api/export_base", "POST", {
      inputs, base_dir, frosty_dir, game_dir, manager_dir,
      mods_dir, moddata_dir, compare_mode, compare_dir, compare_files,
    });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    if (statusEl) statusEl.innerHTML = `<div class="banner banner-err"><strong>启动导出失败：</strong>${esc(e.message)}</div>`;
    alert("启动导出失败：" + e.message);
  }
}

let _footerFlashTimer = null;

function setFooterDockState(state, runningBtnText) {
  const dock = document.getElementById("footer_dock");
  const mainBtn = document.getElementById("btn_primary_action");
  if (_footerFlashTimer) {
    clearTimeout(_footerFlashTimer);
    _footerFlashTimer = null;
  }
  if (dock) {
    dock.classList.remove("is-running", "is-done-flash", "is-err-flash");
  }
  if (mainBtn) {
    mainBtn.classList.remove("is-running");
  }
  if (state === "running") {
    if (dock) dock.classList.add("is-running");
    if (mainBtn) {
      mainBtn.disabled = true;
      mainBtn.classList.add("is-running");
      if (runningBtnText) mainBtn.textContent = runningBtnText;
    }
  } else if (state === "done") {
    if (mainBtn) mainBtn.disabled = false;
    updateViewUI();
    if (dock) {
      dock.classList.add("is-done-flash");
      _footerFlashTimer = setTimeout(() => dock.classList.remove("is-done-flash"), 3600);
    }
  } else if (state === "error") {
    if (mainBtn) mainBtn.disabled = false;
    updateViewUI();
    if (dock) {
      dock.classList.add("is-err-flash");
      _footerFlashTimer = setTimeout(() => dock.classList.remove("is-err-flash"), 4200);
    }
  } else {
    if (mainBtn) mainBtn.disabled = false;
    updateViewUI();
  }
}

function flashAndScrollResult(elId) {
  const el = document.getElementById(elId);
  if (!el) return;
  el.classList.remove("result-flash");
  void el.offsetWidth;
  el.classList.add("result-flash");
  try {
    el.scrollIntoView({ behavior: "smooth", block: "center" });
  } catch (e) {}
  setTimeout(() => el.classList.remove("result-flash"), 3200);
}

function setJobRunningUi(running, action) {
  const btnExp = document.getElementById("btn_export_base");
  const mainBtn = document.getElementById("btn_primary_action");
  const stopBtn = document.getElementById("btn_stop_action");
  const stopExpBtn = document.getElementById("btn_stop_export");
  if (running) {
    activeJobAction = action || "split";
    if (btnExp) {
      btnExp.disabled = true;
      btnExp.textContent = activeJobAction === "export_base" ? "正在导出..." : "一键导出原版资产";
    }
    const runLabel = activeJobAction === "weapon_relocate"
      ? "正在生成武器包..."
      : (activeJobAction === "vehicle_relocate"
        ? "正在生成载具包..."
        : (activeJobAction === "export_base"
          ? "正在导出原版资产..."
          : (activeView === "fuse" ? "正在融合 Mod..." : "正在拆分 Mod...")));
    setFooterDockState("running", runLabel);
    if (stopBtn) {
      stopBtn.classList.remove("hidden");
      stopBtn.disabled = false;
      stopBtn.textContent = "停止";
    }
    if (stopExpBtn) {
      stopExpBtn.classList.remove("hidden");
      stopExpBtn.disabled = false;
      stopExpBtn.textContent = "停止";
    }
  } else {
    activeJobAction = "";
    if (btnExp) {
      btnExp.disabled = false;
      btnExp.textContent = "一键导出原版资产";
    }
    if (mainBtn) {
      mainBtn.disabled = false;
      mainBtn.classList.remove("is-running");
    }
    const dock = document.getElementById("footer_dock");
    if (dock) dock.classList.remove("is-running");
    if (stopBtn) {
      stopBtn.classList.add("hidden");
      stopBtn.disabled = false;
      stopBtn.textContent = "停止";
    }
    if (stopExpBtn) {
      stopExpBtn.classList.add("hidden");
      stopExpBtn.disabled = false;
      stopExpBtn.textContent = "停止";
    }
    updateViewUI();
  }
}

async function stopActiveJob() {
  const stopBtn = document.getElementById("btn_stop_action");
  const stopExpBtn = document.getElementById("btn_stop_export");
  const finishedAction = activeJobAction;
  if (stopBtn) { stopBtn.disabled = true; stopBtn.textContent = "正在停止..."; }
  if (stopExpBtn) { stopExpBtn.disabled = true; stopExpBtn.textContent = "正在停止..."; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  try {
    await api("/api/stop", "POST", {});
  } catch (e) {}
  setJobRunningUi(false);
  const stopHtml = `<div class="banner banner-warn"><strong>已停止当前任务：</strong>你可以修改设置后重新操作。</div>`;
  document.getElementById("split_reminder").innerHTML = stopHtml;
  const statusEl = document.getElementById("export_base_status");
  if (finishedAction === "export_base" && statusEl) statusEl.innerHTML = stopHtml;
  updateLogLatest("已停止当前任务，可以重新操作。");
}

async function startSplit() {
  const output_mode = activeView === "fuse" ? "fuse" : "split";
  const inputs = getActiveInputs();
  const compare_files = output_mode === "fuse" ? Array.from(selectedComparePaths) : [];
  const targetInputs = getModeTargetInputs();
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  const frosty_dir = document.getElementById("frosty_dir").value.trim();
  const game_dir = document.getElementById("game_dir").value.trim();
  const shared_policy = document.getElementById("use_shared_base").checked ? "shared" : "duplicate";
  const no_features = false;
  const fuse_name = document.getElementById("fuse_name").value.trim() || "Fused";
  const split_categories = document.getElementById("fuse_split_categories").checked;
  const auto_convert_texture_skins = !!(document.getElementById("fuse_auto_convert_skins") || {}).checked;
  const conflict_policy = (document.getElementById("fuse_conflict_policy") || {}).value || "asset";
  const decisions_path = ((document.getElementById("decisions_path") || {}).value || "").trim();
  const max_part_mb = parseInt(document.getElementById("max_part_mb").value || "0", 10) || 0;
  const pickedModules = collectSelectedModules();
  const modules = (output_mode === "fuse" && !pickedModules.length) ? ["all"] : pickedModules;
  if (!targetInputs.length) {
    alert(output_mode === "fuse"
      ? "请先选择要融合的 Mod（在「待处理 Mod」或「已启用 Mod」中至少勾选 1 个）。"
      : "请先在「待处理 Mod」中选择文件夹并勾选，或选择单个文件。");
    return;
  }
  if (!base_dir || !out_dir) {
    openEnvModal();
    alert("请先在「环境依赖设置」中配置：原版资产对照缓存目录、输出保存目录。");
    return;
  }
  if (output_mode !== "fuse" && !modules.length) {
    alert("请先点击「分析包含内容」并至少勾选 1 个模块。");
    return;
  }
  await savePrefs();
  setJobRunningUi(true, "split");
  document.getElementById("split_reminder").innerHTML = "";
  document.getElementById("split_outputs").innerHTML = "";
  const startMsg = output_mode === "fuse"
    ? `正在启动 Mod 融合任务（${split_categories ? "7 类分包" : "直合总包"} / ${conflict_policy === "whole_mod" ? "整包隔离" : "尝试强行融合"}，待处理 ${inputs.length} 个 + 已启用 ${compare_files.length} 个，去重后共 ${targetInputs.length} 个）...`
    : "正在启动 Mod 拆分任务...";
  document.getElementById("log_box").textContent = startMsg;
  updateLogLatest(startMsg);
  try {
    await api("/api/split", "POST", { inputs, compare_files, base_dir, out_dir, frosty_dir, game_dir, modules, shared_policy, no_features, output_mode, fuse_name, split_categories, conflict_policy, decisions_path, max_part_mb, auto_convert_texture_skins });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    alert("启动任务失败：" + e.message);
  }
}

let currentDecisionManifest = null;
let currentDecisionAutoPath = "";

function updateDecisionsHint() {
  const el = document.getElementById("decisions_path");
  const hint = document.getElementById("decisions_status_hint");
  const toolHint = document.getElementById("tool_decisions_hint");
  const p = el ? el.value.trim() : "";
  const defP = _computeAutoDecisionsPath();
  if (el && defP) el.placeholder = "默认：" + defP + "（可手填或点击浏览选择）";
  const txt = !p
    ? "未加载决策表：遇到同字段不同数值时，先点右侧扫描并选定保留项——已裁决的冲突会直接合进总包，不产生冲突独立包。"
    : `已绑定决策表：<code>${esc(p)}</code>（融合时自动按此表应用字段与批量规则；不满意可点「打开/重选已有表」修改）`;
  if (hint) hint.innerHTML = txt;
  if (toolHint) toolHint.innerHTML = p ? `当前决策表：<code>${esc(p)}</code>` : "尚未指定决策表文件（可点击下方按钮打开或去「Mod 融合」扫描生成）。";
  updateFuseAdvSummary();
}

function _computeAutoDecisionsPath() {
  const outDir = ((document.getElementById("out_dir") || {}).value || "").trim().replace(/[\\/]+$/, "");
  if (!outDir) return "";
  const rawFuse = ((document.getElementById("fuse_name") || {}).value || "").trim() || "Fused";
  const safeFuse = rawFuse.replace(/[\\/:*?"<>|]+/g, "_") || "Fused";
  const sep = outDir.includes("\\") ? "\\" : "/";
  return `${outDir}${sep}${safeFuse}${sep}${safeFuse}_decisions.json`;
}

function _isAutoManagedDecisionsPath(p) {
  const s = String(p || "").trim();
  if (!s) return true;
  const norm = s.replace(/\\/g, "/");
  const outNorm = ((document.getElementById("out_dir") || {}).value || "").trim().replace(/\\/g, "/").replace(/\/+$/, "");
  const m = norm.match(/^(.*)\/([^/]+)\/\2_decisions\.json$/i);
  if (!m) return false;
  if (!outNorm) return true;
  return m[1].toLowerCase() === outNorm.toLowerCase();
}

function syncDecisionsPathWithFuseName() {
  const el = document.getElementById("decisions_path");
  const autoP = _computeAutoDecisionsPath();
  if (autoP) currentDecisionAutoPath = autoP;
  if (!el) return;
  const cur = el.value.trim();
  if (cur && autoP && _isAutoManagedDecisionsPath(cur) && cur !== autoP) {
    el.value = autoP;
    updateDecisionsHint();
  }
}

function _resolveActiveDecisionsSavePath() {
  const cur = ((document.getElementById("decisions_path") || {}).value || "").trim();
  const autoP = _computeAutoDecisionsPath() || currentDecisionAutoPath;
  if (!cur) return autoP;
  if (autoP && _isAutoManagedDecisionsPath(cur)) return autoP;
  return cur;
}

function clearDecisionsPath() {
  const el = document.getElementById("decisions_path");
  if (el) el.value = "";
  updateDecisionsHint();
  savePrefs();
}

let _decScanTimer = null;
let _decScanStartTs = 0;
let _decAdvRulesOpen = false;
let _decFilterQuery = "";
let _decFilterNewOnly = false;
const _decExpandedRows = new Set();
const _decExpandedGroupFields = new Set();

function toggleDecRowExpand(idx) {
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  if (_decExpandedRows.has(idx)) _decExpandedRows.delete(idx);
  else _decExpandedRows.add(idx);
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

function toggleDecGroupFields(gKey) {
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  if (_decExpandedGroupFields.has(gKey)) _decExpandedGroupFields.delete(gKey);
  else _decExpandedGroupFields.add(gKey);
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

function _parseDecCustomVal(rawVal) {
  const s = String(rawVal ?? "").trim();
  if (s === "true") return true;
  if (s === "false") return false;
  return s !== "" && !isNaN(Number(s)) ? Number(s) : s;
}

function applyGroupFieldDirect(indices, fieldName, val, focusInputId) {
  if (!currentDecisionManifest || !fieldName) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  let choiceVal = val;
  if (val === "__custom__") {
    const inp = focusInputId ? document.getElementById(focusInputId) : null;
    choiceVal = { custom: _parseDecCustomVal(inp ? inp.value : "") };
  }
  indices.forEach(i => {
    const it = currentDecisionManifest.field_decisions[i];
    if (it && String(it.field || "") === fieldName) {
      it.choice = (val === "__custom__") ? { custom: choiceVal.custom } : choiceVal;
    }
  });
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
  if (val === "__custom__" && focusInputId) {
    const newInp = document.getElementById(focusInputId);
    if (newInp) { newInp.focus(); newInp.select(); }
  }
}

function onGroupFieldCustomInput(indices, fieldName, rawVal, rerender) {
  if (!currentDecisionManifest || !fieldName) return;
  const parsed = _parseDecCustomVal(rawVal);
  indices.forEach(i => {
    const it = currentDecisionManifest.field_decisions[i];
    if (it && String(it.field || "") === fieldName) {
      it.choice = { custom: parsed };
      const rowInp = document.getElementById("dec_custom_" + i);
      if (rowInp) rowInp.value = String(parsed);
    }
  });
  if (rerender) {
    const bodyEl = document.querySelector("#decisions_modal .modal-body");
    const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
    renderDecisionsModal();
    if (bodyEl) bodyEl.scrollTop = prevScroll;
  }
}

function onGroupFieldModSelectChange(selEl, customInputId) {
  const inp = document.getElementById(customInputId);
  if (!inp) return;
  const isCust = selEl && selEl.value === "__custom__";
  inp.style.display = isCust ? "" : "none";
  if (isCust) { inp.focus(); inp.select(); }
}

const DEC_FIELD_CN_MAP = {
  "MagazineCapacity": "弹匣容量",
  "NumberOfMagazines": "备弹数量",
  "AmmoPickupMinAmount": "最低补弹量",
  "AmmoPickupMaxAmount": "最高补弹量",
  "AutoReplenishDelay": "自动补弹延迟",
  "AutoReplenishMagazine": "自动补弹",
  "RateOfFire": "射速 (RPM)",
  "RateOfFireForBurst": "点射射速",
  "ReloadTime": "换弹时间",
  "ReloadTimeBulletsLeft": "战术换弹时间",
  "ReloadThreshold": "换弹阈值",
  "BoltActionTime": "拉栓时间",
  "PreFireDelay": "开火前摇",
  "TriggerPullWeight": "扳机延迟",
  "MinAngle": "最小散布",
  "MaxAngle": "最大散布",
  "IncreasePerShot": "单发散布增量",
  "DecreasePerSecond": "散布恢复速度",
  "RecoilAmplitudeMax": "最大后坐力",
  "RecoilAmplitudeIncPerShot": "单发后坐力",
  "HorizontalRecoilAmplitudeMax": "水平后坐力",
  "FirstShotRecoilMultiplier": "首枪后坐倍率",
  "StartDamage": "近距起始伤害",
  "EndDamage": "远距衰减伤害",
  "DamageFalloffStartDistance": "衰减起始距离",
  "DamageFalloffEndDistance": "衰减结束距离",
  "InitialSpeed": "子弹初速",
  "Gravity": "弹道下坠",
  "TimeToLive": "弹体存活时间",
  "InnerBlastRadius": "内圈爆炸半径",
  "BlastRadius": "爆炸半径",
  "BlastDamage": "爆炸伤害",
  "BlastImpulse": "爆炸冲击力",
  "ShockwaveRadius": "冲击波半径",
  "MaxCount": "最大同时存在数",
  "MaxHealth": "最大生命值",
  "MaxArmor": "最大护甲值",
  "RegenerationRate": "回血速度",
  "RegenerationDelay": "回血延迟",
  "SprintMultiplier": "冲刺速度倍率",
  "JumpHeight": "跳跃高度",
  "FieldOfView": "开镜视野 (FOV)",
  "OverHeatDropPerSecond": "散热速度",
  "HeatPerBullet": "单发热量",
  "OverHeatPenaltyTime": "过热惩罚时间",
  "MaxSpeed": "最高速度",
  "EnginePower": "引擎功率",
  "DamageMultiplier": "伤害倍率",
  "HeadshotMultiplier": "爆头倍率"
};

const DEC_ASSET_CN_HINTS = [
  ["breechgun_supported_aa", "防空火箭炮"],
  ["breechgun", "反坦克火箭炮"],
  ["flaregun", "信号枪"],
  ["maximmg0815", "哨兵机枪 (MG08/15)"],
  ["tankgewehr", "反坦克步枪 (Tankgewehr)"],
  ["martinigrenadelauncher", "马提尼榴弹发射器"],
  ["flamethrower", "喷火器"],
  ["villarperosa", "双管冲锋枪 (VP)"],
  ["trenchraider", "战壕奇兵"],
  ["infiltrator", "渗透者"],
  ["9x19mm", "9x19mm 弹药"],
  ["bullets/", "弹药/弹道"],
  ["gadgets/", "兵种装备"],
  ["fieldkits/", "精英兵武器"],
  ["soldiers/", "士兵属性"],
  ["vehicles/", "载具属性"]
];

function _translateFieldCn(fieldName) {
  if (!fieldName) return "";
  if (DEC_FIELD_CN_MAP[fieldName]) return DEC_FIELD_CN_MAP[fieldName];
  const low = String(fieldName).toLowerCase();
  if (low.includes("magazinecapacity")) return "弹匣容量";
  if (low.includes("numberofmagazines")) return "备弹数量";
  if (low.includes("rateoffire")) return "射速";
  if (low.includes("reloadtime")) return "换弹时间";
  if (low.includes("initialspeed")) return "初速";
  if (low.includes("damage")) return "伤害";
  if (low.includes("health")) return "生命值";
  if (low.includes("armor")) return "护甲值";
  if (low.includes("recoil")) return "后坐力";
  if (low.includes("dispersion") || low.includes("spread")) return "散布";
  if (low.includes("blastradius")) return "爆炸半径";
  if (low.includes("gravity")) return "重力/下坠";
  return "";
}

function _translateAssetCn(assetPath) {
  const low = String(assetPath || "").toLowerCase();
  for (const [kw, label] of DEC_ASSET_CN_HINTS) {
    if (low.includes(kw)) return label;
  }
  return "";
}

function _fmtDecVal(val, fieldName) {
  if (val === null || val === undefined) return "null";
  if (typeof val === "boolean") return val ? "true (开)" : "false (关)";
  if (typeof val === "object") return JSON.stringify(val);
  const s = String(val);
  const low = String(fieldName || "").toLowerCase();
  if ((val === -1 || s === "-1") && (low.includes("magazine") || low.includes("ammo") || low.includes("count"))) {
    return "-1 (无限)";
  }
  return s;
}

function _shortModLabel(name) {
  return String(name || "").replace(/\.fbmod$/i, "");
}

function onDecFilterChange() {
  const inp = document.getElementById("dec_filter_input");
  const chk = document.getElementById("dec_filter_new_only");
  _decFilterQuery = inp ? inp.value.trim().toLowerCase() : "";
  _decFilterNewOnly = chk ? !!chk.checked : false;
  renderDecisionsModal();
}

function _syncAdvRulesBtn() {
  const btn = document.getElementById("dec_btn_adv_rules");
  const panel = document.getElementById("dec_adv_rules_panel");
  const cnt = (currentDecisionManifest && Array.isArray(currentDecisionManifest.batch_rules))
    ? currentDecisionManifest.batch_rules.length : 0;
  if (panel) {
    if (_decAdvRulesOpen) panel.classList.remove("hidden");
    else panel.classList.add("hidden");
  }
  if (btn) {
    btn.textContent = `⚙ 高级规则${cnt ? ` (${cnt})` : ""} ${_decAdvRulesOpen ? "▴" : "▾"}`;
  }
}

function toggleAdvRulesPanel(forceState) {
  _decAdvRulesOpen = (typeof forceState === "boolean") ? forceState : !_decAdvRulesOpen;
  _syncAdvRulesBtn();
}

function _setDecisionsLoading(isLoading, titleText, subText) {
  const banner = document.getElementById("dec_loading_banner");
  const quickBar = document.getElementById("dec_quick_bar");
  const filterBar = document.getElementById("dec_filter_bar");
  const advPanel = document.getElementById("dec_adv_rules_panel");
  const btns = ["dec_btn_rescan", "dec_btn_reload", "dec_btn_save_only", "dec_btn_save_fuse"];
  btns.forEach(id => {
    const b = document.getElementById(id);
    if (b) b.disabled = !!isLoading;
  });
  if (_decScanTimer) {
    clearInterval(_decScanTimer);
    _decScanTimer = null;
  }
  if (isLoading) {
    if (titleText) document.getElementById("dec_loading_title").textContent = titleText;
    if (subText) document.getElementById("dec_loading_sub").textContent = subText;
    document.getElementById("dec_loading_timer").textContent = "已耗时 0.0 秒";
    if (banner) banner.classList.remove("hidden");
    if (quickBar) quickBar.classList.add("hidden");
    if (filterBar) filterBar.classList.add("hidden");
    if (advPanel) advPanel.classList.add("hidden");
    _decScanStartTs = Date.now();
    _decScanTimer = setInterval(() => {
      const el = document.getElementById("dec_loading_timer");
      if (el) el.textContent = "已耗时 " + ((Date.now() - _decScanStartTs) / 1000).toFixed(1) + " 秒";
    }, 200);
  } else {
    if (banner) banner.classList.add("hidden");
  }
}

function closeDecisionsModal() {
  _setDecisionsLoading(false);
  document.getElementById("decisions_modal").classList.add("hidden");
}

function _collectDecisionScanPayload() {
  const inputs = getActiveInputs();
  const compare_files = Array.from(selectedComparePaths);
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  const fuse_name = document.getElementById("fuse_name").value.trim() || "Fused";
  const shared_policy = document.getElementById("use_shared_base").checked ? "shared" : "duplicate";
  const modules = collectSelectedModules();
  const decisions_path = ((document.getElementById("decisions_path") || {}).value || "").trim();
  return { inputs, compare_files, base_dir, out_dir, fuse_name, shared_policy, no_features: false, modules: modules.length ? modules : ["all"], decisions_path };
}

async function openDecisionsModal(doScan) {
  document.getElementById("decisions_modal").classList.remove("hidden");
  if (doScan) {
    await scanDecisionsIntoModal();
  } else {
    const p = ((document.getElementById("decisions_path") || {}).value || "").trim();
    if (p) {
      await loadDecisionsIntoModal();
    } else {
      await scanDecisionsIntoModal();
    }
  }
}

async function scanDecisionsIntoModal() {
  const payload = _collectDecisionScanPayload();
  const totalSelected = new Set([...payload.inputs, ...payload.compare_files]).size;
  if (!totalSelected) {
    alert("请先至少勾选 2 个要融合的 Mod。");
    closeDecisionsModal();
    return;
  }
  if (!payload.base_dir || !payload.out_dir) {
    alert("请先在「环境依赖设置」中配置原版资产目录和输出目录。");
    closeDecisionsModal();
    return;
  }
  document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--accent-2);font-weight:600;">扫描中…</span> 正在分析 ${totalSelected} 个 Mod 的字段与记录冲突`;
  document.getElementById("dec_groups_container").innerHTML = "";
  document.getElementById("dec_records_container").innerHTML = "";
  _setDecisionsLoading(
    true,
    `正在扫描 ${totalSelected} 个 Mod 的字段冲突…`,
    "正在比对原版资产与各 Mod 的 EBX 字段差异（增量保留已有选择），通常需要 3~10 秒，请稍候…"
  );
  try {
    const res = await api("/api/decisions/scan", "POST", payload);
    currentDecisionManifest = res.manifest;
    currentDecisionAutoPath = res.auto_path || payload.decisions_path || "";
    _decExpandedRows.clear();
    _decExpandedGroupFields.clear();
    _setDecisionsLoading(false);
    renderDecisionsModal();
  } catch (e) {
    _setDecisionsLoading(false);
    document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--err-text);font-weight:600;">扫描失败：</span>${esc(e.message)}`;
  }
}

async function loadDecisionsIntoModal() {
  const p = ((document.getElementById("decisions_path") || {}).value || "").trim();
  if (!p) {
    alert("请先在输入框填写 decisions.json 路径，或点击「扫描冲突并选择」。");
    return;
  }
  document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--accent-2);font-weight:600;">加载中…</span> 正在读取已有决策表`;
  document.getElementById("dec_groups_container").innerHTML = "";
  document.getElementById("dec_records_container").innerHTML = "";
  _setDecisionsLoading(true, "正在加载已有决策表…", "正在读取本地 JSON 决策文件，马上就好…");
  try {
    const res = await api("/api/decisions/load", "POST", { path: p });
    currentDecisionManifest = res.manifest;
    currentDecisionAutoPath = p;
    _decExpandedRows.clear();
    _decExpandedGroupFields.clear();
    _setDecisionsLoading(false);
    renderDecisionsModal();
  } catch (e) {
    _setDecisionsLoading(false);
    document.getElementById("dec_summary_bar").innerHTML = `<span style="color:var(--err-text);font-weight:600;">加载失败：</span>${esc(e.message)}`;
  }
}

function renderDecisionsModal() {
  const m = currentDecisionManifest;
  if (!m) return;
  const fds = Array.isArray(m.field_decisions) ? m.field_decisions : [];
  const rds = Array.isArray(m.record_decisions) ? m.record_decisions : [];
  const rules = Array.isArray(m.batch_rules) ? m.batch_rules : [];
  const newCount = fds.filter(x => x.status === "new").length + rds.filter(x => x.status === "new").length;
  document.getElementById("dec_summary_bar").innerHTML =
    `共 <strong>${fds.length}</strong> 处字段冲突、<strong>${rds.length}</strong> 处整条记录冲突`
    + (rules.length ? `、<strong>${rules.length}</strong> 条高级规则` : "")
    + (newCount ? `（其中 <span style="color:#d97706;font-weight:600;">新增 ${newCount} 处</span>）` : (fds.length + rds.length ? "（全部已有选择）" : "（无冲突，可直接融合）"));

  const savePath = _resolveActiveDecisionsSavePath();
  document.getElementById("dec_save_path_label").textContent = savePath ? ("保存路径：" + savePath) : "";

  // Populate mod options for both quick bar and advanced batch rules (only mods with actual conflicts)
  const conflictModCounts = new Map();
  fds.forEach(x => Object.keys(x.candidates || {}).forEach(mn => conflictModCounts.set(mn, (conflictModCounts.get(mn) || 0) + 1)));
  rds.forEach(x => (x.candidates || []).forEach(mn => conflictModCounts.set(mn, (conflictModCounts.get(mn) || 0) + 1)));
  const conflictMods = Array.from(conflictModCounts.entries())
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .map(([mn]) => mn);
  const shownMods = conflictMods.length ? conflictMods : Array.from(new Set(m.mods || []));
  const modOptsHtml = shownMods.map(mn => {
    const cnt = conflictModCounts.get(mn) || 0;
    const suffix = cnt > 0 ? ` (${cnt}处冲突)` : "";
    return `<option value="${esc(mn)}">采用：${esc(mn)}${suffix}</option>`;
  }).join("") + `<option value="base">回退原版 (base)</option>`;
  const ruleSel = document.getElementById("dec_rule_choice");
  if (ruleSel) ruleSel.innerHTML = modOptsHtml;
  const quickSel = document.getElementById("dec_quick_all_sel");
  if (quickSel) quickSel.innerHTML = modOptsHtml;

  const quickBar = document.getElementById("dec_quick_bar");
  const filterBar = document.getElementById("dec_filter_bar");
  if (quickBar) {
    if (fds.length + rds.length > 0 || rules.length > 0) quickBar.classList.remove("hidden");
    else quickBar.classList.add("hidden");
  }
  if (filterBar) {
    if (fds.length + rds.length > 0) filterBar.classList.remove("hidden");
    else filterBar.classList.add("hidden");
  }

  // Sync single advanced batch rules toggle button + panel
  if (rules.length > 0) _decAdvRulesOpen = true;
  _syncAdvRulesBtn();

  // Render existing batch rules
  const rulesBox = document.getElementById("dec_batch_rules_list");
  if (!rules.length) {
    rulesBox.innerHTML = `<div class="muted" style="font-size:12px;">暂无高级规则。</div>`;
  } else {
    rulesBox.innerHTML = rules.map((r, idx) => `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 8px;margin-bottom:4px;border:1px solid var(--border);border-radius:6px;font-size:12px;">
        <span>#${idx + 1} 路径 <code>${esc(r.asset_glob || "*")}</code> · 字段 <code>${esc(r.field_glob || "*")}</code> → <strong>${esc(typeof r.choice === "object" ? JSON.stringify(r.choice) : r.choice)}</strong></span>
        <button type="button" onclick="deleteBatchRule(${idx})" style="padding:2px 8px;font-size:12px;">删除</button>
      </div>
    `).join("");
  }

  // Filter field decisions (preserving original indices)
  const fq = _decFilterQuery;
  const fNewOnly = _decFilterNewOnly;
  const filteredFds = [];
  fds.forEach((item, idx) => {
    if (fNewOnly && item.status !== "new") return;
    if (fq) {
      const hay = [
        item.asset, item.class, item.field,
        _translateFieldCn(item.field), _translateAssetCn(item.asset),
        ...Object.keys(item.candidates || {})
      ].join(" ").toLowerCase();
      if (!hay.includes(fq)) return;
    }
    filteredFds.push({ item, idx });
  });
  const filteredRds = [];
  rds.forEach((r, idx) => {
    if (fNewOnly && r.status !== "new") return;
    if (fq) {
      const hay = [r.kind, r.asset, r.reason, ...(r.candidates || [])].join(" ").toLowerCase();
      if (!hay.includes(fq)) return;
    }
    filteredRds.push({ r, idx });
  });

  const filterCountEl = document.getElementById("dec_filter_count");
  if (filterCountEl) {
    const shownTotal = filteredFds.length + filteredRds.length;
    const allTotal = fds.length + rds.length;
    filterCountEl.textContent = (fq || fNewOnly) ? `筛选显示 ${shownTotal} / ${allTotal} 处` : `共 ${allTotal} 处`;
  }

  // Group field decisions by (mods + asset prefix)
  const groupsBox = document.getElementById("dec_groups_container");
  if (!fds.length) {
    groupsBox.innerHTML = `<div class="muted" style="padding:8px 0;">未检测到标量字段冲突（ebx_field_conflict）。</div>`;
  } else if (!filteredFds.length) {
    groupsBox.innerHTML = `<div class="muted" style="padding:14px 4px;text-align:center;">没有匹配当前筛选条件的字段冲突。</div>`;
  } else {
    const grouped = new Map();
    filteredFds.forEach(({ item, idx }) => {
      const prefix = (item.asset || "").split("/").slice(0, 2).join("/") || item.asset || "other";
      const modKey = Object.keys(item.candidates || {}).join(" vs ");
      const gKey = prefix + " || " + modKey;
      if (!grouped.has(gKey)) grouped.set(gKey, { gKey, prefix, modKey, mods: Object.keys(item.candidates || {}), items: [] });
      grouped.get(gKey).items.push({ item, idx });
    });
    let gHtml = "";
    let gIdx = 0;
    for (const grp of grouped.values()) {
      const hasNew = grp.items.some(x => x.item.status === "new");
      const modOpts = grp.mods.map(mn => `<option value="${esc(mn)}">${esc(mn)}</option>`).join("")
        + `<option value="base">base（原版）</option><option value="">继承批量规则</option>`;
      const rows = grp.items.map(({ item, idx }) => {
        const isCustom = item.choice && typeof item.choice === "object" && ("custom" in item.choice);
        const curSel = isCustom ? "__custom__" : String(item.choice ?? "");
        const customVal = isCustom ? String(item.choice.custom) : "";
        const badge = item.status === "new"
          ? `<span style="color:#d97706;font-weight:600;">[新]</span>`
          : `<span class="muted">[已保留]</span>`;
        const fieldCn = _translateFieldCn(item.field);
        const assetCn = _translateAssetCn(item.asset);
        const fieldCnHtml = fieldCn ? `<span class="dec-field-cn">${esc(fieldCn)}</span>` : "";
        const assetCnHtml = assetCn ? `<span class="dec-asset-cn">${esc(assetCn)}</span>` : "";
        const baseDisp = _fmtDecVal(item.base, item.field);
        const allCandEntries = Object.entries(item.candidates || {});
        const isRowExpanded = _decExpandedRows.has(idx);
        let shownCandEntries = allCandEntries;
        let moreCandBtn = "";
        if (allCandEntries.length > 4 && !isRowExpanded) {
          shownCandEntries = allCandEntries.slice(0, 3);
          if (curSel && curSel !== "base" && curSel !== "__custom__") {
            const selEntry = allCandEntries.find(([mn]) => mn === curSel);
            if (selEntry && !shownCandEntries.some(([mn]) => mn === curSel)) {
              shownCandEntries = [selEntry, ...allCandEntries.slice(0, 2)];
            }
          }
          const hiddenCount = allCandEntries.length - shownCandEntries.length;
          moreCandBtn = `<button type="button" class="dec-pill base-opt" style="border-style:dashed;" title="展开查看全部 ${allCandEntries.length} 个候选 Mod" onclick="toggleDecRowExpand(${idx})">+ 其余 ${hiddenCount} 个 ▾</button>`;
        } else if (allCandEntries.length > 4 && isRowExpanded) {
          moreCandBtn = `<button type="button" class="dec-pill base-opt" style="border-style:dashed;" onclick="toggleDecRowExpand(${idx})">收起 ▴</button>`;
        }
        const candPills = shownCandEntries.map(([mn, val]) => {
          const valDisp = _fmtDecVal(val, item.field);
          const shortMn = _shortModLabel(mn);
          const isAct = curSel === mn ? "active" : "";
          return `<button type="button" class="dec-pill ${isAct}" title="${esc(mn)} = ${esc(valDisp)}" onclick="onFieldChoiceChange(${idx}, ${esc(JSON.stringify(mn))})"><span class="dec-pill-mod">${esc(shortMn)}</span><span class="dec-pill-val">${esc(valDisp)}</span></button>`;
        }).join("") + moreCandBtn;
        const basePill = `<button type="button" class="dec-pill base-opt ${curSel === "base" ? "active" : ""}" title="回退游戏原版数值：${esc(baseDisp)}" onclick="onFieldChoiceChange(${idx}, 'base')"><span>原版</span><span class="dec-pill-val">${esc(baseDisp)}</span></button>`;
        const rulePill = (rules.length > 0 || curSel === "")
          ? `<button type="button" class="dec-pill base-opt ${curSel === "" ? "active" : ""}" title="跟随高级批量规则或默认策略" onclick="onFieldChoiceChange(${idx}, '')"><span>按规则</span></button>`
          : "";
        const customPill = `<button type="button" class="dec-pill ${curSel === "__custom__" ? "active" : ""}" title="手动填写自定义数值" onclick="onFieldChoiceChange(${idx}, '__custom__')"><span>自定义</span></button>`;
        return `
          <tr>
            <td style="font-size:12px;width:36%;">
              <div>${badge} ${fieldCnHtml}<strong>${esc(item.field)}</strong>${assetCnHtml}</div>
              <div class="muted" style="font-size:11px;margin-top:2px;word-break:break-all;"><code>${esc(item.asset)}</code> · ${esc(item.class)}</div>
            </td>
            <td style="width:64%;">
              <div class="dec-pill-group">
                ${candPills}${basePill}${rulePill}${customPill}
                <input id="dec_custom_${idx}" type="text" value="${esc(customVal)}" placeholder="输入自定义值"
                       style="width:100px;font-size:12px;padding:3px 7px;${isCustom ? "" : "display:none;"}"
                       oninput="onFieldCustomInput(${idx}, this.value)" />
              </div>
            </td>
          </tr>`;
      }).join("");
      const grpIndicesJson = JSON.stringify(grp.items.map(x => x.idx));
      let grpFieldBarHtml = "";
      if (grp.items.length >= 6) {
        const fieldCounts = new Map();
        const fieldItemsMap = new Map();
        grp.items.forEach(entry => {
          const fn = String(entry.item.field || "");
          fieldCounts.set(fn, (fieldCounts.get(fn) || 0) + 1);
          if (!fieldItemsMap.has(fn)) fieldItemsMap.set(fn, []);
          fieldItemsMap.get(fn).push(entry.item);
        });
        const sortedFields = Array.from(fieldCounts.entries()).sort((a, b) => b[1] - a[1]);
        const fieldOpts = sortedFields.map(([fn, cnt]) => {
          const cn = _translateFieldCn(fn);
          const lbl = cn ? `${cn} · ${fn} (${cnt}处)` : `${fn} (${cnt}处)`;
          return `<option value="${esc(fn)}">${esc(lbl)}</option>`;
        }).join("");
        const isFieldsExpanded = _decExpandedGroupFields.has(grp.gKey);
        const grpModOptsWithCustom = modOpts + `<option value="__custom__">自定义数值…</option>`;
        let allFieldsPanelHtml = "";
        if (isFieldsExpanded) {
          const allFieldRows = sortedFields.map(([fn, cnt], fIdx) => {
            const cn = _translateFieldCn(fn);
            const cnHtml = cn ? `<span class="dec-field-cn">${esc(cn)}</span>` : "";
            const fItems = fieldItemsMap.get(fn) || [];
            const choiceSet = new Set(fItems.map(it => (it.choice && typeof it.choice === "object") ? "__custom__" : String(it.choice ?? "")));
            const uniformChoice = choiceSet.size === 1 ? Array.from(choiceSet)[0] : null;
            const isUniformCustom = uniformChoice === "__custom__";
            const customVals = isUniformCustom ? Array.from(new Set(fItems.map(it => String(it.choice.custom ?? "")))) : [];
            const customDispVal = customVals.length === 1 ? customVals[0] : "";
            const mixedTag = choiceSet.size > 1 ? `<span class="muted" style="font-size:11px;margin-left:4px;">(混合)</span>` : "";
            const gfInpId = `dec_gf_custom_${gIdx}_${fIdx}`;
            const pills = grp.mods.map(mn => {
              const isAct = uniformChoice === mn ? "active" : "";
              return `<button type="button" class="dec-pill ${isAct}" style="padding:2px 7px;font-size:11.5px;" title="本组所有 ${esc(fn)} 字段采用：${esc(mn)}" onclick="applyGroupFieldDirect(${grpIndicesJson}, ${esc(JSON.stringify(fn))}, ${esc(JSON.stringify(mn))})"><span class="dec-pill-mod">${esc(_shortModLabel(mn))}</span></button>`;
            }).join("")
              + `<button type="button" class="dec-pill base-opt ${uniformChoice === "base" ? "active" : ""}" style="padding:2px 7px;font-size:11.5px;" title="本组所有 ${esc(fn)} 字段回退原版" onclick="applyGroupFieldDirect(${grpIndicesJson}, ${esc(JSON.stringify(fn))}, 'base')"><span>原版</span></button>`
              + `<button type="button" class="dec-pill ${isUniformCustom ? "active" : ""}" style="padding:2px 7px;font-size:11.5px;" title="为本组所有 ${esc(fn)} 字段统一填写自定义值" onclick="applyGroupFieldDirect(${grpIndicesJson}, ${esc(JSON.stringify(fn))}, '__custom__', '${gfInpId}')"><span>自定义</span></button>`
              + `<input id="${gfInpId}" type="text" value="${esc(customDispVal)}" placeholder="输入自定义值" style="width:96px;font-size:11.5px;padding:2px 6px;${isUniformCustom ? "" : "display:none;"}" oninput="onGroupFieldCustomInput(${grpIndicesJson}, ${esc(JSON.stringify(fn))}, this.value, false)" onkeydown="if(event.key==='Enter'){event.preventDefault();onGroupFieldCustomInput(${grpIndicesJson}, ${esc(JSON.stringify(fn))}, this.value, true);}" />`;
            return `
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:5px 0;border-top:1px solid #e2e8f0;">
                <div style="font-size:12px;">${cnHtml}<strong>${esc(fn)}</strong> <span class="muted">(${cnt}处)</span>${mixedTag}</div>
                <div class="dec-pill-group">${pills}</div>
              </div>`;
          }).join("");
          allFieldsPanelHtml = `<div style="margin-top:6px;padding-top:2px;">${allFieldRows}</div>`;
        }
        grpFieldBarHtml = `
          <div style="margin-top:8px;padding:6px 8px;background:#f8fafc;border:1px dashed var(--border-hi);border-radius:7px;font-size:12px;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="muted" style="font-weight:600;white-space:nowrap;">组内按字段：</span>
              <select id="dec_grp_field_${gIdx}" style="width:auto;max-width:240px;font-size:12px;padding:2px 6px;">${fieldOpts}</select>
              <span class="muted">→</span>
              <select id="dec_grp_fmod_${gIdx}" style="width:auto;max-width:200px;font-size:12px;padding:2px 6px;" onchange="onGroupFieldModSelectChange(this, 'dec_grp_fcustom_${gIdx}')">${grpModOptsWithCustom}</select>
              <input id="dec_grp_fcustom_${gIdx}" type="text" placeholder="输入自定义值" style="display:none;width:96px;font-size:12px;padding:2px 6px;" />
              <button type="button" style="font-size:12px;padding:2px 8px;white-space:nowrap;" onclick="applyGroupFieldChoice(${grpIndicesJson}, 'dec_grp_field_${gIdx}', 'dec_grp_fmod_${gIdx}', 'dec_grp_fcustom_${gIdx}')">组内应用</button>
              <button type="button" style="font-size:12px;padding:2px 8px;white-space:nowrap;color:#0369a1;border-color:#7dd3fc;background:#f0f9ff;" onclick="toggleDecGroupFields(${esc(JSON.stringify(grp.gKey))})">${isFieldsExpanded ? `收起全部字段 (${sortedFields.length}) ▴` : `展开全部字段 (${sortedFields.length}) ▾`}</button>
            </div>
            ${allFieldsPanelHtml}
          </div>`;
      }
      const grpGlob = grp.prefix.endsWith("/*") ? grp.prefix : (grp.prefix + "/*");
      gHtml += `
        <details ${hasNew || gIdx === 0 || !!fq ? "open" : ""} style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;margin-bottom:8px;">
          <summary style="cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <span><strong>${esc(grp.prefix)}</strong>（${grp.items.length} 处字段冲突 · ${esc(grp.modKey)}）</span>
            <span onclick="event.stopPropagation();" style="display:flex;gap:4px;align-items:center;flex-wrap:wrap;">
              <select id="dec_grp_sel_${gIdx}" style="width:auto;max-width:220px;font-size:12px;padding:2px 6px;">${modOpts}</select>
              <button type="button" style="font-size:12px;padding:2px 8px;white-space:nowrap;" onclick="applyGroupChoice(${grpIndicesJson}, 'dec_grp_sel_${gIdx}')">整组采用</button>
              <button type="button" style="font-size:11.5px;padding:2px 7px;white-space:nowrap;color:#475569;" title="将本组路径 (${esc(grpGlob)}) 带入顶部高级规则" onclick="prefillAdvRuleFromGroup(${esc(JSON.stringify(grpGlob))})">⚙ 设规则</button>
            </span>
          </summary>
          ${grpFieldBarHtml}
          <table style="width:100%;margin-top:8px;">
            <thead><tr><th>字段 / 资产</th><th>点击直接选择要保留的数值（含原版对比）</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </details>`;
      gIdx++;
    }
    groupsBox.innerHTML = gHtml;
  }

  // Render record-level conflicts
  const recBox = document.getElementById("dec_records_container");
  if (!filteredRds.length) {
    recBox.innerHTML = "";
  } else {
    const recRows = filteredRds.map(({ r, idx }) => {
      const opts = (r.candidates || []).map(mn => `<option value="${esc(mn)}" ${r.choice === mn ? "selected" : ""}>${esc(mn)}</option>`).join("")
        + `<option value="" ${!r.choice ? "selected" : ""}>保持隔离/继承规则</option>`;
      return `<tr><td style="font-size:12px;"><code>${esc(r.kind)}:${esc(r.asset)}</code></td><td style="font-size:12px;">${esc(r.reason)}</td><td><select style="width:auto;max-width:240px;" onchange="onRecordChoiceChange(${idx}, this.value)">${opts}</select></td></tr>`;
    }).join("");
    recBox.innerHTML = `
      <details open style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;">
        <summary style="cursor:pointer;"><strong>整条记录冲突（RES / Chunk / 结构不兼容 EBX，共 ${filteredRds.length} 处）</strong></summary>
        <table style="width:100%;margin-top:8px;">
          <thead><tr><th>资产</th><th>原因</th><th>采用选择</th></tr></thead>
          <tbody>${recRows}</tbody>
        </table>
      </details>`;
  }

  // Render Rate-of-Fire linked optic/shake tuning suggestions
  renderDecTuningSection();
}

function _getDecParamOverrideVal(asset, instIdx, instGuid, fieldPath) {
  if (!currentDecisionManifest || !currentDecisionManifest.param_overrides) return undefined;
  const list = currentDecisionManifest.param_overrides[asset] || currentDecisionManifest.param_overrides[asset.toLowerCase()];
  if (!Array.isArray(list)) return undefined;
  const hit = list.find(p => p.field_path === fieldPath && ((instGuid && p.inst_guid === instGuid) || (!instGuid && p.inst_idx === instIdx)));
  return hit ? hit.value : undefined;
}

function setDecParamOverride(asset, instIdx, instGuid, className, fieldPath, rawVal, origVal, rerender = true) {
  if (!currentDecisionManifest) return;
  if (!currentDecisionManifest.param_overrides || typeof currentDecisionManifest.param_overrides !== "object") {
    currentDecisionManifest.param_overrides = {};
  }
  const key = asset;
  if (!Array.isArray(currentDecisionManifest.param_overrides[key])) {
    currentDecisionManifest.param_overrides[key] = [];
  }
  const list = currentDecisionManifest.param_overrides[key];
  const idx = list.findIndex(p => p.field_path === fieldPath && ((instGuid && p.inst_guid === instGuid) || (!instGuid && p.inst_idx === instIdx)));
  const parsed = _parseDecCustomVal(rawVal);
  if (rawVal === null || rawVal === "" || parsed === origVal) {
    if (idx >= 0) list.splice(idx, 1);
    if (!list.length) delete currentDecisionManifest.param_overrides[key];
  } else {
    const entry = { inst_idx: instIdx, inst_guid: instGuid || "", class_name: className, field_path: fieldPath, value: parsed };
    if (idx >= 0) list[idx] = entry;
    else list.push(entry);
  }
  if (rerender) {
    const bodyEl = document.querySelector("#decisions_modal .modal-body");
    const st = bodyEl ? bodyEl.scrollTop : 0;
    renderDecTuningSection();
    if (bodyEl) bodyEl.scrollTop = st;
  }
}

function _renderOpticZldRowsHtml(asset, zld, mode) {
  if (!zld || !Array.isArray(zld.fields) || !zld.fields.length) return `<div class="muted" style="font-size:11.5px;padding:4px 0;">此槽位未配置独立参数。</div>`;
  return zld.fields.map(f => {
    const curVal = mode === "dec"
      ? (_getDecParamOverrideVal(asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value)
      : (_getTunerPendingVal(asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value);
    const isModified = curVal !== f.value;
    const presetBtns = (f.presets || []).map(pr => {
      const act = Number(curVal) === Number(pr.value) ? "active" : "";
      const fnCall = mode === "dec"
        ? `setDecParamOverride(${esc(JSON.stringify(asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, ${esc(JSON.stringify(String(pr.value)))}, ${esc(JSON.stringify(f.value))}, true)`
        : `setTunerFieldPatch(${esc(JSON.stringify(asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, ${esc(JSON.stringify(String(pr.value)))}, ${esc(JSON.stringify(f.value))}, true)`;
      return `<button type="button" class="dec-pill ${act}" style="padding:2px 7px;font-size:11px;" onclick="${fnCall}">${esc(pr.label)}</button>`;
    }).join("");
    const resetCall = mode === "dec"
      ? `setDecParamOverride(${esc(JSON.stringify(asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${esc(JSON.stringify(f.value))}, true)`
      : `setTunerFieldPatch(${esc(JSON.stringify(asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${esc(JSON.stringify(f.value))}, true)`;
    const inputCall = mode === "dec"
      ? `setDecParamOverride(${esc(JSON.stringify(asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${esc(JSON.stringify(f.value))}, false)`
      : `setTunerFieldPatch(${esc(JSON.stringify(asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${esc(JSON.stringify(f.value))}, false)`;
    const resetStyle = isModified ? "font-size:11px;padding:2px 7px;color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "font-size:11px;padding:2px 7px;opacity:0.45;";
    const hintTag = f.recommend_hint ? `<span style="font-size:10.5px;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;margin-left:6px;">${esc(f.recommend_hint)}</span>` : "";
    const modTag = isModified ? `<span style="font-size:10.5px;padding:1px 6px;border-radius:999px;background:#dbeafe;color:#1d4ed8;margin-left:6px;">已调: ${esc(String(f.value))} → ${esc(String(curVal))}</span>` : "";
    return `
      <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;padding:7px 0;border-top:1px solid #f1f5f9;flex-wrap:wrap;">
        <div style="min-width:210px;flex:1;">
          <div style="font-size:12.5px;font-weight:600;color:#0f172a;cursor:pointer;" title="点击展开/隐藏底层参数名" onclick="const c=this.querySelector('.tuner-raw-key');if(c)c.classList.toggle('hidden');">
            ${esc(f.zh || f.field_path)}${hintTag}${modTag}
            <span class="tuner-raw-key hidden" style="margin-left:6px;"><code style="font-size:10.5px;font-weight:400;color:#64748b;">[${f.inst_idx}] ${esc(f.field_path)}</code></span>
          </div>
          ${f.desc ? `<div class="muted" style="font-size:11.5px;margin-top:2px;">${esc(f.desc)}</div>` : ""}
        </div>
        <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
          ${presetBtns}
          <input type="text" value="${esc(String(curVal ?? ""))}" style="width:82px;font-size:12px;padding:3px 6px;${isModified ? "border-color:#2563eb;background:#eff6ff;" : ""}" oninput="${inputCall}; _syncTunerRowDirty(this, ${esc(JSON.stringify(f.value))});" />
          <button type="button" class="tuner-row-reset-btn" style="${resetStyle}" ${isModified ? "" : "disabled"} title="一键恢复默认：${esc(String(f.value ?? ""))}" onclick="${resetCall}">↺ 恢复</button>
        </div>
      </div>`;
  }).join("");
}

function renderDecTuningSection() {
  const box = document.getElementById("dec_tuning_container");
  if (!box) return;
  const sugs = (currentDecisionManifest && Array.isArray(currentDecisionManifest.tuning_suggestions))
    ? currentDecisionManifest.tuning_suggestions : [];
  if (!sugs.length) {
    box.innerHTML = "";
    return;
  }
  const hadRendered = !!box.querySelector("details[data-tune-wep]");
  const openWeps = new Set([...box.querySelectorAll("details[data-tune-wep][open]")].map(el => el.dataset.tuneWep));
  const openSlots = new Set([...box.querySelectorAll("details[data-tune-slot][open]")].map(el => el.dataset.tuneSlot));
  const openHips = new Set([...box.querySelectorAll("details[data-tune-hip][open]")].map(el => el.dataset.tuneHip));
  const wepCards = sugs.map((w, wi) => {
    const badge = w.needs_shake_attention
      ? `<span style="font-size:11px;padding:1px 7px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;">高射速建议调优晃动</span>`
      : `<span style="font-size:11px;padding:1px 7px;border-radius:999px;background:#e0f2fe;color:#0369a1;">射速已变动 · 可选调优</span>`;
    const slotCards = (w.slots || []).map((s, si) => {
      const adsHtml = s.ads ? _renderOpticZldRowsHtml(w.asset, s.ads, "dec") : "";
      const hipHtml = s.hip ? _renderOpticZldRowsHtml(w.asset, s.hip, "dec") : "";
      const slotKey = `${w.asset}::${si}`;
      const slotOpen = hadRendered ? openSlots.has(slotKey) : (si < 2);
      const hipOpen = hadRendered ? openHips.has(slotKey) : false;
      return `
        <details data-tune-slot="${esc(slotKey)}" ${slotOpen ? "open" : ""} style="border:1px solid #e2e8f0;border-radius:7px;padding:6px 10px;margin-top:6px;background:#fff;">
          <summary style="cursor:pointer;font-size:12px;font-weight:600;color:#1e293b;">
            🔭 ${esc(s.slot_label)}
            ${s.ads && s.ads.render_fov != null ? `<span class="muted" style="font-weight:400;margin-left:6px;">开镜 RenderFov=${esc(String(s.ads.render_fov))}</span>` : ""}
          </summary>
          ${s.ads ? `<div style="margin-top:6px;"><div style="font-size:11.5px;font-weight:600;color:#0369a1;margin-bottom:2px;">开镜 (ADS)</div>${adsHtml}</div>` : ""}
          ${s.hip ? `<details data-tune-hip="${esc(slotKey)}" ${hipOpen ? "open" : ""} style="margin-top:6px;padding-top:4px;border-top:1px dashed #e2e8f0;"><summary style="cursor:pointer;font-size:11.5px;font-weight:600;color:#475569;">腰射 (Hip) 晃动与偏移（点击展开）</summary><div style="margin-top:4px;">${hipHtml}</div></details>` : ""}
        </details>`;
    }).join("");
    const wepOpen = hadRendered && openWeps.has(w.asset);
    return `
      <details data-tune-wep="${esc(w.asset)}" ${wepOpen ? "open" : ""} style="border:1px solid #bae6fd;border-radius:8px;padding:8px 10px;margin-top:8px;background:#f8fafc;">
        <summary style="cursor:pointer;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong>${esc(w.weapon_label)}</strong>
          <code style="font-size:11.5px;color:#0369a1;">射速 ${esc(String(w.base_rof))} → ${esc(String(w.merged_rof))} RPM</code>
          ${badge}
          <span class="muted" style="font-size:11px;">(${(w.slots || []).length} 个瞄具槽位)</span>
        </summary>
        ${slotCards}
      </details>`;
  }).join("");
  box.innerHTML = `
    <details open style="border:1px solid #7dd3fc;border-radius:8px;padding:10px 12px;background:#f0f9ff;">
      <summary style="cursor:pointer;font-weight:700;color:#0c4a6e;">
        🎯 射速变动联动 · 枪身晃动与视角调优（共 ${sugs.length} 把武器，按镜子槽位单独调）
      </summary>
      <div class="muted" style="font-size:11.5px;margin-top:4px;">
        检测到以下武器射速相对原版（或新枪基础包）发生了变化。保持原值则不改动；修改后随「保存并立即融合」自动无损写回对应镜子槽位。
      </div>
      ${wepCards}
    </details>`;
}


function addBatchRuleFromUi() {
  if (!currentDecisionManifest) return;
  const asset_glob = document.getElementById("dec_rule_asset").value.trim() || "*";
  const field_glob = document.getElementById("dec_rule_field").value.trim() || "*";
  const choice = document.getElementById("dec_rule_choice").value;
  if (!choice) return;
  if (!Array.isArray(currentDecisionManifest.batch_rules)) currentDecisionManifest.batch_rules = [];
  currentDecisionManifest.batch_rules.push({ asset_glob, class_glob: "*", field_glob, kind: "*", choice });
  document.getElementById("dec_rule_asset").value = "";
  document.getElementById("dec_rule_field").value = "";
  renderDecisionsModal();
}

function deleteBatchRule(idx) {
  if (!currentDecisionManifest || !Array.isArray(currentDecisionManifest.batch_rules)) return;
  currentDecisionManifest.batch_rules.splice(idx, 1);
  renderDecisionsModal();
}

function applyGroupChoice(indices, selId) {
  if (!currentDecisionManifest) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  const val = document.getElementById(selId).value;
  indices.forEach(i => {
    if (currentDecisionManifest.field_decisions[i]) {
      currentDecisionManifest.field_decisions[i].choice = val;
    }
  });
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

function applyGroupFieldChoice(indices, fieldSelId, modSelId, customInpId) {
  if (!currentDecisionManifest) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  const fieldName = (document.getElementById(fieldSelId) || {}).value || "";
  const val = (document.getElementById(modSelId) || {}).value;
  if (!fieldName) return;
  const isCustom = val === "__custom__";
  const parsedCustom = isCustom ? _parseDecCustomVal((document.getElementById(customInpId) || {}).value || "") : null;
  indices.forEach(i => {
    const it = currentDecisionManifest.field_decisions[i];
    if (it && String(it.field || "") === fieldName) {
      it.choice = isCustom ? { custom: parsedCustom } : val;
    }
  });
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
}

function prefillAdvRuleFromGroup(assetGlob) {
  toggleAdvRulesPanel(true);
  const aEl = document.getElementById("dec_rule_asset");
  const fEl = document.getElementById("dec_rule_field");
  if (aEl) aEl.value = assetGlob || "*";
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  if (bodyEl) bodyEl.scrollTo({ top: 0, behavior: "smooth" });
  if (fEl) { fEl.focus(); fEl.select(); }
}

function applyAllConflictsChoice() {
  if (!currentDecisionManifest) return;
  const val = (document.getElementById("dec_quick_all_sel") || {}).value;
  if (!val) return;
  const fds = Array.isArray(currentDecisionManifest.field_decisions) ? currentDecisionManifest.field_decisions : [];
  fds.forEach(item => {
    if (val === "base" || (item.candidates && Object.prototype.hasOwnProperty.call(item.candidates, val))) {
      item.choice = val;
    }
  });
  const rds = Array.isArray(currentDecisionManifest.record_decisions) ? currentDecisionManifest.record_decisions : [];
  rds.forEach(r => {
    if (Array.isArray(r.candidates) && r.candidates.includes(val)) {
      r.choice = val;
    }
  });
  renderDecisionsModal();
}

function toggleAllDecisionGroups(openState) {
  const box = document.getElementById("dec_groups_container");
  if (!box) return;
  box.querySelectorAll("details").forEach(d => { d.open = !!openState; });
}

function onFieldChoiceChange(idx, val) {
  if (!currentDecisionManifest || !currentDecisionManifest.field_decisions[idx]) return;
  const bodyEl = document.querySelector("#decisions_modal .modal-body");
  const prevScroll = bodyEl ? bodyEl.scrollTop : 0;
  const inp = document.getElementById("dec_custom_" + idx);
  if (val === "__custom__") {
    const rawVal = inp ? inp.value.trim() : "";
    const parsed = rawVal !== "" && !isNaN(Number(rawVal)) ? Number(rawVal) : rawVal;
    currentDecisionManifest.field_decisions[idx].choice = { custom: parsed };
  } else {
    currentDecisionManifest.field_decisions[idx].choice = val;
  }
  renderDecisionsModal();
  if (bodyEl) bodyEl.scrollTop = prevScroll;
  if (val === "__custom__") {
    const newInp = document.getElementById("dec_custom_" + idx);
    if (newInp) { newInp.focus(); newInp.select(); }
  }
}

function onFieldCustomInput(idx, rawVal) {
  if (!currentDecisionManifest || !currentDecisionManifest.field_decisions[idx]) return;
  const s = rawVal.trim();
  const parsed = s !== "" && !isNaN(Number(s)) ? Number(s) : s;
  currentDecisionManifest.field_decisions[idx].choice = { custom: parsed };
}

function onRecordChoiceChange(idx, val) {
  if (!currentDecisionManifest || !currentDecisionManifest.record_decisions[idx]) return;
  currentDecisionManifest.record_decisions[idx].choice = val;
}

async function saveDecisionsFromModal(runFuseAfter) {
  if (!currentDecisionManifest) return;
  const savePath = _resolveActiveDecisionsSavePath();
  if (!savePath) {
    alert("请先在「环境依赖设置」配置输出目录，或在输入框填写保存路径。");
    return;
  }
  try {
    const res = await api("/api/decisions/save", "POST", { path: savePath, manifest: currentDecisionManifest });
    document.getElementById("decisions_path").value = res.path;
    updateDecisionsHint();
    await savePrefs();
    closeDecisionsModal();
    if (runFuseAfter) {
      if (activeView !== "fuse") switchView("fuse");
      await startSplit();
    }
  } catch (e) {
    alert("保存决策表失败：" + e.message);
  }
}

async function pollStatus() {
  try {
    const st = await api("/api/status");
    const logs = st.logs || [];
    const box = document.getElementById("log_box");
    box.textContent = logs.join("\n");
    box.scrollTop = box.scrollHeight;
    updateLogLatest(logs.length ? logs[logs.length - 1] : "就绪。");
    const statusEl = document.getElementById("export_base_status");
    if (st.running && activeJobAction === "export_base" && statusEl) {
      const latest = logs.length ? logs[logs.length - 1] : "正在导出原版资产...";
      statusEl.innerHTML = `<div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"><span>${esc(latest)}</span><button type="button" class="btn-ghost" onclick="toggleLogDrawer(true)">展开日志</button></div>`;
    }
    if (!st.running) {
      const finishedAction = activeJobAction;
      clearInterval(pollTimer);
      pollTimer = null;
      setJobRunningUi(false);
      if (st.status === "done" && st.report) {
        if (st.report.action === "export_base") {
          if (st.report.base_dir) document.getElementById("base_dir").value = st.report.base_dir;
          if (st.report.frosty_dir && !document.getElementById("frosty_dir").value.trim()) {
            document.getElementById("frosty_dir").value = st.report.frosty_dir;
          }
          if (st.report.base_dir || st.report.frosty_dir) savePrefs();
          const modeTxt = st.report.reused_all ? "全部已存在，已自动复用（跳过重复导出）" : "增量导出完成，已自动记住此目录";
          const okHtml = `<div class="banner banner-ok"><strong>原版资产准备就绪：</strong><code>${esc(st.report.base_dir)}</code>（${modeTxt}）。</div>`;
          document.getElementById("split_reminder").innerHTML = okHtml;
          if (statusEl) statusEl.innerHTML = okHtml;
          setFooterDockState("done");
        } else if (st.report.action === "weapon_relocate") {
          renderWeaponRelocateResult(st.report);
          setFooterDockState("done");
          flashAndScrollResult("weapon_output_container");
        } else if (st.report.action === "vehicle_relocate") {
          renderVehicleRelocateResult(st.report);
          setFooterDockState("done");
          flashAndScrollResult("veh_relocate_result");
        } else {
          renderSplitResult(st.report);
          setFooterDockState("done");
          flashAndScrollResult("panel_split_results");
        }
      } else if (st.status === "stopped") {
        const stopHtml = `<div class="banner banner-warn"><strong>已停止当前任务：</strong>你可以修改设置后重新操作。</div>`;
        document.getElementById("split_reminder").innerHTML = stopHtml;
        if (finishedAction === "export_base" && statusEl) statusEl.innerHTML = stopHtml;
      } else if (st.status === "error") {
        setFooterDockState("error");
        const errMsg = String(st.error || "");
        toggleLogDrawer(true);
        const errHtml = `<div class="banner banner-err"><strong>任务失败：</strong>${esc(errMsg)}</div>`;
        document.getElementById("split_reminder").innerHTML = errHtml;
        if (finishedAction === "export_base" && statusEl) {
          let actionBtn = "";
          if (errMsg.includes("Frosty Editor")) {
            actionBtn = `<div class="row-actions"><button type="button" onclick="browse('dir','frosty_dir')">选择 Frosty Editor 目录</button></div>`;
          } else if (errMsg.includes("游戏目录")) {
            actionBtn = `<div class="row-actions"><button type="button" onclick="browse('dir','game_dir')">选择游戏目录</button></div>`;
          }
          statusEl.innerHTML = `<div class="banner banner-err"><strong>任务失败：</strong>${esc(errMsg)}${actionBtn}</div>`;
        }
      }
    }
  } catch (e) {}
}

function renderSplitResult(r) {
  const rem = r.post_split_reminder || "";
  const skip = (r.skipped_projects || []).length
    ? `<div class="banner banner-warn">已跳过 ${r.skipped_projects.length} 个未配置 Frosty Editor / 游戏目录的 .fbproject 工程：${esc(r.skipped_projects.join("、"))}</div>`
    : "";
  const warn = r.shared_size_warning ? `<div class="banner banner-warn">${esc(r.shared_size_warning)}</div>` : "";
  const isFuse = r.mode === "fuse";
  const fuseCleanHtml = (isFuse && r.fused_sources && r.fused_sources.length)
    ? `<div class="banner banner-ok"><strong>✓ 无冲突并已融合（${r.fused_sources.length} 个 Mod）：</strong>${esc(r.fused_sources.join("、"))}</div>`
    : (isFuse ? `<div class="banner banner-warn">本次没有可合并到融合包的 Mod（全部存在直接覆盖冲突，已各自输出为冲突独立包）。</div>` : "");
  let fuseConflictHtml = "";
  if (r.fuse_conflicts && r.fuse_conflicts.length) {
    const cRows = r.fuse_conflicts.slice(0, 20).map(c =>
      `<tr><td><code>${esc(c.kind)}</code></td><td><code>${esc(c.name)}</code></td><td>${esc(c.reason_label || c.reason || "")}</td><td>${esc((c.sources || []).join("、"))}</td></tr>`
    ).join("");
    const moreNote = r.fuse_conflicts.length > 20
      ? `<div class="muted" style="margin-top:5px;">仅显示前 20 条冲突，完整 ${r.fuse_conflicts.length} 条明细已写入输出目录 <code>README.md</code>。</div>`
      : "";
    const isoList = (r.conflicting_sources || []).join("、");
    const isWholeModIso = r.conflict_policy === "whole_mod";
    const isoHead = isWholeModIso
      ? `⚠ 已整包隔离 ${(r.conflicting_sources || []).length} 个冲突 Mod（共 ${r.fuse_conflicts.length} 处非合并冲突）：`
      : `⚠ 已隔离 ${(r.conflicting_sources || []).length} 个 Mod 的 ${r.fuse_conflicts.length} 处硬冲突资产（尝试强行融合模式）：`;
    const isoDesc = isWholeModIso
      ? `以上 Mod 的全部功能均未进入融合包，已单独输出为「冲突独立包」，请在 Mod Manager 中自行决定启用哪一方（明细已写入 <code>README.md</code>）。`
      : `以上 Mod 的不冲突部分已并入融合包，仅将不可自动合并的硬冲突资产（及强关联数据块）单独输出为「冲突独立包」，请在 Mod Manager 中放在融合包之后按需启用（明细已写入 <code>README.md</code>）。`;
    fuseConflictHtml = `
      <div class="banner banner-warn">
        <strong>${isoHead}</strong>${esc(isoList)}
        <div style="margin-top:4px;">${isoDesc}</div>
        <table>
          <thead><tr><th>资源类型</th><th>冲突资源路径</th><th>冲突原因</th><th>涉及 Mod</th></tr></thead>
          <tbody>${cRows}</tbody>
        </table>
        ${moreNote}
      </div>
    `;
  }
  const hasSavedDec = !!(((document.getElementById("decisions_path") || {}).value || "").trim());
  const tuningSugs = (isFuse && Array.isArray(r.tuning_suggestions)) ? r.tuning_suggestions : [];
  let fuseTuningHtml = "";
  if (tuningSugs.length) {
    const hiCnt = tuningSugs.filter(x => x.needs_shake_attention).length;
    const preview = tuningSugs.slice(0, 6).map(x => `${x.weapon_label} (${x.base_rof}→${x.merged_rof} RPM)`).join("、");
    const more = tuningSugs.length > 6 ? ` 等共 ${tuningSugs.length} 把` : "";
    fuseTuningHtml = `
      <div class="banner banner-warn" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <div>
          <strong>🎯 检测到 ${tuningSugs.length} 把武器射速相对原版有变动${hiCnt ? `（其中 ${hiCnt} 把高射速建议调优开镜晃动/防抖）` : ""}：</strong>
          <div style="margin-top:3px;font-size:12px;">${esc(preview)}${esc(more)}</div>
        </div>
        <button type="button" class="btn-primary" onclick="openDecisionsModal(true)">🎯 按镜子槽位调优射速/晃动并重打</button>
      </div>
    `;
  }
  const fuseRepickHtml = isFuse ? `
    <div class="banner banner-info" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
      <span>进游戏实测后如对某些冲突数值不满意，可随时改几个字段后一键重打融合包。</span>
      <button type="button" class="btn-ghost" onclick="openDecisionsModal(${hasSavedDec ? "false" : "true"})">⚖ 微调冲突数值并重打</button>
    </div>
  ` : "";
  document.getElementById("split_reminder").innerHTML = `
    <div class="banner banner-ok"><strong>重要提醒：</strong>${esc(rem)}</div>
    ${skip}${warn}${fuseCleanHtml}${fuseTuningHtml}${fuseRepickHtml}${fuseConflictHtml}
  `;
  const rows = (r.modules_output || []).map(m => {
    let tag = "";
    if (isFuse) {
      tag = m.is_conflict_pack ? `<span class="tag-warn">冲突独立包</span> ` : `<span class="tag-on">融合包</span> `;
    } else {
      const fname = String(m.filename || "");
      const isShared = m.key === "shared" || fname.includes("0_Shared");
      const isFeat = m.key === "features" || fname.includes("7_Features");
      if (!isShared) {
        tag = isFeat ? `<span class="tag-on">其余内容</span> ` : `<span class="tag-off">已拆出模块</span> `;
      }
    }
    const displayTitle = m.fbmod_title || m.title || "";
    const titleExtra = (m.title && m.fbmod_title && m.title !== m.fbmod_title)
      ? `<div class="muted" style="font-size:11px;">${esc(m.title)}</div>` : "";
    const displayFile = m.subdir ? `${m.subdir}/${m.filename}` : m.filename;
    return `<tr><td>${tag}${esc(displayFile)}</td><td>${esc(displayTitle)}${titleExtra}</td><td>${m.non_embed_records}</td><td>${fmtMB(m.bytes)}</td><td>${esc(m.description || "")}</td></tr>`;
  }).join("");
  const ov = r.internal_overlap_summary || {};
  const readmeInfo = r.readme_output ? ` · 已生成详细说明文件：<code>${esc(r.readme_output)}</code>` : "";
  document.getElementById("split_outputs").innerHTML = `
    <div class="muted" style="margin-top:8px;">
      内部重叠审计：自动合并表重叠 ${ov.handler_overlap_count || 0} 处，相同只读资产 ${ov.identical_overlap_count || 0} 处，
      <strong>非合并冲突 ${ov.conflict_count || 0} 处</strong>${readmeInfo}
    </div>
    <table>
      <thead><tr><th>导出文件名</th><th>Mod Manager 显示标题（ModTitle）</th><th>记录数</th><th>体积</th><th>具体说明</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
  `;
}

async function openOutDir() {
  const path = document.getElementById("out_dir").value.trim();
  if (!path) { openEnvModal(); return; }
  try { await api("/api/open_dir", "POST", { path }); } catch (e) { alert(e.message); }
}
async function openModsDir() {
  const path = document.getElementById("mods_dir").value.trim();
  if (!path) { openEnvModal(); return; }
  try { await api("/api/open_dir", "POST", { path }); } catch (e) { alert(e.message); }
}

// ---- Toolbox: Weapon Standalone Relocation ----
let weaponScanData = null;
let lastWeaponOutputs = [];

function refreshWeaponQuickPick() {
  const sel = document.getElementById("weapon_quick_pick");
  if (!sel) return;
  const q = String(document.getElementById("weapon_quick_search")?.value || "").trim().toLowerCase();
  const seen = new Set();
  const allOpts = [];
  const addItems = (arr, tag) => {
    (arr || []).forEach(it => {
      const p = String(it.path || "").trim();
      if (!p || !p.toLowerCase().endsWith(".fbmod")) return;
      const k = p.replace(/\//g, "\\").toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      allOpts.push({ path: p, label: `[${tag}] ${it.display || pathBasename(p)}` });
    });
  };
  addItems(inputFiles, "待处理");
  addItems(managerMods, "Mod Manager");
  const opts = q
    ? allOpts.filter(o => o.label.toLowerCase().includes(q) || o.path.toLowerCase().includes(q))
    : allOpts;
  const prev = sel.value;
  const headTxt = q
    ? `（匹配 ${opts.length} / ${allOpts.length} 个 .fbmod${opts.length === 1 ? "，回车直接选中" : ""}）`
    : `（从待处理 / Mod Manager 列表中快选，共 ${allOpts.length} 个 .fbmod）`;
  sel.innerHTML = `<option value="">${headTxt}</option>`
    + opts.map(o => `<option value="${esc(o.path)}">${esc(o.label)}</option>`).join("");
  if (prev && opts.some(o => o.path === prev)) sel.value = prev;
}

function pickFirstWeaponQuickMatch() {
  const sel = document.getElementById("weapon_quick_pick");
  if (!sel || sel.options.length < 2) return;
  sel.selectedIndex = 1;
  onWeaponQuickPick();
}

function onWeaponQuickPick() {
  const sel = document.getElementById("weapon_quick_pick");
  if (!sel || !sel.value) return;
  document.getElementById("weapon_mod_path").value = sel.value;
  savePrefs();
}

async function scanWeaponMod() {
  const modPath = (document.getElementById("weapon_mod_path").value || "").trim();
  if (!modPath) {
    alert("请先选择需要转换的武器 .fbmod 文件。");
    return;
  }
  const btn = document.getElementById("btn_weapon_scan");
  const box = document.getElementById("weapon_list_container");
  const sumEl = document.getElementById("weapon_scan_summary");
  if (btn) { btn.disabled = true; btn.textContent = "扫描中..."; }
  if (sumEl) sumEl.textContent = "正在解析武器蓝图与完整依赖子图...";
  document.getElementById("weapon_output_container").innerHTML = "";
  try {
    const base_dir = (document.getElementById("base_dir")?.value || "").trim();
    const res = await api("/api/weapon/analyze", "POST", { path: modPath, base_dir });
    weaponScanData = res;
    const weps = res.weapons || [];
    const resOnlyWeps = res.res_only_weapons || [];
    if (!weps.length) {
      if (sumEl) sumEl.textContent = `已扫描 ${res.filename}：未发现覆盖原版武器的资产目录。`;
      box.innerHTML = `<div class="banner banner-warn">未在 <code>${esc(res.filename)}</code> 中检测到覆盖原版武器路径（<code>gameplay/weapons/&lt;分类&gt;/&lt;武器名&gt;/...</code>）的资产，该 Mod 可能本身已是新增武器 Mod 或非武器 Mod。</div>`;
      updateViewUI();
      return;
    }
    const pureResCnt = weps.filter(w => w.mode === "pure_res_clone").length;
    if (sumEl) {
      sumEl.textContent = pureResCnt
        ? `已扫描 ${res.filename}（${res.title || "无标题"}）：发现 ${weps.length} 把可转为新增武器的目标（含 ${pureResCnt} 把纯 RES 改模，将克隆原枪蓝图并保留原版皮肤槽位）`
        : `已扫描 ${res.filename}（${res.title || "无标题"}）：发现 ${weps.length} 把可搬迁武器`;
    }
    const clsLabel = {
      smg: "冲锋枪", sidearms: "手枪", lmgs: "轻机枪", rifles: "步枪",
      singleaction: "栓动步枪", slr: "半自动步枪", semiauto: "半自动步枪", shotguns: "霰弹枪",
      melee: "近战", gadgets: "配备",
    };
    box.innerHTML = `<div class="veh-grid">` + weps.map((w, idx) => {
      const isPureRes = w.mode === "pure_res_clone";
      const checked = idx === 0 ? "checked" : "";
      const warnTag = (w.shared_non_relocated && w.shared_non_relocated.length)
        ? `<span class="tag-warn" title="共享全局表已自动剥离，不污染原版">隔离共享表 ${w.shared_non_relocated.length} 项</span>` : "";
      const modeTag = isPureRes
        ? (w.requires_base_dir
          ? `<span class="tag-warn" title="请先在环境依赖设置中配置原版资产目录">纯 RES 改模 · 需原版目录</span>`
          : `<span class="tag-on" title="克隆原枪蓝图，保留原版动作/音效/瞄具与全部原版外观皮肤">纯 RES 改模 · 克隆原枪</span>`)
        : "";
      const metaRow = isPureRes
        ? `<span>Mesh RES <strong>${w.mesh_res_count || 0}</strong></span><span>· 贴图 RES <strong>${w.texture_res_count || 0}</strong></span><span>· EBX <strong>0（自动克隆原枪）</strong></span>${modeTag}`
        : `<span>EBX <strong>${w.ebx_count}</strong></span><span>· RES <strong>${w.res_count}</strong></span><span>· Chunk <strong>${w.chunk_count}</strong></span>${warnTag}`;
      const pureResExtra = isPureRes ? `
          <div class="muted" style="font-size:11px; margin-bottom:4px;">保留原枪动作/音效/瞄具及全部原版外观皮肤，默认继承原枪阵营与兵种。</div>
          ${(w.warnings && w.warnings.length) ? `<div class="banner banner-warn" style="margin:4px 0; padding:6px 8px; font-size:11.5px;">${w.warnings.map(x => esc(x)).join("<br/>")}</div>` : ""}
          <div class="field-col">
            <label style="font-size:11.5px;">游戏内显示名称（支持中文）</label>
            <input type="text" id="wep_dname_${idx}" value="${esc(w.suggested_display_name || w.suggested_title || w.weapon_key)}" placeholder="例如 Model 10-A（改模）" />
          </div>
          ${(w.variants && w.variants.length > 1) ? `
          <div class="field-col">
            <label style="font-size:11.5px;">原版底座变体（决定默认数值与配件）</label>
            <select id="wep_variant_${idx}">
              ${w.variants.map(v => `<option value="${esc(v.unlock_ebx)}" ${v.unlock_ebx === w.default_donor_unlock_ebx ? "selected" : ""}>${esc(v.label)} (${esc(v.debug_id)})</option>`).join("")}
            </select>
          </div>` : `<input type="hidden" id="wep_variant_${idx}" value="${esc(w.default_donor_unlock_ebx || "")}" />`}
      ` : "";
      return `
        <div class="veh-card">
          <div class="veh-card-head">
            <label style="display:flex; align-items:center; gap:6px; cursor:pointer; font-weight:700; color:var(--text-strong);">
              <input type="checkbox" class="wep-check" data-idx="${idx}" ${checked} onchange="updateViewUI()" />
              <span>${esc(w.weapon_key)}</span>
            </label>
            <span class="tag-auto">${esc(clsLabel[w.weapon_class] || w.weapon_class)}</span>
          </div>
          <div class="veh-meta-row">
            ${metaRow}
          </div>
          ${pureResExtra}
          <div class="field-col">
            <label style="font-size:11.5px;">新独立代号（仅小写字母/数字/下划线）</label>
            <input type="text" id="wep_slug_${idx}" value="${esc(w.suggested_slug)}" placeholder="例如 mp18_custom" />
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">Mod Manager 显示标题</label>
            <input type="text" id="wep_title_${idx}" value="${esc(w.suggested_title)}" placeholder="例如 MP18 Custom Standalone" />
          </div>
          ${renderPolicyPickerHtml("wep_fac", idx, "适用阵营", w.detected_factions || res.detected_factions || [], res.known_factions || [], "新阵营代号（逗号分隔，可填其他 Mod 新增阵营）", "全阵营通用")}
          ${renderPolicyPickerHtml("wep_cls", idx, "适用兵种", w.detected_classes || [], w.known_classes || [], "新兵种代号（逗号分隔，可填其他 Mod 新增兵种）", "全兵种通用")}
        </div>
      `;
    }).join("") + `</div>`;
    logMsg(`武器扫描完成：${res.filename}，发现 ${weps.length} 把可搬迁武器。`);
    updateViewUI();
  } catch (e) {
    if (sumEl) sumEl.textContent = "";
    box.innerHTML = `<div class="banner banner-err">扫描失败：${esc(e.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "1. 扫描可搬迁武器"; }
  }
}

function selectAllWeapons(val) {
  document.querySelectorAll(".wep-check").forEach(el => { el.checked = val; });
  updateViewUI();
}

async function runWeaponRelocate() {
  if (!weaponScanData || !(weaponScanData.weapons || []).length) {
    alert("请先点击「1. 扫描可搬迁武器」并至少勾选 1 把武器。");
    return;
  }
  const base_dir = (document.getElementById("base_dir")?.value || "").trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  if (!out_dir) {
    openEnvModal();
    alert("请先在「环境依赖设置」中配置输出保存目录。");
    return;
  }
  const targets = [];
  document.querySelectorAll(".wep-check:checked").forEach(chk => {
    const idx = parseInt(chk.getAttribute("data-idx"), 10);
    const w = weaponScanData.weapons[idx];
    if (!w) return;
    const slug = (document.getElementById("wep_slug_" + idx).value || "").trim() || w.suggested_slug;
    const title = (document.getElementById("wep_title_" + idx).value || "").trim() || w.suggested_title;
    const dnameEl = document.getElementById("wep_dname_" + idx);
    const varEl = document.getElementById("wep_variant_" + idx);
    const fac = collectPolicySelection("wep_fac", idx);
    const cls = collectPolicySelection("wep_cls", idx);
    targets.push({
      mode: w.mode || "relocate",
      weapon_key: w.weapon_key,
      weapon_class: w.weapon_class,
      root_prefix: w.root_prefix,
      new_slug: slug,
      title,
      display_name: dnameEl ? (dnameEl.value || "").trim() : "",
      donor_unlock_ebx: varEl ? (varEl.value || "").trim() : (w.default_donor_unlock_ebx || ""),
      faction_mode: fac.mode,
      target_factions: fac.items,
      class_mode: cls.mode,
      target_classes: cls.items,
    });
  });
  if (!targets.length) {
    alert("请至少勾选 1 把要转为新增武器 Mod 的武器。");
    return;
  }
  if (targets.some(t => t.mode === "pure_res_clone") && !base_dir) {
    openEnvModal();
    alert("纯 RES 改模转新增武器需要先在「环境依赖设置」配置原版资产对照缓存目录。");
    return;
  }
  const seenWepSlugs = new Set();
  const dupWepSlugs = [];
  targets.forEach(t => {
    const k = String(t.new_slug || "").trim().toLowerCase();
    if (seenWepSlugs.has(k) && !dupWepSlugs.includes(k)) dupWepSlugs.push(k);
    seenWepSlugs.add(k);
  });
  if (dupWepSlugs.length) {
    alert(`存在重复的新独立代号：${dupWepSlugs.join(", ")}，请修改为互不相同的代号后再导出。`);
    return;
  }
  const combine_pack = !!document.getElementById("weapon_combine_pack")?.checked;
  const pack_name = (document.getElementById("weapon_pack_name")?.value || "").trim();
  await savePrefs();
  setJobRunningUi(true, "weapon_relocate");
  const modeHint = (combine_pack && targets.length > 1) ? `并合并为 1 个新增武器 Mod（含 ${targets.length} 把）` : `并打包 ${targets.length} 把新增武器 Mod`;
  document.getElementById("weapon_output_container").innerHTML = `<div class="banner banner-info">正在重映射 EBX/RES/Chunk GUID ${modeHint}...</div>`;
  document.getElementById("log_box").textContent = `开始转为新增武器 Mod（共 ${targets.length} 把${combine_pack && targets.length > 1 ? "，合并导出" : ""}）...`;
  updateLogLatest(`开始转为新增武器 Mod（共 ${targets.length} 把${combine_pack && targets.length > 1 ? "，合并导出" : ""}）...`);
  try {
    await api("/api/weapon/relocate", "POST", {
      path: weaponScanData.path,
      base_dir,
      out_dir,
      combine_pack,
      pack_name,
      targets,
    });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    document.getElementById("weapon_output_container").innerHTML = `<div class="banner banner-err">启动失败：${esc(e.message)}</div>`;
  }
}

function renderWeaponRelocateResult(rep) {
  const box = document.getElementById("weapon_output_container");
  if (!box) return;
  const outs = rep.outputs || [];
  lastWeaponOutputs = outs.map(o => o.output).filter(Boolean);
  const rows = outs.map(o => `
    <tr>
      <td><span class="tag-on">${o.combined ? `合并包 · ${o.item_count} 把` : "新增武器"}</span> <code>${esc(o.filename)}</code>${o.mod_title ? `<div class="muted" style="font-size:11px;">ASCII 标题：${esc(o.mod_title)}</div>` : ""}</td>
      <td>${esc(o.weapon_key)} → <strong>${esc(o.new_slug)}</strong></td>
      <td>${o.records} 条（${fmtMB(o.bytes)}）</td>
      <td>
        ${o.audit_passed ? `<span class="tag-on">✓ 零原版覆盖</span>` : `<span class="tag-err">审计异常</span>`}
        ${(o.mounted_kits && o.mounted_kits.length) ? `<span class="tag-on" title="${esc(o.mounted_kits.join(", "))}">✓ 已挂载 ${o.mounted_kits.length} 个兵种表</span>` : `<span class="tag-warn" title="${esc(o.mount_skipped_reason || "未配置原版缓存或无解锁资产")}">未自动挂载兵种表</span>`}
        ${o.rid_odd_ok !== false ? `<span class="tag-auto">✓ RES 奇数 RID</span>` : `<span class="tag-err">RES RID 异常</span>`}
        ${(o.audio_chunks_registered || 0) > 0 ? `<span class="tag-auto">✓ 音频 Chunk 已注册 (${o.audio_chunks_registered})</span>` : ""}
        ${(o.shuffled_ebx && o.shuffled_ebx.length) ? `<span class="tag-err">乱序 ${o.shuffled_ebx.length}</span>` : `<span class="tag-auto">✓ 0 乱序</span>`}
      </td>
    </tr>
  `).join("");
  box.innerHTML = `
    <div class="banner banner-ok">
      <strong>✓ 新增武器 Mod 生成完成（共 ${outs.length} 个）：</strong>已保存至 <code>${esc(rep.out_dir || "")}</code>，全部为只追加资产，与原版武器及其他武器 Mod 零覆盖冲突。
    </div>
    <table>
      <thead><tr><th>输出文件</th><th>原版 → 独立代号</th><th>记录与体积</th><th>完整性审计</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div class="row-actions">
      <button type="button" class="btn-ok" onclick="copyWeaponOutputsToManager()">一键复制到 Mod Manager 目录</button>
      <button type="button" onclick="openOutDir()">打开保存目录</button>
    </div>
  `;
}

async function copyWeaponOutputsToManager() {
  if (!lastWeaponOutputs.length) return;
  const mods_dir = document.getElementById("mods_dir").value.trim();
  if (!mods_dir) { openEnvModal(); alert("请先配置 Mod Manager .fbmod 目录。"); return; }
  try {
    const res = await api("/api/copy_to_manager", "POST", { inputs: lastWeaponOutputs, mods_dir });
    const copied = res.copied || [];
    copied.forEach(p => logMsg("已复制新增武器 Mod 到 Mod Manager：" + p));
    alert(`已复制 ${copied.length} 个新增武器 Mod 到 Mod Manager 目录！`);
    if (managerMods.length) refreshModList(true);
  } catch (e) {
    alert("复制失败：" + e.message);
  }
}

// ---- Toolbox: Weapon Texture to Additive Skin Relocator ----
let skinScanData = null;
let lastSkinOutput = "";

function refreshSkinQuickPick() {
  const sel = document.getElementById("skin_quick_pick");
  if (!sel) return;
  const q = String(document.getElementById("skin_quick_search")?.value || "").trim().toLowerCase();
  const seen = new Set();
  const allOpts = [];
  const addItems = (arr, tag) => {
    (arr || []).forEach(it => {
      const p = String(it.path || "").trim();
      if (!p || !p.toLowerCase().endsWith(".fbmod")) return;
      const k = p.replace(/\//g, "\\").toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      allOpts.push({ path: p, label: `[${tag}] ${it.display || pathBasename(p)}` });
    });
  };
  addItems(inputFiles, "待处理");
  addItems(managerMods, "Mod Manager");
  const opts = q
    ? allOpts.filter(o => o.label.toLowerCase().includes(q) || o.path.toLowerCase().includes(q))
    : allOpts;
  const prev = sel.value;
  const headTxt = q
    ? `（匹配 ${opts.length} / ${allOpts.length} 个 .fbmod${opts.length === 1 ? "，回车直接选中" : ""}）`
    : `（从待处理 / Mod Manager 列表中快选，共 ${allOpts.length} 个 .fbmod）`;
  sel.innerHTML = `<option value="">${headTxt}</option>`
    + opts.map(o => `<option value="${esc(o.path)}">${esc(o.label)}</option>`).join("");
  if (prev && opts.some(o => o.path === prev)) sel.value = prev;
}

function pickFirstSkinQuickMatch() {
  const sel = document.getElementById("skin_quick_pick");
  if (!sel || sel.options.length < 2) return;
  sel.selectedIndex = 1;
  onSkinQuickPick();
}

function onSkinQuickPick() {
  const sel = document.getElementById("skin_quick_pick");
  if (!sel || !sel.value) return;
  document.getElementById("skin_mod_path").value = sel.value;
  savePrefs();
}

async function scanSkinMod() {
  const modPath = (document.getElementById("skin_mod_path")?.value || "").trim();
  const baseDir = (document.getElementById("base_dir")?.value || "").trim();
  if (!modPath) {
    alert("请先选择需要转换的武器贴图 .fbmod 文件。");
    return;
  }
  if (!baseDir) {
    openEnvModal();
    alert("转为新增皮肤需要先在「环境依赖设置」中配置原版资产对照缓存目录（BF1Resource）。");
    return;
  }
  const btn = document.getElementById("btn_skin_scan");
  const box = document.getElementById("skin_list_container");
  const sumEl = document.getElementById("skin_scan_summary");
  if (btn) { btn.disabled = true; btn.textContent = "扫描中..."; }
  if (sumEl) sumEl.textContent = "正在分析武器贴图与原版皮肤模板...";
  document.getElementById("skin_output_container").innerHTML = "";
  try {
    const res = await api("/api/skin/analyze", "POST", { path: modPath, base_dir: baseDir });
    skinScanData = res;
    const cands = res.candidates || [];
    if (!cands.length) {
      if (sumEl) sumEl.textContent = `已扫描 ${res.filename}：未发现覆盖原版武器贴图的记录。`;
      box.innerHTML = `<div class="banner banner-warn">未在 <code>${esc(res.filename)}</code> 中检测到覆盖原版武器贴图（<code>gameplay/weapons/...</code>）的资源。</div>`;
      updateViewUI();
      return;
    }
    const totalMeshRes = Number(res.total_mesh_res ?? res.mesh_res_count ?? 0);
    const hasMeshEdits = Boolean(res.has_mesh_edits || totalMeshRes > 0);
    const pureBadge = res.is_pure_texture
      ? `<span class="tag-on">✓ 纯武器贴图 Mod（融合时也会自动转为新增皮肤）</span>`
      : `<span class="tag-warn">⚠ 混合 Mod（含模型 ${totalMeshRes} / EBX ${res.total_ebx ?? res.ebx_count ?? 0} / 其它 ${res.total_other_res ?? res.other_res_count ?? 0}）</span>`;
    const meshGuideBanner = hasMeshEdits
      ? `<div class="banner banner-info" style="margin:8px 0;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <span>💡 <strong>检测到改模 Mod（含 ${totalMeshRes} 个武器模型 Mesh）：</strong>BF1 皮肤系统仅支持替换贴图/材质，无法在原枪外观栏单独切换 3D 模型；建议改走<strong>「新增武器 Mod」</strong>（既保留原枪又可继续叠用原版外观皮肤）。下方含模型的武器已默认取消勾选，如仍仅需提取贴图可手动勾选。</span>
          <button type="button" class="btn-ghost" style="padding:3px 10px;font-size:12px;" onclick="jumpToStandaloneRelocator('weapon', ${esc(JSON.stringify(res.path || modPath))})">🔫 改用「转为新增武器 Mod」→</button>
        </div>`
      : "";
    if (sumEl) sumEl.textContent = `已扫描 ${res.filename}（${res.mod_title || "无标题"}）：发现 ${cands.length} 把含贴图覆盖的武器`;
    box.innerHTML = `<div style="margin-bottom:8px;">${pureBadge}</div>${meshGuideBanner}<div class="veh-grid">` + cands.map((c, idx) => {
      const candHasMesh = Boolean(c.has_mesh_edits || (c.mesh_res_count || 0) > 0);
      const checked = (c.can_convert && !candHasMesh) ? "checked" : "";
      const disabled = c.can_convert ? "" : "disabled";
      const statusBadge = !c.can_convert
        ? `<span class="tag-err" title="${esc(c.reason || "")}">暂不可转：${esc(c.reason || "缺少基准")}</span>`
        : (candHasMesh
          ? `<span class="tag-warn" title="含武器模型 Mesh，建议走新增武器 Mod">含模型 Mesh · 建议走新增武器</span>`
          : `<span class="tag-on">可转换</span>`);
      const warnHtml = (c.warnings && c.warnings.length)
        ? `<div style="margin-top:4px;font-size:11.5px;color:#92400e;background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:5px 7px;">${c.warnings.map(w => esc(w)).join("<br/>")}</div>`
        : "";
      return `
        <div class="veh-card">
          <div class="veh-card-head">
            <label style="display:flex; align-items:center; gap:6px; cursor:pointer; font-weight:700; color:var(--text-strong);">
              <input type="checkbox" class="skin-check" data-idx="${idx}" ${checked} ${disabled} onchange="updateViewUI()" />
              <span>${esc(c.weapon_key)}</span>
            </label>
            ${statusBadge}
          </div>
          <div class="veh-meta-row">
            <span>贴图 <strong>${c.texture_count}</strong></span>
            ${candHasMesh ? `<span>· 模型 <strong>${c.mesh_res_count}</strong></span>` : ""}
            <span>· 分类 <strong>${esc(c.weapon_class)}</strong></span>
            ${c.has_3p_donor ? `<span class="tag-auto">含 3P 皮肤</span>` : `<span class="tag-opt">仅 1P</span>`}
          </div>
          ${warnHtml}
          <div class="field-col">
            <label style="font-size:11.5px;">新增皮肤代号（仅小写字母/数字/下划线）</label>
            <input type="text" id="skin_slug_${idx}" value="${esc(c.suggested_slug || "")}" placeholder="例如 m1918_custom_skin" ${disabled} />
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">游戏内外观名称（中/英文均可）</label>
            <input type="text" id="skin_name_${idx}" value="${esc(c.suggested_display_name || "")}" placeholder="例如 自定义皮肤" ${disabled} />
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">外观品质标签</label>
            <select id="skin_rarity_${idx}" style="font-size:12px;" ${disabled}>
              <option value="3" selected>传奇（金）</option>
              <option value="2">卓越（蓝）</option>
              <option value="1">特殊（白）</option>
            </select>
          </div>
        </div>
      `;
    }).join("") + `</div>`;
    logMsg(`皮肤扫描完成：${res.filename}，发现 ${cands.length} 把武器（${res.is_pure_texture ? "纯贴图" : "混合 Mod"}）。`);
    updateViewUI();
  } catch (e) {
    if (sumEl) sumEl.textContent = "";
    box.innerHTML = `<div class="banner banner-err">扫描失败：${esc(e.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "1. 扫描可转皮肤武器"; }
  }
}

function selectAllSkins(val) {
  document.querySelectorAll(".skin-check:not(:disabled)").forEach(el => { el.checked = val; });
  updateViewUI();
}

async function runSkinRelocate() {
  if (!skinScanData || !(skinScanData.candidates || []).length) {
    alert("请先点击「1. 扫描可转皮肤武器」并至少勾选 1 把武器。");
    return;
  }
  const base_dir = (document.getElementById("base_dir")?.value || "").trim();
  const out_dir = (document.getElementById("out_dir")?.value || "").trim();
  if (!base_dir || !out_dir) {
    openEnvModal();
    alert("请先在「环境依赖设置」中配置原版资产对照缓存目录与输出保存目录。");
    return;
  }
  const targets = [];
  document.querySelectorAll(".skin-check:checked").forEach(chk => {
    const idx = parseInt(chk.getAttribute("data-idx"), 10);
    const c = skinScanData.candidates[idx];
    if (!c || !c.can_convert) return;
    targets.push({
      weapon_key: c.weapon_key,
      skin_slug: (document.getElementById("skin_slug_" + idx)?.value || "").trim() || c.suggested_slug,
      display_name: (document.getElementById("skin_name_" + idx)?.value || "").trim() || c.suggested_display_name,
      rarity: parseInt(document.getElementById("skin_rarity_" + idx)?.value || "3", 10) || 3,
    });
  });
  if (!targets.length) {
    alert("请至少勾选 1 把可转换的武器。");
    return;
  }
  await savePrefs();
  const box = document.getElementById("skin_output_container");
  box.innerHTML = `<div class="banner banner-info">正在重定位贴图、生成独立皮肤变体与外观表补丁...</div>`;
  try {
    const res = await api("/api/skin/relocate", "POST", {
      path: skinScanData.path || skinScanData.source_path || (document.getElementById("skin_mod_path")?.value || "").trim(),
      base_dir,
      out_dir,
      targets,
    });
    lastSkinOutput = res.output || "";
    const warns = (res.warnings || []).map(w => `<li>${esc(w)}</li>`).join("");
    box.innerHTML = `
      <div class="banner banner-ok">
        <strong>✓ 新增皮肤 Mod 生成完成：</strong><code>${esc(res.filename || "")}</code>（${res.records || 0} 条记录，${fmtMB(res.bytes || 0)}，已保存至 <code>${esc(res.output || "")}</code>）
      </div>
      ${warns ? `<div class="banner banner-warn" style="margin-top:6px;"><strong>注意事项：</strong><ul style="margin:4px 0 0 18px;">${warns}</ul></div>` : ""}
      <div class="row-actions" style="margin-top:8px;">
        <button type="button" class="btn-ok" onclick="copySkinOutputToManager()">一键复制到 Mod Manager 目录</button>
        <button type="button" onclick="openOutDir()">打开保存目录</button>
      </div>
    `;
    logMsg(`新增皮肤 Mod 已生成：${res.output || res.filename}`);
  } catch (e) {
    box.innerHTML = `<div class="banner banner-err">生成失败：${esc(e.message)}</div>`;
  }
}

async function copySkinOutputToManager() {
  if (!lastSkinOutput) return;
  const mods_dir = (document.getElementById("mods_dir")?.value || "").trim();
  if (!mods_dir) { openEnvModal(); alert("请先配置 Mod Manager .fbmod 目录。"); return; }
  try {
    const res = await api("/api/copy_to_manager", "POST", { inputs: [lastSkinOutput], mods_dir });
    const copied = res.copied || [];
    copied.forEach(p => logMsg("已复制新增皮肤 Mod 到 Mod Manager：" + p));
    alert(`已复制新增皮肤 Mod 到 Mod Manager 目录！`);
    if (managerMods.length) refreshModList(true);
  } catch (e) {
    alert("复制失败：" + e.message);
  }
}

// ---- Shared Faction / Class Policy Picker Helpers ----
function renderPolicyPickerHtml(prefix, idx, label, detectedList, knownList, customPlaceholder, allLabel) {
  const detected = Array.isArray(detectedList) ? detectedList : [];
  const known = Array.isArray(knownList) ? knownList : [];
  const mergedMap = new Map();
  known.forEach(it => mergedMap.set(it.code, { code: it.code, label: it.label || it.code, is_custom: !!it.is_custom }));
  detected.forEach(it => {
    if (!mergedMap.has(it.code)) {
      mergedMap.set(it.code, { code: it.code, label: it.label || it.code, is_custom: true });
    }
  });
  const detCodes = new Set(detected.map(x => x.code));
  const followSummary = detected.length
    ? `按原 Mod：${detected.map(x => x.label || x.code).join(" / ")}`
    : `按原 Mod：${allLabel}（未限定）`;
  const checksHtml = Array.from(mergedMap.values()).map(it => {
    const checked = detCodes.size ? detCodes.has(it.code) : false;
    const badge = it.is_custom ? ` <span class="tag-warn" style="font-size:10px; padding:0 4px;">新</span>` : "";
    return `<label style="display:inline-flex; align-items:center; gap:3px; font-size:11px; margin:2px 8px 2px 0; cursor:pointer;">
      <input type="checkbox" class="${prefix}-chk-${idx}" value="${esc(it.code)}" ${checked ? "checked" : ""} />
      <span>${esc(it.label)}${badge}</span>
    </label>`;
  }).join("");
  return `
    <div class="field-col" style="margin-top:4px;">
      <label style="font-size:11.5px;">${esc(label)}</label>
      <select id="${prefix}_mode_${idx}" onchange="togglePolicyCustomBox('${prefix}', ${idx})" style="font-size:12px;">
        <option value="follow_mod" selected>${esc(followSummary)}</option>
        <option value="all">${esc(allLabel)}</option>
        <option value="custom">指定勾选（支持新代号）</option>
      </select>
      <div id="${prefix}_custom_box_${idx}" style="display:none; margin-top:4px; padding:6px 8px; border:1px dashed var(--border); border-radius:6px; background:var(--surface-alt,#f8fafc);">
        <div style="display:flex; flex-wrap:wrap;">${checksHtml}</div>
        <input type="text" id="${prefix}_extra_${idx}" placeholder="${esc(customPlaceholder)}" style="margin-top:4px; font-size:11.5px;" />
      </div>
    </div>
  `;
}

function togglePolicyCustomBox(prefix, idx) {
  const sel = document.getElementById(`${prefix}_mode_${idx}`);
  const box = document.getElementById(`${prefix}_custom_box_${idx}`);
  if (!sel || !box) return;
  box.style.display = sel.value === "custom" ? "block" : "none";
}

function collectPolicySelection(prefix, idx) {
  const mode = document.getElementById(`${prefix}_mode_${idx}`)?.value || "follow_mod";
  if (mode !== "custom") return { mode, items: [] };
  const items = [];
  document.querySelectorAll(`.${prefix}-chk-${idx}:checked`).forEach(el => {
    const v = String(el.value || "").trim().toLowerCase();
    if (v && !items.includes(v)) items.push(v);
  });
  const extraRaw = String(document.getElementById(`${prefix}_extra_${idx}`)?.value || "");
  extraRaw.split(/[,，\s;]+/).forEach(tok => {
    const v = tok.trim().toLowerCase();
    if (v && !items.includes(v)) items.push(v);
  });
  return { mode: items.length ? "custom" : "all", items };
}

// ---- Toolbox: Vehicle Standalone Relocation & Env Quick Cards ----
let vehicleScanData = null;
let lastVehicleOutputs = [];

function refreshVehicleQuickPick() {
  const sel = document.getElementById("vehicle_quick_pick");
  if (!sel) return;
  const q = String(document.getElementById("vehicle_quick_search")?.value || "").trim().toLowerCase();
  const seen = new Set();
  const allOpts = [];
  const addItems = (arr, tag) => {
    (arr || []).forEach(it => {
      const p = String(it.path || "").trim();
      if (!p || !p.toLowerCase().endsWith(".fbmod")) return;
      const k = p.replace(/\//g, "\\").toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      allOpts.push({ path: p, label: `[${tag}] ${it.display || pathBasename(p)}` });
    });
  };
  addItems(inputFiles, "待处理");
  addItems(managerMods, "Mod Manager");
  const opts = q
    ? allOpts.filter(o => o.label.toLowerCase().includes(q) || o.path.toLowerCase().includes(q))
    : allOpts;
  const prev = sel.value;
  const headTxt = q
    ? `（匹配 ${opts.length} / ${allOpts.length} 个 .fbmod${opts.length === 1 ? "，回车直接选中" : ""}）`
    : `（从待处理 / Mod Manager 列表中快选，共 ${allOpts.length} 个 .fbmod）`;
  sel.innerHTML = `<option value="">${headTxt}</option>`
    + opts.map(o => `<option value="${esc(o.path)}">${esc(o.label)}</option>`).join("");
  if (prev && opts.some(o => o.path === prev)) sel.value = prev;
}

function pickFirstVehicleQuickMatch() {
  const sel = document.getElementById("vehicle_quick_pick");
  if (!sel || sel.options.length < 2) return;
  sel.selectedIndex = 1;
  onVehicleQuickPick();
}

function onVehicleQuickPick() {
  const sel = document.getElementById("vehicle_quick_pick");
  if (!sel || !sel.value) return;
  document.getElementById("vehicle_mod_path").value = sel.value;
  savePrefs();
}

function renderToolEnvCards() {
  const box = document.getElementById("tool_env_cards");
  if (!box) return;
  const rows = [
    { title: "Mod Manager 目录", val: document.getElementById("manager_dir").value.trim(), action: "openModsDir()", btn: "打开 Mod 目录" },
    { title: "原版资产对照缓存目录", val: document.getElementById("base_dir").value.trim(), action: "exportBaseAssets()", btn: "增量导出/校验原版资产" },
    { title: "输出保存目录", val: document.getElementById("out_dir").value.trim(), action: "openOutDir()", btn: "打开保存目录" },
    { title: "游戏根目录 / Frosty Editor", val: [document.getElementById("game_dir").value.trim(), document.getElementById("frosty_dir").value.trim()].filter(Boolean).join(" | "), action: "openEnvModal()", btn: "修改路径设置" },
  ];
  box.innerHTML = rows.map(r => `
    <div class="concept-card">
      <strong>${esc(r.title)} ${r.val ? `<span class="tag-on">已配置</span>` : `<span class="tag-warn">未配置</span>`}</strong>
      <div class="muted" style="word-break:break-all; margin:4px 0 8px;">${r.val ? `<code>${esc(r.val)}</code>` : "尚未设置"}</div>
      <button type="button" class="btn-ghost" onclick="${r.action}">${esc(r.btn)}</button>
    </div>
  `).join("");
}

async function scanVehicleMod() {
  const modPath = (document.getElementById("vehicle_mod_path").value || "").trim();
  if (!modPath) {
    alert("请先选择需要转换的载具 .fbmod 文件。");
    return;
  }
  const btn = document.getElementById("btn_vehicle_scan");
  const box = document.getElementById("vehicle_list_container");
  const sumEl = document.getElementById("vehicle_scan_summary");
  if (btn) { btn.disabled = true; btn.textContent = "扫描中..."; }
  if (sumEl) sumEl.textContent = "正在解析载具蓝图与完整依赖子图...";
  document.getElementById("vehicle_output_container").innerHTML = "";
  try {
    const res = await api("/api/vehicle/analyze", "POST", { path: modPath });
    vehicleScanData = res;
    const vehs = res.vehicles || [];
    if (!vehs.length) {
      if (sumEl) sumEl.textContent = `已扫描 ${res.filename}：未发现覆盖原版载具的 VehicleBlueprint。`;
      box.innerHTML = `<div class="banner banner-warn">未在 <code>${esc(res.filename)}</code> 中检测到覆盖原版载具路径（<code>gameplay/vehicles/&lt;载具名&gt;/...</code>）的 <code>VehicleBlueprint</code>，该 Mod 可能本身已是新增载具 Mod 或非载具 Mod。</div>`;
      updateViewUI();
      return;
    }
    const maxEbxByArch = {};
    vehs.forEach(v => {
      const a = v.archetype || "generic_vehicle";
      maxEbxByArch[a] = Math.max(maxEbxByArch[a] || 0, v.ebx_count || 0);
    });
    const primaryItems = [];
    const shellItems = [];
    vehs.forEach((v, idx) => {
      const a = v.archetype || "generic_vehicle";
      const maxEbx = maxEbxByArch[a] || 0;
      const isShell = maxEbx >= 20 && (v.ebx_count || 0) <= Math.max(10, maxEbx * 0.2);
      (isShell ? shellItems : primaryItems).push({ v, idx, isShell });
    });
    if (sumEl) {
      sumEl.textContent = shellItems.length
        ? `已扫描 ${res.filename}（${res.title || "无标题"}）：发现 ${primaryItems.length} 辆主载具（另有 ${shellItems.length} 个阵营复用壳已折叠）`
        : `已扫描 ${res.filename}（${res.title || "无标题"}）：发现 ${primaryItems.length} 辆可搬迁载具`;
    }
    const archLabel = { attack_plane: "攻击机", light_tank: "轻坦", generic_vehicle: "通用载具" };
    const renderCard = ({ v, idx, isShell }) => {
      const checked = (!isShell && primaryItems.length && idx === primaryItems[0].idx) ? "checked" : "";
      const warnTag = (v.shared_non_relocated && v.shared_non_relocated.length)
        ? `<span class="tag-warn" title="共享全局表已自动剥离，不污染原版">隔离共享表 ${v.shared_non_relocated.length} 项</span>` : "";
      const shellTag = isShell ? `<span class="tag-muted" title="资产数量远低于同型本体，通常为其他阵营的复用入口">复用壳</span>` : "";
      return `
        <div class="veh-card${isShell ? " veh-card-shell" : ""}">
          <div class="veh-card-head">
            <label style="display:flex; align-items:center; gap:6px; cursor:pointer; font-weight:700; color:var(--text-strong);">
              <input type="checkbox" class="veh-check" data-idx="${idx}" data-shell="${isShell ? "1" : "0"}" ${checked} onchange="updateViewUI()" />
              <span>${esc(v.vehicle_key)}</span>
            </label>
            <span style="display:flex; gap:4px; align-items:center;">${shellTag}<span class="tag-auto">${esc(archLabel[v.archetype] || v.archetype)}</span></span>
          </div>
          <div class="veh-meta-row">
            <span>EBX <strong>${v.ebx_count}</strong></span>
            <span>· RES <strong>${v.res_count}</strong></span>
            <span>· Chunk <strong>${v.chunk_count}</strong></span>
            ${warnTag}
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">新独立代号（仅小写字母/数字/下划线）</label>
            <input type="text" id="veh_slug_${idx}" value="${esc(v.suggested_slug)}" placeholder="例如 a10_warthog" />
          </div>
          <div class="field-col">
            <label style="font-size:11.5px;">Mod Manager 显示标题</label>
            <input type="text" id="veh_title_${idx}" value="${esc(v.suggested_title)}" placeholder="例如 A-10 Warthog Standalone" />
          </div>
          ${renderPolicyPickerHtml("veh_fac", idx, "适用阵营", v.detected_factions || res.detected_factions || [], res.known_factions || [], "新阵营代号（逗号分隔，可填其他 Mod 新增阵营）", "全阵营通用")}
        </div>
      `;
    };
    const shellsHtml = shellItems.length
      ? `<details class="veh-shells-fold" style="margin-top:10px; border:1px dashed var(--border); border-radius:8px; padding:8px 12px; background:var(--surface-alt,#f8fafc);">
          <summary style="cursor:pointer; font-size:12.5px; color:var(--text-muted); user-select:none;">另有 ${shellItems.length} 个阵营复用壳已自动折叠（仅引用本体资产，通常无需单独勾选）</summary>
          <div class="veh-grid" style="margin-top:10px;">${shellItems.map(renderCard).join("")}</div>
        </details>`
      : "";
    box.innerHTML = `<div class="veh-grid">${primaryItems.map(renderCard).join("")}</div>${shellsHtml}`;
    logMsg(`载具扫描完成：${res.filename}，发现 ${primaryItems.length} 辆主载具${shellItems.length ? `（折叠 ${shellItems.length} 个阵营复用壳）` : ""}。`);
    updateViewUI();
  } catch (e) {
    if (sumEl) sumEl.textContent = "";
    box.innerHTML = `<div class="banner banner-err">扫描失败：${esc(e.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "1. 扫描可搬迁载具"; }
  }
}

function selectAllVehicles(val) {
  document.querySelectorAll(".veh-check").forEach(el => {
    if (val && el.getAttribute("data-shell") === "1") {
      el.checked = false;
      return;
    }
    el.checked = val;
  });
  updateViewUI();
}

async function runVehicleRelocate() {
  if (!vehicleScanData || !(vehicleScanData.vehicles || []).length) {
    alert("请先点击「1. 扫描可搬迁载具」并至少勾选 1 辆载具。");
    return;
  }
  const base_dir = document.getElementById("base_dir").value.trim();
  const out_dir = document.getElementById("out_dir").value.trim();
  if (!base_dir || !out_dir) {
    openEnvModal();
    alert("请先在「环境依赖设置」中配置：原版资产对照缓存目录、输出保存目录。");
    return;
  }
  const targets = [];
  document.querySelectorAll(".veh-check:checked").forEach(chk => {
    const idx = parseInt(chk.getAttribute("data-idx"), 10);
    const v = vehicleScanData.vehicles[idx];
    if (!v) return;
    const slug = (document.getElementById("veh_slug_" + idx).value || "").trim() || v.suggested_slug;
    const title = (document.getElementById("veh_title_" + idx).value || "").trim() || v.suggested_title;
    const fac = collectPolicySelection("veh_fac", idx);
    targets.push({
      vehicle_key: v.vehicle_key,
      new_slug: slug,
      title,
      faction_mode: fac.mode,
      target_factions: fac.items,
    });
  });
  if (!targets.length) {
    alert("请至少勾选 1 辆要转为新增载具 Mod 的载具。");
    return;
  }
  const seenVehSlugs = new Set();
  const dupVehSlugs = [];
  targets.forEach(t => {
    const k = String(t.new_slug || "").trim().toLowerCase();
    if (seenVehSlugs.has(k) && !dupVehSlugs.includes(k)) dupVehSlugs.push(k);
    seenVehSlugs.add(k);
  });
  if (dupVehSlugs.length) {
    alert(`存在重复的新独立代号：${dupVehSlugs.join(", ")}，请修改为互不相同的代号后再导出。`);
    return;
  }
  const combine_pack = !!document.getElementById("vehicle_combine_pack")?.checked;
  const pack_name = (document.getElementById("vehicle_pack_name")?.value || "").trim();
  await savePrefs();
  setJobRunningUi(true, "vehicle_relocate");
  const modeHint = (combine_pack && targets.length > 1) ? `并合并为 1 个新增载具 Mod（含 ${targets.length} 辆）` : `并打包 ${targets.length} 辆新增载具 Mod`;
  document.getElementById("vehicle_output_container").innerHTML = `<div class="banner banner-info">正在重映射 GUID、合成 BlueprintBundle ${modeHint}...</div>`;
  document.getElementById("log_box").textContent = `开始转为新增载具 Mod（共 ${targets.length} 辆${combine_pack && targets.length > 1 ? "，合并导出" : ""}）...`;
  updateLogLatest(`开始转为新增载具 Mod（共 ${targets.length} 辆${combine_pack && targets.length > 1 ? "，合并导出" : ""}）...`);
  try {
    await api("/api/vehicle/relocate", "POST", {
      path: vehicleScanData.path,
      base_dir,
      out_dir,
      combine_pack,
      pack_name,
      targets,
    });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 800);
  } catch (e) {
    setJobRunningUi(false);
    document.getElementById("vehicle_output_container").innerHTML = `<div class="banner banner-err">启动失败：${esc(e.message)}</div>`;
  }
}

function renderVehicleRelocateResult(rep) {
  const box = document.getElementById("vehicle_output_container");
  if (!box) return;
  const outs = rep.outputs || [];
  lastVehicleOutputs = outs.map(o => o.output).filter(Boolean);
  const rows = outs.map(o => `
    <tr>
      <td><span class="tag-on">${o.combined ? `合并包 · ${o.item_count} 辆` : "新增载具"}</span> <code>${esc(o.filename)}</code></td>
      <td>${esc(o.vehicle_key)} → <strong>${esc(o.new_slug)}</strong></td>
      <td>${o.records} 条（${fmtMB(o.bytes)}）</td>
      <td>
        ${o.blueprint_bundle_synthesized ? `<span class="tag-on">✓ BlueprintBundle 已合成</span>` : `<span class="tag-warn">未合成 Bundle</span>`}
        ${(o.mounted_collections && o.mounted_collections.length) ? `<span class="tag-on" title="${esc(o.mounted_collections.join(", "))}">✓ 已挂载 ${o.mounted_collections.length} 个载具集合</span>` : `<span class="tag-warn">未挂载载具集合</span>`}
        ${o.audit_passed ? `<span class="tag-on">✓ 零原版覆盖</span>` : `<span class="tag-err">审计异常</span>`}
        ${(o.shuffled_ebx && o.shuffled_ebx.length) ? `<span class="tag-err">乱序 ${o.shuffled_ebx.length}</span>` : `<span class="tag-auto">✓ 0 乱序</span>`}
      </td>
    </tr>
  `).join("");
  box.innerHTML = `
    <div class="banner banner-ok">
      <strong>✓ 新增载具 Mod 生成完成（共 ${outs.length} 个）：</strong>已保存至 <code>${esc(rep.out_dir || "")}</code>，全部为只追加资产，与原版载具及其他载具 Mod 零冲突。
    </div>
    <table>
      <thead><tr><th>输出文件</th><th>原版 → 独立代号</th><th>记录与体积</th><th>完整性审计</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div class="row-actions">
      <button type="button" class="btn-ok" onclick="copyVehicleOutputsToManager()">一键复制到 Mod Manager 目录</button>
      <button type="button" onclick="openOutDir()">打开保存目录</button>
    </div>
  `;
}

async function copyVehicleOutputsToManager() {
  if (!lastVehicleOutputs.length) return;
  const mods_dir = document.getElementById("mods_dir").value.trim();
  if (!mods_dir) { openEnvModal(); alert("请先配置 Mod Manager .fbmod 目录。"); return; }
  try {
    const res = await api("/api/copy_to_manager", "POST", { inputs: lastVehicleOutputs, mods_dir });
    const copied = res.copied || [];
    copied.forEach(p => logMsg("已复制新增载具 Mod 到 Mod Manager：" + p));
    alert(`已复制 ${copied.length} 个新增载具 Mod 到 Mod Manager 目录！`);
    if (managerMods.length) refreshModList(true);
  } catch (e) {
    alert("复制失败：" + e.message);
  }
}

loadPrefs();
