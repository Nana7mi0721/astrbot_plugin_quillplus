/* 首次使用引导：只在角色卡与世界书都为空时出现，可由用户永久关闭。 */
import { api } from "../api.js";
import { $ } from "../utils.js";

export { dismissQuickStart, initQuickStart };

const DISMISS_KEY = "quill.panel.quickStart.dismissed.v1";
let loading = false;

function _isDismissed() {
  try {
    return localStorage.getItem(DISMISS_KEY) === "1";
  } catch (_) {
    return false;
  }
}

function _hide(card) {
  if (card) card.hidden = true;
}

function dismissQuickStart() {
  _hide($("#quickStartCard"));
  try {
    localStorage.setItem(DISMISS_KEY, "1");
  } catch (_) { /* 沙箱禁用存储时仅关闭本次显示 */ }
}

async function initQuickStart() {
  const card = $("#quickStartCard");
  if (!card || loading || _isDismissed()) return;
  loading = true;
  try {
    const [personas, worldbooks] = await Promise.all([api("/persona/list"), api("/wb/list")]);
    const personaCount = Array.isArray(personas) ? personas.length : 0;
    const wbCount = Array.isArray(worldbooks?.worldbooks) ? worldbooks.worldbooks.length : 0;
    card.hidden = personaCount > 0 || wbCount > 0;
  } catch (_) {
    _hide(card);
  } finally {
    loading = false;
  }
}
