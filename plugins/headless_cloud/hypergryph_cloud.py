"""Hypergryph Cloud Game (《云·终末地》) state machine, QR/SMS/password login, queue & maintenance guard.

Tailored for https://endfield.hypergryph.com/cloud (Welink WebRTC stream + Hypergryph Account SDK):
- Real WebRTC stream detection prioritizing ``#game-video #WelinkGameVideo`` (ignoring ``silent.*.mp4``)
- QR code login extraction & expiry refresh (for Web Console & CloudGameUID)
- Stepwise phone + SMS / password + GeeTest captcha login APIs (aligned with OK-WW / SRA)
- Queue progress tracking, resume-queue confirmation, and timeout/reconnect recovery
- Two-stage (web DOM + in-game OCR) server maintenance detection
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import DEFAULT_MAINTENANCE_KEYWORDS
from plugins.headless_cloud.headless_browser import sanitize_account_tag

logger = logging.getLogger("headless_cloud.hypergryph")

# Strictly user-authenticated lobby markers that never appear on unauthenticated promo/landing pages.
STRONG_LOBBY_AUTH_TEXTS = (
    "通行证UID",
    "退出登录",
    "未开通畅玩卡",
    "正在使用畅玩卡",
    "正在使用体验卡",
    "体验卡生效中",
    "畅玩卡生效中",
    "准备开始游戏",
)

# Official strings extracted from endfield.hypergryph.com/cloud frontend bundle & hg-account-web-sdk.
# IMPORTANT: "开始游戏" is rendered on the UNAUTHENTICATED landing page too, so it MUST NOT be in LOBBY_AUTH_TEXTS!
LOBBY_AUTH_TEXTS = (
    "通行证UID",
    "退出登录",
    "免费时长",
    "付费时长",
    "协议点",
    "畅玩卡",
    "未开通畅玩卡",
    "正在使用畅玩卡",
    "正在使用体验卡",
    "体验卡生效中",
    "畅玩卡生效中",
    "准备开始游戏",
)

LANDING_PAGE_MARKERS = (
    "开始游戏",
    "下载游戏",
    "用户中心",
)

QUEUE_TEXT_MARKERS = (
    "排队中",
    "排队中，预计",
    "正在恢复排队进程",
    "免费时长队列",
    "使用协议点加速排队中",
    "正在使用协议点加速排队",
    "正在使用畅玩卡加速排队",
    "有正在进行中的排队",
    "排队完成，点击进入游戏",
    "模拟排队中",
)

LOGIN_PROMPT_MARKERS = (
    "您的通行证账号登录已失效",
    "登录信息已失效",
    "登录已失效",
    "请重新登录",
    "扫码登录",
    "扫码登录更方便",
    "扫描二维码",
    "扫码成功",
    "请在手机上确认登录",
    "支持 App：",
    "支持 App:",
    "手机号登录",
    "验证码登录",
    "密码登录",
    "获取验证码",
    "发送验证码",
    "请输入手机号",
    "请输入验证码",
    "请输入密码",
    "快速登录",
    "登录其他账号",
    "鹰角网络通行证",
    "登录鹰角",
    "注册/登录",
)

LOGIN_DIALOG_SELECTORS = [
    "[class*='normalLogin']",
    "[class*='scanLogin']",
    "[class*='quickLogin']",
    "[class*='qrcodeImage']",
]

QR_SWITCH_BUTTON_SELECTORS = [
    "[class*='qrcodeBtn']",
    "[class*='scanLoginButton']",
]

QR_REFRESH_SELECTORS = [
    "[class*='scanLogin'] [class*='statusWrapper'][class*='visible']",
    "[class*='scanLogin'] [class*='refreshBtn']",
    "[class*='statusWrapper'][class*='visible']",
]

QR_BACK_BUTTON_SELECTORS = [
    "[class*='normalLogin'] [class*='back']",
    "[class*='layer'] [class*='backBtn']",
    "[class*='layer'] [class*='back__']",
]

CONNECTION_ERROR_MARKERS = (
    "连接服务器超时",
    "服务器连接超时",
    "游戏重连失败，已退出游戏",
    "开始游戏失败，请稍后再试",
    "断开连接",
)

# Cloud session ended / kicked / inactivity / playtime-expired modals rendered on the web
# layer above the (frozen/blurred) game video. Must abort running OK tasks immediately
# instead of letting ensure_main() spin for 600s.
CLOUD_SESSION_ENDED_MARKERS = (
    "您已在其他设备登录云游戏",
    "本次游戏结束",
    "本次游戏已自动结束",
    "由于您长时间未操作",
    "您的游戏时长已用完",
    "本次云游戏已结束",
    "游戏已结束",
    "游戏已断开",
    "已在其他设备登录",
)

# Retryable Hypergryph dispatch / queue / runtime error modals (codes 21002, 21003,
# 22001-22003, 6017/6114/504/-1, 6076/6095-6108, etc.) that require clicking "知道了"
# (which invokes Hypergryph's gameManager.exitGame()) and backing off before retrying.
DATA_PROCESSING_MODAL_MARKERS = (
    "您上次游戏的数据正在火速处理中",
    "上次游戏的数据正在",
)

SESSION_RETRY_MODAL_MARKERS = (
    "您上次游戏的数据正在火速处理中",
    "上次游戏的数据正在",
    "当前节点排队人数过多",
    "测速失败，请稍后再试",
    "排队异常，请稍后再进行排队",
    "当前网络异常，请检查网络连接后重试",
    "排队超时",
    "账号在其他设备开始排队",
    "排队已过号",
    "游戏运行异常，请稍后重试",
    "开始游戏失败",
)

# Rate-limit toast (code 12105): do NOT click "开始游戏", enforce backoff.
RATE_LIMIT_TOAST_MARKERS = (
    "操作太快了，请稍后再试",
)

# New-version modal (code 12107): click "刷新页面" (or reload page).
NEW_VERSION_MODAL_MARKERS = (
    "有新版本，请刷新页面以更新",
)

# In-flight startup loading overlays (mask: true) while Welink init/speed-test/dispatch runs.
# Re-clicking "开始游戏" via DOM .click() while these are active collides with /api/v1/session/dispatch.
INFLIGHT_STARTUP_MARKERS = (
    "正在检测网络环境",
    "正在恢复排队进程",
    "正在分配",
    "正在连接",
    "正在启动",
    "正在进入游戏",
    "游戏启动中",
    "加载中",
)

DEFAULT_START_CLICK_COOLDOWN = 12.0
DEFAULT_POST_QUEUE_START_COOLDOWN = 25.0
DEFAULT_DATA_PROCESSING_BACKOFF = 10.0
DEFAULT_SESSION_RETRY_BACKOFF = 8.0
DEFAULT_RATE_LIMIT_BACKOFF = 10.0
DEFAULT_NEW_VERSION_BACKOFF = 5.0
DEFAULT_CONNECTION_ERROR_BACKOFF = 6.0

_CLICK_TEXT_BUTTON_JS_TEMPLATE = """(labels) => {
    const requireUnobscured = __REQUIRE_UNOBSCURED__;
    const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
    const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
        const r = el.getBoundingClientRect();
        return r.width >= 10 && r.height >= 10;
    };
    const isDisabled = (el) => {
        let cur = el;
        for (let depth = 0; cur && depth < 3; depth++, cur = cur.parentElement) {
            if (cur.disabled === true) return true;
            if (cur.hasAttribute && cur.hasAttribute('disabled')) return true;
            const aria = cur.getAttribute ? String(cur.getAttribute('aria-disabled') || '').toLowerCase() : '';
            if (aria === 'true') return true;
            const cls = String(cur.className || '').toLowerCase();
            if (/(^|[\\s_-])disabled($|[\\s_-])/.test(cls) || cls.includes('is-disabled') || cls.includes('btn-disabled')) return true;
        }
        return false;
    };
    const isUnobscured = (el) => {
        if (!requireUnobscured) return true;
        if (typeof document.elementFromPoint !== 'function') return true;
        const r = el.getBoundingClientRect();
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        if (!Number.isFinite(cx) || !Number.isFinite(cy)) return false;
        const hit = document.elementFromPoint(cx, cy);
        if (!hit) return false;
        if (hit === el) return true;
        if (typeof el.contains === 'function' && el.contains(hit)) return true;
        if (
            hit !== document.body &&
            hit !== document.documentElement &&
            typeof hit.contains === 'function' &&
            hit.contains(el)
        ) {
            return true;
        }
        if (typeof el.closest === 'function') {
            const btn = el.closest('button, [role="button"], a');
            if (btn && (btn === hit || (typeof btn.contains === 'function' && btn.contains(hit)))) {
                return true;
            }
        }
        return false;
    };
    const nodes = Array.from(document.querySelectorAll('button, [role="button"], a, div, span'));
    for (const want of labels) {
        let best = null;
        let bestLen = 1e9;
        for (const el of nodes) {
            if (!isVisible(el) || isDisabled(el)) continue;
            const txt = norm(el.innerText || el.textContent);
            if (!txt || !txt.includes(want)) continue;
            if (txt.length > want.length + 18) continue;
            if (!isUnobscured(el)) continue;
            if (txt.length < bestLen) {
                best = el;
                bestLen = txt.length;
            }
        }
        if (best) {
            const r = best.getBoundingClientRect();
            best.click();
            return { clicked: true, label: want, x: r.left + r.width / 2, y: r.top + r.height / 2 };
        }
    }
    return { clicked: false, label: '' };
}"""


def _build_click_text_button_js(*, require_unobscured: bool = False) -> str:
    return _CLICK_TEXT_BUTTON_JS_TEMPLATE.replace(
        "__REQUIRE_UNOBSCURED__",
        "true" if require_unobscured else "false",
    )

CAPTCHA_SELECTORS = [
    ".geetest_panel .geetest_panel_box",
    ".geetest_popup_box",
    ".geetest_box",
    ".geetest_widget",
    "[class*='geetest_panel']",
    "[class*='geetest']",
    "[class*='captcha']",
    "iframe[src*='geetest']",
    "iframe[src*='captcha']",
]

PHONE_INPUT_SELECTORS = [
    "input[type='tel']",
    "input[placeholder*='手机']",
    "input[placeholder*='电话']",
    "input[placeholder*='账号']",
    "input[name*='phone']",
    "input[name*='mobile']",
]

CODE_INPUT_SELECTORS = [
    "input[placeholder*='验证码']",
    "input[name*='code']",
    "input[name*='sms']",
    "input[maxlength='6']",
    "input[maxlength='4']",
]

PASSWORD_INPUT_SELECTORS = [
    "input[type='password']",
    "input[placeholder*='密码']",
]

AGREE_CHECKBOX_SELECTORS = [
    "[class*='checkboxMultiline']",
    "div[class*='checkbox__']",
    "input[type='checkbox']",
    "[role='checkbox']",
    "[class*='checkbox']",
    "[class*='agree']",
]

AGREEMENT_MODAL_KEYWORDS = (
    "游戏条款与政策",
    "条款与政策",
    "云游戏使用许可",
    "同意以下协议",
    "协议内容有更新",
    "第三方信息共享清单",
    "用户协议",
    "隐私政策",
    "隐私协议",
    "服务协议",
    "协议更新",
    "个人信息保护",
    "儿童隐私",
    "使用条款",
    "许可及服务协议",
    "云游戏服务协议",
    "云游戏用户协议",
    "免责声明",
)

AGREEMENT_ACCEPT_BUTTON_LABELS = (
    "同意并继续",
    "同意并登录",
    "同意并进入",
    "同意以上协议",
    "确认同意",
    "确认并同意",
    "阅读并同意",
    "我已阅读并同意",
    "已阅读并同意",
    "全部同意",
    "同意协议",
    "同意",
    "接受",
    "确认",
    "我知道了",
)

AGREEMENT_REJECT_BUTTON_LABELS = (
    "不同意",
    "拒绝",
    "暂不同意",
    "取消",
    "退出",
    "关闭",
    "放弃",
    "暂不",
    "残忍拒绝",
)

_ACCEPT_AGREEMENT_MODAL_JS = """async (cfg) => {
    const keywords = Array.isArray(cfg && cfg.keywords) ? cfg.keywords : [];
    const acceptLabels = Array.isArray(cfg && cfg.accept_labels) ? cfg.accept_labels : [];
    const rejectLabels = Array.isArray(cfg && cfg.reject_labels) ? cfg.reject_labels : [];
    const waitMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const empty = {
        found: false,
        accepted: false,
        disabled: false,
        button: '',
        label: '',
        scrolled: false,
        checked: false,
        excerpt: '',
    };
    const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
    const readText = (el) => {
        if (!el) return '';
        if (el.tagName === 'INPUT') return norm(el.value || '');
        return norm(el.innerText || el.textContent || '');
    };
    const isVisible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
        const r = el.getBoundingClientRect();
        return r.width >= 8 && r.height >= 8;
    };
    const isDisabled = (el, stopAt) => {
        let cur = el;
        for (let depth = 0; cur && depth < 3; depth++, cur = cur.parentElement) {
            if (cur.disabled === true) return true;
            if (cur.hasAttribute && cur.hasAttribute('disabled')) return true;
            const aria = cur.getAttribute ? String(cur.getAttribute('aria-disabled') || '').toLowerCase() : '';
            if (aria === 'true') return true;
            const tag = String(cur.tagName || '').toUpperCase();
            const role = String(cur.getAttribute ? cur.getAttribute('role') || '' : '').toLowerCase();
            if (depth === 0 || tag === 'BUTTON' || role === 'button') {
                const dc = cur.getAttribute ? String(cur.getAttribute('data-checked') || '').toLowerCase() : '';
                if (dc === 'false') return true;
            }
            const cls = String(cur.className || '').toLowerCase();
            if (/(^|[\\s_-])disabled($|[\\s_-])/.test(cls) || cls.includes('is-disabled') || cls.includes('btn-disabled')) {
                return true;
            }
            if (stopAt && cur === stopAt) break;
        }
        return false;
    };
    const collectElements = (root) => {
        const out = [];
        const stack = [root];
        while (stack.length) {
            const node = stack.pop();
            if (!node || !node.querySelectorAll) continue;
            const els = node.querySelectorAll('*');
            for (let i = 0; i < els.length; i++) {
                const el = els[i];
                out.push(el);
                if (el.shadowRoot) stack.push(el.shadowRoot);
            }
        }
        return out;
    };
    const hasAgreementText = (txt) => {
        if (!txt) return false;
        if (keywords.some((k) => txt.includes(k))) return true;
        return /云游戏[^\\n]{0,16}(?:协议(?!点)|许可)/.test(txt);
    };
    const containsActiveLoginWidget = (container) => {
        const nodes = collectElements(container);
        for (const el of nodes) {
            if (!isVisible(el)) continue;
            const tag = String(el.tagName || '').toUpperCase();
            if (tag === 'INPUT') {
                const typ = String(el.type || '').toLowerCase();
                const ph = String(el.placeholder || '');
                if (typ === 'tel' || typ === 'password' || /(手机|电话|验证码|密码)/.test(ph)) {
                    return true;
                }
            }
            if (tag === 'IMG' || tag === 'CANVAS') {
                const r = el.getBoundingClientRect();
                const isSquare = r.width >= 64 && r.height >= 64 && Math.abs(r.width - r.height) <= Math.max(24, r.width * 0.25);
                if (!isSquare) continue;
                if (tag === 'IMG' && !(el.complete && Number(el.naturalWidth || 0) >= 64 && Number(el.naturalHeight || 0) >= 64)) {
                    continue;
                }
                let cur = el;
                for (let d = 0; cur && d < 4; d++, cur = cur.parentElement) {
                    const meta = (String(cur.className || '') + ' ' + String(cur.id || '') + ' ' + String(cur.alt || '')).toLowerCase();
                    if (meta.includes('qrcodeimage') || meta.includes('scanlogin') || meta.includes('qrcode')) {
                        return true;
                    }
                }
            }
        }
        return false;
    };
    const isModalCandidate = (el, isChildFrame) => {
        if (!el || el === document.documentElement) return false;
        if (!isVisible(el)) return false;
        const r = el.getBoundingClientRect();
        if (r.width < 200 || r.height < 100) return false;
        if (el === document.body) return Boolean(isChildFrame);
        const role = String(el.getAttribute ? el.getAttribute('role') || '' : '').toLowerCase();
        const ariaModal = String(el.getAttribute ? el.getAttribute('aria-modal') || '' : '').toLowerCase();
        if (role === 'dialog' || role === 'alertdialog' || ariaModal === 'true' || el.tagName === 'DIALOG') {
            return true;
        }
        const clsId = (String(el.className || '') + ' ' + String(el.id || '')).toLowerCase();
        if (/(modal|dialog|popup|overlay|layer|drawer|agreement|protocol|policy|consent|terms|notice|prompt)/.test(clsId)) {
            return true;
        }
        const st = window.getComputedStyle(el);
        const z = Number(st.zIndex);
        if (st.position === 'fixed') return true;
        if (st.position === 'absolute' && Number.isFinite(z) && z >= 10) return true;
        if (st.position === 'absolute' && Number.isFinite(z) && z >= 1 && el.parentElement) {
            const pst = window.getComputedStyle(el.parentElement);
            const pz = pst ? Number(pst.zIndex) : NaN;
            if (pst && (pst.position === 'fixed' || (pst.position === 'absolute' && Number.isFinite(pz) && pz >= 10))) {
                return true;
            }
        }
        return false;
    };
    const isInsideLabelOrCheckbox = (el, stopAt) => {
        let cur = el;
        while (cur && cur !== stopAt) {
            const tag = String(cur.tagName || '').toUpperCase();
            if (tag === 'LABEL') return true;
            const role = String(cur.getAttribute ? cur.getAttribute('role') || '' : '').toLowerCase();
            if (role === 'checkbox') return true;
            const cls = String(cur.className || '').toLowerCase();
            if (cls.includes('checkbox')) return true;
            cur = cur.parentElement;
        }
        return false;
    };
    const findAcceptButton = (container) => {
        const nodes = collectElements(container);
        const btnTags = new Set(['BUTTON', 'INPUT', 'A', 'DIV', 'SPAN']);
        let best = null;
        for (let labelIdx = 0; labelIdx < acceptLabels.length; labelIdx++) {
            const want = acceptLabels[labelIdx];
            for (const el of nodes) {
                const tag = String(el.tagName || '').toUpperCase();
                const role = String(el.getAttribute ? el.getAttribute('role') || '' : '').toLowerCase();
                if (!btnTags.has(tag) && role !== 'button') continue;
                if (tag === 'INPUT') {
                    const typ = String(el.type || '').toLowerCase();
                    if (typ !== 'button' && typ !== 'submit') continue;
                }
                if (tag === 'A') {
                    const href = String(el.getAttribute('href') || '').trim();
                    if (href && !href.startsWith('#') && !href.toLowerCase().startsWith('javascript:')) continue;
                }
                const semantic = tag === 'BUTTON' || tag === 'INPUT' || role === 'button' ? 1 : 0;
                if (!semantic && isInsideLabelOrCheckbox(el, container)) continue;
                if (!isVisible(el)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 16 || r.height < 16) continue;
                const txt = readText(el);
                if (!txt || txt.includes('《') || txt.includes('》')) continue;
                if (rejectLabels.some((rej) => txt.includes(rej))) continue;
                const base = txt.replace(/[\\s(（]*\\d+\\s*[sS秒]?[)）]?\\s*$/, '').trim();
                const exact = txt === want || base === want;
                const nearMatch = want.length >= 4 && txt.includes(want) && txt.length <= want.length + 6;
                if (!exact && !nearMatch) continue;
                const dis = isDisabled(el, container);
                const area = r.width * r.height;
                const better =
                    !best ||
                    semantic > best.semantic ||
                    (semantic === best.semantic && best.disabled && !dis) ||
                    (semantic === best.semantic && best.disabled === dis && labelIdx < best.labelIdx) ||
                    (semantic === best.semantic && best.disabled === dis && labelIdx === best.labelIdx && exact && !best.exact) ||
                    (semantic === best.semantic && best.disabled === dis && labelIdx === best.labelIdx && exact === best.exact && area < best.area);
                if (better) {
                    best = { el, label: want, text: txt, disabled: dis, semantic, labelIdx, exact, area };
                }
            }
        }
        return best;
    };

    const isChildFrame = (() => {
        try {
            return window.self !== window.top;
        } catch (e) {
            return true;
        }
    })();

    const allNodes = collectElements(document);
    if (isChildFrame && document.body) allNodes.push(document.body);
    let chosen = null;
    for (const el of allNodes) {
        if (!isModalCandidate(el, isChildFrame)) continue;
        const txt = readText(el);
        if (!hasAgreementText(txt)) continue;
        if (containsActiveLoginWidget(el)) continue;
        const btn = findAcceptButton(el);
        if (!btn) continue;
        const r = el.getBoundingClientRect();
        const area = r.width * r.height;
        const st = window.getComputedStyle(el);
        const z = Number.isFinite(Number(st.zIndex)) ? Number(st.zIndex) : 0;
        const isBody = el === document.body ? 1 : 0;
        if (
            !chosen ||
            isBody < chosen.isBody ||
            (isBody === chosen.isBody && area < chosen.area) ||
            (isBody === chosen.isBody && area === chosen.area && z > chosen.z)
        ) {
            chosen = { el, txt, area, z, isBody };
        }
    }
    if (!chosen) return empty;

    const modal = chosen.el;
    let scrolled = false;
    const modalNodes = [modal, ...collectElements(modal)];
    for (const el of modalNodes) {
        if (!isVisible(el)) continue;
        const sh = Number(el.scrollHeight || 0);
        const ch = Number(el.clientHeight || 0);
        if (sh > ch + 8 && ch >= 40) {
            const before = Number(el.scrollTop || 0);
            el.scrollTop = sh;
            try {
                el.dispatchEvent(new Event('scroll', { bubbles: true }));
            } catch (e) {}
            if (Number(el.scrollTop || 0) !== before || sh > ch + 8) {
                scrolled = true;
            }
        }
    }

    let checked = false;
    const nativeCbs = modalNodes.filter((el) => String(el.tagName || '').toUpperCase() === 'INPUT' && String(el.type || '').toLowerCase() === 'checkbox');
    if (nativeCbs.length > 0) {
        for (const cb of nativeCbs) {
            if (cb.disabled || cb.checked) continue;
            const st = window.getComputedStyle(cb);
            const parentVis = cb.parentElement ? isVisible(cb.parentElement) : false;
            if ((st && st.display !== 'none') || parentVis) {
                cb.click();
                checked = true;
            }
        }
    } else {
        const isCustomCb = (el) => {
            const tag = String(el.tagName || '').toUpperCase();
            if (tag === 'A' || tag === 'BUTTON') return false;
            if (el.closest && (el.closest('a') || el.closest('button'))) return false;
            const role = String(el.getAttribute ? el.getAttribute('role') || '' : '').toLowerCase();
            const cls = String(el.className || '').toLowerCase();
            const dc = String(el.getAttribute ? el.getAttribute('data-checked') || '' : '').toLowerCase();
            return role === 'checkbox' || cls.includes('checkbox') || (tag === 'LABEL' && dc === 'false');
        };
        const isCbChecked = (el) => {
            let cur = el;
            for (let d = 0; cur && d < 3; d++, cur = cur.parentElement) {
                if (cur.checked === true) return true;
                const aria = String(cur.getAttribute ? cur.getAttribute('aria-checked') || '' : '').toLowerCase();
                if (aria === 'true') return true;
                const dc = String(cur.getAttribute ? cur.getAttribute('data-checked') || '' : '').toLowerCase();
                if (dc === 'true') return true;
                const cls = String(cur.className || '').toLowerCase();
                if (/(^|[\\s_-])(checked|selected)($|[\\s_-])/.test(cls) || cls.includes('is-checked')) return true;
                if (cur === modal) break;
            }
            return false;
        };
        const customCbs = modalNodes.filter((el) => el !== modal && isVisible(el) && isCustomCb(el));
        for (const cb of customCbs) {
            const hasNestedCb = customCbs.some((other) => other !== cb && cb.contains && cb.contains(other));
            if (hasNestedCb) continue;
            if (isCbChecked(cb)) continue;
            const iconChild = collectElements(cb).find((ch) => {
                const t = String(ch.tagName || '').toUpperCase();
                if (t === 'A' || t === 'BUTTON') return false;
                return String(ch.getAttribute ? ch.getAttribute('aria-hidden') || '' : '').toLowerCase() === 'true' && isVisible(ch);
            });
            (iconChild || cb).click();
            checked = true;
        }
    }

    // Yield briefly so React/Vue state updates (e.g. checkbox -> data-checked="true" & enabled handler) commit before clicking accept
    if (scrolled || checked) {
        await waitMs(80);
        // Fallback: if a native checkbox remained unchecked after direct .click(), click its safe label icon
        if (nativeCbs.length > 0) {
            let retried = false;
            for (const cb of nativeCbs) {
                if (cb.disabled || cb.checked) continue;
                const lbl = cb.parentElement && String(cb.parentElement.tagName || '').toUpperCase() === 'LABEL'
                    ? cb.parentElement
                    : (cb.closest ? cb.closest('label') : null);
                if (!lbl) continue;
                const safeTarget = collectElements(lbl).find((ch) => {
                    const t = String(ch.tagName || '').toUpperCase();
                    if (t === 'A' || t === 'BUTTON' || t === 'INPUT') return false;
                    return String(ch.getAttribute ? ch.getAttribute('aria-hidden') || '' : '').toLowerCase() === 'true' && isVisible(ch);
                });
                if (safeTarget) {
                    safeTarget.click();
                    retried = true;
                }
            }
            if (retried) {
                await waitMs(80);
            }
        }
    }

    const finalBtn = findAcceptButton(modal);
    const excerpt = chosen.txt.slice(0, 120);
    if (!finalBtn) {
        return { found: true, accepted: false, disabled: false, button: '', label: '', scrolled, checked, excerpt };
    }
    if (finalBtn.disabled) {
        return { found: true, accepted: false, disabled: true, button: finalBtn.text, label: finalBtn.label, scrolled, checked, excerpt };
    }
    const br = finalBtn.el.getBoundingClientRect();
    finalBtn.el.click();
    return {
        found: true,
        accepted: true,
        disabled: false,
        button: finalBtn.text,
        label: finalBtn.label,
        scrolled,
        checked,
        x: br.left + br.width / 2,
        y: br.top + br.height / 2,
        excerpt,
    };
}"""


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _extract_queue_info(text: str) -> dict[str, Any] | None:
    norm = _normalize_text(text)
    if not any(m in norm for m in QUEUE_TEXT_MARKERS):
        return None
    pos = None
    eta = ""
    m_pos = re.search(r"(?:前面还有|当前排队|排在|第)\s*(\d+)\s*(?:人|位)?", norm)
    if m_pos:
        try:
            pos = int(m_pos.group(1))
        except ValueError:
            pos = None
    m_eta = re.search(r"预计(?:等待|还需)?\s*([^\s，,。]{1,20})", norm)
    if m_eta:
        eta = m_eta.group(1)
    return {
        "in_queue": True,
        "ready_to_enter": "排队完成" in norm,
        "resume_prompt": "有正在进行中的排队" in norm,
        "position": pos,
        "eta": eta,
        "excerpt": norm[:240],
    }


CLOUD_NO_PLAYTIME_MESSAGE = "云游戏无畅玩卡且可用游戏时长为 0，已自动停止任务"

_PASS_NAME_RE = r"(?:尊享畅玩卡|超级畅玩卡|云游戏畅玩卡|畅玩卡|体验卡|无限畅玩卡|无限畅玩会员|无限畅玩|畅玩会员|会员畅玩|月卡)"
_PROMO_PREFIX_RE = re.compile(r"(?:立即|去|点击)?(?:开通|购买|充值|赠送|售价|立享|升级|解锁|享)\s*$")
_PROMO_PRICE_SUFFIX_RE = re.compile(r"^\s*(?:仅需|仅售|只要|元|¥|￥|起|体验)")

_PASS_DAYS_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,10}}(?:剩余|还剩|有效期剩余)\s*(\d{{1,4}})\s*天"
)
_PASS_BARE_DAYS_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,6}}(\d{{1,4}})\s*天(?:后到期|有效|剩余)?"
)
_PASS_EXPIRE_DATE_RE = re.compile(
    rf"({_PASS_NAME_RE})[^\n]{{0,18}}?(?:有效期至|到期时间|到期日|有效至|至)\s*(\d{{4}})\s*[-/.年]\s*(\d{{1,2}})\s*[-/.月]\s*(\d{{1,2}})\s*日?"
)
_PASS_DATE_EXPIRE_RE = re.compile(
    rf"({_PASS_NAME_RE})[^\n]{{0,14}}?(\d{{4}})\s*[-/.年]\s*(\d{{1,2}})\s*[-/.月]\s*(\d{{1,2}})\s*日?\s*(?:到期|过期|截止)"
)
_PASS_ACTIVE_WORD_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,8}}(已开通|生效中|使用中|有效期内|会员有效|有效|无限时长|不限时)"
)
_PASS_ACTIVE_BEFORE_RE = re.compile(
    rf"(正在使用)[\s]{{0,4}}({_PASS_NAME_RE})"
)
_PASS_INACTIVE_AFTER_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,10}}(未开通|未购买|已过期|已到期|立即开通|去开通|点击开通|开通)"
)
_PASS_INACTIVE_BEFORE_RE = re.compile(
    rf"(未开通|暂无|无|立即开通|去开通|点击开通|开通)[\s]{{0,4}}({_PASS_NAME_RE})"
)

_DUR_UNIT_RE = (
    r"(?:\d{1,3}:\d{2}:\d{2}"
    r"|\d+\s*天\s*\d+\s*(?:小时|时|h)\s*\d+\s*(?:分钟|分|m)"
    r"|\d+\s*(?:小时|时|hrs?|h)\s*\d+\s*(?:分钟|分|mins?|m)(?:\s*\d+\s*(?:秒钟|秒|secs?|s))?"
    r"|\d+\s*(?:小时|时|hrs?|h)"
    r"|\d+\s*(?:分钟|分|mins?|m)"
    r"|\d+\s*(?:秒钟|秒|secs?|s))"
)
_DUR_OR_ZERO_RE = rf"(?:{_DUR_UNIT_RE}|\d{{1,3}}:\d{{2}}(?=\s|$|[，。,、|/|;；)）])|0(?=\s|$|[，。,、|/|;；)）]))"

_FREE_TIME_RE = re.compile(
    rf"(?:每日免费时长|免费剩余时长|免费游戏时长|免费时长|赠送时长|体验时长|试玩时长|免费剩余)\s*[:：为]?\s*({_DUR_OR_ZERO_RE})",
    re.IGNORECASE,
)
_PAID_TIME_RE = re.compile(
    rf"(?:付费剩余时长|付费游戏时长|付费时长|购买时长|充值时长|计费时长|时长卡剩余|云币时长|协议点时长|付费剩余)\s*[:：为]?\s*({_DUR_OR_ZERO_RE})",
    re.IGNORECASE,
)
_COIN_TIME_RE = re.compile(
    rf"(?:鸣潮币|云币|协议点)\s*[:：]?\s*({_DUR_UNIT_RE})",
    re.IGNORECASE,
)
_REMAIN_TIME_RE = re.compile(
    rf"(?:剩余可用时长|总可用时长|可用游戏时长|剩余游戏时长|云游戏时长|可用时长|剩余时长|当前时长|剩余时间)\s*[:：为]?\s*({_DUR_OR_ZERO_RE})",
    re.IGNORECASE,
)

_EXPLICIT_ZERO_DURATION_MARKERS = (
    "时长不足",
    "游戏时长不足",
    "云游戏时长不足",
    "可用时长不足",
    "剩余时长不足",
    "剩余时长为0",
    "剩余时长为 0",
    "可用时长为0",
    "可用时长为 0",
    "可用游戏时长为0",
    "可用游戏时长为 0",
    "时长已用完",
    "游戏时长已用完",
    "时长已耗尽",
    "可用时长已耗尽",
    "请购买时长",
    "请先购买时长",
    "暂无可用时长",
    "无可用时长",
    "当前无可用时长",
)
_FREE_EXHAUSTED_MARKERS = (
    "免费时长已用完",
    "免费时长已耗尽",
    "今日免费时长已用完",
    "免费体验时长已用完",
)

_PROBE_QUOTA_EXTRA_JS = r"""() => {
  const out = { extra_text: '' };
  try {
    const snippets = [];
    const seen = new Set();
    const isVis = (el) => {
      if (!el) return false;
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    };
    const nodes = Array.from(document.querySelectorAll(
      '[class*="time"], [class*="quota"], [class*="card"], [class*="vip"], [class*="pass"], [class*="duration"], [class*="coin"]'
    )).slice(0, 80);
    for (const node of nodes) {
      if (!isVis(node)) continue;
      for (const attr of ['title', 'aria-label']) {
        const av = (node.getAttribute && node.getAttribute(attr)) || '';
        const clean = String(av).replace(/\s+/g, ' ').trim();
        if (clean && clean.length <= 120 && !seen.has(clean)) {
          seen.add(clean);
          snippets.push(clean);
        }
      }
    }
    out.extra_text = snippets.join('\n');
    const storages = [];
    try { if (window.localStorage) storages.push(window.localStorage); } catch (e) {}
    try { if (window.sessionStorage) storages.push(window.sessionStorage); } catch (e) {}
    const scanObj = (obj, depth) => {
      if (!obj || typeof obj !== 'object' || depth > 3) return;
      for (const k of Object.keys(obj)) {
        const v = obj[k];
        const lk = String(k).toLowerCase();
        if (typeof v === 'boolean') {
          if (lk === 'haspass' || lk === 'has_pass' || lk === 'isunlimited' || lk === 'passactive') {
            out.has_pass = v;
          }
        } else if (typeof v === 'number' && Number.isFinite(v) && v >= 0) {
          if (lk === 'freeminutes' || lk === 'free_minutes') out.free_minutes = v;
          else if (lk === 'paidminutes' || lk === 'paid_minutes') out.paid_minutes = v;
          else if (lk === 'remainminutes' || lk === 'remaining_minutes') out.remaining_minutes = v;
          else if (lk === 'freeseconds' || lk === 'free_seconds') out.free_seconds = v;
          else if (lk === 'paidseconds' || lk === 'paid_seconds') out.paid_seconds = v;
          else if (lk === 'remainseconds' || lk === 'remaining_seconds') out.remaining_seconds = v;
          else if (lk === 'passdaysleft' || lk === 'pass_days_left' || lk === 'carddaysleft') out.pass_days_left = v;
        } else if (v && typeof v === 'object' && !Array.isArray(v)) {
          scanObj(v, depth + 1);
        }
      }
    };
    for (const st of storages) {
      try {
        const len = Math.min(st.length || 0, 60);
        for (let i = 0; i < len; i += 1) {
          const sk = st.key(i);
          if (!sk) continue;
          const lsk = String(sk).toLowerCase();
          if (!/(quota|time|duration|pass|card|vip|cloud|user|account|hg|endfield)/.test(lsk)) continue;
          const raw = st.getItem(sk);
          if (!raw || raw.length > 32768 || raw[0] !== '{') continue;
          try {
            scanObj(JSON.parse(raw), 0);
          } catch (e) {}
        }
      } catch (e) {}
    }
  } catch (e) {}
  return out;
}"""


def default_cloud_quota(*, supported: bool = True) -> dict[str, Any]:
    """Return the unified unchecked cloud_quota payload."""
    return {
        "supported": bool(supported),
        "checked": False,
        "has_pass": None,
        "pass_name": "",
        "pass_days_left": None,
        "pass_expire_text": "",
        "remaining_minutes": None,
        "free_minutes": None,
        "paid_minutes": None,
        "remaining_text": "",
        "can_play": None,
        "exhausted": False,
        "raw_summary": "",
    }


def _format_minutes_cn(minutes: int) -> str:
    mins = max(0, int(minutes))
    if mins == 0:
        return "0分钟"
    hours, rem = divmod(mins, 60)
    if hours > 0 and rem > 0:
        return f"{hours}小时{rem}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{rem}分钟"


def _parse_duration_to_minutes(expr: str, *, allow_bare_zero: bool = False) -> int | None:
    s = (expr or "").strip()
    if not s:
        return None
    m_hms = re.fullmatch(r"(\d{1,3}):(\d{2}):(\d{2})", s)
    if m_hms:
        total_sec = int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
        return 0 if total_sec == 0 else (total_sec + 59) // 60
    m_hm = re.fullmatch(r"(\d{1,3}):(\d{2})", s)
    if m_hm:
        return int(m_hm.group(1)) * 60 + int(m_hm.group(2))
    m_units = re.fullmatch(
        r"(?:(\d+)\s*天)?\s*(?:(\d+)\s*(?:小时|时|hrs?|h))?\s*(?:(\d+)\s*(?:分钟|分|mins?|m))?\s*(?:(\d+)\s*(?:秒钟|秒|secs?|s))?",
        s,
        re.IGNORECASE,
    )
    if m_units and any(g is not None for g in m_units.groups()):
        days = int(m_units.group(1) or 0)
        hours = int(m_units.group(2) or 0)
        mins = int(m_units.group(3) or 0)
        secs = int(m_units.group(4) or 0)
        total_sec = days * 86400 + hours * 3600 + mins * 60 + secs
        return 0 if total_sec == 0 else (total_sec + 59) // 60
    if allow_bare_zero and re.fullmatch(r"0(?:\.0+)?", s):
        return 0
    return None


def _coerce_nonneg_minutes(val: Any, *, is_seconds: bool = False) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num < 0:
        return None
    if is_seconds:
        sec = int(round(num))
        return 0 if sec == 0 else (sec + 59) // 60
    return int(round(num))


def parse_cloud_quota_from_text(text: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse pass status and remaining playtime into the unified ``cloud_quota`` schema."""
    quota = default_cloud_quota(supported=True)
    extra_dict = extra if isinstance(extra, dict) else {}
    parts: list[str] = []
    if isinstance(text, str) and text.strip():
        parts.append(text)
    extra_text = extra_dict.get("extra_text")
    if isinstance(extra_text, str) and extra_text.strip():
        parts.append(extra_text)
    raw_combined = "\n".join(parts)
    norm_lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw_combined.splitlines()]
    combined = "\n".join(ln for ln in norm_lines if ln)

    snippets: list[str] = []
    has_pass: bool | None = None
    pass_name = ""
    pass_days_left: int | None = None
    pass_expire_text = ""

    # 1. Active pass detection
    m_days = _PASS_DAYS_RE.search(combined)
    if m_days:
        has_pass = True
        pass_name = m_days.group(1)
        pass_days_left = int(m_days.group(2))
        pass_expire_text = f"剩余{pass_days_left}天"
        snippets.append(m_days.group(0).replace("\n", " ").strip())

    if has_pass is None:
        for m_exp in list(_PASS_EXPIRE_DATE_RE.finditer(combined)) + list(_PASS_DATE_EXPIRE_RE.finditer(combined)):
            try:
                exp_date = date(int(m_exp.group(2)), int(m_exp.group(3)), int(m_exp.group(4)))
            except ValueError:
                continue
            delta = (exp_date - datetime.now().date()).days
            pass_name = m_exp.group(1)
            if delta >= 0:
                has_pass = True
                pass_days_left = delta
                pass_expire_text = f"有效期至{exp_date.isoformat()}"
            else:
                has_pass = False
                pass_days_left = 0
                pass_expire_text = f"已过期({exp_date.isoformat()})"
            snippets.append(m_exp.group(0).replace("\n", " ").strip())
            break

    if has_pass is None:
        for m_bd in _PASS_BARE_DAYS_RE.finditer(combined):
            prefix = combined[max(0, m_bd.start() - 10):m_bd.start()]
            suffix = combined[m_bd.end():min(len(combined), m_bd.end() + 10)]
            if _PROMO_PREFIX_RE.search(prefix) or _PROMO_PRICE_SUFFIX_RE.search(suffix):
                continue
            has_pass = True
            pass_name = m_bd.group(1)
            pass_days_left = int(m_bd.group(2))
            pass_expire_text = f"剩余{pass_days_left}天"
            snippets.append(m_bd.group(0).replace("\n", " ").strip())
            break

    if has_pass is None:
        for m_act in _PASS_ACTIVE_WORD_RE.finditer(combined):
            prefix = combined[max(0, m_act.start() - 10):m_act.start()]
            if _PROMO_PREFIX_RE.search(prefix):
                continue
            has_pass = True
            pass_name = m_act.group(1)
            pass_expire_text = m_act.group(2)
            snippets.append(m_act.group(0).replace("\n", " ").strip())
            break

    if has_pass is None:
        m_act_b = _PASS_ACTIVE_BEFORE_RE.search(combined)
        if m_act_b:
            has_pass = True
            pass_name = m_act_b.group(2)
            pass_expire_text = "生效中"
            snippets.append(m_act_b.group(0).replace("\n", " ").strip())

    # 2. Inactive / no-pass detection
    if has_pass is None:
        m_inact = _PASS_INACTIVE_AFTER_RE.search(combined)
        if m_inact:
            has_pass = False
            pass_name = m_inact.group(1)
            status_word = m_inact.group(2)
            pass_expire_text = "已过期" if status_word in ("已过期", "已到期") else "未开通"
            snippets.append(m_inact.group(0).replace("\n", " ").strip())
        else:
            m_inact_b = _PASS_INACTIVE_BEFORE_RE.search(combined)
            if m_inact_b:
                has_pass = False
                pass_name = m_inact_b.group(2)
                pass_expire_text = "未开通"
                snippets.append(m_inact_b.group(0).replace("\n", " ").strip())

    # 3. Playtime parsing
    free_minutes: int | None = None
    paid_minutes: int | None = None
    remaining_minutes: int | None = None

    m_free = _FREE_TIME_RE.search(combined)
    if m_free:
        free_minutes = _parse_duration_to_minutes(m_free.group(1), allow_bare_zero=True)
        if free_minutes is not None:
            snippets.append(m_free.group(0).replace("\n", " ").strip())

    m_paid = _PAID_TIME_RE.search(combined) or _COIN_TIME_RE.search(combined)
    if m_paid:
        paid_minutes = _parse_duration_to_minutes(m_paid.group(1), allow_bare_zero=True)
        if paid_minutes is not None:
            snippets.append(m_paid.group(0).replace("\n", " ").strip())

    m_rem = _REMAIN_TIME_RE.search(combined)
    if m_rem:
        remaining_minutes = _parse_duration_to_minutes(m_rem.group(1), allow_bare_zero=True)
        if remaining_minutes is not None:
            snippets.append(m_rem.group(0).replace("\n", " ").strip())

    # 4. Merge structured extra probe values
    if isinstance(extra_dict.get("has_pass"), bool) and has_pass is None:
        has_pass = extra_dict["has_pass"]
        if not pass_name:
            pass_name = str(extra_dict.get("pass_name") or ("畅玩卡" if has_pass else ""))
    if pass_days_left is None and extra_dict.get("pass_days_left") is not None and not isinstance(extra_dict.get("pass_days_left"), bool):
        try:
            d_val = int(extra_dict["pass_days_left"])
            if d_val >= 0:
                pass_days_left = d_val
                if not pass_expire_text:
                    pass_expire_text = f"剩余{d_val}天"
                if has_pass is None and d_val > 0:
                    has_pass = True
                    if not pass_name:
                        pass_name = str(extra_dict.get("pass_name") or "畅玩卡")
        except (TypeError, ValueError):
            pass
    if not pass_expire_text and isinstance(extra_dict.get("pass_expire_text"), str):
        pass_expire_text = extra_dict["pass_expire_text"].strip()

    if free_minutes is None:
        free_minutes = _coerce_nonneg_minutes(extra_dict.get("free_minutes"))
    if free_minutes is None:
        free_minutes = _coerce_nonneg_minutes(extra_dict.get("free_seconds"), is_seconds=True)
    if paid_minutes is None:
        paid_minutes = _coerce_nonneg_minutes(extra_dict.get("paid_minutes"))
    if paid_minutes is None:
        paid_minutes = _coerce_nonneg_minutes(extra_dict.get("paid_seconds"), is_seconds=True)
    if remaining_minutes is None:
        remaining_minutes = _coerce_nonneg_minutes(extra_dict.get("remaining_minutes"))
    if remaining_minutes is None:
        remaining_minutes = _coerce_nonneg_minutes(extra_dict.get("remaining_seconds"), is_seconds=True)

    if free_minutes is not None or paid_minutes is not None:
        part_sum = (free_minutes or 0) + (paid_minutes or 0)
        if remaining_minutes is None:
            remaining_minutes = part_sum
        else:
            remaining_minutes = max(remaining_minutes, part_sum)

    # 5. Explicit zero-duration prompts
    explicit_prompt_hit = ""
    for marker in _EXPLICIT_ZERO_DURATION_MARKERS:
        if marker in combined:
            explicit_prompt_hit = marker
            break
    if not explicit_prompt_hit and extra_dict.get("zero_duration_prompt"):
        explicit_prompt_hit = str(extra_dict.get("zero_duration_prompt"))

    free_exhausted_hit = ""
    for marker in _FREE_EXHAUSTED_MARKERS:
        if marker in combined:
            free_exhausted_hit = marker
            break

    if explicit_prompt_hit:
        snippets.append(explicit_prompt_hit)
    elif free_exhausted_hit:
        snippets.append(free_exhausted_hit)

    # 6. Compute checked, exhausted (zero-false-positive), and can_play
    checked = any(
        (
            has_pass is not None,
            remaining_minutes is not None,
            free_minutes is not None,
            paid_minutes is not None,
            bool(explicit_prompt_hit),
            bool(free_exhausted_hit),
        )
    )

    exhausted = False
    if checked and has_pass is not True:
        if explicit_prompt_hit:
            exhausted = True
            if remaining_minutes is None:
                remaining_minutes = 0
        elif free_exhausted_hit and (remaining_minutes is None or remaining_minutes == 0):
            exhausted = True
            if remaining_minutes is None:
                remaining_minutes = 0
        elif has_pass is False and remaining_minutes == 0:
            exhausted = True

    can_play: bool | None = None
    if exhausted:
        can_play = False
    elif has_pass is True or (remaining_minutes is not None and remaining_minutes > 0):
        can_play = True

    remaining_text = _format_minutes_cn(remaining_minutes) if remaining_minutes is not None else ""
    dedup_snippets: list[str] = []
    for sn in snippets:
        if sn and sn not in dedup_snippets:
            dedup_snippets.append(sn)

    quota.update(
        {
            "supported": True,
            "checked": checked,
            "has_pass": has_pass,
            "pass_name": pass_name,
            "pass_days_left": pass_days_left,
            "pass_expire_text": pass_expire_text,
            "remaining_minutes": remaining_minutes,
            "free_minutes": free_minutes,
            "paid_minutes": paid_minutes,
            "remaining_text": remaining_text,
            "can_play": can_play,
            "exhausted": exhausted,
            "raw_summary": " | ".join(dedup_snippets)[:240],
        }
    )
    return quota


