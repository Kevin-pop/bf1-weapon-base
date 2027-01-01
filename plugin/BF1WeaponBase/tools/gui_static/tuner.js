// =========================================================================
// Toolbox Parameter Workshop (Weapons / Optics / Sway / Gadgets / Maps)
// =========================================================================
let tunerAssetsData = null;
let tunerCategory = "weapons";
let tunerSelectedAsset = "";
let tunerCurrentInspect = null;
let tunerFreeMode = false;
let tunerPendingPatches = {}; // { asset: [ {inst_idx, inst_guid, class_name, field_path, value, orig} ] }

function refreshTunerQuickPick() {
  const sel = document.getElementById("tuner_quick_pick");
  if (!sel) return;
  const seen = new Set();
  const opts = [`<option value="">快选 Mod…</option>`];
  const pushList = (arr, tag) => {
    (arr || []).forEach(it => {
      const p = String((typeof it === "string" ? it : it.path) || "").trim();
      if (!p || !p.toLowerCase().endsWith(".fbmod")) return;
      const k = p.replace(/\//g, "\\").toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      const lbl = (typeof it === "object" && it.display) ? it.display : pathBasename(p);
      opts.push(`<option value="${esc(p)}">[${tag}] ${esc(lbl)}</option>`);
    });
  };
  pushList(inputFiles, "待处理");
  pushList(managerMods, "Mod Manager");
  const prev = sel.value;
  sel.innerHTML = opts.join("");
  if (prev) sel.value = prev;
}

function onTunerQuickPick() {
  const sel = document.getElementById("tuner_quick_pick");
  if (sel && sel.value) {
    document.getElementById("tuner_mod_path").value = sel.value;
    scanTunerMod();
  }
}

function _collectTunerModPaths() {
  const seen = new Set();
  const out = [];
  const addP = p => {
    const s = String(p || "").trim();
    if (!s || !s.toLowerCase().endsWith(".fbmod")) return;
    const k = s.replace(/\//g, "\\").toLowerCase();
    if (seen.has(k)) return;
    seen.add(k);
    out.push(s);
  };
  if (document.getElementById("tuner_include_checked")?.checked) {
    const p = _collectDecisionScanPayload();
    (p.inputs || []).forEach(addP);
    (p.compare_files || []).forEach(addP);
  }
  const extra = (document.getElementById("tuner_mod_path")?.value || "").trim();
  if (extra) addP(extra);
  return out;
}

let _tunerPollTimer = null;
let _tunerSearchTimer = null;
let _tunerQuerySeq = 0;
let _tunerOnlyModDiff = false;
let globalItemLang = (typeof localStorage !== "undefined" && localStorage.getItem("bf1_gui_lang")) || "zh_cn";
if (!["zh_cn", "zh_tw", "en"].includes(globalItemLang)) globalItemLang = "zh_cn";

function setTunerOnlyModDiff(val) {
  _tunerOnlyModDiff = Boolean(val);
  if (tunerCurrentInspect) renderTunerEditorPane();
}

function _pickFieldTitle(f) {
  if (!f) return "";
  if (globalItemLang === "en") return f.en || f.zh || "";
  if (globalItemLang === "zh_tw") return f.zh_tw || f.zh || "";
  return f.zh || "";
}

function _pickFieldDesc(f) {
  if (!f) return "";
  if (globalItemLang === "en") return f.desc_en || f.desc || "";
  if (globalItemLang === "zh_tw") return f.desc_tw || f.desc || "";
  return f.desc || "";
}

function _pickClassTitle(inst) {
  if (!inst) return "";
  if (globalItemLang === "en") return inst.class_en || inst.class_zh || "";
  if (globalItemLang === "zh_tw") return inst.class_zh_tw || inst.class_zh || "";
  return inst.class_zh || "";
}

function _pickClassDesc(inst) {
  if (!inst) return "";
  if (globalItemLang === "en") return inst.class_desc_en || inst.class_desc || "";
  if (globalItemLang === "zh_tw") return inst.class_desc_tw || inst.class_desc || "";
  return inst.class_desc || "";
}

function _modRowClass(f) {
  if (!f || !f.mod_changed) return "";
  return f.mod_added_field ? " is-mod-added" : " is-mod-changed";
}

function _modInputStyle(f, isMod) {
  if (isMod) return "border-color:#2563eb;background:#eff6ff;";
  if (!f || !f.mod_changed) return "";
  return f.mod_added_field
    ? "border-color:#a78bfa;background:#f5f3ff;font-weight:600;color:#4c1d95;"
    : "border-color:#f59e0b;background:#fffbeb;font-weight:600;color:#92400e;";
}

function _fmtShortVal(v) {
  if (v === undefined || v === null) return "?";
  if (typeof v === "number") {
    if (!Number.isFinite(v)) return String(v);
    return Math.abs(v - Math.round(v)) < 1e-4 ? String(Math.round(v)) : String(Number(v.toFixed(3)));
  }
  const s = String(v);
  return s.length > 18 ? s.slice(0, 16) + "…" : s;
}

function _renderModDiffBadge(f) {
  if (!f || !f.mod_changed) return "";
  if (f.mod_added_field) {
    const lbl = globalItemLang === "en" ? "✨ Mod Added" : "✨ Mod 新增";
    return `<span style="font-size:10.5px;font-weight:600;padding:1px 6px;border-radius:999px;background:#ede9fe;color:#5b21b6;border:1px solid #c4b5fd;margin-left:6px;" title="原版资产无此组件/字段，由 Mod 新增">${esc(lbl)}</span>`;
  }
  const bv = _fmtShortVal(f.base_value);
  const cv = _fmtShortVal(f.value);
  const lbl = globalItemLang === "en"
    ? `Vanilla ${bv} → ${cv}`
    : (globalItemLang === "zh_tw" ? `原版 ${bv} → ${cv}` : `原版 ${bv} → ${cv}`);
  return `<span style="font-size:10.5px;font-weight:600;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #f59e0b;margin-left:6px;" title="相对游戏本体已被 Mod 修改">${esc(lbl)}</span>`;
}

function jumpToTunerAdvModDiff() {
  tunerFreeMode = true;
  _tunerOnlyModDiff = true;
  renderTunerEditorPane();
}

function _syncGlobalLangBtn() {
  const btn = document.getElementById("btn_global_lang");
  if (!btn) return;
  const labelMap = { zh_cn: "🌐 简体中文", zh_tw: "🌐 繁體中文", en: "🌐 English" };
  btn.textContent = labelMap[globalItemLang] || "🌐 简体中文";
}

function toggleGlobalLang() {
  const order = ["zh_cn", "zh_tw", "en"];
  const idx = order.indexOf(globalItemLang);
  globalItemLang = order[(idx + 1) % order.length];
  try { localStorage.setItem("bf1_gui_lang", globalItemLang); } catch (_) {}
  _syncGlobalLangBtn();
  if (tunerAssetsData) renderTunerAssetList();
  if (tunerCurrentInspect) renderTunerEditorPane();
}
document.addEventListener("DOMContentLoaded", _syncGlobalLangBtn);

function fillTunerExportDirFromMods() {
  const modsDir = (document.getElementById("mods_dir")?.value || document.getElementById("out_dir")?.value || "").trim();
  const inp = document.getElementById("tuner_export_dir");
  if (!modsDir) { alert("请先在环境设置中配置 FMM Mods 目录或输出目录。"); return; }
  if (inp) inp.value = modsDir;
}

function onTunerSearchInput() {
  if (_tunerSearchTimer) clearTimeout(_tunerSearchTimer);
  _tunerSearchTimer = setTimeout(() => renderTunerAssetList(), 140);
}

function _setTunerProgress(visible, pct = 0, msg = "", elapsedMs = 0) {
  const box = document.getElementById("tuner_progress_box");
  if (!box) return;
  box.classList.toggle("hidden", !visible);
  if (!visible) return;
  const bar = document.getElementById("tuner_progress_bar");
  const msgEl = document.getElementById("tuner_progress_msg");
  const metaEl = document.getElementById("tuner_progress_meta");
  const clamped = Math.max(0, Math.min(100, Math.round(Number(pct) || 0)));
  if (bar) bar.style.width = clamped + "%";
  if (msgEl && msg) msgEl.textContent = msg;
  if (metaEl) metaEl.textContent = `${clamped}% · ${(Math.max(0, elapsedMs) / 1000).toFixed(1)}s`;
}

async function scanTunerMod(preferredCategory = "") {
  const includeBase = !!document.getElementById("tuner_include_base")?.checked;
  const baseDir = (document.getElementById("base_dir")?.value || "").trim();
  const modPaths = _collectTunerModPaths();
  if (!modPaths.length && (!includeBase || !baseDir)) {
    alert("请先在环境设置中配置原版资产目录，或勾选/指定至少 1 个 .fbmod 文件。");
    return;
  }
  if (_tunerPollTimer) { clearTimeout(_tunerPollTimer); _tunerPollTimer = null; }
  const sumEl = document.getElementById("tuner_scan_summary");
  const btn = document.getElementById("btn_tuner_scan");
  if (btn) btn.disabled = true;
  if (sumEl) sumEl.textContent = "";
  const t0 = Date.now();
  _setTunerProgress(true, 2, "正在启动资产扫描任务…", 0);
  try {
    const startRes = await api("/api/tuner/assets_start", "POST", {
      base_dir: includeBase ? baseDir : "",
      mod_paths: modPaths,
      include_base: includeBase,
    });
    const jobId = startRes.job_id;
    const res = await new Promise((resolve, reject) => {
      let stopped = false;
      const poll = async () => {
        if (stopped) return;
        try {
          const st = await api(`/api/tuner/assets_status?job_id=${encodeURIComponent(jobId)}`, "GET");
          const elapsed = st.elapsed_ms != null ? st.elapsed_ms : (Date.now() - t0);
          _setTunerProgress(true, st.percent || 0, st.message || "正在扫描…", elapsed);
          if (st.status === "done") {
            stopped = true;
            _tunerPollTimer = null;
            resolve(st.result);
            return;
          }
          if (st.status === "error") {
            stopped = true;
            _tunerPollTimer = null;
            reject(new Error(st.error || "扫描失败"));
            return;
          }
          _tunerPollTimer = setTimeout(poll, 180);
        } catch (err) {
          stopped = true;
          _tunerPollTimer = null;
          reject(err);
        }
      };
      poll();
    });
    tunerAssetsData = res;
    tunerSelectedAsset = "";
    tunerCurrentInspect = null;
    tunerPendingPatches = {};
    _tunerBatchActive = false;
    _tunerBatchMatched = [];
    _tunerBatchChecked = new Set();
    document.getElementById("tuner_workbench").classList.remove("hidden");
    const expDirEl = document.getElementById("tuner_export_dir");
    if (expDirEl && !expDirEl.value.trim()) {
      expDirEl.value = (document.getElementById("out_dir")?.value || document.getElementById("mods_dir")?.value || "").trim();
    }
    document.getElementById("tuner_cnt_weapons").textContent = String(res.counts.weapons || 0);
    document.getElementById("tuner_cnt_gadgets").textContent = String(res.counts.gadgets || 0);
    document.getElementById("tuner_cnt_maps_vehicles").textContent = String(res.counts.maps_vehicles || 0);
    document.getElementById("tuner_cnt_all").textContent = String(res.total_ebx || 0);
    const sc = res.source_counts || {};
    const costSec = ((Date.now() - t0) / 1000).toFixed(1);
    if (sumEl) {
      sumEl.textContent = `已加载 ${res.total_ebx.toLocaleString()} 条 EBX（游戏本体 ${sc.vanilla || 0} / Mod 覆盖 ${sc.mod_override || 0} / Mod 新增 ${sc.mod_added || 0}；已叠加 ${(res.mod_names || []).length} 个 Mod，耗时 ${costSec}s）`;
    }
    _setTunerProgress(false);
    const autoCat = preferredCategory || (res.counts.weapons > 0 ? "weapons" : (res.counts.gadgets > 0 ? "gadgets" : (res.counts.maps_vehicles > 0 ? "maps_vehicles" : "all")));
    setTunerCategory(autoCat);
    updateTunerPendingSummary();
  } catch (e) {
    _setTunerProgress(false);
    if (sumEl) sumEl.textContent = "加载失败：" + e.message;
  } finally {
    if (btn) btn.disabled = false;
  }
}

let tunerSubGroup = "all";

function setTunerCategory(cat) {
  _tunerBatchActive = false;
  tunerCategory = cat;
  if (cat !== "maps_vehicles") tunerSubGroup = "all";
  ["weapons", "gadgets", "maps_vehicles", "all"].forEach(c => {
    const el = document.getElementById("tuner_cat_" + c);
    if (el) el.classList.toggle("active", c === cat);
  });
  const subBar = document.getElementById("tuner_mv_subbar");
  if (subBar) subBar.classList.toggle("hidden", cat !== "maps_vehicles");
  ["all", "land", "air", "behemoth_static", "map"].forEach(sg => {
    const el = document.getElementById("tuner_sub_" + sg);
    if (el) el.classList.toggle("active", sg === tunerSubGroup);
  });
  renderTunerAssetList();
}

function setTunerSubGroup(sg) {
  tunerSubGroup = sg || "all";
  ["all", "land", "air", "behemoth_static", "map"].forEach(k => {
    const el = document.getElementById("tuner_sub_" + k);
    if (el) el.classList.toggle("active", k === tunerSubGroup);
  });
  renderTunerAssetList();
}

async function renderTunerAssetList() {
  const box = document.getElementById("tuner_asset_list");
  if (!box || !tunerAssetsData) return;
  const q = (document.getElementById("tuner_asset_search")?.value || "").trim();
  if (_tunerBatchActive) {
    _renderTunerBatchAssetList(box, q);
    return;
  }
  const srcFilter = document.getElementById("tuner_source_filter")?.value || "all";
  const sortBy = document.getElementById("tuner_sort_by")?.value || "mod_first";
  const lang = globalItemLang || "zh_cn";
  const mySeq = ++_tunerQuerySeq;
  let items = [];
  let totalMatched = 0;
  try {
    const res = await api("/api/tuner/query", "POST", {
      category: tunerCategory,
      sub_group: tunerCategory === "maps_vehicles" ? tunerSubGroup : "all",
      source: srcFilter,
      sort: sortBy,
      lang,
      q,
      limit: 300,
    });
    if (mySeq !== _tunerQuerySeq) return;
    if (res.cache_empty) {
      box.innerHTML = `<div class="empty-state" style="margin:12px;">服务刚刚热重载，正在自动重新加载资产索引…</div>`;
      scanTunerMod(tunerCategory);
      return;
    }
    if (tunerCategory === "maps_vehicles" && res.sub_counts) {
      ["all", "land", "air", "behemoth_static", "map"].forEach(k => {
        const el = document.getElementById("tuner_sub_cnt_" + k);
        if (el) el.textContent = String(res.sub_counts[k] || 0);
      });
    }
    items = res.items || [];
    totalMatched = Number(res.total_matched || items.length);
  } catch (e) {
    if (mySeq !== _tunerQuerySeq) return;
    box.innerHTML = `<div class="empty-state" style="margin:12px;color:#dc2626;">筛选失败：${esc(e.message)}</div>`;
    return;
  }
  if (!items.length) {
    box.innerHTML = `<div class="empty-state" style="margin:12px;">当前筛选下没有匹配的 EBX 资产。</div>`;
    return;
  }
  const tailHint = totalMatched > items.length ? `<div class="muted" style="padding:8px 10px;font-size:11px;text-align:center;">已显示前 ${items.length} / ${totalMatched.toLocaleString()} 条，请输入关键词搜索精确定位。</div>` : "";
  box.innerHTML = items.map(it => {
    const act = it.asset === tunerSelectedAsset;
    const compAssets = (it.companion_assets || []).map(c => c.asset).filter(Boolean);
    const pCnt = [it.asset, ...compAssets].reduce((acc, a) => acc + (tunerPendingPatches[a] || []).length, 0);
    const pTag = pCnt ? `<span style="font-size:10px;padding:1px 5px;border-radius:999px;background:#2563eb;color:#fff;margin-left:4px;">${pCnt}改</span>` : "";
    const srcBadge = it.source === "mod_override"
      ? `<span style="font-size:10px;padding:0 5px;border-radius:4px;background:#fef3c7;color:#92400e;margin-left:4px;" title="来自 ${esc(it.source_mod)}">Mod覆盖</span>`
      : (it.source === "mod_added"
        ? `<span style="font-size:10px;padding:0 5px;border-radius:4px;background:#f3e8ff;color:#6b21a8;margin-left:4px;" title="来自 ${esc(it.source_mod)}">Mod新增</span>`
        : `<span style="font-size:10px;padding:0 5px;border-radius:4px;background:#ecfdf5;color:#065f46;margin-left:4px;">游戏本体</span>`);
    return `
      <div class="tuner-asset-row" data-asset="${esc(it.asset)}" data-companions="${esc(JSON.stringify(compAssets))}" onclick="selectTunerAsset(${esc(JSON.stringify(it.asset))})" title="${esc(it.asset)}"
           style="cursor:pointer;padding:8px 10px;border-bottom:1px solid #eef2f7;${act ? "background:#e0f2fe;border-left:3px solid #0284c7;" : ""}">
        <div style="font-size:13px;font-weight:600;color:#0f172a;word-break:break-all;">${esc(it.label)}${srcBadge}<span class="tuner-row-pcnt">${pTag}</span></div>
        ${it.role_desc ? `<div class="muted" style="font-size:11px;margin-top:2px;line-height:1.35;">${esc(it.role_desc)}</div>` : ""}
      </div>`;
  }).join("") + tailHint;
}

function _syncTunerAssetListState() {
  const box = document.getElementById("tuner_asset_list");
  if (!box) return;
  box.querySelectorAll(".tuner-asset-row").forEach(row => {
    const a = row.getAttribute("data-asset") || "";
    let comps = [];
    try { comps = JSON.parse(row.getAttribute("data-companions") || "[]"); } catch (_) {}
    const act = a === tunerSelectedAsset;
    row.style.background = act ? "#e0f2fe" : "";
    row.style.borderLeft = act ? "3px solid #0284c7" : "";
    const badgeWrap = row.querySelector(".tuner-row-pcnt");
    if (badgeWrap) {
      const pCnt = [a, ...comps].reduce((acc, k) => acc + (tunerPendingPatches[k] || []).length, 0);
      badgeWrap.innerHTML = pCnt ? `<span style="font-size:10px;padding:1px 5px;border-radius:999px;background:#2563eb;color:#fff;margin-left:4px;">${pCnt}改</span>` : "";
    }
  });
}

let _tunerInspectSeq = 0;

async function selectTunerAsset(asset) {
  tunerSelectedAsset = asset;
  _syncTunerAssetListState();
  const pane = document.getElementById("tuner_editor_pane");
  const mySeq = ++_tunerInspectSeq;
  let spinnerTimer = null;
  if (pane) {
    pane.style.opacity = "0.72";
    spinnerTimer = setTimeout(() => {
      if (mySeq !== _tunerInspectSeq) return;
      pane.style.opacity = "1";
      pane.innerHTML = `<div class="empty-state" style="display:flex;flex-direction:column;align-items:center;gap:10px;padding:28px 16px;">
        <div class="dec-spinner"></div>
        <div>正在解析 <strong>${esc(asset)}</strong> 的全部可调参数…</div>
        <div class="dec-progress-track"><div class="dec-progress-indeterminate"></div></div>
      </div>`;
    }, 150);
  }
  try {
    const includeBase = !!document.getElementById("tuner_include_base")?.checked;
    const baseDir = (document.getElementById("base_dir")?.value || "").trim();
    const modPaths = _collectTunerModPaths();
    const res = await api("/api/tuner/inspect", "POST", {
      asset,
      base_dir: includeBase ? baseDir : "",
      mod_paths: modPaths,
    });
    if (spinnerTimer) clearTimeout(spinnerTimer);
    if (mySeq !== _tunerInspectSeq) return;
    if (pane) pane.style.opacity = "1";
    tunerCurrentInspect = res;
    renderTunerEditorPane(true);
  } catch (e) {
    if (spinnerTimer) clearTimeout(spinnerTimer);
    if (mySeq !== _tunerInspectSeq) return;
    if (pane) pane.style.opacity = "1";
    if (pane) pane.innerHTML = `<div class="empty-state" style="color:#dc2626;">解析失败：${esc(e.message)}</div>`;
  }
}

function _getTunerPendingVal(asset, instIdx, instGuid, fieldPath) {
  const list = tunerPendingPatches[asset];
  if (!Array.isArray(list)) return undefined;
  const hit = list.find(p => p.field_path === fieldPath && ((instGuid && p.inst_guid === instGuid) || (!instGuid && p.inst_idx === instIdx)));
  return hit ? hit.value : undefined;
}

function setTunerFieldPatch(asset, instIdx, instGuid, className, fieldPath, rawVal, origVal, rerender = true) {
  if (!Array.isArray(tunerPendingPatches[asset])) tunerPendingPatches[asset] = [];
  const list = tunerPendingPatches[asset];
  const idx = list.findIndex(p => p.field_path === fieldPath && ((instGuid && p.inst_guid === instGuid) || (!instGuid && p.inst_idx === instIdx)));
  const parsed = _parseDecCustomVal(rawVal);
  if (rawVal === null || rawVal === "" || parsed === origVal) {
    if (idx >= 0) list.splice(idx, 1);
    if (!list.length) delete tunerPendingPatches[asset];
  } else {
    const entry = { inst_idx: instIdx, inst_guid: instGuid || "", class_name: className, field_path: fieldPath, value: parsed, orig: origVal };
    if (idx >= 0) list[idx] = entry;
    else list.push(entry);
  }
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  if (rerender) {
    renderTunerEditorPane(false);
  }
}

function _syncTunerRowDirty(inp, origVal) {
  if (!inp) return;
  const parsed = _parseDecCustomVal(inp.value);
  const dirty = inp.value !== "" && parsed !== origVal;
  inp.style.borderColor = dirty ? "#2563eb" : "";
  inp.style.background = dirty ? "#eff6ff" : "";
  const btn = inp.parentElement ? inp.parentElement.querySelector(".tuner-row-reset-btn") : null;
  if (btn) {
    btn.disabled = !dirty;
    btn.style.opacity = dirty ? "1" : "0.45";
    btn.style.color = dirty ? "#1d4ed8" : "";
    btn.style.borderColor = dirty ? "#93c5fd" : "";
    btn.style.background = dirty ? "#eff6ff" : "";
  }
}

function updateTunerPendingSummary() {
  const el = document.getElementById("tuner_pending_summary");
  const assets = Object.keys(tunerPendingPatches).filter(k => (tunerPendingPatches[k] || []).length > 0);
  const total = assets.reduce((acc, k) => acc + tunerPendingPatches[k].length, 0);
  if (el) {
    el.innerHTML = total
      ? `<strong style="color:#1d4ed8;">待保存修改：${assets.length} 个资产，共 ${total} 处参数</strong>`
      : "当前暂无待保存的参数修改。";
  }
  ["btn_tuner_reset_all_top", "btn_tuner_reset_all_bot"].forEach(id => {
    const b = document.getElementById(id);
    if (!b) return;
    b.disabled = total === 0;
    b.textContent = total ? `↺ 全局一键恢复 (${total})` : "↺ 全局一键恢复";
    b.style.color = total ? "#b91c1c" : "";
    b.style.borderColor = total ? "#fca5a5" : "";
    b.style.background = total ? "#fef2f2" : "";
  });
  const revBtn = document.getElementById("btn_tuner_review");
  if (revBtn) {
    revBtn.disabled = total === 0;
    revBtn.textContent = total ? `📋 查看改动 (${total})` : "📋 查看改动";
  }
  const expJsonBtn = document.getElementById("btn_tuner_export_json");
  if (expJsonBtn) expJsonBtn.disabled = total === 0;
}

let tunerAutoReloadFix = true;
try {
  const savedRf = localStorage.getItem("bf1_tuner_auto_reload_fix");
  if (savedRf === "0") tunerAutoReloadFix = false;
} catch (_) {}

function setTunerAutoReloadFix(flag) {
  tunerAutoReloadFix = !!flag;
  try { localStorage.setItem("bf1_tuner_auto_reload_fix", tunerAutoReloadFix ? "1" : "0"); } catch (_) {}
}

function _getTunerImportPatch(asset, importIdx) {
  const list = tunerPendingPatches[asset];
  if (!Array.isArray(list)) return null;
  return list.find(p => p.op === "replace_import" && p.import_idx === importIdx) || null;
}

function setTunerImportPatch(asset, importIdx, targetHex, origHex, targetLabel, rerender = true) {
  if (!Array.isArray(tunerPendingPatches[asset])) tunerPendingPatches[asset] = [];
  const list = tunerPendingPatches[asset];
  const idx = list.findIndex(p => p.op === "replace_import" && p.import_idx === importIdx);
  const normTarget = String(targetHex || "").trim().toLowerCase();
  const normOrig = String(origHex || "").trim().toLowerCase();
  if (!normTarget || normTarget === normOrig) {
    if (idx >= 0) list.splice(idx, 1);
    if (!list.length) delete tunerPendingPatches[asset];
  } else {
    const entry = {
      op: "replace_import",
      import_idx: importIdx,
      class_name: "FiringFunctionData",
      field_path: "Shot.ProjectileData",
      value: normTarget,
      orig: normOrig,
      label: targetLabel || normTarget.slice(0, 12),
    };
    if (idx >= 0) list[idx] = entry;
    else list.push(entry);
  }
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  if (rerender) renderTunerEditorPane(false);
}

function applyQuickMagCapacity(asset, newCapRaw) {
  const d = tunerCurrentInspect;
  if (!d || d.asset !== asset || !d.quick_controls) return;
  const qc = d.quick_controls;
  const f = qc.fields || {};
  const origCap = Number(f["Ammo.MagazineCapacity"]);
  if (!Number.isFinite(origCap)) return;
  const newCap = newCapRaw === null ? origCap : Math.max(1, Math.round(Number(newCapRaw)));
  if (!Number.isFinite(newCap)) return;

  setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "Ammo.MagazineCapacity", newCap === origCap ? null : String(newCap), origCap, false);

  if (tunerAutoReloadFix) {
    const origMode = f["FireLogic.FireLogicType"];
    const origRof = Number(f["FireLogic.RateOfFire"]);
    const boltDelay = Number(f["FireLogic.BoltAction.BoltActionDelay"] || 0);
    const boltTime = Number(f["FireLogic.BoltAction.BoltActionTime"] || 0);
    const origStrip = f["Ammo.StripperClipSize"];
    const origIgnore = f["FireLogic.ReloadInfoIgnoreAmmoToFillMagCheck"];

    if (newCap === origCap) {
      // Restore auto-reload-fix companion fields back to original
      if (origCap === 1 && origMode === 1) {
        setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.FireLogicType", null, origMode, false);
        if (Number.isFinite(origRof)) {
          setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.RateOfFire", null, origRof, false);
        }
      }
      if (origStrip !== undefined && Number(origStrip) > 0) {
        setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "Ammo.StripperClipSize", null, origStrip, false);
      }
      if (origIgnore !== undefined) {
        setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.ReloadInfoIgnoreAmmoToFillMagCheck", null, origIgnore, false);
      }
    } else if (newCap > origCap) {
      // Case 1: Single-shot bolt gun (e.g. Martini-Henry, origCap == 1 & bolt-action)
      if (origCap === 1 && origMode === 1) {
        setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.FireLogicType", "0", origMode, false);
        const cycle = boltDelay + boltTime;
        if (cycle > 0 && Number.isFinite(origRof)) {
          const cappedRof = Math.max(15, Math.round(60 / cycle));
          if (cappedRof < origRof) {
            setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.RateOfFire", String(cappedRof), origRof, false);
          }
        }
      }
      // Case 2: Stripper-clip / tube-mag / revolver weapons with StripperClipSize > 0
      if (origStrip !== undefined && Number(origStrip) > 0 && newCap > Number(origStrip)) {
        setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "Ammo.StripperClipSize", String(newCap), origStrip, false);
      }
      if (origIgnore !== undefined && origIgnore === false) {
        setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.ReloadInfoIgnoreAmmoToFillMagCheck", "true", origIgnore, false);
      }
    }
  }
  renderTunerEditorPane(false);
}

