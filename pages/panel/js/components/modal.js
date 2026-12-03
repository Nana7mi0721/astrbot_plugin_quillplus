/* components/modal.js — 由 index.html 拆分生成（可读性优先，逻辑与拆分前逐行一致） */
import { S } from "../state.js";
import { closeCtxMenu } from "../components/contextmenu.js";
import { closeSelMenus } from "../components/select.js";
import { $, esc } from "../utils.js";

const SCRIM_STACK = Object.freeze([
  "cropScrim", "alertScrim", "textScrim",
  "usageTrendScrim", "usageSettingsScrim", "groupRecentScrim",
  "exportScrim", "astrbotScrim", "scrim",
]);

export { EMPTY_ICON, SCRIM_STACK, autoSizeModalTextareas, closeModal, closeScrim, openModal, openScrim, renderEmptyState };

/* ── D. 模态框 ─────────────────────────────────────────────────────── */







function openScrim(scrim) {
  if (!scrim) return;
  // 焦点归还锚点：仅记录最外层弹层打开前的焦点，避免嵌套弹层互相覆盖
  if (!S._lastFocused) {
    S._lastFocused = document.activeElement;
    S._scrollLockTab = S._lastCfgTab;
  }
  // 锁内容区滚动（HIG：模态期间背景不应滚动）
  const c = $("#content");
  if (c) { S._scrollLockTop = c.scrollTop; c.style.overflow = "hidden"; }
  scrim.classList.remove("is-closing");
  scrim.classList.add("is-open");
  // 焦点移入弹窗：aria-modal 声明了行为就必须实现，否则 Tab 会走到遮罩后面
  const box = scrim.querySelector(".modal, .alert");
  if (box) {
    if (!box.hasAttribute("tabindex")) box.setAttribute("tabindex", "-1");
    // 让当前帧先完成布局，再落焦点，避免 Safari/Chromium 抢回焦点
    requestAnimationFrame(() => {
      if (!scrim.classList.contains("is-open")) return;
      const first = box.querySelector("input:not([type=hidden]):not([disabled]), textarea:not([disabled]), select:not([disabled]), button:not([disabled])");
      (first || box).focus({ preventScroll: true });
    });
  }
}

function closeScrim(scrim) {
  if (!scrim || !scrim.classList.contains("is-open")) return;
  scrim.classList.add("is-closing");
  // 浮层挂在 body 下，模态关闭时其锚点会被销毁，必须一并收起
  closeSelMenus(null);
  closeCtxMenu(true);
  setTimeout(() => {
    scrim.classList.remove("is-open", "is-closing");
    // 仍有多层弹层打开时，不解锁滚动、不归还焦点
    const stillOpen = SCRIM_STACK
      .some(id => { const s = document.getElementById(id); return s && s.classList.contains("is-open"); });
    if (stillOpen) {
      // 关闭上层弹层后，焦点必须回到仍在打开的最上层，否则 activeElement
      // 会停在已隐藏的按钮上，Tab 焦点陷阱随即失效。
      const top = SCRIM_STACK
        .map(id => document.getElementById(id))
        .find(s => s && s.classList.contains("is-open") && !s.classList.contains("is-closing"));
      if (top) {
        const box = top.querySelector(".modal, .alert");
        const candidates = box ? [...box.querySelectorAll(
          "input:not([type=hidden]):not([disabled]), textarea:not([disabled]), " +
          "select:not([disabled]), button:not([disabled]), a[href], " +
          "[tabindex]:not([tabindex='-1'])"
        )].filter(el => el.offsetParent !== null) : [];
        const target = candidates[0] || box;
        if (target) target.focus({ preventScroll: true });
      }
      return;
    }
    const c = $("#content");
    const switchedTab = S._scrollLockTab && S._lastCfgTab !== S._scrollLockTab;
    if (c) {
      c.style.overflow = "";
      if (!switchedTab) c.scrollTop = S._scrollLockTop;
    }
    if (!switchedTab && S._lastFocused && S._lastFocused.isConnected) { try { S._lastFocused.focus({ preventScroll: true }); } catch (_) {} }
    S._lastFocused = null;
    S._scrollLockTab = "";
  }, 180);
}

function openModal() { openScrim($("#scrim")); }

function autoSizeModalTextareas(root) {
  (root || $("#modalBody"))?.querySelectorAll("textarea.field").forEach(ta => {
    ta.style.height = "auto";
    ta.style.height = Math.min(240, Math.max(64, ta.scrollHeight)) + "px";
  });
}

function closeModal() {
  closeScrim($("#scrim"));
  const saveBtn = $("#modalSaveBtn");
  if (saveBtn) {
    saveBtn.hidden = false;
    saveBtn.disabled = false;
    saveBtn.textContent = "保存";
  }
  S._modalState = null;
  S._modalMode = null;
}

/* ── E. 面板状态持久化 ───────────────────────────────────────────── */
/* 面板界面状态持久化已整体移除：配置页卡片折叠与侧栏分组折叠都不再存在，
   面板没有需要跨刷新记住的界面偏好。（localStorage 在面板沙箱内不可用，
   故「无需持久化」意味着这段逻辑可以直接删除，而不是换一种存储。）
   插件侧 /panel/ui_state 接口保留，供旧客户端平滑过渡。 */

/* ── 空状态 ────────────────────────────────────────────────────────── */

const EMPTY_ICON = {
  book: "i-book", worldbook: "i-books", persona: "i-person",
  doc: "i-doc", search: "i-search", memory: "i-brain", archive: "i-archive",
};

function renderEmptyState(iconType, title, description, extraHtml) {
  const icon = EMPTY_ICON[iconType] || EMPTY_ICON.book;
  return `<div class="empty-state">
    <svg class="icon icon--xl" aria-hidden="true"><use href="#${icon}"/></svg>
    <div class="empty-title">${esc(title)}</div>
    <div class="empty-desc">${esc(description)}</div>
    ${extraHtml ? `<div class="empty-extra">${extraHtml}</div>` : ""}
  </div>`;
}