class HypergryphCloudManager:
    """Manages 《云·终末地》 login, queue, game entry, session persistence, and maintenance detection."""

    def __init__(
        self,
        capture_getter: Callable[[], Any],
        settings_getter: Callable[[], dict[str, Any]],
        llm_vision_getter: Callable[[], Any] | None = None,
        logs_dir: str | Path = "logs",
        sessions_dir: str | Path = "configs/cloud_sessions",
    ):
        self._capture_getter = capture_getter
        self._settings_getter = settings_getter
        self._llm_vision_getter = llm_vision_getter
        self.logs_dir = Path(logs_dir)
        self.sessions_dir = Path(sessions_dir)

        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.detail: str = ""
        self.url: str = ""
        self.queue_info: dict[str, Any] | None = None
        self.maintenance_info: dict[str, Any] | None = None
        self.cloud_quota: dict[str, Any] = default_cloud_quota()
        self.last_checked_at: float = 0.0
        self._last_login_stage: str = "idle"
        self._last_login_error: str = ""
        self._last_phone: str = ""
        self._last_inspect_meta: dict[str, Any] = {}
        self._last_snapshot_saved_at: float = 0.0
        self._last_snapshot_tag: str = ""
        self._last_disabled_agreement_log_at: float = 0.0
        self._last_startup_inflight_log_at: float = 0.0
        self._last_rate_limit_log_at: float = 0.0
        self._last_connecting_guard_log_at: float = 0.0
        self._consecutive_stream_loss_checks: int = 0

    def _capture(self) -> Any:
        return self._capture_getter()

    def _maintenance_keywords(self) -> list[str]:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        kws = mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS
        return [str(k).strip() for k in kws if str(k).strip()]

    def reset_maintenance(self) -> None:
        with self._lock:
            self.maintenance_info = None
            if self.state == "maintenance":
                self.state = "loading"

    def get_status(self) -> dict[str, Any]:
        cap = self._capture()
        connected = bool(cap is not None and cap.connected())
        with self._lock:
            eff_state = self.state if connected or self.state == "maintenance" else "stopped"
            return {
                "state": eff_state,
                "connected": connected,
                "logged_in": eff_state in ("logged_in_lobby", "in_queue", "in_game"),
                "frame_source": str(getattr(cap, "frame_source", "none") or "none") if connected else "none",
                "url": self.url or (cap.get_current_url() if connected else ""),
                "detail": self.detail,
                "queue": self.queue_info,
                "maintenance": self.maintenance_info,
                "cloud_quota": dict(self.cloud_quota),
                "last_checked_at": self.last_checked_at,
                "login_stage": self._last_login_stage,
                "login_error": self._last_login_error,
            }

    # ── Maintenance detection ──

    def _match_maintenance_text(self, text: str) -> str | None:
        if not text:
            return None
        lower = text.lower()
        for kw in self._maintenance_keywords():
            if kw.lower() in lower:
                idx = lower.find(kw.lower())
                start = max(0, idx - 30)
                end = min(len(text), idx + len(kw) + 60)
                return _normalize_text(text[start:end])
        return None

    def check_web_maintenance(self, *, confirm: bool = False) -> str | None:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        if not mcfg.get("enabled", True):
            return None
        cap = self._capture()
        if cap is None or not cap.connected():
            return None

        checks = int(mcfg.get("confirm_checks", 2)) if confirm else 1
        interval = float(mcfg.get("confirm_interval", 2.0))
        matched_detail: str | None = None

        for i in range(max(1, checks)):
            http_err = getattr(cap, "_last_http_error", None)
            err_status = 0
            err_url = ""
            err_fresh = True
            if isinstance(http_err, (tuple, list)) and len(http_err) >= 2:
                try:
                    err_status = int(http_err[0])
                except (TypeError, ValueError):
                    err_status = 0
                err_url = str(http_err[1] or "")
                if len(http_err) >= 3 and isinstance(http_err[2], (int, float)):
                    err_fresh = (time.monotonic() - float(http_err[2])) <= 60.0
            elif isinstance(http_err, dict):
                try:
                    err_status = int(http_err.get("status", 0))
                except (TypeError, ValueError):
                    err_status = 0
                err_url = str(http_err.get("url", "") or "")

            if err_fresh and err_status in (502, 503, 504):
                matched_detail = f"HTTP {err_status} ({err_url})"
            else:
                text = cap.get_visible_text()
                matched_detail = self._match_maintenance_text(text)
            if not matched_detail:
                return None
            if i + 1 < checks:
                time.sleep(max(0.2, interval))

        screenshot_path = ""
        if matched_detail and mcfg.get("save_screenshot", True):
            screenshot_path = self._save_maintenance_screenshot()

        with self._lock:
            self.state = "maintenance"
            self.detail = matched_detail
            self.maintenance_info = {
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "stage": "web",
                "detail": matched_detail,
                "screenshot_path": screenshot_path,
            }
        return matched_detail

    def check_ingame_ocr_maintenance(self, ocr_boxes: list[Any], _task: Any = None) -> str | None:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        if not mcfg.get("enabled", True):
            return None
        joined = " ".join(str(getattr(b, "name", b) or "") for b in (ocr_boxes or []))
        matched = self._match_maintenance_text(joined)
        if not matched:
            return None
        screenshot_path = self._save_maintenance_screenshot() if mcfg.get("save_screenshot", True) else ""
        with self._lock:
            self.state = "maintenance"
            self.detail = matched
            self.maintenance_info = {
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "stage": "ingame_ocr",
                "detail": matched,
                "screenshot_path": screenshot_path,
            }
        return matched

    def check_runtime_session_health(self, *, stream_loss_threshold: int = 3) -> dict[str, Any]:
        """Lightweight in-task cloud session health check (no screenshots or cookie queries).

        Detects web-layer session-ended modals (e.g. ``您已在其他设备登录云游戏，本次游戏结束``,
        inactivity auto-exit), connection-error dialogs, maintenance overlays, browser closure,
        and sustained drops back to the lobby/login page while a task is executing.
        """
        cap = self._capture()
        if cap is None or not cap.connected():
            reason = "无头浏览器页面已关闭或断开"
            with self._lock:
                self.state = "stopped"
                self.detail = reason
                self.last_checked_at = time.time()
            return {"healthy": False, "kind": "browser_closed", "marker": "browser_closed", "reason": reason}

        frame_texts: list[str] = []
        try:
            frames = cap.evaluate_all_frames(
                "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
            )
            for item in frames or []:
                t = str(item.get("result") or "")
                if t:
                    frame_texts.append(t)
        except Exception:
            try:
                t = str(cap.get_visible_text() or "")
                if t:
                    frame_texts.append(t)
            except Exception:
                return {"healthy": True, "kind": "ok", "marker": "", "reason": ""}

        text = _normalize_text("\n".join(frame_texts))

        ended_marker = next((m for m in CLOUD_SESSION_ENDED_MARKERS if m in text), "")
        if ended_marker:
            reason = f"云游戏会话已结束（{ended_marker}）"
            with self._lock:
                self.state = "disconnected"
                self.detail = reason
                self.last_checked_at = time.time()
            return {"healthy": False, "kind": "session_ended", "marker": ended_marker, "reason": reason}

        conn_marker = next((m for m in CONNECTION_ERROR_MARKERS if m in text), "")
        if conn_marker:
            reason = f"云游戏连接异常断开（{conn_marker}）"
            with self._lock:
                self.state = "disconnected"
                self.detail = reason
                self.last_checked_at = time.time()
            return {"healthy": False, "kind": "connection_error", "marker": conn_marker, "reason": reason}

        maint = self._match_maintenance_text(text)
        if maint:
            self.check_web_maintenance(confirm=False)
            return {
                "healthy": False,
                "kind": "maintenance",
                "marker": maint,
                "reason": f"检测到服务器维护（{maint}）",
            }

        has_stream = False
        try:
            has_stream = bool(cap.has_live_webrtc_video())
        except Exception:
            has_stream = True

        if has_stream:
            self._consecutive_stream_loss_checks = 0
            return {"healthy": True, "kind": "ok", "marker": "", "reason": ""}

        session_expired = "登录已失效" in text or "登录信息已失效" in text or "请重新登录" in text
        back_in_lobby = "开始游戏" in text and (
            any(m in text for m in LOBBY_AUTH_TEXTS) or any(m in text for m in LANDING_PAGE_MARKERS)
        )
        if session_expired or back_in_lobby:
            self._consecutive_stream_loss_checks += 1
            eff_threshold = max(1, int(stream_loss_threshold))
            if self._consecutive_stream_loss_checks >= eff_threshold:
                kind = "session_expired" if session_expired else "stream_lost"
                marker = "登录已失效" if session_expired else "lobby_fallback"
                reason = (
                    "云游戏登录态已失效，会话已中断"
                    if session_expired
                    else "云游戏画面已断开并退回大厅页面"
                )
                with self._lock:
                    self.state = "need_login" if session_expired else "disconnected"
                    self.detail = reason
                    self.last_checked_at = time.time()
                return {"healthy": False, "kind": kind, "marker": marker, "reason": reason}
        else:
            self._consecutive_stream_loss_checks = 0

        return {"healthy": True, "kind": "ok", "marker": "", "reason": ""}

    def _save_maintenance_screenshot(self) -> str:
        cap = self._capture()
        if cap is None or not cap.connected():
            return ""
        try:
            jpg = cap.capture_jpeg(quality=80)
            if not jpg:
                return ""
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            path = self.logs_dir / f"maintenance_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            path.write_bytes(jpg)
            return str(path)
        except Exception:
            return ""

    # ── Page inspection & state machine ──

    def _collect_page_snapshot(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"connected": False}

        url = cap.get_current_url()
        has_stream = bool(cap.has_live_webrtc_video())
        auth = cap.get_auth_signals()
        frame_texts: list[str] = []
        main_text = ""
        try:
            frames = cap.evaluate_all_frames(
                "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
            )
            for item in frames:
                t = str(item.get("result") or "")
                if t:
                    frame_texts.append(t)
                    if item.get("is_main"):
                        main_text = t
        except Exception:
            main_text = cap.get_visible_text()
            if main_text:
                frame_texts.append(main_text)

        raw_text = "\n".join(frame_texts)
        combined_text = _normalize_text(raw_text)
        return {
            "connected": True,
            "url": url,
            "has_stream": has_stream,
            "auth": auth,
            "main_text": _normalize_text(main_text),
            "raw_text": raw_text,
            "combined_text": combined_text,
        }

    def _probe_quota_extra(self, cap: Any) -> dict[str, Any]:
        eval_fn = getattr(cap, "evaluate_js", None)
        if not callable(eval_fn):
            return {}
        try:
            res = eval_fn(_PROBE_QUOTA_EXTRA_JS)
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}

    def _update_cloud_quota(self, text: str, *, logged_in: bool, in_game: bool = False) -> dict[str, Any]:
        if not logged_in:
            q = default_cloud_quota()
            with self._lock:
                self.cloud_quota = q
            return dict(q)
        cap = self._capture()
        extra = self._probe_quota_extra(cap) if (cap is not None and not in_game) else {}
        parsed = parse_cloud_quota_from_text(text, extra=extra)
        with self._lock:
            if parsed.get("checked"):
                self.cloud_quota = parsed
            elif not in_game and not self.cloud_quota.get("checked"):
                self.cloud_quota = parsed
            return dict(self.cloud_quota)

    def _has_login_dialog_visible(self) -> bool:
        cap = self._capture()
        if cap is None or not cap.connected():
            return False
        try:
            res = cap.has_visible_selector_in_frames(
                LOGIN_DIALOG_SELECTORS + PHONE_INPUT_SELECTORS + PASSWORD_INPUT_SELECTORS,
                timeout_ms=300,
            )
            if isinstance(res, dict) and res.get("found"):
                return True
        except Exception:
            pass
        return False

    def inspect_state(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                self.state = "stopped"
                self.detail = "浏览器未启动"
                self.queue_info = None
                self.cloud_quota = default_cloud_quota()
                self.last_checked_at = time.time()
            return self.get_status()

        snap = self._collect_page_snapshot()
        url = snap.get("url", "")
        text = snap.get("combined_text", "")
        raw_text = snap.get("raw_text", "") or text
        has_stream = bool(snap.get("has_stream"))
        auth = snap.get("auth") or {}

        # 1. Maintenance check (unless already streaming live game)
        if not has_stream:
            maint = self._match_maintenance_text(text)
            if maint:
                self.check_web_maintenance(confirm=False)
                return self.get_status()

        # 2. Live WebRTC game stream active
        if has_stream:
            self._consecutive_stream_loss_checks = 0
            self._update_cloud_quota(raw_text, logged_in=True, in_game=True)
            with self._lock:
                self.state = "in_game"
                self.url = url
                self.detail = "已进入《云·终末地》实时画面"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        # 3. Queue state
        q_info = _extract_queue_info(text)
        if q_info is not None:
            self._update_cloud_quota(raw_text, logged_in=True, in_game=False)
            with self._lock:
                self.state = "in_queue"
                self.url = url
                self.detail = q_info["excerpt"][:120]
                self.queue_info = q_info
                self.last_checked_at = time.time()
            return self.get_status()

        # 4. Login prompt / visible login modal / unauthenticated landing page
        login_prompt_hit = any(m in text for m in LOGIN_PROMPT_MARKERS)
        lobby_auth_hit = any(m in text for m in LOBBY_AUTH_TEXTS)
        strong_lobby_auth_hit = any(m in text for m in STRONG_LOBBY_AUTH_TEXTS)
        landing_page_hit = any(m in text for m in LANDING_PAGE_MARKERS)
        session_expired = "登录已失效" in text or "登录信息已失效" in text or "请重新登录" in text
        has_token = bool(auth.get("has_token"))
        has_sdk_token = bool(auth.get("has_sdk_token"))
        login_dialog_visible = self._has_login_dialog_visible() or (self._find_qrcode_element() is not None)
        committed_lobby_auth = strong_lobby_auth_hit or (lobby_auth_hit and has_token)

        # On endfield.hypergryph.com/cloud, the unauthenticated/unhydrated landing page renders
        # "下载游戏" + "开始游戏" (and "用户中心") while in-memory auth atom `XM` is still null —
        # even when localStorage["cloud-game-web:user"].isLogin === "true" (`has_sdk_token=True`)
        # is already persisted from a prior login session. Never suppress `unauth_landing_hit`
        # based on `has_sdk_token`; only real committed lobby UI clears it.
        unauth_landing_hit = (
            (
                ("下载游戏" in text and "开始游戏" in text)
                or (landing_page_hit and not has_token)
            )
            and not committed_lobby_auth
        )

        inspect_meta = {
            "has_token": has_token,
            "has_sdk_token": has_sdk_token,
            "session_expired": session_expired,
            "login_dialog_visible": login_dialog_visible,
            "login_prompt_hit": login_prompt_hit,
            "unauth_landing_hit": unauth_landing_hit,
            "lobby_auth_hit": lobby_auth_hit,
            "committed_lobby_auth": committed_lobby_auth,
            "text_excerpt": text[:120],
        }

        if (
            session_expired
            or login_dialog_visible
            or unauth_landing_hit
            or (login_prompt_hit and "退出登录" not in text)
        ):
            self._update_cloud_quota("", logged_in=False)
            with self._lock:
                self.state = "need_login"
                self.url = url
                self.detail = "需要完成鹰角通行证登录（支持扫码或手机号验证码）"
                self.queue_info = None
                self._last_inspect_meta = inspect_meta
                self.last_checked_at = time.time()
            return self.get_status()

        # 5. Logged-in lobby: strictly require committed lobby UI (`committed_lobby_auth`).
        # Stale localStorage["cloud-game-web:user"].isLogin (`has_sdk_token`) persists across
        # browser restarts before React finishes async `checkLogin()` hydration; reporting
        # `logged_in_lobby` prematurely causes `enter_game()` to click "开始游戏" while
        # `h.W5()` is still false (which opens the login dialog and triggers false session expiry).
        if committed_lobby_auth:
            self._update_cloud_quota(raw_text, logged_in=True, in_game=False)
            with self._lock:
                self.state = "logged_in_lobby"
                self.url = url
                self.detail = "已登录《云·终末地》大厅，等待开始游戏"
                self.queue_info = None
                self._last_inspect_meta = inspect_meta
                self.last_checked_at = time.time()
            return self.get_status()

        # 6. Loading / transitional
        with self._lock:
            self.state = "loading"
            self.url = url
            self.detail = text[:120] if text else "云游戏页面加载中"
            self.queue_info = None
            self._last_inspect_meta = inspect_meta
            self.last_checked_at = time.time()
        return self.get_status()

    # ── UI button click helpers ──

    def _click_text_button(
        self,
        labels: list[str] | tuple[str, ...],
        *,
        require_unobscured: bool = False,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"clicked": False, "label": ""}
        script = _build_click_text_button_js(require_unobscured=require_unobscured)
        frames = cap.evaluate_all_frames(script, list(labels))
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("clicked"):
                return res
        return {"clicked": False, "label": ""}

    def _accept_agreement_modal(self) -> dict[str, Any]:
        """Detect and accept a standalone agreement / privacy policy modal across frames.

        Strictly scoped to visible modal/dialog containers that do not contain an active
        phone/password/QR login widget, scrolling terms containers and checking modal-scoped
        checkboxes before clicking an enabled primary accept button.
        """
        empty: dict[str, Any] = {
            "found": False,
            "accepted": False,
            "disabled": False,
            "button": "",
            "label": "",
            "scrolled": False,
            "checked": False,
            "excerpt": "",
            "frame_url": "",
        }
        cap = self._capture()
        if cap is None or not cap.connected():
            return empty
        payload = {
            "keywords": list(AGREEMENT_MODAL_KEYWORDS),
            "accept_labels": list(AGREEMENT_ACCEPT_BUTTON_LABELS),
            "reject_labels": list(AGREEMENT_REJECT_BUTTON_LABELS),
        }
        try:
            frames = cap.evaluate_all_frames(_ACCEPT_AGREEMENT_MODAL_JS, payload)
        except Exception as e:
            logger.debug("Agreement modal inspection failed: %s", e)
            return empty

        disabled_hit: dict[str, Any] | None = None
        for item in frames or []:
            if not isinstance(item, dict):
                continue
            res = item.get("result")
            if not isinstance(res, dict):
                continue
            if res.get("accepted") is True:
                out = {
                    **empty,
                    **res,
                    "found": True,
                    "accepted": True,
                    "disabled": False,
                    "frame_url": str(item.get("url") or ""),
                }
                logger.info(
                    "Accepted agreement modal button=%r (scrolled=%s, checked=%s, excerpt=%r)",
                    out.get("button") or out.get("label"),
                    bool(out.get("scrolled")),
                    bool(out.get("checked")),
                    str(out.get("excerpt") or "")[:80],
                )
                return out
            if res.get("found") is True and res.get("disabled") is True and disabled_hit is None:
                disabled_hit = {
                    **empty,
                    **res,
                    "found": True,
                    "accepted": False,
                    "disabled": True,
                    "frame_url": str(item.get("url") or ""),
                }

        if disabled_hit is not None:
            now = time.monotonic()
            if (now - self._last_disabled_agreement_log_at) >= 10.0:
                self._last_disabled_agreement_log_at = now
                logger.warning(
                    "Agreement modal detected but confirm button %r remains disabled (scrolled=%s, checked=%s, excerpt=%r)",
                    disabled_hit.get("button") or disabled_hit.get("label"),
                    bool(disabled_hit.get("scrolled")),
                    bool(disabled_hit.get("checked")),
                    str(disabled_hit.get("excerpt") or "")[:80],
                )
            return disabled_hit
        return empty

    def _dismiss_transient_modals(self) -> dict[str, Any]:
        """Handle agreement, resume-queue, ready-to-enter, new-version, rate-limit,
        retryable dispatch/session modals (e.g. code 21002), connection errors, and
        in-flight startup masks.

        Returns a structured dict with keys:
        ``dismissed``, ``in_flight``, ``kind``, ``marker``, ``button``, ``backoff_sec``.
        """
        empty: dict[str, Any] = {
            "dismissed": False,
            "in_flight": False,
            "kind": "",
            "marker": "",
            "button": "",
            "backoff_sec": 0.0,
        }
        agree = self._accept_agreement_modal()
        if agree.get("accepted"):
            return {
                **empty,
                "dismissed": True,
                "kind": "agreement",
                "marker": str(agree.get("excerpt") or "")[:60],
                "button": str(agree.get("button") or agree.get("label") or ""),
            }
        if agree.get("found") and agree.get("disabled"):
            return {
                **empty,
                "dismissed": True,
                "kind": "agreement_pending",
                "marker": str(agree.get("excerpt") or "")[:60],
                "button": str(agree.get("button") or agree.get("label") or ""),
            }

        snap = self._collect_page_snapshot()
        text = snap.get("combined_text", "")
        if "有正在进行中的排队" in text:
            res = self._click_text_button(["继续排队", "继续", "确定", "确认"])
            if res.get("clicked"):
                return {
                    **empty,
                    "dismissed": True,
                    "kind": "resume_queue",
                    "marker": "有正在进行中的排队",
                    "button": str(res.get("label") or ""),
                }
        if "排队完成" in text:
            res = self._click_text_button(["进入游戏", "点击进入游戏", "立即进入"])
            if res.get("clicked"):
                return {
                    **empty,
                    "dismissed": True,
                    "kind": "queue_ready",
                    "marker": "排队完成",
                    "button": str(res.get("label") or ""),
                }

        # Code 12107: new cloud web version requires page refresh
        version_marker = next((m for m in NEW_VERSION_MODAL_MARKERS if m in text), "")
        if version_marker:
            res = self._click_text_button(["刷新页面", "立即刷新", "确定"])
            btn_label = str(res.get("label") or "")
            if not res.get("clicked"):
                cap = self._capture()
                eval_fn = getattr(cap, "evaluate_js", None) if (cap is not None and cap.connected()) else None
                if callable(eval_fn):
                    try:
                        eval_fn("() => { window.location.reload(); return true; }")
                        btn_label = "window.location.reload"
                    except Exception:
                        pass
            logger.info(
                "Handled Hypergryph new-version modal %r via %r; backing off %.1fs before retry.",
                version_marker,
                btn_label or "reload",
                DEFAULT_NEW_VERSION_BACKOFF,
            )
            return {
                **empty,
                "dismissed": True,
                "kind": "new_version",
                "marker": version_marker,
                "button": btn_label,
                "backoff_sec": DEFAULT_NEW_VERSION_BACKOFF,
            }

        # Retryable session/dispatch/queue/runtime modals (code 21002, 21003, 22001-22003, 6076, etc.)
        retry_marker = next((m for m in SESSION_RETRY_MODAL_MARKERS if m in text), "")
        if retry_marker:
            backoff = (
                DEFAULT_DATA_PROCESSING_BACKOFF
                if any(m in text for m in DATA_PROCESSING_MODAL_MARKERS)
                else DEFAULT_SESSION_RETRY_BACKOFF
            )
            res = self._click_text_button(["知道了", "我知道了", "确定", "确认"])
            if res.get("clicked"):
                btn_label = str(res.get("label") or "")
                logger.info(
                    "Dismissed Hypergryph retryable modal %r via %r; backing off %.1fs before retrying start.",
                    retry_marker,
                    btn_label,
                    backoff,
                )
                return {
                    **empty,
                    "dismissed": True,
                    "kind": "session_retry",
                    "marker": retry_marker,
                    "button": btn_label,
                    "backoff_sec": backoff,
                }
            # Modal text is visible even if button is still animating; never click-through onto 开始游戏
            return {
                **empty,
                "dismissed": True,
                "kind": "session_retry_pending",
                "marker": retry_marker,
                "backoff_sec": min(backoff, 4.0),
            }

        # Prior cloud session ended / kicked modal (e.g. "您已在其他设备登录云游戏，本次游戏结束")
        ended_marker = next((m for m in CLOUD_SESSION_ENDED_MARKERS if m in text), "")
        if ended_marker:
            res = self._click_text_button(["知道了", "我知道了", "确定", "确认"])
            btn_label = str(res.get("label") or "")
            if res.get("clicked"):
                logger.info(
                    "Dismissed Hypergryph session-ended modal %r via %r; backing off %.1fs before restarting.",
                    ended_marker,
                    btn_label,
                    DEFAULT_SESSION_RETRY_BACKOFF,
                )
                return {
                    **empty,
                    "dismissed": True,
                    "kind": "session_ended",
                    "marker": ended_marker,
                    "button": btn_label,
                    "backoff_sec": DEFAULT_SESSION_RETRY_BACKOFF,
                }
            return {
                **empty,
                "dismissed": True,
                "kind": "session_ended_pending",
                "marker": ended_marker,
                "backoff_sec": min(DEFAULT_SESSION_RETRY_BACKOFF, 4.0),
            }

        # Code 12105 rate-limit toast: suppress clicking 开始游戏 and back off
        rate_marker = next((m for m in RATE_LIMIT_TOAST_MARKERS if m in text), "")
        if rate_marker:
            now = time.monotonic()
            if (now - self._last_rate_limit_log_at) >= 5.0:
                self._last_rate_limit_log_at = now
                logger.info(
                    "Detected Hypergryph rate-limit toast %r; backing off %.1fs before retrying start.",
                    rate_marker,
                    DEFAULT_RATE_LIMIT_BACKOFF,
                )
            return {
                **empty,
                "dismissed": True,
                "kind": "rate_limit",
                "marker": rate_marker,
                "backoff_sec": DEFAULT_RATE_LIMIT_BACKOFF,
            }

        conn_marker = next((m for m in CONNECTION_ERROR_MARKERS if m in text), "")
        if conn_marker:
            res = self._click_text_button(["重试连接", "重新连接", "知道了", "确定", "退出游戏"])
            if res.get("clicked"):
                btn_label = str(res.get("label") or "")
                backoff = DEFAULT_CONNECTION_ERROR_BACKOFF if btn_label in ("知道了", "确定", "退出游戏") else 0.0
                logger.info(
                    "Dismissed Hypergryph connection modal %r via %r (backoff=%.1fs).",
                    conn_marker,
                    btn_label,
                    backoff,
                )
                return {
                    **empty,
                    "dismissed": True,
                    "kind": "connection_error",
                    "marker": conn_marker,
                    "button": btn_label,
                    "backoff_sec": backoff,
                }

        if "点击空白处继续" in text:
            cap = self._capture()
            if cap is not None and cap.connected():
                cap.remote_click(cap.width / 2, cap.height / 2)
                return {
                    **empty,
                    "dismissed": True,
                    "kind": "click_to_continue",
                    "marker": "点击空白处继续",
                }

        # In-flight startup mask (e.g. "正在检测网络环境"): do not click 开始游戏 while active
        inflight_marker = next((m for m in INFLIGHT_STARTUP_MARKERS if m in text), "")
        if inflight_marker:
            now = time.monotonic()
            if (now - self._last_startup_inflight_log_at) >= 8.0:
                self._last_startup_inflight_log_at = now
                logger.info(
                    "Hypergryph cloud startup in flight (%r); waiting without re-clicking start button.",
                    inflight_marker,
                )
            return {
                **empty,
                "in_flight": True,
                "kind": "startup_in_flight",
                "marker": inflight_marker,
                "backoff_sec": 4.0,
            }

        return empty

    def exit_game(self, *, timeout: float = 2.5) -> bool:
        """Best-effort graceful cloud game/queue exit before browser teardown.

        Invokes Hypergryph's UI exit flow (``退出游戏`` -> ``确认退出`` / ``取消排队``)
        so Welink sends ``用户主动退出`` and the backend releases the cloud session cleanly
        instead of holding it in ``21002`` (``您上次游戏的数据正在火速处理中``).
        Strictly bounded by ``timeout`` and never raises.
        """
        cap = self._capture()
        if cap is None or not cap.connected():
            return False
        with self._lock:
            cur_state = self.state
        if cur_state not in ("in_game", "in_queue"):
            return False

        deadline = time.monotonic() + max(0.2, min(5.0, float(timeout)))

        def _remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        try:
            # 1. If a page exposes gameManager.exitGame globally, call it first as a fast path
            eval_fn = getattr(cap, "evaluate_js", None)
            if callable(eval_fn) and _remaining() > 0.1:
                try:
                    called = eval_fn(
                        "() => { try { const gm = window.gameManager || (window.__CLOUD_GAME__ && window.__CLOUD_GAME__.gameManager);"
                        " if (gm && typeof gm.exitGame === 'function') { gm.exitGame(1); return true; } } catch (e) {} return false; }"
                    )
                    if called is True:
                        logger.info("Triggered Hypergryph graceful exitGame(1) via JS handle.")
                        sleep_for = min(0.4, _remaining())
                        if sleep_for > 0:
                            time.sleep(sleep_for)
                        return True
                except Exception:
                    pass

            # 2. Queue exit path
            if cur_state == "in_queue" and _remaining() > 0.1:
                clicked = self._click_text_button(["取消排队", "退出排队"])
                if clicked.get("clicked"):
                    sleep_for = min(0.35, max(0.0, _remaining() - 0.1))
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    if _remaining() > 0.02:
                        self._click_text_button(["确认取消", "确认退出", "确定", "确认"])
                    logger.info("Requested graceful Hypergryph queue exit via UI.")
                    sleep_for = min(0.35, _remaining())
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    return True
                return False

            # 3. In-game exit path: click "退出游戏" directly or open floating menu first
            clicked_exit = self._click_text_button(["退出游戏"])
            if not clicked_exit.get("clicked") and _remaining() > 0.4:
                # Best-effort click on floating menu toggle button if menu is collapsed
                try:
                    cap.evaluate_all_frames(
                        """() => {
                            const isVis = (el) => {
                                if (!el) return false;
                                const st = window.getComputedStyle(el);
                                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                                const r = el.getBoundingClientRect();
                                return r.width >= 16 && r.height >= 16 && r.width <= 120 && r.height <= 120;
                            };
                            const cands = Array.from(document.querySelectorAll(
                                'button, [role="button"], [class*="float"], [class*="ball"], [class*="menuTrigger"], [class*="menuBtn"]'
                            ));
                            for (const el of cands) {
                                if (!isVis(el)) continue;
                                const meta = (
                                    String(el.getAttribute && el.getAttribute('aria-label') || '') + ' ' +
                                    String(el.getAttribute && el.getAttribute('title') || '') + ' ' +
                                    String(el.className || '')
                                ).toLowerCase();
                                if (/(悬浮|菜单|工具|控制|float|ball|menutrigger|menubtn)/.test(meta)) {
                                    el.click();
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    )
                except Exception:
                    pass
                sleep_for = min(0.3, max(0.0, _remaining() - 0.15))
                if sleep_for > 0:
                    time.sleep(sleep_for)
                if _remaining() > 0.05:
                    clicked_exit = self._click_text_button(["退出游戏"])

            if clicked_exit.get("clicked"):
                sleep_for = min(0.35, max(0.0, _remaining() - 0.1))
                if sleep_for > 0:
                    time.sleep(sleep_for)
                if _remaining() > 0.02:
                    self._click_text_button(["确认退出", "确定", "确认"])
                logger.info("Requested graceful Hypergryph in-game exit via UI.")
                sleep_for = min(0.5, _remaining())
                if sleep_for > 0:
                    time.sleep(sleep_for)
                return True
        except Exception as e:
            logger.debug("Best-effort Hypergryph exit_game() ignored error: %s", e)
        return False

    # ── Enter game & queue polling ──

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
        poll_interval: float = 1.5,
        on_quota: Callable[[dict[str, Any]], None] | None = None,
        login_hydration_grace: float | None = None,
        start_click_cooldown: float = DEFAULT_START_CLICK_COOLDOWN,
        post_queue_cooldown: float | None = None,
        retry_backoff_sec: float | None = None,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器尚未启动")

        def _check_and_report_quota(st_obj: dict[str, Any]) -> None:
            q = st_obj.get("cloud_quota")
            if not isinstance(q, dict):
                with self._lock:
                    q = dict(self.cloud_quota)
            if q.get("checked") and callable(on_quota):
                try:
                    on_quota(dict(q))
                except Exception as cb_err:
                    logger.debug("on_quota callback failed: %s", cb_err)
            if q.get("exhausted") is True:
                raise CloudPlaytimeExhaustedError(CLOUD_NO_PLAYTIME_MESSAGE, cloud_quota=q)

        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))
        eff_start_cooldown = max(0.0, float(start_click_cooldown))
        if post_queue_cooldown is not None:
            eff_post_queue_cooldown = max(0.0, float(post_queue_cooldown))
        else:
            eff_post_queue_cooldown = (
                max(eff_start_cooldown, DEFAULT_POST_QUEUE_START_COOLDOWN)
                if eff_start_cooldown >= 1.0
                else eff_start_cooldown
            )
        start_time = time.monotonic()
        deadline = start_time + max(10.0, max_wait)
        next_start_click_at = 0.0
        loading_since = start_time
        need_login_since: float | None = None
        seen_logged_in = False
        promoted_on_enter = False

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "state": self.state, "message": "已取消进入游戏"}

            st = self.inspect_state()
            state = st.get("state")

            if state == "maintenance":
                info = self.maintenance_info or {}
                raise ServerMaintenanceError(
                    "检测到《云·终末地》服务器正在维护",
                    detail=str(info.get("detail") or self.detail),
                    screenshot_path=str(info.get("screenshot_path") or ""),
                )

            if state == "need_login":
                agree = self._accept_agreement_modal()
                if agree.get("accepted"):
                    need_login_since = None
                    time.sleep(min(0.5, max(0.05, float(poll_interval))))
                    continue
                with self._lock:
                    meta = dict(self._last_inspect_meta)
                if agree.get("found") and agree.get("disabled"):
                    now = time.monotonic()
                    if need_login_since is None:
                        need_login_since = now
                    eff_wait = min(15.0, max(0.5, (deadline - start_time) * 0.5))
                    if (now - need_login_since) < eff_wait:
                        time.sleep(min(0.5, max(0.05, float(poll_interval))))
                        continue
                hard_unauth = (
                    seen_logged_in
                    or bool(meta.get("session_expired"))
                    or bool(meta.get("login_dialog_visible"))
                )
                if not hard_unauth:
                    now = time.monotonic()
                    first_wait = need_login_since is None
                    if first_wait:
                        need_login_since = now
                    if login_hydration_grace is not None:
                        eff_grace = max(0.0, float(login_hydration_grace))
                    else:
                        base_grace = 15.0 if (meta.get("has_token") or meta.get("has_sdk_token")) else 2.5
                        eff_grace = min(base_grace, max(0.5, (deadline - start_time) * 0.5))
                    if (now - need_login_since) < eff_grace:
                        log_fn = logger.info if first_wait else logger.debug
                        log_fn(
                            "Transient need_login during SPA hydration (has_token=%s, has_sdk_token=%s, elapsed=%.2fs/%.2fs, excerpt=%r); waiting...",
                            bool(meta.get("has_token")),
                            bool(meta.get("has_sdk_token")),
                            now - need_login_since,
                            eff_grace,
                            str(meta.get("text_excerpt") or "")[:80],
                        )
                        time.sleep(min(0.5, max(0.05, float(poll_interval))))
                        continue
                logger.warning(
                    "Cloud login required (seen_logged_in=%s, hard_unauth=%s, meta=%s)",
                    seen_logged_in,
                    hard_unauth,
                    meta,
                )
                raise CloudLoginRequiredError("《云·终末地》登录态不存在或已过期，请先通过 Web 控制台扫码或手机号登录")

            if state in ("logged_in_lobby", "in_queue", "in_game"):
                seen_logged_in = True
                need_login_since = None
                if not promoted_on_enter:
                    self._persist_confirmed_login(cap, account_tag=account_tag, save_snapshot=False)
                    promoted_on_enter = True

            _check_and_report_quota(st)

            if state == "in_game":
                self._consecutive_stream_loss_checks = 0
                self._persist_confirmed_login(cap, account_tag=account_tag, save_snapshot=True, force_snapshot=True)
                cap.focus_game_surface()
                return {"ok": True, "state": "in_game", "message": "已成功进入《云·终末地》"}

            # Dismiss transient prompts / retryable dispatch modals / in-flight startup masks
            modal_res = self._dismiss_transient_modals()
            if isinstance(modal_res, dict):
                raw_backoff = float(modal_res.get("backoff_sec") or 0.0)
                if raw_backoff > 0.0:
                    kind = str(modal_res.get("kind") or "")
                    if retry_backoff_sec is not None and kind in (
                        "session_retry",
                        "session_retry_pending",
                        "session_ended",
                        "session_ended_pending",
                        "rate_limit",
                        "new_version",
                        "connection_error",
                    ):
                        eff_backoff = max(0.0, float(retry_backoff_sec))
                    elif kind == "startup_in_flight":
                        eff_backoff = min(raw_backoff, eff_start_cooldown)
                    else:
                        eff_backoff = raw_backoff
                    next_start_click_at = max(next_start_click_at, time.monotonic() + eff_backoff)
                if modal_res.get("dismissed"):
                    time.sleep(min(1.0, max(0.05, float(poll_interval))))
                    continue
                if modal_res.get("in_flight"):
                    time.sleep(max(0.05, float(poll_interval)))
                    continue
            elif modal_res:
                time.sleep(min(1.0, max(0.05, float(poll_interval))))
                continue

            if state == "logged_in_lobby":
                now_mono = time.monotonic()
                if now_mono >= next_start_click_at:
                    has_connecting_fn = getattr(cap, "has_connecting_or_live_webrtc", None)
                    if callable(has_connecting_fn) and bool(has_connecting_fn()):
                        guard_backoff = min(max(eff_start_cooldown, 0.2), 6.0)
                        next_start_click_at = max(next_start_click_at, now_mono + guard_backoff)
                        if (now_mono - self._last_connecting_guard_log_at) >= 8.0:
                            self._last_connecting_guard_log_at = now_mono
                            logger.info(
                                "Cloud WebRTC session already connecting/mounted; deferring duplicate start click for %.1fs.",
                                guard_backoff,
                            )
                    else:
                        clicked = self._click_text_button(
                            ["开始游戏", "进入游戏", "立即体验", "启动游戏"],
                            require_unobscured=True,
                        )
                        if clicked.get("clicked"):
                            logger.info("Clicked cloud game start button: %s", clicked.get("label"))
                            next_start_click_at = time.monotonic() + eff_start_cooldown
            elif state == "in_queue":
                # Continuously extend start-click cooldown while queued so the 10-15s
                # post-queue Welink WebRTC startup transition never triggers a duplicate
                # "开始游戏" click that self-kicks the newly allocated cloud session.
                next_start_click_at = max(next_start_click_at, time.monotonic() + eff_post_queue_cooldown)
                q = self.queue_info or {}
                if q.get("ready_to_enter"):
                    self._click_text_button(["进入游戏", "点击进入游戏", "立即进入"])
                    next_start_click_at = max(next_start_click_at, time.monotonic() + eff_post_queue_cooldown)
                logger.info("Waiting in《云·终末地》queue: %s", q.get("excerpt", "")[:80])
            elif state == "loading":
                if time.monotonic() - loading_since > 25.0:
                    self._click_text_button(["开始游戏", "重新加载"], require_unobscured=True)
                    loading_since = time.monotonic()

            time.sleep(max(0.05, float(poll_interval)))

        return {"ok": False, "state": self.state, "message": f"等待进入《云·终末地》超时 ({int(max_wait)}s)"}

    # ── Session persistence snapshot ──

    def _persist_confirmed_login(
        self,
        cap: Any | None = None,
        *,
        account_tag: str | None = None,
        save_snapshot: bool = False,
        force_snapshot: bool = False,
    ) -> int:
        """Promote session cookies to persistent storage and optionally save a storage snapshot."""
        target_cap = cap if cap is not None else self._capture()
        if target_cap is None or not target_cap.connected():
            return 0
        promoted = 0
        promote_fn = getattr(target_cap, "promote_session_cookies", None)
        if callable(promote_fn):
            try:
                res = promote_fn()
                if isinstance(res, int):
                    promoted = res
            except Exception as e:
                logger.debug("Promoting session cookies failed: %s", e)

        if save_snapshot:
            eff_tag = sanitize_account_tag(
                account_tag or str(getattr(target_cap, "account_tag", "") or "default")
            )
            now = time.monotonic()
            should_save = force_snapshot or promoted > 0 or (
                eff_tag != self._last_snapshot_tag or (now - self._last_snapshot_saved_at) >= 15.0
            )
            if should_save:
                saved = self.save_session_snapshot(account_tag=eff_tag)
                if saved is not None:
                    self._last_snapshot_saved_at = now
                    self._last_snapshot_tag = eff_tag
        return promoted

    def save_session_snapshot(self, account_tag: str = "default") -> Path | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        try:
            state = cap.export_storage_state()
            if not state:
                return None
            safe = sanitize_account_tag(account_tag)
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{safe}.json"
            out.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            return out
        except Exception as e:
            logger.debug("Saving session snapshot failed: %s", e)
            return None

    # ── Captcha & QR Code extraction ──

    def _find_visible_box(self, selectors: list[str]) -> dict[str, Any] | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """(selectors) => {
            for (const sel of selectors) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width >= 60 && r.height >= 60) {
                        return { selector: sel, x: r.left, y: r.top, width: r.width, height: r.height };
                    }
                }
            }
            return null;
        }"""
        frames = cap.evaluate_all_frames(script, selectors)
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("width", 0) >= 60:
                ox, oy = item.get("offset") or [0.0, 0.0]
                return {
                    "selector": res["selector"],
                    "frame_url": item.get("url", ""),
                    "x": float(res["x"]) + float(ox),
                    "y": float(res["y"]) + float(oy),
                    "width": float(res["width"]),
                    "height": float(res["height"]),
                }
        return None

    def _find_qrcode_element(self) -> dict[str, Any] | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """() => {
            const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 90 && r.height >= 90 && r.width <= 480 && r.height <= 480;
            };
            const isSquare = (r) => Math.abs(r.width - r.height) <= Math.max(24, r.width * 0.25);
            const hasRealContent = (el) => {
                if (el.tagName === 'IMG') {
                    // Reject 1x1 transparent placeholder (hg-account-web-sdk renders a 1x1 PNG before QR loads)
                    return Boolean(el.complete && Number(el.naturalWidth || 0) >= 64 && Number(el.naturalHeight || 0) >= 64);
                }
                if (el.tagName === 'CANVAS') {
                    return Number(el.width || 0) >= 64 && Number(el.height || 0) >= 64;
                }
                return false;
            };
            const extractDataUrl = (el) => {
                try {
                    if (el.tagName === 'CANVAS') return el.toDataURL('image/png');
                    if (String(el.src || '').startsWith('data:image/')) return el.src;
                } catch (e) {}
                return '';
            };
            const readOverlayFlags = (el) => {
                let expired = false;
                let scanned = false;
                try {
                    const container = el.closest("[class*='scanLogin'], [class*='mainWrapper']") || el.parentElement;
                    const overlay = container ? container.querySelector("[class*='statusWrapper'][class*='visible']") : null;
                    if (overlay) {
                        const txt = String(overlay.textContent || '');
                        if (txt.includes('已过期')) expired = true;
                        if (txt.includes('扫码成功') || txt.includes('确认登录')) scanned = true;
                    }
                } catch (e) {}
                return { expired, scanned };
            };
            const isExcluded = (el) => {
                const alt = String(el.alt || '');
                if (alt.includes('分享') || alt.includes('支付')) return true;
                let cur = el;
                for (let depth = 0; cur && depth < 5; depth++, cur = cur.parentElement) {
                    const cls = String(cur.className || '').toLowerCase();
                    if (
                        cls.includes('qrcodebtn') ||
                        cls.includes('supportedapps') ||
                        cls.includes('share') ||
                        cls.includes('pay_') ||
                        cls.includes('payment')
                    ) {
                        return true;
                    }
                }
                return false;
            };

            // 1. Exact Hypergryph Account Web SDK QR element (scanLogin -> img.qrcodeImage / canvas)
            const sdkEls = Array.from(document.querySelectorAll("img[class*='qrcodeImage'], [class*='scanLogin'] img[class*='qrcode'], [class*='scanLogin'] canvas"));
            for (const el of sdkEls) {
                if (!isVisible(el) || isExcluded(el) || !hasRealContent(el)) continue;
                const r = el.getBoundingClientRect();
                if (!isSquare(r)) continue;
                const flags = readOverlayFlags(el);
                return {
                    tag: el.tagName,
                    x: r.left, y: r.top, width: r.width, height: r.height,
                    data_url: extractDataUrl(el),
                    expired: flags.expired,
                    scanned: flags.scanned,
                };
            }

            // 2. Fallback: visible square canvas/img inside explicit QR-named containers (excluding corner toggle & share/pay QR)
            const qrHints = ['qr', 'qrcode', 'scan', 'code'];
            const candidates = Array.from(document.querySelectorAll('canvas, img'));
            for (const el of candidates) {
                if (!isVisible(el) || isExcluded(el) || !hasRealContent(el)) continue;
                const r = el.getBoundingClientRect();
                if (!isSquare(r)) continue;
                const parent = el.parentElement;
                const grand = parent ? parent.parentElement : null;
                const meta = (
                    String(el.id || '') + ' ' +
                    String(el.className || '') + ' ' +
                    String(el.alt || '') + ' ' +
                    String(parent ? parent.className : '') + ' ' +
                    String(grand ? grand.className : '')
                ).toLowerCase();
                if (qrHints.some((h) => meta.includes(h))) {
                    const flags = readOverlayFlags(el);
                    return {
                        tag: el.tagName,
                        x: r.left, y: r.top, width: r.width, height: r.height,
                        data_url: extractDataUrl(el),
                        expired: flags.expired,
                        scanned: flags.scanned,
                    };
                }
            }
            return null;
        }"""
        frames = cap.evaluate_all_frames(script)
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("width", 0) >= 90:
                ox, oy = item.get("offset") or [0.0, 0.0]
                return {
                    "tag": res.get("tag", ""),
                    "frame_url": item.get("url", ""),
                    "x": float(res["x"]) + float(ox),
                    "y": float(res["y"]) + float(oy),
                    "width": float(res["width"]),
                    "height": float(res["height"]),
                    "data_url": str(res.get("data_url") or ""),
                    "expired": bool(res.get("expired", False)),
                    "scanned": bool(res.get("scanned", False)),
                }
        return None

    def _click_qr_switch_button(self) -> bool:
        """Click the QR-login switcher inside Hypergryph's login modal.

        On desktop viewports (1920x1080), hg-account-web-sdk hides ``.scanLoginButton`` (display:none)
        and only exposes the bottom-left corner icon ``.qrcodeBtn`` whose tooltip has ``opacity: 0``.
        """
        cap = self._capture()
        if cap is None or not cap.connected():
            return False
        try:
            res = cap.find_frame_and_click(QR_SWITCH_BUTTON_SELECTORS, timeout_ms=1000)
            if isinstance(res, dict) and res.get("clicked"):
                return True
        except Exception:
            pass
        clicked = self._click_text_button(["扫码登录", "二维码登录"])
        return bool(clicked.get("clicked"))

    def _click_qr_refresh_button(self) -> bool:
        cap = self._capture()
        if cap is None or not cap.connected():
            return False
        try:
            res = cap.find_frame_and_click(QR_REFRESH_SELECTORS, timeout_ms=1000)
            if isinstance(res, dict) and res.get("clicked"):
                return True
        except Exception:
            pass
        clicked = self._click_text_button(["点击刷新", "刷新", "重新获取"])
        return bool(clicked.get("clicked"))

    def _is_scan_login_view_visible(self) -> bool:
        cap = self._capture()
        if cap is None or not cap.connected():
            return False
        try:
            res = cap.has_visible_selector_in_frames(["[class*='scanLogin']"], timeout_ms=300)
            return bool(isinstance(res, dict) and res.get("found"))
        except Exception:
            return False

    def login_get_qrcode(
        self,
        *,
        refresh_if_expired: bool = True,
        force_refresh: bool = False,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {
                "ok": False,
                "available": False,
                "logged_in": False,
                "qrcode_available": False,
                "state": "stopped",
                "stage": "stopped",
                "message": "无头浏览器尚未启动",
            }

        cur_state = self.inspect_state()
        if not cur_state.get("logged_in") and cur_state.get("state") not in ("in_game", "in_queue", "maintenance"):
            agree = self._accept_agreement_modal()
            if agree.get("accepted"):
                time.sleep(0.6)
                cur_state = self.inspect_state()
        if cur_state.get("logged_in"):
            self._persist_confirmed_login(cap, save_snapshot=True)
            self._last_login_stage = "logged_in"
            return {
                "ok": False,
                "available": False,
                "logged_in": True,
                "qrcode_available": False,
                "state": cur_state.get("state"),
                "stage": "logged_in",
                "message": "当前已处于登录状态，无需扫码",
            }

        snap = self._collect_page_snapshot()
        text = snap.get("combined_text", "")
        qr = self._find_qrcode_element()
        expired_or_err = (
            "二维码已过期" in text
            or "网络不给力" in text
            or bool(qr and qr.get("expired"))
        )

        if expired_or_err and (refresh_if_expired or force_refresh):
            self._click_qr_refresh_button()
            time.sleep(0.4)
            qr = None
        elif force_refresh and qr is not None:
            # Force-regenerate QR inside hg-account-web-sdk by toggling back -> QR tab when possible
            if self._is_scan_login_view_visible():
                try:
                    back = cap.find_frame_and_click(QR_BACK_BUTTON_SELECTORS, timeout_ms=800)
                except Exception:
                    back = {}
                if isinstance(back, dict) and back.get("clicked"):
                    time.sleep(0.3)
                    self._click_qr_switch_button()
                    time.sleep(0.4)
                    qr = None

        deadline = time.monotonic() + max(2.0, float(timeout))
        if qr is None:
            # Step 1: Ensure login modal is open on the page
            if not self._has_login_dialog_visible() and not self._is_scan_login_view_visible():
                self._click_text_button(["开始游戏", "用户中心", "登录", "立即登录", "注册/登录"])
                modal_deadline = min(deadline, time.monotonic() + 4.0)
                while time.monotonic() < modal_deadline:
                    qr = self._find_qrcode_element()
                    if qr is not None or self._has_login_dialog_visible() or self._is_scan_login_view_visible():
                        break
                    time.sleep(0.25)

            # Step 2: If Hypergryph quick-login prompt is shown, switch to normal login
            if qr is None:
                snap = self._collect_page_snapshot()
                text = snap.get("combined_text", "")
                if "登录其他账号" in text:
                    self._click_text_button(["登录其他账号"])
                    time.sleep(0.4)

            # Step 3: Switch from default phone-SMS tab to QR-code login tab
            if qr is None and not self._is_scan_login_view_visible():
                self._click_qr_switch_button()
                time.sleep(0.3)

            # Step 4: Poll until Hypergryph SDK finishes genLoginScanUrl + QR canvas rendering
            refreshed_once = False
            while qr is None and time.monotonic() < deadline:
                qr = self._find_qrcode_element()
                if qr is not None:
                    break
                snap = self._collect_page_snapshot()
                text = snap.get("combined_text", "")
                if ("二维码已过期" in text or "网络不给力" in text) and not refreshed_once:
                    self._click_qr_refresh_button()
                    refreshed_once = True
                elif not self._is_scan_login_view_visible() and self._has_login_dialog_visible():
                    self._click_qr_switch_button()
                else:
                    st_now = self.inspect_state()
                    if st_now.get("logged_in"):
                        self._persist_confirmed_login(cap, save_snapshot=True)
                        self._last_login_stage = "logged_in"
                        return {
                            "ok": True,
                            "available": False,
                            "logged_in": True,
                            "qrcode_available": False,
                            "state": st_now.get("state"),
                            "stage": "logged_in",
                            "message": "已登录",
                        }
                time.sleep(0.3)

        if qr is None:
            st_end = self.inspect_state()
            logged_in_end = bool(st_end.get("logged_in"))
            return {
                "ok": False,
                "available": False,
                "logged_in": logged_in_end,
                "qrcode_available": False,
                "state": st_end.get("state"),
                "stage": "logged_in" if logged_in_end else self._last_login_stage,
                "message": "当前页面未检测到登录二维码（请点击「刷新二维码」或「重新拉起登录弹窗」重试）",
            }

        snap_end = self._collect_page_snapshot()
        text_end = snap_end.get("combined_text", "")
        expired = bool(qr.get("expired") or ("二维码已过期" in text_end))
        scanned = bool(qr.get("scanned") or ("扫码成功" in text_end))
        self._last_login_stage = "qrcode_scanned" if scanned else ("qrcode_expired" if expired else "qrcode_ready")
        return {
            "ok": True,
            "available": True,
            "logged_in": False,
            "qrcode_available": True,
            "state": "need_login",
            "stage": self._last_login_stage,
            "message": "扫码成功，请在手机上确认登录" if scanned else ("二维码已过期，请点击刷新" if expired else "请使用鹰角/森空岛 App 扫描二维码登录"),
            "box": {"x": qr["x"], "y": qr["y"], "width": qr["width"], "height": qr["height"]},
            "expired": expired,
            "scanned": scanned,
            "data_url_present": bool(qr.get("data_url")),
        }

    def login_get_qrcode_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        qr = self._find_qrcode_element()
        if qr is None:
            self._click_qr_switch_button()
            deadline = time.monotonic() + 3.0
            while qr is None and time.monotonic() < deadline:
                time.sleep(0.3)
                qr = self._find_qrcode_element()
        if qr is None:
            return None
        data_url = str(qr.get("data_url") or "")
        if data_url.startswith("data:image/") and "," in data_url:
            try:
                raw = base64.b64decode(data_url.split(",", 1)[1])
                # Reject tiny 1x1 transparent PNG placeholders (~68 bytes)
                if len(raw) >= 200 and raw.startswith((b"\x89PNG", b"\xff\xd8\xff", b"RIFF")):
                    return raw
            except Exception:
                pass
        return cap.capture_clip_png(qr["x"] - 8, qr["y"] - 8, qr["width"] + 16, qr["height"] + 16)

    # ── Stepwise Phone / SMS / Password / Captcha Login (aligned with OK-WW API) ──

    def login_status(self) -> dict[str, Any]:
        cap = self._capture()
        connected = bool(cap is not None and cap.connected())

        def _evaluate() -> tuple[dict[str, Any], Any, Any, bool, dict[str, Any], dict[str, Any], str | None, bool]:
            st_cur = self.inspect_state()
            c_box = self._find_visible_box(CAPTCHA_SELECTORS) if connected else None
            q_box = self._find_qrcode_element() if connected else None
            d_vis = self._has_login_dialog_visible() if connected else False
            p_vis = cap.has_visible_selector_in_frames(PHONE_INPUT_SELECTORS) if connected else {"found": False}
            auth_cur = cap.get_auth_signals() if connected else {}
            r_state = st_cur.get("state")
            has_ui = bool(c_box or q_box or d_vis or p_vis.get("found"))
            if r_state in ("in_queue", "in_game"):
                is_in = True
            elif r_state == "logged_in_lobby":
                is_in = not has_ui
            else:
                is_in = False
            return st_cur, c_box, q_box, d_vis, p_vis, auth_cur, r_state, is_in

        st, captcha_box, qr_box, dialog_vis, phone_vis, auth, raw_state, logged_in = _evaluate()
        agreement_accepted = False
        agreement_pending = False
        if connected and raw_state not in ("in_game", "in_queue", "maintenance") and not captcha_box:
            agree = self._accept_agreement_modal()
            if agree.get("accepted"):
                agreement_accepted = True
                time.sleep(0.6)
                st, captcha_box, qr_box, dialog_vis, phone_vis, auth, raw_state, logged_in = _evaluate()
            elif agree.get("found") and agree.get("disabled"):
                agreement_pending = True

        eff_state = raw_state if (logged_in or raw_state != "logged_in_lobby") else "need_login"
        if logged_in and connected:
            self._persist_confirmed_login(cap, save_snapshot=True)
            self._last_login_stage = "logged_in"

        qr_stage = (
            "qrcode_scanned"
            if (qr_box and qr_box.get("scanned"))
            else ("qrcode_expired" if (qr_box and qr_box.get("expired")) else "qrcode_ready")
        )
        stage = "logged_in" if logged_in else (
            "captcha" if captcha_box else (
                qr_stage if qr_box else (
                    "login_dialog" if (dialog_vis or phone_vis.get("found")) else self._last_login_stage
                )
            )
        )
        return {
            "ok": True,
            "logged_in": logged_in,
            "has_token": bool(auth.get("has_token")),
            "state": eff_state,
            "stage": stage,
            "login_dialog_visible": bool(dialog_vis or phone_vis.get("found") or qr_box),
            "qrcode_available": bool(qr_box),
            "captcha_required": bool(captcha_box),
            "agreement_accepted": agreement_accepted,
            "agreement_pending": agreement_pending,
            "captcha": {"active": bool(captcha_box), "box": captcha_box, "hint": "请完成人机滑块/点选验证" if captcha_box else ""},
            "sms_countdown": 0,
            "error_message": self._last_login_error,
            "cloud_quota": dict(st.get("cloud_quota") or default_cloud_quota()),
            "message": (
                "已登录"
                if logged_in
                else (
                    "检测到协议弹窗，等待同意按钮可用"
                    if agreement_pending
                    else (
                        "扫码成功，请在手机上确认登录"
                        if stage == "qrcode_scanned"
                        else (st.get("detail") or "未登录")
                    )
                )
            ),
        }

    def login_open(self, *, force: bool = False, timeout: float = 8.0, poll_interval: float = 0.4) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "logged_in": False, "message": "无头浏览器尚未启动"}

        st = self.login_status()
        if st.get("logged_in") and not force:
            return {**st, "ok": True, "message": "当前已处于登录状态"}

        if st.get("logged_in") and force:
            # Attempt graceful logout via 用户中心 -> 退出登录 -> 确认 before reopening login modal
            self._click_text_button(["用户中心"])
            time.sleep(0.4)
            if self._click_text_button(["退出登录"]).get("clicked"):
                time.sleep(0.4)
                self._click_text_button(["确认", "确定"])
                time.sleep(0.8)

        deadline = time.monotonic() + max(1.0, float(timeout))
        if not self._has_login_dialog_visible():
            self._click_text_button(["开始游戏", "用户中心", "登录", "立即登录", "注册/登录", "手机号登录"])
        while time.monotonic() < deadline:
            if force:
                snap = self._collect_page_snapshot()
                if "登录其他账号" in snap.get("combined_text", ""):
                    self._click_text_button(["登录其他账号"])
                    time.sleep(0.4)
            cur = self.login_status()
            if (cur.get("logged_in") and not force) or cur.get("login_dialog_visible") or cur.get("qrcode_available"):
                self._last_login_stage = cur.get("stage", "login_dialog")
                return {**cur, "ok": True, "message": "登录界面已就绪"}
            time.sleep(max(0.15, float(poll_interval)))

        cur = self.login_status()
        return {**cur, "ok": False, "message": "未检测到登录弹窗，请通过实时画面点击登录入口"}

    def login_input_phone(self, phone: str, *, agree: bool = True) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clean = re.sub(r"\D", "", str(phone or ""))
        if len(clean) < 7:
            return {"ok": False, "message": "请输入有效的手机号"}

        # Switch to phone/SMS tab if currently on QR tab
        res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._click_text_button(["验证码登录", "手机号登录", "短信登录", "其他登录方式", "密码登录"])
            time.sleep(0.5)
            res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._last_login_error = "未找到手机号输入框"
            return {"ok": False, "message": self._last_login_error}

        self._last_phone = clean
        if agree:
            cap.find_frame_and_click(AGREE_CHECKBOX_SELECTORS, only_if_unchecked=True)
        self._last_login_stage = "phone_entered"
        self._last_login_error = ""
        return {**self.login_status(), "ok": True, "message": "已填入手机号"}

    def login_send_code(self, *, timeout: float = 4.0, poll_interval: float = 0.4) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clicked = self._click_text_button(["获取验证码", "发送验证码", "重新获取"])
        if not clicked.get("clicked"):
            self._last_login_error = "未找到获取验证码按钮"
            return {"ok": False, "message": self._last_login_error}

        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            st = self.login_status()
            if st.get("captcha_required"):
                self._last_login_stage = "captcha"
                return {**st, "ok": True, "message": "已触发人机验证，请完成滑块/点选验证"}
            time.sleep(max(0.15, float(poll_interval)))

        self._last_login_stage = "code_sent"
        return {**self.login_status(), "ok": True, "message": "已触发发送短信验证码"}

    def login_get_captcha(self) -> dict[str, Any]:
        st = self.login_status()
        return {
            "ok": True,
            "captcha_required": bool(st.get("captcha_required")),
            "captcha": st.get("captcha"),
            "message": "检测到人机验证" if st.get("captcha_required") else "当前无活跃人机验证",
        }

    def login_get_captcha_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        box = self._find_visible_box(CAPTCHA_SELECTORS)
        if box is None:
            return None
        return cap.capture_clip_png(box["x"], box["y"], box["width"], box["height"])

    def login_interact_captcha(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        p = params or {}
        act = (action or "").strip().lower()
        box = self._find_visible_box(CAPTCHA_SELECTORS)
        ox = float(box["x"]) if (box and p.get("relative_to_box")) else 0.0
        oy = float(box["y"]) if (box and p.get("relative_to_box")) else 0.0

        if act == "refresh":
            refreshed = cap.find_frame_and_click([".geetest_refresh_1", ".geetest_refresh", "[class*='refresh']"], timeout_ms=800)
            if not (isinstance(refreshed, dict) and refreshed.get("clicked")):
                self._click_text_button(["刷新", "换一张"])
        elif act == "click":
            if box and "x_ratio" in p and "y_ratio" in p:
                cx = float(box["x"]) + float(p["x_ratio"]) * float(box["width"])
                cy = float(box["y"]) + float(p["y_ratio"]) * float(box["height"])
            else:
                cx = float(p["x"]) + ox
                cy = float(p["y"]) + oy
            cap.remote_click(cx, cy)
        elif act == "clicks":
            pts = p.get("points") if isinstance(p.get("points"), list) else []
            if not pts:
                return {"ok": False, "message": "缺少点选坐标"}
            for pt in pts:
                if not isinstance(pt, dict):
                    continue
                if box and "x_ratio" in pt and "y_ratio" in pt:
                    cx = float(box["x"]) + float(pt["x_ratio"]) * float(box["width"])
                    cy = float(box["y"]) + float(pt["y_ratio"]) * float(box["height"])
                elif "x" in pt and "y" in pt:
                    cx = float(pt["x"]) + ox
                    cy = float(pt["y"]) + oy
                else:
                    continue
                cap.remote_click(cx, cy)
                time.sleep(0.18)
            # Click GeeTest confirm button if present after point selection
            cap.find_frame_and_click([".geetest_commit", ".geetest_commit_tip"], timeout_ms=500)
        elif act == "drag":
            if box and "from_x_ratio" in p and "to_x_ratio" in p:
                x1 = float(box["x"]) + float(p["from_x_ratio"]) * float(box["width"])
                y1 = float(box["y"]) + float(p.get("from_y_ratio", 0.5)) * float(box["height"])
                x2 = float(box["x"]) + float(p["to_x_ratio"]) * float(box["width"])
                y2 = float(box["y"]) + float(p.get("to_y_ratio", p.get("from_y_ratio", 0.5))) * float(box["height"])
            else:
                x1 = float(p["x1"]) + ox
                y1 = float(p["y1"]) + oy
                x2 = float(p["x2"]) + ox
                y2 = float(p["y2"]) + oy
            cap.remote_drag(
                x1,
                y1,
                x2,
                y2,
                duration_ms=int(p.get("duration_ms", 420)),
                steps=int(p.get("steps", 20)),
            )
        else:
            return {"ok": False, "message": f"不支持的验证码操作: {action}"}

        if wait_after > 0:
            time.sleep(min(5.0, float(wait_after)))
        return {**self.login_status(), "ok": True, "message": f"已执行人机验证操作: {act}"}

    def login_input_code(self, code: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clean = str(code or "").strip()
        if not clean:
            return {"ok": False, "message": "验证码不能为空"}
        res = cap.find_frame_and_fill(CODE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._last_login_error = "未找到验证码输入框"
            return {"ok": False, "message": self._last_login_error}
        self._last_login_stage = "code_entered"
        return {**self.login_status(), "ok": True, "message": "已填入短信验证码"}

    def login_input_password(self, password: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        if not password:
            return {"ok": False, "message": "密码不能为空"}
        res = cap.find_frame_and_fill(PASSWORD_INPUT_SELECTORS, password)
        if not res.get("ok"):
            self._click_text_button(["密码登录", "账号密码登录"])
            time.sleep(0.5)
            res = cap.find_frame_and_fill(PASSWORD_INPUT_SELECTORS, password)
        if not res.get("ok"):
            self._last_login_error = "未找到密码输入框"
            return {"ok": False, "message": self._last_login_error}
        self._last_login_stage = "password_entered"
        return {**self.login_status(), "ok": True, "message": "已填入密码"}

    def login_submit(
        self,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "logged_in": False, "message": "无头浏览器尚未启动"}

        self._click_text_button(["登录", "立即登录", "确认登录", "下一步"])
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            st = self.login_status()
            if st.get("logged_in"):
                self._persist_confirmed_login(cap, account_tag=account_tag, save_snapshot=True, force_snapshot=True)
                self._last_login_stage = "logged_in"
                self._last_login_error = ""
                return {**st, "ok": True, "logged_in": True, "message": "《云·终末地》登录成功"}
            if st.get("captcha_required"):
                return {**st, "ok": False, "logged_in": False, "message": "需要完成人机验证"}
            if st.get("agreement_accepted"):
                continue
            time.sleep(max(0.2, float(poll_interval)))

        st = self.login_status()
        return {**st, "ok": False, "logged_in": False, "message": "等待登录态生效超时，请检查验证码或人机验证"}

    def sms_send_code(self, phone: str) -> dict[str, Any]:
        open_res = self.login_open(force=False, timeout=5.0)
        if open_res.get("logged_in"):
            return open_res
        p_res = self.login_input_phone(phone, agree=True)
        if not p_res.get("ok"):
            return p_res
        return self.login_send_code(timeout=4.0)

    def sms_verify_code(
        self,
        code: str,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        c_res = self.login_input_code(code)
        if not c_res.get("ok"):
            return {**c_res, "logged_in": False}
        return self.login_submit(account_tag=account_tag, timeout=timeout, poll_interval=poll_interval)