function applyQuickFireMode(asset, modeVal, burstCountOpt = null) {
  const d = tunerCurrentInspect;
  if (!d || d.asset !== asset || !d.quick_controls) return;
  const qc = d.quick_controls;
  const f = qc.fields || {};
  const origMode = f["FireLogic.FireLogicType"];
  if (origMode === undefined) return;
  const m = Number(modeVal);
  setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.FireLogicType", m === origMode ? null : String(m), origMode, false);

  if (m === 3) {
    const origBurst = f["Shot.NumberOfBulletsPerBurst"];
    const curBurst = _getTunerPendingVal(asset, qc.inst_idx, qc.inst_guid, "Shot.NumberOfBulletsPerBurst") ?? origBurst;
    const targetBurst = burstCountOpt != null
      ? Math.max(2, Math.min(32, Math.round(Number(burstCountOpt) || 3)))
      : (Number(curBurst) >= 2 ? Number(curBurst) : 3);
    if (origBurst !== undefined) {
      setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "Shot.NumberOfBulletsPerBurst", targetBurst === origBurst ? null : String(targetBurst), origBurst, false);
    }
    const origBurstRof = f["FireLogic.RateOfFireForBurst"];
    const curRof = _getTunerPendingVal(asset, qc.inst_idx, qc.inst_guid, "FireLogic.RateOfFire") ?? f["FireLogic.RateOfFire"];
    if (origBurstRof !== undefined && Number(origBurstRof) <= 0 && Number(curRof) > 0) {
      setTunerFieldPatch(asset, qc.inst_idx, qc.inst_guid, qc.class_name, "FireLogic.RateOfFireForBurst", String(curRof), origBurstRof, false);
    }
  }
  renderTunerEditorPane(false);
}

function applyQuickProjectileSwap(asset, targetHex) {
  const d = tunerCurrentInspect;
  if (!d || d.asset !== asset || !d.quick_controls || !d.quick_controls.projectile) return;
  const qc = d.quick_controls;
  const proj = qc.projectile;
  const catalog = Array.isArray(d.projectile_catalog) ? d.projectile_catalog : [];
  const normTarget = String(targetHex || "").trim().toLowerCase();
  const isOrig = !normTarget || normTarget === proj.current_hex;
  const hit = catalog.find(x => x.id === normTarget);
  setTunerImportPatch(asset, proj.import_idx, isOrig ? "" : normTarget, proj.current_hex, hit ? hit.name : "", false);

  // Shotgun pellet safety: auto-set NumberOfBulletsPerShell = 1 when swapping to an explosive/special projectile
  const origPellets = (qc.fields || {})["Shot.NumberOfBulletsPerShell"];
  if (origPellets !== undefined && Number(origPellets) > 1) {
    setTunerFieldPatch(
      asset,
      qc.inst_idx,
      qc.inst_guid,
      qc.class_name,
      "Shot.NumberOfBulletsPerShell",
      isOrig ? null : "1",
      origPellets,
      false
    );
  }
  renderTunerEditorPane(false);
}

// Weapon Quick-Workbench Strip (Magazine Expand + Reload Auto-Fix, Fire-Mode Switcher,
// Projectile Swapper) inspired by and adapted from B站 UP主 @BlueVitriol (BF1-WeaponEditor-Beta2.9).
function _renderWeaponQuickWorkbenchHtml(d) {
  const qc = d && d.quick_controls;
  if (!qc || !qc.fields) return "";
  const f = qc.fields;
  const cards = [];

  // Card 1: Magazine Expand & Auto Reload Fix
  if (f["Ammo.MagazineCapacity"] !== undefined) {
    const origCap = Number(f["Ammo.MagazineCapacity"]);
    const curCap = Number(_getTunerPendingVal(d.asset, qc.inst_idx, qc.inst_guid, "Ammo.MagazineCapacity") ?? origCap);
    const isMagDirty = curCap !== origCap;
    const x2Val = Math.max(2, origCap * 2);
    const reloadHintParts = [];
    if (origCap === 1 && f["FireLogic.FireLogicType"] === 1) reloadHintParts.push("单发栓动扩容将自动转半自动并限速防卡壳");
    else if (Number(f["Ammo.StripperClipSize"] || 0) > 0) reloadHintParts.push(`桥夹/单发装填上限 (${f["Ammo.StripperClipSize"]}) 将同步放大`);
    const reloadHint = reloadHintParts.length
      ? reloadHintParts.join("；")
      : "同步修补 EBX 换弹判定，本功能只做轻量改动，不改动完整动画";
    cards.push(`
      <div class="tuner-quick-card ${isMagDirty ? "is-dirty" : ""}">
        <div class="tuner-quick-head">
          <span>📦 弹匣扩容与换弹修复</span>
          <span class="muted" style="font-size:11px;font-weight:500;">原装 ${origCap} 发${isMagDirty ? ` → <strong style="color:#1d4ed8;">${curCap} 发</strong>` : ""}</span>
        </div>
        <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
          <input type="number" min="1" max="999" value="${esc(String(curCap))}" style="width:68px;font-size:12px;padding:3px 6px;${isMagDirty ? "border-color:#2563eb;background:#eff6ff;" : ""}" onchange="applyQuickMagCapacity(${esc(JSON.stringify(d.asset))}, this.value)" />
          <button type="button" class="dec-pill ${curCap === x2Val ? "active" : ""}" style="padding:2px 7px;font-size:11px;" onclick="applyQuickMagCapacity(${esc(JSON.stringify(d.asset))}, ${x2Val})">×2 (${x2Val})</button>
          <button type="button" class="dec-pill ${curCap === origCap + 5 ? "active" : ""}" style="padding:2px 7px;font-size:11px;" onclick="applyQuickMagCapacity(${esc(JSON.stringify(d.asset))}, ${origCap + 5})">+5</button>
          <button type="button" class="dec-pill ${curCap === origCap + 10 ? "active" : ""}" style="padding:2px 7px;font-size:11px;" onclick="applyQuickMagCapacity(${esc(JSON.stringify(d.asset))}, ${origCap + 10})">+10</button>
          <button type="button" style="padding:2px 7px;font-size:11px;${isMagDirty ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${isMagDirty ? "" : "disabled"} onclick="applyQuickMagCapacity(${esc(JSON.stringify(d.asset))}, null)">↺ 原装</button>
        </div>
        <label style="display:flex;align-items:center;gap:5px;font-size:11.5px;color:#475569;cursor:pointer;line-height:1.3;" title="${esc(reloadHint)}">
          <input type="checkbox" ${tunerAutoReloadFix ? "checked" : ""} onchange="setTunerAutoReloadFix(this.checked)" style="margin:0;" />
          <span>扩容自动修复换弹判定 <span class="muted" style="font-size:10.5px;">ⓘ</span></span>
        </label>
      </div>`);
  }

  // Card 2: Fire-Mode Switcher
  if (f["FireLogic.FireLogicType"] !== undefined) {
    const origMode = Number(f["FireLogic.FireLogicType"]);
    const curMode = Number(_getTunerPendingVal(d.asset, qc.inst_idx, qc.inst_guid, "FireLogic.FireLogicType") ?? origMode);
    const origBurst = Number(f["Shot.NumberOfBulletsPerBurst"] ?? 3);
    const curBurst = Number(_getTunerPendingVal(d.asset, qc.inst_idx, qc.inst_guid, "Shot.NumberOfBulletsPerBurst") ?? origBurst);
    const isModeDirty = curMode !== origMode || (curMode === 3 && curBurst !== origBurst);
    const modes = [
      { v: 0, lbl: "单发/半自动" },
      { v: 1, lbl: "栓动单发" },
      { v: 2, lbl: "全自动" },
      { v: 3, lbl: "点射" },
    ];
    const origLbl = (modes.find(x => x.v === origMode) || {}).lbl || String(origMode);
    cards.push(`
      <div class="tuner-quick-card ${isModeDirty ? "is-dirty" : ""}">
        <div class="tuner-quick-head">
          <span title="动态改写 FiringFunctionData.FireLogicType，适用原版与所有第三方武器 Mod">🔥 开火模式切换 <span class="muted" style="font-size:10.5px;font-weight:400;">ⓘ</span></span>
          <span class="muted" style="font-size:11px;font-weight:500;">原装：${esc(origLbl)}</span>
        </div>
        <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
          ${modes.map(m => `<button type="button" class="dec-pill ${curMode === m.v ? "active" : ""}" style="padding:3px 8px;font-size:11px;" onclick="applyQuickFireMode(${esc(JSON.stringify(d.asset))}, ${m.v})">${m.lbl}</button>`).join("")}
        </div>
        ${curMode === 3 ? `
        <div style="display:flex;align-items:center;gap:6px;font-size:11.5px;color:#334155;">
          <span>每次点射发数：</span>
          <input type="number" min="2" max="32" value="${esc(String(Math.max(2, curBurst)))}" style="width:62px;font-size:11.5px;padding:2px 6px;" onchange="applyQuickFireMode(${esc(JSON.stringify(d.asset))}, 3, this.value)" />
          <span class="muted">(2~32 发)</span>
        </div>` : ""}
      </div>`);
  }

  // Card 3: Projectile Swapper
  if (qc.projectile) {
    const proj = qc.projectile;
    const impPatch = _getTunerImportPatch(d.asset, proj.import_idx);
    const curHex = impPatch ? impPatch.value : proj.current_hex;
    const isProjDirty = Boolean(impPatch);
    const catalog = Array.isArray(d.projectile_catalog) ? d.projectile_catalog : [];
    const infItems = catalog.filter(x => x.where === "w");
    const vehItems = catalog.filter(x => x.where === "v");
    const origPellets = Number(f["Shot.NumberOfBulletsPerShell"] || 1);
    const projModBadge = proj.mod_changed
      ? `<span style="font-size:10.5px;font-weight:600;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;margin-left:4px;" title="原版弹体：${esc(proj.base_name || proj.base_hex || "")}">${globalItemLang === "en" ? "Mod swapped" : (globalItemLang === "zh_tw" ? "Mod 已換彈體" : "Mod 已换弹体")}</span>`
      : "";
    cards.push(`
      <div class="tuner-quick-card ${isProjDirty ? "is-dirty" : ""}" style="${proj.mod_changed && !isProjDirty ? "border-color:#f59e0b;background:#fffdf5;" : ""}">
        <div class="tuner-quick-head">
          <span title="直接替换 Shot.ProjectileData 导入 GUID，导出 .fbmod 后全图生效">🚀 弹体替换 <span class="muted" style="font-size:10.5px;font-weight:400;">ⓘ</span>${projModBadge}</span>
          ${isProjDirty ? `<button type="button" style="padding:1px 7px;font-size:10.5px;color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" onclick="applyQuickProjectileSwap(${esc(JSON.stringify(d.asset))}, '')">↺ 恢复原装</button>` : `<span class="muted" style="font-size:11px;font-weight:500;">导入槽 #${proj.import_idx}</span>`}
        </div>
        <select style="width:100%;font-size:12px;padding:4px 7px;${isProjDirty ? "border-color:#2563eb;background:#eff6ff;font-weight:600;" : ""}" onchange="applyQuickProjectileSwap(${esc(JSON.stringify(d.asset))}, this.value)">
          <option value="" ${!isProjDirty ? "selected" : ""}>${proj.mod_changed ? "当前 Mod 弹体" : "原装弹体"}：${esc(proj.current_name)}</option>
          <optgroup label="步兵支援（全地图可用，无需载具包）">
            ${infItems.map(it => `<option value="${esc(it.id)}" ${curHex === it.id ? "selected" : ""}>${esc(it.name)}</option>`).join("")}
          </optgroup>
          <optgroup label="载具/火炮（需当前地图含对应载具）">
            ${vehItems.map(it => `<option value="${esc(it.id)}" ${curHex === it.id ? "selected" : ""}>${esc(it.name)}</option>`).join("")}
          </optgroup>
        </select>
        ${proj.mod_changed ? `<div style="font-size:11px;color:#92400e;">原版弹体：<code>${esc(proj.base_name || proj.base_hex || "")}</code></div>` : ""}
        ${origPellets > 1 ? `<div class="muted" style="font-size:11px;line-height:1.3;">霰弹枪（${origPellets} 颗弹丸）换装特殊弹体将自动设为 1 发防闪退。</div>` : ""}
      </div>`);
  }

  if (!cards.length) return "";
  return `<div class="tuner-quick-strip">${cards.join("")}</div>`;
}

function openTunerReviewModal() {
  const modal = document.getElementById("tuner_review_modal");
  const body = document.getElementById("tuner_review_body");
  const foot = document.getElementById("tuner_review_foot_info");
  if (!modal || !body) return;
  const assets = Object.keys(tunerPendingPatches).filter(k => (tunerPendingPatches[k] || []).length > 0);
  const total = assets.reduce((acc, k) => acc + tunerPendingPatches[k].length, 0);
  if (!total) {
    body.innerHTML = `<div class="empty-state">当前没有任何待保存的参数修改。</div>`;
  } else {
    body.innerHTML = assets.map(asset => {
      const plist = tunerPendingPatches[asset] || [];
      const leaf = asset.split("/").pop();
      const rows = plist.map((p, idx) => {
        const isImp = p.op === "replace_import";
        const fieldDisp = isImp
          ? `🚀 弹体替换 (import #${p.import_idx})`
          : `<code>${esc(p.field_path)}</code>`;
        const valDisp = isImp
          ? `<span class="muted">原装</span> → <strong style="color:#1d4ed8;">${esc(p.label || String(p.value).slice(0, 12) + "…")}</strong>`
          : `<span class="muted">${esc(String(p.orig ?? "—"))}</span> → <strong style="color:#1d4ed8;">${esc(String(p.value))}</strong>`;
        return `
          <tr>
            <td style="width:44%;word-break:break-all;">${fieldDisp}</td>
            <td style="width:42%;word-break:break-all;">${valDisp}</td>
            <td style="width:14%;text-align:right;">
              <button type="button" style="font-size:11px;padding:1px 7px;color:#b91c1c;" onclick="removeTunerSinglePatch(${esc(JSON.stringify(asset))}, ${idx})">↺ 撤销</button>
            </td>
          </tr>`;
      }).join("");
      return `
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;background:#fafcff;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px;">
            <strong style="font-size:12.5px;color:#0f172a;">${esc(leaf)} <code style="font-size:10.5px;font-weight:400;color:#64748b;">${esc(asset)}</code></strong>
            <span class="muted" style="font-size:11px;">${plist.length} 处改动</span>
          </div>
          <table style="margin-top:4px;"><tbody>${rows}</tbody></table>
        </div>`;
    }).join("");
  }
  if (foot) foot.textContent = `共 ${assets.length} 个资产，${total} 处待保存修改`;
  modal.classList.remove("hidden");
}

function closeTunerReviewModal() {
  const modal = document.getElementById("tuner_review_modal");
  if (modal) modal.classList.add("hidden");
}

function removeTunerSinglePatch(asset, patchIdx) {
  const list = tunerPendingPatches[asset];
  if (!Array.isArray(list) || patchIdx < 0 || patchIdx >= list.length) return;
  list.splice(patchIdx, 1);
  if (!list.length) delete tunerPendingPatches[asset];
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  if (tunerCurrentInspect) renderTunerEditorPane(false);
  openTunerReviewModal();
}

function exportTunerPresetJson() {
  const assets = Object.keys(tunerPendingPatches).filter(k => (tunerPendingPatches[k] || []).length > 0);
  if (!assets.length) { alert("当前没有可导出的参数修改。"); return; }
  const payload = {
    schema: "bf1_param_tuner_v1",
    exported_at: new Date().toISOString(),
    asset_patches: tunerPendingPatches,
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `BF1_ParamPreset_${new Date().toISOString().slice(0, 10)}.json`;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(url); }, 200);
}

function importTunerPresetJson(inputEl) {
  const file = inputEl && inputEl.files && inputEl.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const obj = JSON.parse(String(reader.result || "{}"));
      const patches = (obj && typeof obj.asset_patches === "object" && obj.asset_patches) ? obj.asset_patches : obj;
      if (!patches || typeof patches !== "object" || Array.isArray(patches)) {
        throw new Error("JSON 结构无效，缺少 asset_patches 对象");
      }
      let added = 0;
      Object.entries(patches).forEach(([asset, plist]) => {
        if (!Array.isArray(plist) || !plist.length) return;
        if (!Array.isArray(tunerPendingPatches[asset])) tunerPendingPatches[asset] = [];
        plist.forEach(p => {
          if (!p || typeof p !== "object") return;
          const isImp = p.op === "replace_import";
          const idx = tunerPendingPatches[asset].findIndex(x =>
            isImp
              ? (x.op === "replace_import" && x.import_idx === p.import_idx)
              : (x.field_path === p.field_path && ((p.inst_guid && x.inst_guid === p.inst_guid) || (!p.inst_guid && x.inst_idx === p.inst_idx)))
          );
          if (idx >= 0) tunerPendingPatches[asset][idx] = p;
          else tunerPendingPatches[asset].push(p);
          added++;
        });
      });
      updateTunerPendingSummary();
      _syncTunerAssetListState();
      if (tunerCurrentInspect) renderTunerEditorPane(false);
      const box = document.getElementById("tuner_result_box");
      if (box) {
        box.innerHTML = `<div style="padding:7px 10px;border-radius:7px;background:#eff6ff;border:1px solid #93c5fd;color:#1e40af;font-size:12px;">✅ 已从 <code>${esc(file.name)}</code> 导入 <strong>${added}</strong> 处参数改动（可点「📋 查看改动」核对后再导出 .fbmod）。</div>`;
      }
    } catch (e) {
      alert("导入 JSON 方案失败：" + e.message);
    } finally {
      inputEl.value = "";
    }
  };
  reader.readAsText(file, "utf-8");
}

function clearTunerPending() {
  const assets = Object.keys(tunerPendingPatches).filter(k => (tunerPendingPatches[k] || []).length > 0);
  const total = assets.reduce((acc, k) => acc + tunerPendingPatches[k].length, 0);
  if (!total) return;
  if (total > 1 && !confirm(`确定将全部 ${assets.length} 个资产共 ${total} 处未保存修改一键恢复为初始值吗？`)) return;
  tunerPendingPatches = {};
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  if (tunerCurrentInspect) renderTunerEditorPane(false);
}

function resetTunerAsset(asset) {
  if (!asset) return;
  const targets = [asset];
  if (tunerCurrentInspect && tunerCurrentInspect.asset === asset && Array.isArray(tunerCurrentInspect.companion_groups)) {
    tunerCurrentInspect.companion_groups.forEach(cg => {
      if (cg && cg.asset) targets.push(cg.asset);
    });
  }
  let changed = false;
  targets.forEach(a => {
    if ((tunerPendingPatches[a] || []).length) {
      delete tunerPendingPatches[a];
      changed = true;
    }
  });
  if (!changed) return;
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  if (tunerCurrentInspect && tunerCurrentInspect.asset === asset) renderTunerEditorPane(false);
}

function resetTunerCompanionGroup(compAsset) {
  if (!compAsset || !(tunerPendingPatches[compAsset] || []).length) return;
  delete tunerPendingPatches[compAsset];
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  if (tunerCurrentInspect) renderTunerEditorPane(false);
}

function resetTunerSlot(asset, slotIdx) {
  if (!asset || !tunerCurrentInspect || !Array.isArray(tunerCurrentInspect.optic_slots)) return;
  const slot = tunerCurrentInspect.optic_slots[slotIdx];
  if (!slot) return;
  const list = tunerPendingPatches[asset];
  if (!Array.isArray(list) || !list.length) return;
  const targetFields = [...((slot.ads && slot.ads.fields) || []), ...((slot.hip && slot.hip.fields) || [])];
  const matchSet = new Set(targetFields.map(f => `${f.inst_guid || f.inst_idx}::${f.field_path}`));
  tunerPendingPatches[asset] = list.filter(p => !matchSet.has(`${p.inst_guid || p.inst_idx}::${p.field_path}`));
  if (!tunerPendingPatches[asset].length) delete tunerPendingPatches[asset];
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  renderTunerEditorPane(false);
}

function resetTunerVariant(asset, varIdx) {
  if (!asset || !tunerCurrentInspect || !Array.isArray(tunerCurrentInspect.variant_modifiers)) return;
  const grp = tunerCurrentInspect.variant_modifiers[varIdx];
  if (!grp || !Array.isArray(grp.fields)) return;
  const list = tunerPendingPatches[asset];
  if (!Array.isArray(list) || !list.length) return;
  const matchSet = new Set(grp.fields.map(f => `${f.inst_guid || f.inst_idx}::${f.field_path}`));
  tunerPendingPatches[asset] = list.filter(p => !matchSet.has(`${p.inst_guid || p.inst_idx}::${p.field_path}`));
  if (!tunerPendingPatches[asset].length) delete tunerPendingPatches[asset];
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  renderTunerEditorPane(false);
}

function resetTunerVariantSlot(asset, slotIdx, varIdx) {
  if (!asset || !tunerCurrentInspect) return;
  const list = tunerPendingPatches[asset];
  if (!Array.isArray(list) || !list.length) return;
  const targetFields = [];
  if (slotIdx >= 0 && Array.isArray(tunerCurrentInspect.optic_slots) && tunerCurrentInspect.optic_slots[slotIdx]) {
    const slot = tunerCurrentInspect.optic_slots[slotIdx];
    targetFields.push(...((slot.ads && slot.ads.fields) || []), ...((slot.hip && slot.hip.fields) || []));
  }
  if (varIdx >= 0 && Array.isArray(tunerCurrentInspect.variant_modifiers) && tunerCurrentInspect.variant_modifiers[varIdx]) {
    const grp = tunerCurrentInspect.variant_modifiers[varIdx];
    targetFields.push(...(grp.fields || []));
  }
  if (!targetFields.length) return;
  const matchSet = new Set(targetFields.map(f => `${f.inst_guid || f.inst_idx}::${f.field_path}`));
  tunerPendingPatches[asset] = list.filter(p => !matchSet.has(`${p.inst_guid || p.inst_idx}::${p.field_path}`));
  if (!tunerPendingPatches[asset].length) delete tunerPendingPatches[asset];
  updateTunerPendingSummary();
  _syncTunerAssetListState();
  renderTunerEditorPane(false);
}

function toggleAllTunerSlots(openFlag) {
  const pane = document.getElementById("tuner_editor_pane");
  if (!pane) return;
  pane.querySelectorAll('details[data-tuner-detail^="slot_"], details[data-tuner-detail^="var_"]').forEach(el => {
    el.open = !!openFlag;
  });
}

function setTunerEditorTab(isAdvanced) {
  tunerFreeMode = !!isAdvanced;
  renderTunerEditorPane(true);
}

let _tunerPaneSearchQuery = "";
let tunerShowRawKeys = false;
try { tunerShowRawKeys = localStorage.getItem("bf1_tuner_show_raw_keys") === "1"; } catch (_) {}

function setTunerShowRawKeys(show) {
  tunerShowRawKeys = !!show;
  try { localStorage.setItem("bf1_tuner_show_raw_keys", tunerShowRawKeys ? "1" : "0"); } catch (_) {}
  const pane = document.getElementById("tuner_editor_pane");
  if (!pane) return;
  pane.querySelectorAll(".tuner-raw-key, .tuner-raw-asset").forEach(el => {
    el.classList.toggle("hidden", !tunerShowRawKeys);
  });
  const lbl = pane.querySelector(".tuner-raw-toggle-lbl");
  if (lbl) {
    lbl.style.borderColor = tunerShowRawKeys ? "#93c5fd" : "#e2e8f0";
    lbl.style.background = tunerShowRawKeys ? "#eff6ff" : "#f8fafc";
    lbl.style.color = tunerShowRawKeys ? "#1d4ed8" : "#475569";
  }
}

function onTunerPaneSearchInput(val) {
  _tunerPaneSearchQuery = String(val || "");
  renderTunerEditorPane(false);
  const inp = document.getElementById("tuner_pane_search");
  if (inp) {
    inp.focus();
    try { inp.setSelectionRange(inp.value.length, inp.value.length); } catch (_) {}
  }
}

function clearTunerPaneSearch() {
  _tunerPaneSearchQuery = "";
  renderTunerEditorPane(false);
}

function toggleTunerFreeMode() {
  setTunerEditorTab(!tunerFreeMode);
}

function renderTunerEditorPane(resetScroll = false) {
  const pane = document.getElementById("tuner_editor_pane");
  if (!pane || !tunerCurrentInspect) return;
  const prevAsset = pane.getAttribute("data-rendered-asset") || "";
  const sameAsset = !resetScroll && prevAsset === tunerCurrentInspect.asset;
  const prevScrollTop = sameAsset ? pane.scrollTop : 0;
  const openMap = {};
  if (sameAsset) {
    pane.querySelectorAll("details[data-tuner-detail]").forEach(el => {
      openMap[el.getAttribute("data-tuner-detail")] = el.open;
    });
  }
  const d = tunerCurrentInspect;
  const displayTitle =
    globalItemLang === "en" && d.label_en
      ? d.label_en
      : globalItemLang === "zh_tw" && d.label_tw
      ? d.label_tw
      : d.label;
  const isWeapon = d.category === "weapons";
  const isGadget = d.category === "gadgets";
  const assetLow = (d.asset || "").toLowerCase();
  const isLauncherGadget = isGadget && /(atrocket|rocketgun|crossbow|riflegrenade|flaregun|mortar|kbullet)/.test(assetLow)
    && !/(ammocrate|ammobag|ammopouch|medkit|medicalcrate|medicalpouch|syringe|repairtool|periscope|sniperdecoy|snipershield|gasmask)/.test(assetLow);
  const rofBadge = ((isWeapon || isLauncherGadget) && d.max_rof != null) ? `<span style="font-size:11.5px;padding:2px 8px;border-radius:999px;background:#e0f2fe;color:#0369a1;margin-left:6px;">最高射速 ${esc(String(d.max_rof))} RPM</span>` : "";
  const searchPlaceholder = isWeapon
    ? "搜本枪具体参数（如 晃动 / 射速 / 弹匣 / 过热 / 屏息 / FOV / Recoil）…"
    : (isGadget
      ? "搜本配备参数（如 携带数 / 冷却 / 半径 / 伤害 / 引信 / 存活时间）…"
      : "搜载具或地图参数（如 血量 / 动力 / 射速 / 弹药 / 爆炸伤害）…");
  const compGroups = Array.isArray(d.companion_groups) ? d.companion_groups : [];
  const assetModCount = [d.asset, ...compGroups.map(cg => cg.asset)].reduce((acc, a) => acc + (tunerPendingPatches[a] || []).length, 0);

  const pq = (_tunerPaneSearchQuery || "").trim().toLowerCase();
  const onlyModDiff = Boolean(_tunerOnlyModDiff && (d.mod_diff_count || 0) > 0);
  const _matchField = (f, extra = "") => {
    if (onlyModDiff && !f.mod_changed) return false;
    if (!pq) return true;
    return (
      (f.zh || "").toLowerCase().includes(pq) ||
      (f.zh_tw || "").toLowerCase().includes(pq) ||
      (f.en || "").toLowerCase().includes(pq) ||
      (f.desc || "").toLowerCase().includes(pq) ||
      (f.desc_tw || "").toLowerCase().includes(pq) ||
      (f.desc_en || "").toLowerCase().includes(pq) ||
      (f.field_path || "").toLowerCase().includes(pq) ||
      (f.class_name || "").toLowerCase().includes(pq) ||
      (f.inst_tag || "").toLowerCase().includes(pq) ||
      extra.toLowerCase().includes(pq)
    );
  };

  // Feature #1: Mod Origin Metadata strip (.fbmod Title/Author/Version/Description) + Inline Diff Summary
  const mm = d.source_mod_meta;
  const _diffSummaryChips = [];
  const _seenDiffLabels = new Set();
  const _pushDiffChip = (label, text, isAdded, isAdvOnly) => {
    if (_diffSummaryChips.length >= 6 || !label || _seenDiffLabels.has(label)) return;
    _seenDiffLabels.add(label);
    const clickAction = isAdvOnly ? "jumpToTunerAdvModDiff()" : "setTunerOnlyModDiff(!_tunerOnlyModDiff)";
    _diffSummaryChips.push(
      `<span class="tuner-mod-summary-chip ${isAdded ? "is-added" : ""}" onclick="${clickAction}" title="${isAdvOnly ? "点击切到高级参数并只看 Mod 改动" : "点击切换只看 Mod 改动"}">${esc(label)}：<strong>${esc(text)}</strong></span>`
    );
  };
  if (d.quick_controls && d.quick_controls.projectile && d.quick_controls.projectile.mod_changed) {
    const p = d.quick_controls.projectile;
    _pushDiffChip(globalItemLang === "en" ? "Projectile" : "换弹体", `${p.base_name || "?"} → ${p.current_name || "?"}`, false, false);
  }
  const _recDiffSources = [
    ...(d.recommended_fields || []),
    ...compGroups.flatMap(cg => cg.recommended_fields || []),
  ];
  _recDiffSources.forEach(f => {
    if (!f || !f.mod_changed) return;
    const lbl = _pickFieldTitle(f) || f.field_path;
    const txt = f.mod_added_field
      ? `${globalItemLang === "en" ? "Added" : "新增"} ${_fmtShortVal(f.value)}`
      : `${_fmtShortVal(f.base_value)} → ${_fmtShortVal(f.value)}`;
    _pushDiffChip(lbl, txt, Boolean(f.mod_added_field), false);
  });
  if (_diffSummaryChips.length < 4 && (d.mod_diff_count || 0) > 0) {
    const _allDiffSources = [
      ...(d.all_instances || []).flatMap(inst => inst.fields || []),
      ...compGroups.flatMap(cg => (cg.all_instances || []).flatMap(inst => inst.fields || [])),
    ];
    _allDiffSources.forEach(f => {
      if (!f || !f.mod_changed || f.is_boilerplate) return;
      const lbl = _pickFieldTitle(f) || f.field_path;
      const txt = f.mod_added_field
        ? `${globalItemLang === "en" ? "Added" : "新增"} ${_fmtShortVal(f.value)}`
        : `${_fmtShortVal(f.base_value)} → ${_fmtShortVal(f.value)}`;
      _pushDiffChip(lbl, txt, Boolean(f.mod_added_field), true);
    });
  }
  const _remainingDiffs = Math.max(0, (d.mod_diff_count || 0) - _diffSummaryChips.length);
  const diffSummaryInner = _diffSummaryChips.length
    ? `<div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:6px;">
        ${_diffSummaryChips.join("")}
        ${_remainingDiffs > 0 ? `<span style="font-size:11px;color:#64748b;cursor:pointer;" onclick="jumpToTunerAdvModDiff()">+${_remainingDiffs} 项…</span>` : ""}
      </div>`
    : "";

  let modMetaHtml = "";
  const _hasModDetails = Boolean(diffSummaryInner || (mm && mm.description));
  if (mm && mm.title) {
    const verStr = mm.version ? ` v${esc(mm.version)}` : "";
    const authStr = mm.author ? ` · ${globalItemLang === "en" ? "by " : "作者："}${esc(mm.author)}` : "";
    const originPrefix = d.mod_via_companion
      ? (globalItemLang === "en" ? "Mod Companion:" : (globalItemLang === "zh_tw" ? "Mod 覆蓋附屬：" : "Mod 覆盖附属："))
      : (d.has_base
        ? (globalItemLang === "en" ? "Mod Override:" : (globalItemLang === "zh_tw" ? "Mod 覆蓋原版：" : "Mod 覆盖原版："))
        : (globalItemLang === "en" ? "Mod Added:" : (globalItemLang === "zh_tw" ? "Mod 新增資產：" : "Mod 新增资产：")));
    const diffHint = (d.mod_diff_count || 0) > 0
      ? `<span style="font-size:10.5px;font-weight:600;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;margin-left:6px;">${globalItemLang === "en" ? `${d.mod_diff_count} diffs` : `改/增 ${d.mod_diff_count} 项`}</span>`
      : "";
    if (_hasModDetails) {
      modMetaHtml = `
        <details style="background:#eef2ff;border:1px solid #c7d2fe;border-radius:7px;padding:6px 10px;margin-bottom:8px;font-size:11.5px;color:#312e81;">
          <summary style="cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;list-style:none;">
            <span>📦 <strong>${originPrefix}</strong>${esc(mm.title)}${verStr}${authStr}${diffHint}</span>
            <span style="font-size:11px;color:#4338ca;">${globalItemLang === "en" ? "Details ▾" : "展开速览/简介 ▾"}</span>
          </summary>
          ${diffSummaryInner}
          ${mm.description ? `<div style="font-size:11px;color:#475569;margin-top:5px;padding-top:5px;border-top:1px dashed #c7d2fe;white-space:pre-wrap;line-height:1.4;">${esc(mm.description)}</div>` : ""}
        </details>`;
    } else {
      modMetaHtml = `
        <div style="background:#eef2ff;border:1px solid #c7d2fe;border-radius:7px;padding:5px 10px;margin-bottom:8px;font-size:11.5px;color:#312e81;">
          📦 <strong>${originPrefix}</strong>${esc(mm.title)}${verStr}${authStr}
        </div>`;
    }
  } else if (diffSummaryInner) {
    modMetaHtml = `
      <details style="background:#fffbeb;border:1px solid #fde68a;border-radius:7px;padding:5px 10px;margin-bottom:8px;font-size:11.5px;color:#92400e;">
        <summary style="cursor:pointer;list-style:none;display:flex;align-items:center;justify-content:space-between;">
          <span>⚡ <strong>${globalItemLang === "en" ? `Mod Changes (${d.mod_diff_count})` : `本项 Mod 改/增 ${d.mod_diff_count} 项`}</strong></span>
          <span style="font-size:11px;">展开速览 ▾</span>
        </summary>
        ${diffSummaryInner}
      </details>`;
  }

  // Feature #2 & #4: Compact deduplicated inline spec summary (no separate gray pill row in sticky header)
  const assetCustomDesc = globalItemLang === "en"
    ? (d.asset_desc_en || d.asset_desc_zh || "")
    : (globalItemLang === "zh_tw" ? (d.asset_desc_tw || d.asset_desc_zh || "") : (d.asset_desc_zh || ""));
  const capTags = globalItemLang === "en"
    ? (d.capability_tags_en || [])
    : (globalItemLang === "zh_tw" ? (d.capability_tags_tw || []) : (d.capability_tags_zh || []));
  const _inlineSpecs = [];
  const _specialBadges = [];
  capTags.forEach(t => {
    const s = String(t || "").trim();
    if (!s) return;
    if (/爆炸|Blast|过热|過熱|Overheat/i.test(s)) {
      _specialBadges.push(`<span style="font-size:10.5px;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;margin-left:5px;">${esc(s)}</span>`);
    } else if (!/单发|單發|半自动|半自動|全自动|全自動|栓动|栓動|Semi|Auto|Bolt/i.test(s)) {
      _inlineSpecs.push(s.replace(/^最高射速\s*|^Max ROF\s*/i, ""));
    }
  });
  const inlineSpecHtml = _inlineSpecs.length
    ? `<span class="muted" style="font-size:11.5px;margin-left:8px;font-weight:500;">${esc(_inlineSpecs.join(" · "))}</span>`
    : rofBadge;

  const diffToggleHtml = (d.mod_diff_count || 0) > 0
    ? `<label style="display:inline-flex;align-items:center;gap:4px;font-size:11.5px;cursor:pointer;user-select:none;padding:3px 9px;border-radius:999px;border:1px solid ${onlyModDiff ? "#f59e0b" : "#cbd5e1"};background:${onlyModDiff ? "#fef3c7" : "#f8fafc"};color:${onlyModDiff ? "#92400e" : "#475569"};white-space:nowrap;" title="仅显示相对游戏本体被 Mod 修改过的字段">
        <input type="checkbox" ${onlyModDiff ? "checked" : ""} onchange="setTunerOnlyModDiff(this.checked)" style="margin:0;cursor:pointer;" />
        <span>${globalItemLang === "en" ? `Mod Diff (${d.mod_diff_count})` : (globalItemLang === "zh_tw" ? `只看 Mod 改動 (${d.mod_diff_count})` : `只看 Mod 改动 (${d.mod_diff_count})`)}</span>
      </label>`
    : "";

  let html = `
    <div style="position:sticky;top:-12px;z-index:4;background:#fff;margin:-12px -12px 10px -12px;padding:8px 12px;border-bottom:1px solid #e2e8f0;display:flex;flex-direction:column;gap:6px;">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <div style="min-width:0;">
        <strong style="font-size:15px;cursor:pointer;" title="点击展开/隐藏底层资产路径" onclick="const c=this.parentElement.querySelector('.tuner-raw-asset');if(c)c.classList.toggle('hidden');">${esc(displayTitle)}</strong>${inlineSpecHtml}${_specialBadges.join("")}
        <div class="tuner-raw-asset ${tunerShowRawKeys ? "" : "hidden"} muted" style="font-size:11px;margin-top:2px;word-break:break-all;"><code>${esc(d.asset)}</code>${d.source_mod ? ` · 来源：${esc(d.source_mod)}` : ""}</div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
        <button type="button" style="font-size:11.5px;padding:3px 9px;${assetModCount ? "color:#b91c1c;border-color:#fca5a5;background:#fef2f2;" : "opacity:0.45;"}" ${assetModCount ? "" : "disabled"} title="将当前道具的所有已修改参数一键恢复默认" onclick="resetTunerAsset(${esc(JSON.stringify(d.asset))})">
          ${assetModCount ? `↺ 恢复本项 (${assetModCount})` : "↺ 恢复本项"}
        </button>
        <div style="display:inline-flex;background:#f1f5f9;border:1px solid #cbd5e1;border-radius:999px;padding:2px;gap:2px;">
          <button type="button" class="dec-pill ${!tunerFreeMode ? "active" : ""}" style="font-size:11.5px;padding:3px 10px;border:none;" onclick="setTunerEditorTab(false)">基础参数</button>
          <button type="button" class="dec-pill ${tunerFreeMode ? "active" : ""}" style="font-size:11.5px;padding:3px 10px;border:none;" onclick="setTunerEditorTab(true)">高级参数</button>
        </div>
      </div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
        <input type="text" id="tuner_pane_search" value="${esc(_tunerPaneSearchQuery)}" placeholder="${esc(searchPlaceholder)}" style="flex:1;min-width:160px;font-size:12px;padding:4px 9px;" oninput="onTunerPaneSearchInput(this.value)" onkeydown="if(event.key==='Enter'){event.preventDefault();onTunerPaneSearchInput(this.value);}" />
        ${diffToggleHtml}
        <label class="tuner-raw-toggle-lbl" style="display:inline-flex;align-items:center;gap:4px;font-size:11.5px;color:${tunerShowRawKeys ? "#1d4ed8" : "#475569"};cursor:pointer;user-select:none;padding:3px 8px;border-radius:999px;border:1px solid ${tunerShowRawKeys ? "#93c5fd" : "#cbd5e1"};background:${tunerShowRawKeys ? "#eff6ff" : "#f8fafc"};white-space:nowrap;" title="一键显示或隐藏本页所有参数的底层英文键与资产路径">
          <input type="checkbox" ${tunerShowRawKeys ? "checked" : ""} onchange="setTunerShowRawKeys(this.checked)" style="margin:0;cursor:pointer;" />
          <span>英文键</span>
        </label>
        <button type="button" style="font-size:11.5px;padding:3px 10px;" onclick="const i=document.getElementById('tuner_pane_search');onTunerPaneSearchInput(i?i.value:'');">🔍 搜索</button>
        ${pq ? `<button type="button" style="font-size:11.5px;padding:3px 8px;" onclick="clearTunerPaneSearch()">✕ 清空</button>` : ""}
      </div>
    </div>
    ${modMetaHtml}
    ${assetCustomDesc ? `<div class="muted" style="font-size:11.5px;margin-bottom:8px;line-height:1.4;">${esc(assetCustomDesc)}</div>` : ""}`;

  if (!tunerFreeMode) {
  // === BASIC TAB: Curated experience parameters ===
  let basicMatchCards = 0;
  // 0. Weapon Quick-Workbench Strip (weapons + firing/launcher gadgets like mortar/AT rocket/crossbow/flaregun; never supply crates/medkits)
  if ((isWeapon || isLauncherGadget) && !pq && d.quick_controls) {
    html += _renderWeaponQuickWorkbenchHtml(d);
  }
  // 1. Unified per-variant & per-optic cards (weapons only; gadgets inherit dummy default hipfire zoom slots)
  const opticSlots = isWeapon && Array.isArray(d.optic_slots) ? d.optic_slots : [];
  const varMods = isWeapon && Array.isArray(d.variant_modifiers) ? d.variant_modifiers : [];
  const _renderVarModRows = (vflds) => `<div class="tuner-param-grid">` + vflds.map(f => {
    const curVal = _getTunerPendingVal(d.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value;
    const isMod = curVal !== f.value;
    const presetBtns = (f.presets || []).map(pr => {
      const act = Number(curVal) === Number(pr.value) ? "active" : "";
      return `<button type="button" class="dec-pill ${act}" style="padding:2px 7px;font-size:11px;" onclick="setTunerFieldPatch(${esc(JSON.stringify(d.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, ${JSON.stringify(String(pr.value))}, ${JSON.stringify(f.value)}, true)">${esc(pr.label)}</button>`;
    }).join("");
    return `
      <div class="tuner-param-row${_modRowClass(f)}">
        <div style="min-width:170px;flex:1;">
          <div style="font-size:12.5px;font-weight:600;color:#0f172a;cursor:pointer;" title="点击展开/隐藏底层参数名" onclick="const c=this.querySelector('.tuner-raw-key');if(c)c.classList.toggle('hidden');">
            ${esc(_pickFieldTitle(f) || f.field_path)}${_renderModDiffBadge(f)}${f.inst_tag ? `<span style="font-size:10.5px;font-weight:500;padding:1px 6px;border-radius:999px;background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;margin-left:6px;">${esc(f.inst_tag)}</span>` : ""}
            <span class="tuner-raw-key hidden" style="margin-left:6px;"><code style="font-size:10.5px;font-weight:400;color:#64748b;">[${f.inst_idx}] ${esc(f.class_name)}.${esc(f.field_path)}</code></span>
          </div>
          ${_pickFieldDesc(f) ? `<div class="muted" style="font-size:11.5px;margin-top:2px;">${esc(_pickFieldDesc(f))}</div>` : ""}
        </div>
        <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
          ${presetBtns}
          <input type="text" value="${esc(String(curVal ?? ""))}" style="width:86px;font-size:12px;padding:3px 6px;${_modInputStyle(f, isMod)}" oninput="setTunerFieldPatch(${esc(JSON.stringify(d.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${JSON.stringify(f.value)}, false); _syncTunerRowDirty(this, ${JSON.stringify(f.value)});" />
          <button type="button" class="tuner-row-reset-btn" style="font-size:11px;padding:2px 7px;${isMod ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${isMod ? "" : "disabled"} title="一键恢复默认：${esc(String(f.value ?? ""))}" onclick="setTunerFieldPatch(${esc(JSON.stringify(d.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${JSON.stringify(f.value)}, true)">↺ 恢复</button>
        </div>
      </div>`;
  }).join("") + `</div>`;

  if (opticSlots.length || varMods.length) {
    const varByGuid = new Map();
    let nopackageVar = null;
    varMods.forEach((vg, vi) => {
      const g = (vg.unlock_guid || "").toLowerCase();
      if (g) varByGuid.set(g, { vg, vi });
      if ((vg.unlock_name || "").toLowerCase().includes("nopackage") && !nopackageVar) {
        nopackageVar = { vg, vi };
      }
    });
    const usedVarIdx = new Set();
    const variantCards = [];
    const sharedOpticCards = [];

    const hasDedicatedBuckhorn = opticSlots.some(x => (x.unlock_asset || "").toLowerCase().includes("buckhorn"));
    opticSlots.forEach((s, si) => {
      const g = (s.unlock_guid || "").toLowerCase();
      let matchedVar = g && varByGuid.has(g) ? varByGuid.get(g) : null;
      if (!matchedVar && s.slot_id === "default" && nopackageVar && !usedVarIdx.has(nopackageVar.vi)) {
        matchedVar = nopackageVar;
      }
      if (matchedVar) usedVarIdx.add(matchedVar.vi);
      const vg = matchedVar ? matchedVar.vg : null;
      const vi = matchedVar ? matchedVar.vi : -1;

      const uLow = `${s.unlock_asset || ""} ${vg ? (vg.unlock_name || "") : ""}`.toLowerCase();
      const isVariantBound = Boolean(vg) || uLow.includes("package_") || s.slot_id === "default";
      const displaySlotLabel = s.slot_id === "default"
        ? (hasDedicatedBuckhorn ? "金属瞄具（基础默认开镜）" : "金属瞄具（基础默认开镜 · 含鹿角瞄具）")
        : s.slot_label;
      const labelExtra = `${displaySlotLabel || ""} ${s.slot_label || ""} ${vg ? (vg.variant_label || "") : ""} 金属瞄具 机瞄 鹿角 原厂 轻量 步兵 变种`;
      const adsFiltered = s.ads ? Object.assign({}, s.ads, { fields: (s.ads.fields || []).filter(f => _matchField(f, labelExtra)) }) : null;
      const hipFiltered = s.hip ? Object.assign({}, s.hip, { fields: (s.hip.fields || []).filter(f => _matchField(f, labelExtra)) }) : null;
      const vflds = vg ? (vg.fields || []).filter(f => _matchField(f, labelExtra)) : [];
      if (pq && !(adsFiltered && adsFiltered.fields.length) && !(hipFiltered && hipFiltered.fields.length) && !vflds.length) return;

      const adsHtml = adsFiltered && adsFiltered.fields.length ? _renderOpticZldRowsHtml(d.asset, adsFiltered, "tuner") : "";
      const hipHtml = hipFiltered && hipFiltered.fields.length ? _renderOpticZldRowsHtml(d.asset, hipFiltered, "tuner") : "";
      const varRowsHtml = vflds.length ? _renderVarModRows(vflds) : "";

      const allGroupFields = [...((s.ads && s.ads.fields) || []), ...((s.hip && s.hip.fields) || []), ...((vg && vg.fields) || [])];
      const grpModCount = allGroupFields.filter(f => (_getTunerPendingVal(d.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value) !== f.value).length;
      const isSlotOpen = pq ? true : (Object.prototype.hasOwnProperty.call(openMap, `slot_${si}`) ? openMap[`slot_${si}`] : false);
      const kindText = vg && (vg.modifier_kinds || []).length ? ` · ${(vg.modifier_kinds || []).join(" · ")}` : "";
      const hasVarOverride = Boolean(vg);
      const cardTitle = (hasVarOverride && s.slot_id !== "default") ? (vg.variant_label || displaySlotLabel) : displaySlotLabel;
      const cardHtml = `
        <details class="tuner-fold" data-tuner-detail="slot_${si}" ${isSlotOpen ? "open" : ""} style="border:1px solid ${grpModCount ? "#93c5fd" : "#e2e8f0"};border-radius:7px;padding:7px 10px;margin-top:6px;background:${isVariantBound ? "#faf8ff" : "#fafcff"};">
          <summary style="cursor:pointer;font-size:12.5px;font-weight:600;color:${isVariantBound ? "#4c1d95" : "#0f172a"};display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">
              <span class="tuner-caret">▸</span>
              <span>${esc(cardTitle)}</span>
              ${s.ads && s.ads.render_fov != null ? `<span class="muted" style="font-weight:400;margin-left:4px;">开镜 RenderFov=${esc(String(s.ads.render_fov))}</span>` : ""}
              ${kindText ? `<span style="font-size:11px;font-weight:500;padding:1px 6px;border-radius:999px;background:#ede9fe;color:#6d28d9;">含变种专属数值${esc(kindText)}</span>` : ""}
            </span>
            <button type="button" style="font-size:11px;padding:1px 7px;${grpModCount ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${grpModCount ? "" : "disabled"} title="一键恢复此变种/瞄具槽位的全部参数" onclick="event.stopPropagation();event.preventDefault();resetTunerVariantSlot(${esc(JSON.stringify(d.asset))}, ${si}, ${vi})">${grpModCount ? `↺ 恢复本组 (${grpModCount})` : "↺ 恢复本组"}</button>
          </summary>
          <div class="tuner-children ${isVariantBound ? "tuner-children-variant" : "tuner-children-optic"}">
            ${adsHtml ? `<div class="tuner-sub-group"><div style="font-size:11.5px;font-weight:700;color:#0369a1;margin-bottom:4px;">🔭 瞄具视角 · 开镜 (ADS)</div><div class="tuner-sub-indent">${adsHtml}</div></div>` : ""}
            ${hipHtml ? `<details class="tuner-fold tuner-sub-group" data-tuner-detail="hip_${si}" ${(pq || openMap[`hip_${si}`]) ? "open" : ""}><summary style="cursor:pointer;font-size:11.5px;font-weight:600;color:#475569;display:flex;align-items:center;gap:4px;"><span class="tuner-caret">▸</span><span>腰射 (Hip) 晃动与偏移（点击展开）</span></summary><div class="tuner-sub-indent" style="margin-top:4px;">${hipHtml}</div></details>` : ""}
            ${varRowsHtml ? `<div class="tuner-sub-group" style="margin-top:8px;"><div style="font-size:11.5px;font-weight:700;color:#6d28d9;margin-bottom:4px;">🧩 变种专属覆写（仅此变种生效）</div><div class="tuner-sub-indent">${varRowsHtml}</div></div>` : ""}
          </div>
        </details>`;
      if (isVariantBound) variantCards.push(cardHtml);
      else sharedOpticCards.push(cardHtml);
    });

    // Remaining variant modifiers that have no matching optic slot (e.g. nopackage default state / standalone modifiers)
    varMods.forEach((vg, vi) => {
      if (usedVarIdx.has(vi)) return;
      const vflds = (vg.fields || []).filter(f => _matchField(f, vg.variant_label || ""));
      if (pq && !vflds.length) return;
      const vgModCount = (vg.fields || []).filter(f => (_getTunerPendingVal(d.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value) !== f.value).length;
      const isOpen = pq ? true : (Object.prototype.hasOwnProperty.call(openMap, `var_${vi}`) ? openMap[`var_${vi}`] : false);
      const kindText = (vg.modifier_kinds || []).join(" · ");
      variantCards.push(`
        <details class="tuner-fold" data-tuner-detail="var_${vi}" ${isOpen ? "open" : ""} style="border:1px solid ${vgModCount ? "#c4b5fd" : "#e2e8f0"};border-radius:7px;padding:7px 10px;margin-top:6px;background:#faf5ff;">
          <summary style="cursor:pointer;font-size:12.5px;font-weight:600;color:#4c1d95;display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">
              <span class="tuner-caret">▸</span>
              <span>${esc(vg.variant_label)}</span>
              ${kindText ? `<span class="muted" style="font-weight:400;margin-left:4px;font-size:11.5px;">${esc(kindText)}</span>` : ""}
            </span>
            <button type="button" style="font-size:11px;padding:1px 7px;${vgModCount ? "color:#6d28d9;border-color:#c4b5fd;background:#ede9fe;" : "opacity:0.45;"}" ${vgModCount ? "" : "disabled"} title="一键恢复此变种的全部专属参数" onclick="event.stopPropagation();event.preventDefault();resetTunerVariant(${esc(JSON.stringify(d.asset))}, ${vi})">${vgModCount ? `↺ 恢复本组 (${vgModCount})` : "↺ 恢复本组"}</button>
          </summary>
          <div class="tuner-children tuner-children-variant"><div class="tuner-sub-group" style="margin-top:0;">${_renderVarModRows(vflds)}</div></div>
        </details>`);
    });

    if (variantCards.length) {
      basicMatchCards += variantCards.length;
      html += `<div style="background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;margin-bottom:10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
          <div style="font-size:13px;font-weight:700;color:#6d28d9;">🧩 变种专属 <span class="muted" style="font-weight:400;font-size:11.5px;">（共 ${variantCards.length} 组 · 仅影响对应变种/自带倍镜，点击展开）</span></div>
          ${(variantCards.length + sharedOpticCards.length) > 1 ? `<div style="display:flex;gap:5px;">
            <button type="button" style="font-size:11px;padding:2px 7px;" onclick="toggleAllTunerSlots(true)">展开全部</button>
            <button type="button" style="font-size:11px;padding:2px 7px;" onclick="toggleAllTunerSlots(false)">折叠全部</button>
          </div>` : ""}
        </div>${variantCards.join("")}</div>`;
    }

    if (sharedOpticCards.length) {
      basicMatchCards += sharedOpticCards.length;
      html += `<div style="background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;margin-bottom:10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
          <div style="font-size:13px;font-weight:700;color:#0c4a6e;">🔭 通用可选瞄具 <span class="muted" style="font-weight:400;font-size:11.5px;">（共 ${sharedOpticCards.length} 个 · 跨变种共用同一份参数，改一处所有装配此镜的变种同步生效）</span></div>
        </div>${sharedOpticCards.join("")}</div>`;
    }
  }

  // 2. Curated Recommended Fields (Shared across variants unless overridden above)
  if (Array.isArray(d.recommended_fields) && d.recommended_fields.length) {
    const rflds = d.recommended_fields.filter(f => _matchField(f));
    if (!pq || rflds.length) {
    basicMatchCards += rflds.length;
    const recModCount = d.recommended_fields.filter(f => (_getTunerPendingVal(d.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value) !== f.value).length;
    const isRecOpen = pq ? true : (Object.prototype.hasOwnProperty.call(openMap, "sec_rec") ? openMap["sec_rec"] : false);
    const sharedPrefix = (isWeapon && (opticSlots.length || varMods.length))
      ? "全变种共用 · "
      : (isGadget ? "配备 · " : (d.category === "maps_vehicles" ? "载具/地图 · " : ""));
    html += `<details class="tuner-fold" data-tuner-detail="sec_rec" ${isRecOpen ? "open" : ""} style="background:#fff;border:1px solid ${recModCount ? "#93c5fd" : "#e2e8f0"};border-radius:8px;padding:10px 12px;margin-bottom:10px;">
      <summary style="cursor:pointer;font-size:13px;font-weight:700;color:#0f172a;display:flex;align-items:center;justify-content:space-between;gap:8px;">
        <span style="display:flex;align-items:center;gap:4px;"><span class="tuner-caret">▸</span><span>⚙️ ${sharedPrefix}常用核心参数</span><span class="muted" style="font-weight:400;font-size:11.5px;">（共 ${rflds.length} 项，点击展开）</span></span>
        ${recModCount ? `<span style="font-size:11px;padding:1px 7px;border-radius:999px;background:#dbeafe;color:#1d4ed8;">已改 ${recModCount}</span>` : ""}
      </summary><div class="tuner-children"><div class="tuner-param-grid">`;
    html += rflds.map(f => {
      const curVal = _getTunerPendingVal(d.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value;
      const isMod = curVal !== f.value;
      const presetBtns = (f.presets || []).map(pr => {
        const act = Number(curVal) === Number(pr.value) ? "active" : "";
        return `<button type="button" class="dec-pill ${act}" style="padding:2px 7px;font-size:11px;" onclick="setTunerFieldPatch(${esc(JSON.stringify(d.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, ${JSON.stringify(String(pr.value))}, ${JSON.stringify(f.value)}, true)">${esc(pr.label)}</button>`;
      }).join("");
      return `
        <div class="tuner-param-row${_modRowClass(f)}">
          <div style="min-width:170px;flex:1;">
            <div style="font-size:12.5px;font-weight:600;color:#0f172a;cursor:pointer;" title="点击展开/隐藏底层参数名" onclick="const c=this.querySelector('.tuner-raw-key');if(c)c.classList.toggle('hidden');">
              ${esc(_pickFieldTitle(f) || f.field_path)}${_renderModDiffBadge(f)}${f.inst_tag ? `<span style="font-size:10.5px;font-weight:500;padding:1px 6px;border-radius:999px;background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;margin-left:6px;">${esc(f.inst_tag)}</span>` : ""}
              <span class="tuner-raw-key hidden" style="margin-left:6px;"><code style="font-size:10.5px;font-weight:400;color:#64748b;">[${f.inst_idx}] ${esc(f.field_path)}</code></span>
            </div>
            ${_pickFieldDesc(f) ? `<div class="muted" style="font-size:11.5px;margin-top:2px;">${esc(_pickFieldDesc(f))}</div>` : ""}
          </div>
          <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
            ${presetBtns}
            <input type="text" value="${esc(String(curVal ?? ""))}" style="width:86px;font-size:12px;padding:3px 6px;${_modInputStyle(f, isMod)}" oninput="setTunerFieldPatch(${esc(JSON.stringify(d.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${JSON.stringify(f.value)}, false); _syncTunerRowDirty(this, ${JSON.stringify(f.value)});" />
            <button type="button" class="tuner-row-reset-btn" style="font-size:11px;padding:2px 7px;${isMod ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${isMod ? "" : "disabled"} title="一键恢复默认：${esc(String(f.value ?? ""))}" onclick="setTunerFieldPatch(${esc(JSON.stringify(d.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${JSON.stringify(f.value)}, true)">↺ 恢复</button>
          </div>
        </div>`;
    }).join("");
    html += `</div></div></details>`;
    }
  }

  // 2.5 Folded Companion Sub-Assets (GunSway Recoil/Dispersion & Aux modifiers)
  const basicComps = compGroups.filter(cg => (Array.isArray(cg.recommended_fields) && cg.recommended_fields.length) || (Array.isArray(cg.sway_variant_mods) && cg.sway_variant_mods.length));
  if (basicComps.length) {
    basicComps.forEach((cg, ci) => {
      const cflds = (cg.recommended_fields || []).filter(f => _matchField(f, `${cg.label || ""} ${cg.asset || ""} 后座 后坐 扩散 散射 recoil dispersion sway`));
      const swayMods = Array.isArray(cg.sway_variant_mods) ? cg.sway_variant_mods : [];
      let swayModHtml = "";
      let swayModMatched = 0;
      let swayModDirtyTotal = 0;
      if (swayMods.length) {
        const vBlocks = [];
        swayMods.forEach((vg, vi) => {
          const tCards = [];
          (vg.templates || []).forEach((tm, ti) => {
            const extraStr = `${vg.variant_label || ""} ${tm.label || ""} ${tm.asset || ""} 变种 倍率 握把 制退器 原厂 壕沟 扫荡 冲锋 后座 扩散`;
            const tflds = (tm.fields || []).filter(f => _matchField(f, extraStr));
            if (pq && !tflds.length) return;
            swayModMatched += tflds.length;
            const tmDirty = (tunerPendingPatches[tm.asset] || []).length;
            swayModDirtyTotal += tmDirty;
            const tmKey = `gsmod_${ci}_${vi}_${ti}`;
            const isTmOpen = pq ? true : (Object.prototype.hasOwnProperty.call(openMap, tmKey) ? openMap[tmKey] : false);
            const warnBadge = `<span style="font-size:10.5px;padding:1px 6px;border-radius:999px;background:#ecfdf5;color:#047857;border:1px solid #6ee7b7;" title="全库反查确认：仅当前这一把武器引用此修正文件，可放心单独调整">✅ 仅本枪独用</span>`;
            const tmRows = tflds.map(f => {
              const curVal = _getTunerPendingVal(tm.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value;
              const isMod = curVal !== f.value;
              return `
                <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;padding:6px 0;border-top:1px solid #f1f5f9;flex-wrap:wrap;">
                  <div style="min-width:210px;flex:1;">
                    <div style="font-size:12px;font-weight:600;color:#0f172a;cursor:pointer;" title="点击展开/隐藏底层参数名" onclick="const c=this.querySelector('.tuner-raw-key');if(c)c.classList.toggle('hidden');">
                      ${esc(_pickFieldTitle(f) || f.field_path)}${_renderModDiffBadge(f)}${f.inst_tag ? `<span style="font-size:10.5px;font-weight:500;padding:1px 6px;border-radius:999px;background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;margin-left:6px;">${esc(f.inst_tag)}</span>` : ""}
                      <span class="tuner-raw-key hidden" style="margin-left:6px;"><code style="font-size:10px;font-weight:400;color:#64748b;">${esc(tm.asset)} :: ${esc(f.field_path)}</code></span>
                    </div>
                    ${_pickFieldDesc(f) ? `<div class="muted" style="font-size:11px;margin-top:2px;">${esc(_pickFieldDesc(f))}</div>` : ""}
                  </div>
                  <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
                    <input type="text" value="${esc(String(curVal ?? ""))}" style="width:86px;font-size:12px;padding:3px 6px;${isMod ? "border-color:#d97706;background:#fffbeb;" : ""}" oninput="setTunerFieldPatch(${esc(JSON.stringify(tm.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${JSON.stringify(f.value)}, false); _syncTunerRowDirty(this, ${JSON.stringify(f.value)});" />
                    <button type="button" class="tuner-row-reset-btn" style="font-size:11px;padding:2px 7px;${isMod ? "color:#b45309;border-color:#fcd34d;background:#fffbeb;" : "opacity:0.45;"}" ${isMod ? "" : "disabled"} title="一键恢复默认：${esc(String(f.value ?? ""))}" onclick="setTunerFieldPatch(${esc(JSON.stringify(tm.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${JSON.stringify(f.value)}, true)">↺ 恢复</button>
                  </div>
                </div>`;
            }).join("");
            tCards.push(`
              <details class="tuner-fold" data-tuner-detail="${tmKey}" ${isTmOpen ? "open" : ""} style="border:1px solid ${tmDirty ? "#f59e0b" : "#e2e8f0"};border-radius:6px;padding:6px 10px;margin-top:6px;background:${tm.is_global_shared ? "#fffdf5" : "#f8fafc"};">
                <summary style="cursor:pointer;font-size:12px;font-weight:600;color:#334155;display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;">
                  <span style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span class="tuner-caret">▸</span>
                    <span style="padding:1px 6px;border-radius:4px;background:#ede9fe;color:#6d28d9;font-size:11px;">${esc(vg.variant_label)}</span>
                    <span>${esc(tm.label)}</span>
                    ${warnBadge}
                  </span>
                  <button type="button" style="font-size:11px;padding:1px 7px;${tmDirty ? "color:#b45309;border-color:#fcd34d;background:#fffbeb;" : "opacity:0.45;"}" ${tmDirty ? "" : "disabled"} onclick="event.stopPropagation();event.preventDefault();resetTunerCompanionGroup(${esc(JSON.stringify(tm.asset))})">${tmDirty ? `↺ 恢复此模板 (${tmDirty})` : "↺ 恢复此模板"}</button>
                </summary>
                <div class="tuner-children" style="margin-top:4px;">${tmRows}</div>
              </details>`);
          });
          if (tCards.length) vBlocks.push(tCards.join(""));
        });
        if (vBlocks.length) {
          swayModHtml = `
            <div style="margin:6px 0 10px 0;padding:8px 10px;border-radius:7px;background:#f8fafc;border:1px dashed #cbd5e1;">
              <div style="font-size:12px;font-weight:700;color:#047857;margin-bottom:4px;">🔀 本枪独享的变种手感修正 <span class="muted" style="font-weight:400;font-size:11px;">（已自动排除跨枪共用模板，以下修正仅当前武器独用，可放心单独调整）</span></div>
              ${vBlocks.join("")}
            </div>`;
        }
      }
      if (pq && !cflds.length && !swayModMatched) return;
      basicMatchCards += cflds.length + swayModMatched;
      const cgModCount = (tunerPendingPatches[cg.asset] || []).length + swayModDirtyTotal;
      const cgModDiffCount = Number(cg.mod_diff_count || 0) || (cg.recommended_fields || []).filter(f => f.mod_changed).length;
      const isCgOpen = (pq || onlyModDiff)
        ? true
        : (Object.prototype.hasOwnProperty.call(openMap, `comp_${ci}`) ? openMap[`comp_${ci}`] : (cgModDiffCount > 0));
      const isGunsway = cg.kind === "gunsway";
      const isBullet = cg.kind === "bullet";
      const isVehWeapon = cg.kind === "veh_weapon";
      const isVehConfig = cg.kind === "veh_config";
      const _gsLeaf = (cg.asset || "").split("/").pop().toLowerCase();
      let _gsTag = "";
      if (isGunsway) {
        if (/_slug(?:$|_)/.test(_gsLeaf)) _gsTag = " · 独头弹";
        else if (/_bipod(?:$|_)/.test(_gsLeaf)) _gsTag = " · 脚架";
        else if (/_trench(?:$|_)/.test(_gsLeaf)) _gsTag = " · 壕沟";
        else if (/_storm(?:$|_)/.test(_gsLeaf)) _gsTag = " · 冲锋";
        else if (/_optical(?:$|_)/.test(_gsLeaf)) _gsTag = " · 光学";
        else if (/_factory(?:$|_)/.test(_gsLeaf)) _gsTag = " · 原厂";
        else if (/_sniper(?:$|_)/.test(_gsLeaf)) _gsTag = " · 狙击手";
        else if (/_carbine(?:$|_)/.test(_gsLeaf)) _gsTag = " · 卡宾";
        else if (/_sweeper(?:$|_)/.test(_gsLeaf)) _gsTag = " · 扫荡";
        else if (/_hunter(?:$|_)/.test(_gsLeaf)) _gsTag = " · 猎人";
        else if (/_backbored(?:$|_)/.test(_gsLeaf)) _gsTag = " · 扩膛";
        else if (/_experimental(?:$|_)/.test(_gsLeaf)) _gsTag = " · 实验";
      }
      const bulletTitle = isGadget ? "📦 投掷物 / 实体参数" : (d.category === "maps_vehicles" ? "💣 弹药 / 炸弹与爆炸" : "🔫 弹药与弹道");
      const cgTitle = isGunsway
        ? `🎯 后座与扩散${_gsTag}`
        : (isVehWeapon ? "🔫 车载武器与开火" : (isBullet ? bulletTitle : (isVehConfig ? "⚙️ 气动 / 挂载与变体" : "🧩 附属子项参数")));
      const leafName = (cg.asset || "").split("/").pop();
      const sharedBy = Array.isArray(cg.shared_by) ? cg.shared_by : [];
      const isSharedComp = sharedBy.length > 1;
      const sharedUnit = d.category === "maps_vehicles" ? "载具" : "枪";
      const sharedNoun = d.category === "maps_vehicles" ? "辆载具" : "把武器";
      const sharedPill = isSharedComp
        ? `<span style="font-size:10.5px;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;" title="被 ${sharedBy.length} ${sharedNoun}共用：${esc(sharedBy.join("、"))}">⚠ 共用 (${sharedBy.length}${sharedUnit})</span>`
        : "";
      const sharedBannerHtml = isSharedComp
        ? `<div class="tuner-shared-banner">⚠️ <strong>共用资源提醒</strong>：此附属文件同时被 <strong>${sharedBy.length}</strong> ${sharedNoun}引用（${esc(sharedBy.slice(0, 8).join("、"))}${sharedBy.length > 8 ? ` 等共 ${sharedBy.length} 项` : ""}），调整此处参数会同步影响上述资产。</div>`
        : "";
      const cgRows = `<div class="tuner-param-grid">` + cflds.map(f => {
        const curVal = _getTunerPendingVal(cg.asset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value;
        const isMod = curVal !== f.value;
        const presetBtns = (f.presets || []).map(pr => {
          const act = Number(curVal) === Number(pr.value) ? "active" : "";
          return `<button type="button" class="dec-pill ${act}" style="padding:2px 7px;font-size:11px;" onclick="setTunerFieldPatch(${esc(JSON.stringify(cg.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, ${JSON.stringify(String(pr.value))}, ${JSON.stringify(f.value)}, true)">${esc(pr.label)}</button>`;
        }).join("");
        return `
          <div class="tuner-param-row${_modRowClass(f)}">
            <div style="min-width:170px;flex:1;">
              <div style="font-size:12.5px;font-weight:600;color:#0f172a;cursor:pointer;" title="点击展开/隐藏底层参数名" onclick="const c=this.querySelector('.tuner-raw-key');if(c)c.classList.toggle('hidden');">
                ${esc(_pickFieldTitle(f) || f.field_path)}${_renderModDiffBadge(f)}${f.inst_tag ? `<span style="font-size:10.5px;font-weight:500;padding:1px 6px;border-radius:999px;background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;margin-left:6px;">${esc(f.inst_tag)}</span>` : ""}
                <span class="tuner-raw-key hidden" style="margin-left:6px;"><code style="font-size:10.5px;font-weight:400;color:#64748b;">[${f.inst_idx}] ${esc(f.field_path)}</code></span>
              </div>
              ${_pickFieldDesc(f) ? `<div class="muted" style="font-size:11.5px;margin-top:2px;">${esc(_pickFieldDesc(f))}</div>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
              ${presetBtns}
              <input type="text" value="${esc(String(curVal ?? ""))}" style="width:86px;font-size:12px;padding:3px 6px;${_modInputStyle(f, isMod)}" oninput="setTunerFieldPatch(${esc(JSON.stringify(cg.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${JSON.stringify(f.value)}, false); _syncTunerRowDirty(this, ${JSON.stringify(f.value)});" />
              <button type="button" class="tuner-row-reset-btn" style="font-size:11px;padding:2px 7px;${isMod ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${isMod ? "" : "disabled"} title="一键恢复默认：${esc(String(f.value ?? ""))}" onclick="setTunerFieldPatch(${esc(JSON.stringify(cg.asset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${JSON.stringify(f.value)}, true)">↺ 恢复</button>
            </div>
          </div>`;
      }).join("") + `</div>`;
      const cgBasicDiffCount = (cg.recommended_fields || []).filter(f => f.mod_changed).length;
      const cgAdvOnlyDiffCount = Math.max(0, cgModDiffCount - cgBasicDiffCount);
      const cgDiffPill = cgModDiffCount > 0
        ? (cgAdvOnlyDiffCount > 0
          ? `<span style="font-size:10.5px;font-weight:600;padding:1px 7px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #f59e0b;cursor:pointer;" title="点击切到高级参数查看全部 Mod 改动" onclick="event.stopPropagation();event.preventDefault();jumpToTunerAdvModDiff();">${globalItemLang === "en" ? `Mod diff ${cgModDiffCount} (+${cgAdvOnlyDiffCount} adv)` : `Mod 改/增 ${cgModDiffCount} 项（含高级 ${cgAdvOnlyDiffCount} 项 ↗）`}</span>`
          : `<span style="font-size:10.5px;font-weight:600;padding:1px 7px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #f59e0b;">${globalItemLang === "en" ? `Mod diff (${cgModDiffCount})` : `Mod 改/增 ${cgModDiffCount} 项`}</span>`)
        : "";
      html += `
        <details class="tuner-fold" data-tuner-detail="comp_${ci}" ${isCgOpen ? "open" : ""} style="background:#fff;border:1px solid ${cgModCount ? "#93c5fd" : (cgModDiffCount > 0 ? "#f59e0b" : (isSharedComp ? "#fcd34d" : "#e2e8f0"))};border-radius:8px;padding:10px 12px;margin-bottom:10px;">
          <summary style="cursor:pointer;font-size:13px;font-weight:700;color:${isGunsway ? "#0f766e" : "#334155"};display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
              <span class="tuner-caret">▸</span>
              <span>${cgTitle}</span>
              ${cgDiffPill}
              ${sharedPill}
              <span class="muted" style="font-weight:400;font-size:11.5px;">(${esc(leafName)} · 共 ${cflds.length} 项${swayMods.length ? ` + ${swayMods.length} 组变种倍率` : ""}，点击展开)</span>
            </span>
            <button type="button" style="font-size:11px;padding:1px 7px;${(tunerPendingPatches[cg.asset] || []).length ? "color:#0f766e;border-color:#5eead4;background:#f0fdfa;" : "opacity:0.45;"}" ${(tunerPendingPatches[cg.asset] || []).length ? "" : "disabled"} title="一键恢复此子项的全部参数" onclick="event.stopPropagation();event.preventDefault();resetTunerCompanionGroup(${esc(JSON.stringify(cg.asset))})">${(tunerPendingPatches[cg.asset] || []).length ? `↺ 恢复本组 (${(tunerPendingPatches[cg.asset] || []).length})` : "↺ 恢复本组"}</button>
          </summary>
          <div class="tuner-children">${sharedBannerHtml}${swayModHtml}${cgRows}</div>
        </details>`;
    });
  }

  if (!(d.optic_slots || []).length && !(d.variant_modifiers || []).length && !(d.recommended_fields || []).length && !basicComps.length) {
    html += `<div class="empty-state" style="margin-top:14px;padding:18px 14px;font-size:12.5px;">
      此文件暂无基础体验参数（瞄具晃动 / 变种修饰 / 射速 / 弹药 / 后坐扩散 / 爆炸伤害）。<br/>
      如需查看或修改底层结构数值，请点击右上角切换到 <strong>「高级参数」</strong>。
    </div>`;
  } else if (pq && !basicMatchCards) {
    html += `<div class="empty-state" style="margin-top:14px;padding:18px 14px;font-size:12.5px;">
      基础参数中未找到匹配「<strong>${esc(_tunerPaneSearchQuery)}</strong>」的项目。<br/>
      <button type="button" style="margin-top:8px;font-size:12px;padding:4px 12px;" onclick="setTunerEditorTab(true)">切换到「高级参数」继续搜底层字段 →</button>
    </div>`;
  }
  } else {
  // === ADVANCED TAB: All safe scalar fields ===
  {
    const q = pq;
    html += `
      <div style="background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
          <strong style="font-size:13px;color:#334155;">🔓 高级参数 · 全部底层安全标量字段</strong>
        </div>`;
    const _renderAdvInst = (targetAsset, inst, detailKey, extraSearch = "") => {
      const flds = (inst.fields || []).filter(f => {
        if (onlyModDiff && !f.mod_changed) return false;
        if (!q) return true;
        return (
          f.field_path.toLowerCase().includes(q) ||
          inst.class_name.toLowerCase().includes(q) ||
          (inst.class_zh || "").toLowerCase().includes(q) ||
          (inst.class_zh_tw || "").toLowerCase().includes(q) ||
          (inst.class_en || "").toLowerCase().includes(q) ||
          (inst.class_desc || "").toLowerCase().includes(q) ||
          (inst.class_desc_en || "").toLowerCase().includes(q) ||
          (f.zh || "").toLowerCase().includes(q) ||
          (f.zh_tw || "").toLowerCase().includes(q) ||
          (f.en || "").toLowerCase().includes(q) ||
          (f.desc || "").toLowerCase().includes(q) ||
          (f.desc_en || "").toLowerCase().includes(q) ||
          extraSearch.toLowerCase().includes(q)
        );
      });
      if (!flds.length) return "";
      shownInst++;
      const rows = flds.slice(0, 120).map(f => {
        const curVal = _getTunerPendingVal(targetAsset, f.inst_idx, f.inst_guid, f.field_path) ?? f.value;
        const isMod = curVal !== f.value;
        const bpStyle = f.is_boilerplate ? "opacity:0.72;" : "";
        const fTitle = _pickFieldTitle(f);
        const fDesc = _pickFieldDesc(f);
        return `
          <div class="tuner-adv-row${_modRowClass(f)}" style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;padding:5px 6px;border-top:1px solid #f1f5f9;border-radius:5px;${bpStyle}">
            <div style="font-size:11.5px;min-width:0;flex:1;word-break:break-word;">
              <div>
                ${fTitle ? `<strong style="color:#0f172a;">${esc(fTitle)}</strong> · ` : ""}<code>${esc(f.field_path)}</code> <span class="muted">(${esc(f.type_label)})</span>${_renderModDiffBadge(f)}
              </div>
              ${fDesc ? `<div class="muted" style="font-size:11px;margin-top:2px;line-height:1.35;">${esc(fDesc)}</div>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:4px;flex-shrink:0;">
              <input type="text" value="${esc(String(curVal ?? ""))}" style="width:88px;font-size:11.5px;padding:2px 6px;${_modInputStyle(f, isMod)}" oninput="setTunerFieldPatch(${esc(JSON.stringify(targetAsset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, this.value, ${JSON.stringify(f.value)}, false); _syncTunerRowDirty(this, ${JSON.stringify(f.value)});" />
              <button type="button" class="tuner-row-reset-btn" style="font-size:10.5px;padding:1px 6px;${isMod ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${isMod ? "" : "disabled"} title="一键恢复默认：${esc(String(f.value ?? ""))}" onclick="setTunerFieldPatch(${esc(JSON.stringify(targetAsset))}, ${f.inst_idx}, ${esc(JSON.stringify(f.inst_guid || ""))}, ${esc(JSON.stringify(f.class_name))}, ${esc(JSON.stringify(f.field_path))}, null, ${JSON.stringify(f.value)}, true)">↺ 恢复</button>
            </div>
          </div>`;
      }).join("");
      const cTitleText = _pickClassTitle(inst);
      const cDescText = _pickClassDesc(inst);
      const clsDiffBadge = (inst.mod_diff_count || 0) > 0
        ? `<span style="font-size:10.5px;padding:1px 6px;border-radius:999px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;margin-left:4px;">${globalItemLang === "en" ? `${inst.mod_diff_count} modified` : `Mod 改 ${inst.mod_diff_count} 项`}</span>`
        : "";
      const clsTitle = cTitleText
        ? `<strong>${esc(cTitleText)}</strong> <code style="font-size:11px;color:#64748b;margin-left:4px;">[${inst.inst_idx}] ${esc(inst.class_name)}</code>${clsDiffBadge}`
        : `<strong>[${inst.inst_idx}] ${esc(inst.class_name)}</strong>${clsDiffBadge}`;
      return `
        <details class="tuner-fold" data-tuner-detail="${detailKey}" ${(Object.prototype.hasOwnProperty.call(openMap, detailKey) ? openMap[detailKey] : Boolean(q || onlyModDiff)) ? "open" : ""} style="border:1px solid #e2e8f0;border-radius:6px;padding:6px 8px;margin-bottom:6px;background:#fff;">
          <summary style="cursor:pointer;font-size:12px;display:flex;align-items:center;gap:4px;flex-wrap:wrap;"><span class="tuner-caret">▸</span>${clsTitle} <span class="muted">(${flds.length} 个字段${inst.inst_guid ? " · " + inst.inst_guid.slice(0, 8) : ""})</span></summary>
          <div class="tuner-children">
            ${cDescText ? `<div class="muted" style="font-size:11px;padding:3px 0 6px 0;">${esc(cDescText)}</div>` : ""}
            ${rows}
          </div>
        </details>`;
    };

    let shownInst = 0;
    (d.all_instances || []).forEach(inst => {
      html += _renderAdvInst(d.asset, inst, `inst_${inst.inst_idx}`);
    });
    // Also include folded companion sub-assets (gunsway, ve_dof/ve_isdof, aux) in Advanced Tab
    compGroups.forEach((cg, ci) => {
      const compLeaf = (cg.asset || "").split("/").pop();
      const compBulletTag = isGadget ? "投掷物/实体" : (d.category === "maps_vehicles" ? "弹药/炸弹与爆炸" : "弹药与弹道");
      const compTag = cg.kind === "gunsway"
        ? "后座与扩散"
        : (cg.kind === "veh_weapon" ? "车载武器与开火" : (cg.kind === "bullet" ? compBulletTag : (cg.kind === "veh_config" ? "气动/挂载与变体" : (cg.kind === "visual" ? "景深/视觉附属" : "附属子文件"))));
      const cgModCount = (tunerPendingPatches[cg.asset] || []).length;
      const cgInstHtml = (cg.all_instances || []).map(inst => _renderAdvInst(cg.asset, inst, `adv_comp_${ci}_${inst.inst_idx}`, `${compLeaf} ${compTag}`)).filter(Boolean).join("");
      if (!cgInstHtml) return;
      const gKey = `adv_comp_grp_${ci}`;
      const cgAdvDiff = Number(cg.mod_diff_count || 0);
      html += `
        <details class="tuner-fold" data-tuner-detail="${gKey}" ${(Object.prototype.hasOwnProperty.call(openMap, gKey) ? openMap[gKey] : Boolean(q || onlyModDiff || cgAdvDiff > 0)) ? "open" : ""} style="border:1px solid ${cgModCount ? "#93c5fd" : (cgAdvDiff > 0 ? "#f59e0b" : "#cbd5e1")};border-radius:7px;padding:7px 9px;margin-top:8px;background:#f8fafc;">
          <summary style="cursor:pointer;font-size:12px;font-weight:700;color:#334155;display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="display:flex;align-items:center;gap:5px;"><span class="tuner-caret">▸</span><span>📎 ${esc(compTag)} · ${esc(compLeaf)}</span></span>
            <button type="button" style="font-size:10.5px;padding:1px 6px;${cgModCount ? "color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;" : "opacity:0.45;"}" ${cgModCount ? "" : "disabled"} onclick="event.stopPropagation();event.preventDefault();resetTunerCompanionGroup(${esc(JSON.stringify(cg.asset))})">${cgModCount ? `↺ 恢复 (${cgModCount})` : "↺ 恢复"}</button>
          </summary>
          <div class="tuner-children">${cgInstHtml}</div>
        </details>`;
    });
    if (!shownInst) html += `<div class="muted" style="font-size:12px;">没有匹配的字段。</div>`;
    html += `</div>`;
  }
  }

  pane.setAttribute("data-rendered-asset", d.asset);
  pane.innerHTML = html;
  if (tunerShowRawKeys) {
    pane.querySelectorAll(".tuner-raw-key, .tuner-raw-asset").forEach(el => el.classList.remove("hidden"));
  }
  pane.scrollTop = sameAsset ? prevScrollTop : 0;
}

let _tunerBatchActive = false;
let _tunerBatchMatched = [];
let _tunerBatchChecked = new Set();

function toggleTunerBatchPanel() {
  const p = document.getElementById("tuner_batch_panel");
  if (!p) return;
  p.classList.toggle("hidden");
}

function exitTunerBatchFilter(silent = false) {
  if (!_tunerBatchActive) return;
  _tunerBatchActive = false;
  _tunerBatchMatched = [];
  _tunerBatchChecked = new Set();
  if (!silent) renderTunerAssetList();
}

function onTunerBatchCheckToggle(asset, checked) {
  if (checked) _tunerBatchChecked.add(asset);
  else _tunerBatchChecked.delete(asset);
  const cntEl = document.getElementById("tuner_bf_checked_cnt");
  if (cntEl) cntEl.textContent = String(_tunerBatchChecked.size);
}

function _renderTunerBatchAssetList(box, q = "") {
  const ql = (q || "").trim().toLowerCase();
  const visible = ql
    ? _tunerBatchMatched.filter(it =>
        String(it.label || "").toLowerCase().includes(ql) ||
        String(it.asset || "").toLowerCase().includes(ql) ||
        String(it.source_mod || "").toLowerCase().includes(ql)
      )
    : _tunerBatchMatched;
  const header = `
    <div style="position:sticky;top:0;z-index:2;padding:7px 9px;background:#e0f2fe;border-bottom:1px solid #bae6fd;display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;font-size:11.5px;">
      <span style="font-weight:600;color:#0369a1;">⚡ 筛选结果 ${_tunerBatchMatched.length} 把（已勾 <span id="tuner_bf_checked_cnt">${_tunerBatchChecked.size}</span>）</span>
      <div style="display:flex;gap:4px;align-items:center;">
        <button type="button" style="font-size:11px;padding:1px 6px;" onclick="toggleAllBatchMatches(true)">全选</button>
        <button type="button" style="font-size:11px;padding:1px 6px;" onclick="toggleAllBatchMatches(false)">全不选</button>
        <button type="button" style="font-size:11px;padding:1px 6px;color:#b91c1c;" onclick="exitTunerBatchFilter()">✕ 退出</button>
      </div>
    </div>`;
  if (!visible.length) {
    box.innerHTML = header + `<div class="empty-state" style="margin:12px;">${_tunerBatchMatched.length ? "当前搜索词下没有匹配的筛选武器。" : "没有符合当前筛选条件的武器，请放宽射速或关键词范围。"}</div>`;
    return;
  }
  const compByAsset = new Map();
  ((tunerAssetsData && tunerAssetsData.items) || []).forEach(full => {
    if (full && full.asset) {
      compByAsset.set(String(full.asset).toLowerCase(), (full.companion_assets || []).map(c => c.asset).filter(Boolean));
    }
  });
  box.innerHTML = header + visible.map(it => {
    const act = it.asset === tunerSelectedAsset;
    const chk = _tunerBatchChecked.has(it.asset);
    const compAssets = compByAsset.get(String(it.asset || "").toLowerCase()) || [];
    const pCnt = [it.asset, ...compAssets].reduce((acc, a) => acc + (tunerPendingPatches[a] || []).length, 0);
    const pTag = pCnt ? `<span style="font-size:10px;padding:1px 5px;border-radius:999px;background:#2563eb;color:#fff;margin-left:4px;">${pCnt}改</span>` : "";
    const rofTag = it.max_rof != null ? `<span style="display:inline-block;white-space:nowrap;font-size:10px;padding:0 5px;border-radius:4px;background:#dbeafe;color:#1d4ed8;margin-left:4px;font-weight:600;">${esc(String(it.max_rof))} RPM</span>` : "";
    const srcBadge = it.source === "mod_override"
      ? `<span style="display:inline-block;white-space:nowrap;font-size:10px;padding:0 5px;border-radius:4px;background:#fef3c7;color:#92400e;margin-left:4px;" title="来自 ${esc(it.source_mod)}">Mod覆盖</span>`
      : (it.source === "mod_added"
        ? `<span style="display:inline-block;white-space:nowrap;font-size:10px;padding:0 5px;border-radius:4px;background:#f3e8ff;color:#6b21a8;margin-left:4px;" title="来自 ${esc(it.source_mod)}">Mod新增</span>`
        : `<span style="display:inline-block;white-space:nowrap;font-size:10px;padding:0 5px;border-radius:4px;background:#ecfdf5;color:#065f46;margin-left:4px;">游戏本体</span>`);
    return `
      <div class="tuner-asset-row" data-asset="${esc(it.asset)}" data-companions="${esc(JSON.stringify(compAssets))}" onclick="selectTunerAsset(${esc(JSON.stringify(it.asset))})" title="${esc(it.asset)}"
           style="cursor:pointer;padding:8px 10px;border-bottom:1px solid #eef2f7;display:flex;align-items:flex-start;gap:7px;${act ? "background:#e0f2fe;border-left:3px solid #0284c7;" : ""}">
        <input type="checkbox" class="tuner-bf-chk" value="${esc(it.asset)}" ${chk ? "checked" : ""}
               onclick="event.stopPropagation(); onTunerBatchCheckToggle(${esc(JSON.stringify(it.asset))}, this.checked)"
               style="margin:3px 0 0 0;flex-shrink:0;cursor:pointer;" />
        <div style="min-width:0;flex:1;">
          <div style="font-size:13px;font-weight:600;color:#0f172a;word-break:break-all;">${esc(it.label)}${rofTag}${srcBadge}<span class="tuner-row-pcnt">${pTag}</span></div>
          ${it.source_mod && it.source !== "vanilla" ? `<div class="muted" style="font-size:11px;margin-top:2px;">来源：${esc(it.source_mod)}</div>` : ""}
        </div>
      </div>`;
  }).join("");
}

function applyTunerBatchPreset(kind) {
  const minEl = document.getElementById("tuner_bf_min_rof");
  const maxEl = document.getElementById("tuner_bf_max_rof");
  const srcEl = document.getElementById("tuner_bf_source");
  const kwEl = document.getElementById("tuner_bf_kw");
  if (kind === "high_rof") {
    if (minEl) minEl.value = "600";
    if (maxEl) maxEl.value = "";
    if (srcEl) srcEl.value = "all";
    if (kwEl) kwEl.value = "";
  } else if (kind === "mod_only") {
    if (minEl) minEl.value = "";
    if (maxEl) maxEl.value = "";
    if (srcEl) srcEl.value = "mod";
    if (kwEl) kwEl.value = "";
  } else {
    if (minEl) minEl.value = "";
    if (maxEl) maxEl.value = "";
    if (srcEl) srcEl.value = "all";
    if (kwEl) kwEl.value = "";
  }
  runTunerBatchFilter();
}

function onTunerBatchFieldChange() {
  const sel = document.getElementById("tuner_bp_field");
  const customEl = document.getElementById("tuner_bp_custom_field");
  const valEl = document.getElementById("tuner_bp_val");
  const opEl = document.getElementById("tuner_bp_op");
  if (!sel) return;
  const v = sel.value;
  if (customEl) customEl.classList.toggle("hidden", v !== "__custom__");
  const defaults = {
    "AnimationSettings.ShakeAmount": { op: "set", val: "0.5" },
    "AnimationSettings.CenterofShaking": { op: "set", val: "0" },
    "FireLogic.RateOfFire": { op: "mul", val: "1.2" },
    "Ammo.MagazineCapacity": { op: "mul", val: "1.5" },
    "Ammo.NumberOfMagazines": { op: "set", val: "6" },
    "OverHeat.HeatPerBullet": { op: "set", val: "0" },
    "OverHeat.HeatDropPerSecond": { op: "mul", val: "2" },
    "Shot.InitialSpeed.z": { op: "mul", val: "1.2" },
  };
  if (defaults[v]) {
    if (opEl) opEl.value = defaults[v].op;
    if (valEl) valEl.value = defaults[v].val;
  }
}

function toggleAllBatchMatches(checked) {
  if (checked) {
    _tunerBatchMatched.forEach(it => _tunerBatchChecked.add(it.asset));
  } else {
    _tunerBatchChecked.clear();
  }
  document.querySelectorAll(".tuner-bf-chk").forEach(el => { el.checked = !!checked; });
  const cntEl = document.getElementById("tuner_bf_checked_cnt");
  if (cntEl) cntEl.textContent = String(_tunerBatchChecked.size);
}

async function runTunerBatchFilter() {
  if (!tunerAssetsData) {
    alert("请先点击「加载可调资产（本体 + Mod）」完成扫描。");
    return;
  }
  const btn = document.getElementById("btn_tuner_bf_run");
  const msgEl = document.getElementById("tuner_bp_msg");
  const includeBase = !!document.getElementById("tuner_include_base")?.checked;
  const baseDir = (document.getElementById("base_dir")?.value || "").trim();
  const modPaths = _collectTunerModPaths();
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/tuner/batch_filter", "POST", {
      base_dir: includeBase ? baseDir : "",
      mod_paths: modPaths,
      min_rof: (document.getElementById("tuner_bf_min_rof")?.value || "").trim(),
      max_rof: (document.getElementById("tuner_bf_max_rof")?.value || "").trim(),
      source: document.getElementById("tuner_bf_source")?.value || "all",
      keyword: (document.getElementById("tuner_bf_kw")?.value || "").trim(),
      lang: globalItemLang || "zh_cn",
    });
    if (res.cache_empty) {
      alert("服务端缓存已刷新，请重新点击「加载可调资产（本体 + Mod）」。");
      return;
    }
    _tunerBatchMatched = res.items || [];
    _tunerBatchChecked = new Set(_tunerBatchMatched.map(it => it.asset));
    _tunerBatchActive = true;
    tunerCategory = "weapons";
    ["weapons", "gadgets", "maps_vehicles", "all"].forEach(c => {
      const el = document.getElementById("tuner_cat_" + c);
      if (el) el.classList.toggle("active", c === "weapons");
    });
    const searchEl = document.getElementById("tuner_asset_search");
    if (searchEl) searchEl.value = "";
    renderTunerAssetList();
    if (msgEl) msgEl.textContent = `已在左侧列出 ${_tunerBatchMatched.length} 把符合条件的武器（默认全选，可直接勾选/点选调参）`;
  } catch (e) {
    alert("批量筛选失败：" + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function runTunerBatchApplyParam() {
  const checked = Array.from(_tunerBatchChecked);
  if (!checked.length) {
    alert("请先点击「🔍 一键筛选到左侧列表」并确保至少勾选 1 把武器。");
    return;
  }
  const selVal = document.getElementById("tuner_bp_field")?.value || "";
  const fieldPath = selVal === "__custom__"
    ? (document.getElementById("tuner_bp_custom_field")?.value || "").trim()
    : selVal;
  if (!fieldPath) { alert("请输入要批量修改的字段路径。"); return; }
  const op = document.getElementById("tuner_bp_op")?.value || "set";
  const rawVal = (document.getElementById("tuner_bp_val")?.value || "").trim();
  if (rawVal === "" || isNaN(Number(rawVal))) { alert("请输入有效的目标数值。"); return; }
  const btn = document.getElementById("btn_tuner_bp_apply");
  const msgEl = document.getElementById("tuner_bp_msg");
  const includeBase = !!document.getElementById("tuner_include_base")?.checked;
  const baseDir = (document.getElementById("base_dir")?.value || "").trim();
  const modPaths = _collectTunerModPaths();
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/tuner/batch_apply_param", "POST", {
      assets: checked,
      base_dir: includeBase ? baseDir : "",
      mod_paths: modPaths,
      field_path: fieldPath,
      op,
      value: Number(rawVal),
      only_ads: true,
    });
    if (!res.field_count) {
      if (msgEl) msgEl.textContent = "所选武器中没有需要变更的匹配字段（或已是目标值）。";
      return;
    }
    Object.entries(res.asset_patches || {}).forEach(([asset, plist]) => {
      if (!Array.isArray(tunerPendingPatches[asset])) tunerPendingPatches[asset] = [];
      plist.forEach(p => {
        const idx = tunerPendingPatches[asset].findIndex(x => x.field_path === p.field_path && ((p.inst_guid && x.inst_guid === p.inst_guid) || (!p.inst_guid && x.inst_idx === p.inst_idx)));
        if (idx >= 0) tunerPendingPatches[asset][idx] = p;
        else tunerPendingPatches[asset].push(p);
      });
    });
    updateTunerPendingSummary();
    _syncTunerAssetListState();
    if (tunerCurrentInspect) renderTunerEditorPane(false);
    if (msgEl) msgEl.innerHTML = `<strong style="color:#059669;">✅ 已批量修改 ${res.weapon_count} 把武器共 ${res.field_count} 处参数（可随时点「全局一键恢复」撤销）</strong>`;
  } catch (e) {
    alert("批量修改参数失败：" + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function runTunerBatchShake() {
  const mp = (document.getElementById("tuner_mod_path")?.value || "").trim();
  if (!mp) { alert("请先选择 .fbmod 文件。"); return; }
  try {
    const res = await api("/api/tuner/batch_shake", "POST", { mod_path: mp, rof_threshold: 600, target_shake: 0.5 });
    if (!res.field_count) {
      alert("扫描完成：本包内没有需要压低晃动的高射速武器（≥600 RPM 且 ShakeAmount > 0.5）。");
      return;
    }
    const listStr = (res.summary || []).map(s => `• ${s.label} (${s.max_rof} RPM，${s.slot_count} 个槽位)`).join("\n");
    if (!confirm(`检测到 ${res.weapon_count} 把高射速武器共 ${res.field_count} 处开镜晃动 > 0.5：\n\n${listStr}\n\n是否加入待保存列表（将 ShakeAmount 统一压至 0.5）？`)) return;
    Object.entries(res.asset_patches || {}).forEach(([asset, plist]) => {
      if (!Array.isArray(tunerPendingPatches[asset])) tunerPendingPatches[asset] = [];
      plist.forEach(p => {
        const idx = tunerPendingPatches[asset].findIndex(x => x.field_path === p.field_path && ((p.inst_guid && x.inst_guid === p.inst_guid) || (!p.inst_guid && x.inst_idx === p.inst_idx)));
        if (idx >= 0) tunerPendingPatches[asset][idx] = p;
        else tunerPendingPatches[asset].push(p);
      });
    });
    updateTunerPendingSummary();
    renderTunerAssetList();
    if (tunerCurrentInspect) renderTunerEditorPane();
  } catch (e) {
    alert("批量防晃扫描失败：" + e.message);
  }
}

async function saveTunerPatches(mode) {
  const assets = Object.keys(tunerPendingPatches).filter(k => (tunerPendingPatches[k] || []).length > 0);
  if (!assets.length) { alert("当前没有任何待保存的参数修改。"); return; }
  const mp = (document.getElementById("tuner_mod_path")?.value || "").trim();
  const includeBase = !!document.getElementById("tuner_include_base")?.checked;
  const baseDir = (document.getElementById("base_dir")?.value || "").trim();
  const modPaths = _collectTunerModPaths();
  const box = document.getElementById("tuner_result_box");

  if (mode === "inplace") {
    if (!mp) { alert("原位写回需要先在上方指定单个 .fbmod 文件；若修改了游戏本体或多 Mod，请点「导出独立微调包 (.fbmod)」。"); return; }
    if (box) box.innerHTML = `<div class="muted" style="font-size:12px;">正在无损写回 ${esc(mp)}…</div>`;
    try {
      const res = await api("/api/tuner/apply", "POST", {
        mode: "inplace",
        mod_path: mp,
        output_path: mp,
        asset_patches: tunerPendingPatches,
        make_backup: true,
      });
      if (box) {
        box.innerHTML = `<div style="padding:8px 10px;border-radius:7px;background:#ecfdf5;border:1px solid #6ee7b7;color:#065f46;font-size:12px;">
          ✅ 原位写回成功！共无损修改 <strong>${res.applied_fields}</strong> 处参数（涉及 ${(res.patched_assets || []).length} 个资产），输出：<code>${esc(res.output_path)}</code>
          ${res.backup_path ? `<div style="margin-top:2px;">已自动备份原文件：<code>${esc(res.backup_path)}</code></div>` : ""}
        </div>`;
      }
      tunerPendingPatches = {};
      updateTunerPendingSummary();
      if (tunerSelectedAsset) selectTunerAsset(tunerSelectedAsset);
    } catch (e) {
      if (box) box.innerHTML = `<div style="padding:8px 10px;border-radius:7px;background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;font-size:12px;">❌ 写回失败：${esc(e.message)}</div>`;
    }
    return;
  }

  // Export standalone lightweight .fbmod (supports Game Base + Any Selected Mods!)
  const dirEl = document.getElementById("tuner_export_dir");
  const nameEl = document.getElementById("tuner_export_name");
  let exportDir = (dirEl?.value || document.getElementById("out_dir")?.value || document.getElementById("mods_dir")?.value || "").trim();
  if (!exportDir) {
    alert("请先在下方「导出目录」选择保存文件夹（可点「浏览」或「用 Mod 目录」）。");
    if (dirEl) dirEl.focus();
    return;
  }
  let fileName = (nameEl?.value || "BF1_ParamTune.fbmod").trim().replace(/[\\/:*?"<>|]+/g, "_");
  if (!fileName) fileName = "BF1_ParamTune.fbmod";
  if (!fileName.toLowerCase().endsWith(".fbmod")) fileName += ".fbmod";
  const outPath = `${exportDir.replace(/[\\/]+$/, "")}\\${fileName}`;
  if (box) box.innerHTML = `<div class="muted" style="font-size:12px;">正在生成独立微调包 <code>${esc(outPath)}</code>…</div>`;
  try {
    const res = await api("/api/tuner/apply", "POST", {
      mode: "export",
      output_path: outPath,
      base_dir: includeBase ? baseDir : "",
      mod_paths: modPaths,
      asset_patches: tunerPendingPatches,
      mod_title: fileName.replace(/\.fbmod$/i, ""),
    });
    if (box) {
      box.innerHTML = `<div style="padding:8px 10px;border-radius:7px;background:#ecfdf5;border:1px solid #6ee7b7;color:#065f46;font-size:12px;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <span>✅ 独立微调包导出成功！共打包 <strong>${res.applied_fields}</strong> 处修改（${(res.patched_assets || []).length} 个 EBX，仅 ${(res.size / 1024).toFixed(1)} KB）</span>
          <button type="button" style="font-size:11.5px;padding:2px 8px;" onclick="api('/api/open_dir','POST',{path:${esc(JSON.stringify(exportDir))}})">打开所在文件夹</button>
        </div>
        <div style="margin-top:3px;">输出文件：<code>${esc(res.output_path)}</code></div>
        <div style="margin-top:2px;">在 Frosty Mod Manager 中将该包放在原 Mod 之后勾选启用即可生效，不破坏游戏本体。</div>
      </div>`;
    }
    tunerPendingPatches = {};
    updateTunerPendingSummary();
  } catch (e) {
    if (box) box.innerHTML = `<div style="padding:8px 10px;border-radius:7px;background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;font-size:12px;">❌ 导出失败：${esc(e.message)}</div>`;
  }
}

