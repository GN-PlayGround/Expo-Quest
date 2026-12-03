function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatDateTime(isoStr) {
  if (!isoStr) return "-";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return isoStr;
  return d.toLocaleString("id-ID", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

const _SVG_PATHS = {
  camera: '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/>',
  share: '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
  copy: '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  print: '<polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/>',
  expand: '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/>',
  refresh: '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>',
  lock: '<rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  check: '<polyline points="20 6 9 17 4 12"/>',
  info: '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
  compass: '<circle cx="12" cy="12" r="10"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/>',
  zap: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
  route: '<circle cx="6" cy="19" r="3"/><path d="M9 19h8.5a3.5 3.5 0 0 0 0-7h-11a3.5 3.5 0 0 1 0-7H15"/><circle cx="18" cy="5" r="3"/>',
  award: '<circle cx="12" cy="8" r="7"/><polyline points="8.21 13.89 7 23 12 20 17 23 15.79 13.88"/>',
  layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
  edit: '<path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
  file: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/>',
  star: '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
  sliders: '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
  sparkles: '<path d="M12 3l1.9 5.8L20 10.7l-5.8 1.9L12 19l-2.2-6.4L4 10.7l6.1-1.9L12 3z"/>',
};

function uiIcon(name, size = 16) {
  const body = _SVG_PATHS[name] || _SVG_PATHS.award;
  return `<svg class="inline-icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
}

const _BADGE_EMBLEMS = {
  compass: {
    color: "#059669",
    svg: '<circle cx="24" cy="24" r="20" fill="#ecfdf5" stroke="#059669" stroke-width="2.5"/><circle cx="24" cy="24" r="14" fill="#d1fae5"/><path d="M24 7v4M24 37v4M7 24h4M37 24h4" stroke="#047857" stroke-width="2" stroke-linecap="round"/><polygon points="31,17 26.5,26.5 17,31 21.5,21.5" fill="#f59e0b" stroke="#047857" stroke-width="1.5" stroke-linejoin="round"/><circle cx="24" cy="24" r="2.2" fill="#047857"/>',
  },
  zap: {
    color: "#4f46e5",
    svg: '<polygon points="24,3 42,13 42,35 24,45 6,35 6,13" fill="#eef2ff" stroke="#4f46e5" stroke-width="2.5" stroke-linejoin="round"/><polygon points="24,8 37,15.5 37,32.5 24,40 11,32.5 11,15.5" fill="#4f46e5"/><polygon points="26,11 16,25 23,25 21,37 32,22 25,22" fill="#fde047" stroke="#f59e0b" stroke-width="1" stroke-linejoin="round"/>',
  },
  route: {
    color: "#0284c7",
    svg: '<path d="M9 7h30v20c0 9-15 16-15 16S9 36 9 27V7z" fill="#e0f2fe" stroke="#0284c7" stroke-width="2.5" stroke-linejoin="round"/><path d="M16 33c0-5 16-4 16-10s-14-4-14-10" fill="none" stroke="#0284c7" stroke-width="2.5" stroke-linecap="round" stroke-dasharray="3 3"/><circle cx="16" cy="33" r="3" fill="#0ea5e9"/><path d="M29 10v11M29 10l8 3.5L29 17z" fill="#f97316" stroke="#ea580c" stroke-width="1.5" stroke-linejoin="round"/>',
  },
  award: {
    color: "#d97706",
    svg: '<path d="M17 31l-4 13 11-5 11 5-4-13" fill="#ef4444" stroke="#b91c1c" stroke-width="1.8" stroke-linejoin="round"/><circle cx="24" cy="20" r="15" fill="#fef3c7" stroke="#d97706" stroke-width="2.5"/><path d="M15 24l2-9 7 4 7-4 2 9H15z" fill="#fbbf24" stroke="#b45309" stroke-width="1.8" stroke-linejoin="round"/><circle cx="17" cy="13.5" r="1.8" fill="#ef4444"/><circle cx="24" cy="17.5" r="1.8" fill="#ef4444"/><circle cx="31" cy="13.5" r="1.8" fill="#ef4444"/>',
  },
  layers: {
    color: "#6366f1",
    svg: '<rect x="5" y="10" width="24" height="24" rx="6" fill="#e0e7ff" stroke="#4f46e5" stroke-width="2.3"/><rect x="19" y="14" width="24" height="24" rx="6" fill="#ccfbf1" stroke="#0d9488" stroke-width="2.3"/><circle cx="17" cy="22" r="4" fill="#4f46e5"/><circle cx="31" cy="26" r="4" fill="#0d9488"/><path d="M20 23l8 2" stroke="#1e293b" stroke-width="2" stroke-linecap="round"/>',
  },
  edit: {
    color: "#7c3aed",
    svg: '<path d="M24 4l4.5 4.2 6.1-.8 1.4 6 5.4 2.9-2.1 5.8 2.1 5.8-5.4 2.9-1.4 6-6.1-.8L24 44l-4.5-4.2-6.1.8-1.4-6-5.4-2.9 2.1-5.8-2.1-5.8 5.4-2.9 1.4-6 6.1.8z" fill="#f3e8ff" stroke="#7c3aed" stroke-width="2.2" stroke-linejoin="round"/><path d="M29 14l5 5-12 12-6 1 1-6z" fill="#ec4899" stroke="#9d174d" stroke-width="1.8" stroke-linejoin="round"/><circle cx="25.5" cy="22.5" r="1.6" fill="#fde047"/>',
  },
  file: {
    color: "#0f766e",
    svg: '<rect x="8" y="6" width="26" height="34" rx="4" fill="#f0fdfa" stroke="#0f766e" stroke-width="2.4"/><path d="M14 14h14M14 20h14M14 26h9" stroke="#0f766e" stroke-width="2.4" stroke-linecap="round"/><circle cx="34" cy="33" r="9" fill="#f59e0b" stroke="#b45309" stroke-width="2"/><path d="M30 33l2.6 2.6L38 30" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>',
  },
  star: {
    color: "#f59e0b",
    svg: '<circle cx="24" cy="24" r="20" fill="#fffbeb" stroke="#f59e0b" stroke-width="2.5"/><polygon points="24,8 28.6,17.5 39,19 31.5,26.3 33.3,36.7 24,31.8 14.7,36.7 16.5,26.3 9,19 19.4,17.5" fill="#fbbf24" stroke="#b45309" stroke-width="1.8" stroke-linejoin="round"/>',
  },
  sliders: {
    color: "#2563eb",
    svg: '<rect x="5" y="7" width="38" height="34" rx="10" fill="#eff6ff" stroke="#2563eb" stroke-width="2.4"/><path d="M24 13v22M13 18h22M19 35h10" stroke="#1d4ed8" stroke-width="2.4" stroke-linecap="round"/><path d="M13 18l-3.5 8h7zM35 18l-3.5 8h7z" fill="#60a5fa" stroke="#1d4ed8" stroke-width="1.6" stroke-linejoin="round"/>',
  },
  sparkles: {
    color: "#0891b2",
    svg: '<polygon points="24,5 39,14 43,24 39,34 24,43 9,34 5,24 9,14" fill="#ecfeff" stroke="#0891b2" stroke-width="2.4" stroke-linejoin="round"/><polygon points="24,11 35,21 24,37 13,21" fill="#06b6d4" stroke="#0e7490" stroke-width="1.8" stroke-linejoin="round"/><polygon points="24,11 29,21 24,37 19,21" fill="#a5f3fc"/>',
  },
};

const _BADGE_ID_TO_KEY = {
  first_step: "compass",
  local_unlocker: "zap",
  halfway_hero: "route",
  exhibition_champion: "award",
  cross_category: "layers",
  critical_reviewer: "edit",
  expo_journalist: "file",
  perfect_ten: "star",
  five_star_fan: "star",
  volcano_fan: "star",
  objective_curator: "sliders",
  hidden_gem_hunter: "sparkles",
};

function resolveBadgeKey(badgeOrKey) {
  if (badgeOrKey && typeof badgeOrKey === "object") {
    if (badgeOrKey.icon && _BADGE_EMBLEMS[badgeOrKey.icon]) return badgeOrKey.icon;
    if (badgeOrKey.id && _BADGE_ID_TO_KEY[badgeOrKey.id]) return _BADGE_ID_TO_KEY[badgeOrKey.id];
    return "award";
  }
  if (typeof badgeOrKey === "string") {
    if (_BADGE_EMBLEMS[badgeOrKey]) return badgeOrKey;
    if (_BADGE_ID_TO_KEY[badgeOrKey]) return _BADGE_ID_TO_KEY[badgeOrKey];
  }
  return "award";
}

function badgeIconSvg(badgeOrKey, size = 42) {
  const key = resolveBadgeKey(badgeOrKey);
  const art = _BADGE_EMBLEMS[key] || _BADGE_EMBLEMS.award;
  return `<svg width="${size}" height="${size}" viewBox="0 0 48 48" aria-hidden="true">${art.svg}</svg>`;
}

function drawBadgeCanvasEmblem(ctx, badgeOrKey, cx, cy, unlocked) {
  const key = resolveBadgeKey(badgeOrKey);
  const art = _BADGE_EMBLEMS[key] || _BADGE_EMBLEMS.award;
  ctx.save();
  ctx.fillStyle = unlocked ? art.color : "#94a3b8";
  ctx.beginPath();
  ctx.arc(cx, cy, 17, 0, Math.PI * 2);
  ctx.fill();

  ctx.fillStyle = "#ffffff";
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.lineJoin = "round";
  ctx.lineCap = "round";

  if (key === "star") {
    ctx.beginPath();
    for (let k = 0; k < 5; k++) {
      const a1 = -Math.PI / 2 + (k * 2 * Math.PI) / 5;
      const a2 = a1 + Math.PI / 5;
      ctx[k === 0 ? "moveTo" : "lineTo"](cx + 9 * Math.cos(a1), cy + 9 * Math.sin(a1));
      ctx.lineTo(cx + 4 * Math.cos(a2), cy + 4 * Math.sin(a2));
    }
    ctx.closePath();
    ctx.fill();
  } else if (key === "zap") {
    ctx.beginPath();
    ctx.moveTo(cx + 2, cy - 9);
    ctx.lineTo(cx - 6, cy + 1);
    ctx.lineTo(cx, cy + 1);
    ctx.lineTo(cx - 2, cy + 9);
    ctx.lineTo(cx + 6, cy - 1);
    ctx.lineTo(cx, cy - 1);
    ctx.closePath();
    ctx.fill();
  } else if (key === "sparkles") {
    ctx.beginPath();
    ctx.moveTo(cx, cy - 9);
    ctx.lineTo(cx + 8, cy - 2);
    ctx.lineTo(cx, cy + 9);
    ctx.lineTo(cx - 8, cy - 2);
    ctx.closePath();
    ctx.fill();
  } else if (key === "award") {
    ctx.beginPath();
    ctx.moveTo(cx - 8, cy + 5);
    ctx.lineTo(cx - 6, cy - 5);
    ctx.lineTo(cx, cy);
    ctx.lineTo(cx + 6, cy - 5);
    ctx.lineTo(cx + 8, cy + 5);
    ctx.closePath();
    ctx.fill();
  } else if (key === "compass") {
    ctx.beginPath();
    ctx.moveTo(cx + 6, cy - 6);
    ctx.lineTo(cx + 2, cy + 2);
    ctx.lineTo(cx - 6, cy + 6);
    ctx.lineTo(cx - 2, cy - 2);
    ctx.closePath();
    ctx.fill();
  } else if (key === "route") {
    ctx.beginPath();
    ctx.moveTo(cx - 5, cy + 7);
    ctx.lineTo(cx - 5, cy - 7);
    ctx.lineTo(cx + 6, cy - 3);
    ctx.lineTo(cx - 5, cy + 1);
    ctx.stroke();
  } else if (key === "layers") {
    ctx.strokeRect(cx - 7, cy - 7, 9, 9);
    ctx.strokeRect(cx - 2, cy - 2, 9, 9);
  } else if (key === "edit") {
    ctx.beginPath();
    ctx.moveTo(cx - 6, cy + 6);
    ctx.lineTo(cx + 4, cy - 6);
    ctx.lineTo(cx + 7, cy - 3);
    ctx.lineTo(cx - 3, cy + 7);
    ctx.closePath();
    ctx.fill();
  } else if (key === "file") {
    ctx.strokeRect(cx - 6, cy - 7, 12, 14);
    ctx.beginPath();
    ctx.moveTo(cx - 3, cy - 2);
    ctx.lineTo(cx + 3, cy - 2);
    ctx.moveTo(cx - 3, cy + 2);
    ctx.lineTo(cx + 3, cy + 2);
    ctx.stroke();
  } else {
    // sliders / objective balance
    ctx.beginPath();
    ctx.moveTo(cx, cy - 7);
    ctx.lineTo(cx, cy + 7);
    ctx.moveTo(cx - 7, cy - 2);
    ctx.lineTo(cx + 7, cy - 2);
    ctx.moveTo(cx - 4, cy + 7);
    ctx.lineTo(cx + 4, cy + 7);
    ctx.stroke();
  }
  ctx.restore();
}

function renderStarsSvg(rating, max = 10, size = 14) {
  const filledCount = Math.round(Number(rating) || 0);
  let html = '<span class="star-inline-row" aria-label="Rating bintang">';
  for (let i = 1; i <= max; i++) {
    const filled = i <= filledCount;
    html += `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="${filled ? "#f59e0b" : "none"}" stroke="${filled ? "#f59e0b" : "#cbd5e1"}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>`;
  }
  html += "</span>";
  return html;
}

function renderStarsText(rating) {
  const val = Number(rating) || 0;
  const starSvg =
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="#f59e0b" stroke="#f59e0b" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>';
  const formatted = Number.isInteger(val) ? String(val) : val.toFixed(2);
  return `<span class="star-inline-row">${starSvg} <strong>${formatted} / 10</strong></span>`;
}

function renderSentimentChips(posList, negList) {
  const posHtml = (posList || [])
    .map((k) => `<span class="pos-chip">+ ${escapeHtml(k)}</span>`)
    .join("");
  const negHtml = (negList || [])
    .map((k) => `<span class="neg-chip">- ${escapeHtml(k)}</span>`)
    .join("");
  return posHtml + negHtml;
}

function getDeviceId() {
  const key = "expo_device_id";
  let dev = localStorage.getItem(key);
  if (!dev) {
    dev =
      (window.crypto && crypto.randomUUID && crypto.randomUUID()) ||
      `dev_${Date.now()}_${Math.random().toString(36).slice(2, 12)}`;
    localStorage.setItem(key, dev);
  }
  return dev;
}

function showToast(message, type = "info") {
  let container = document.getElementById("toast-container");
  if (!container) {
    container = document.createElement("div");
    container.id = "toast-container";
    container.className = "toast-container";
    document.body.appendChild(container);
  }
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => {
    el.remove();
  }, 4500);
}

async function apiFetch(url, options = {}) {
  const opts = {
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  };
  const res = await fetch(url, opts);
  let data = null;
  const contentType = res.headers.get("Content-Type") || "";
  if (contentType.includes("application/json")) {
    data = await res.json();
  } else {
    data = await res.text();
  }
  if (!res.ok) {
    const errMsg = (data && data.error) || `Permintaan gagal (${res.status})`;
    const err = new Error(errMsg);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return { status: res.status, ...((typeof data === "object" && data !== null) ? data : { text: data }) };
}

async function requireSession(expectedRole) {
  const allowed = Array.isArray(expectedRole) ? expectedRole : expectedRole ? [expectedRole] : [];
  try {
    const res = await apiFetch("/api/me");
    const user = res.user;
    if (allowed.length && !allowed.includes(user.role)) {
      redirectByRole(user.role);
      return null;
    }
    return user;
  } catch (err) {
    if (allowed.includes("owner")) {
      window.location.href = "/owner/login";
    } else if (allowed.includes("admin") || allowed.includes("dosen")) {
      window.location.href = "/admin/login";
    } else {
      const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
      window.location.href = `/visitor/login?next=${nextUrl}`;
    }
    return null;
  }
}

function redirectByRole(role) {
  if (role === "visitor") {
    window.location.href = "/visitor.html";
  } else if (role === "owner") {
    window.location.href = "/owner.html";
  } else if (role === "admin" || role === "dosen") {
    window.location.href = "/admin.html";
  }
}

async function logoutUser(redirectPath = "/") {
  try {
    await apiFetch("/api/logout", { method: "POST", body: "{}" });
  } catch (_) {
    // ignore
  }
  window.location.href = redirectPath;
}

let _rankingCountdownTimer = null;
const _leaderboardActiveTabs = {};
const _leaderboardStates = {};

function paginateSlice(items, page = 1, pageSize = 10) {
  const list = Array.isArray(items) ? items : [];
  const total = list.length;
  const size = Math.max(1, Number(pageSize) || 10);
  const totalPages = Math.max(1, Math.ceil(total / size));
  const safePage = Math.min(Math.max(1, Number(page) || 1), totalPages);
  const start = (safePage - 1) * size;
  return {
    items: list.slice(start, start + size),
    page: safePage,
    page_size: size,
    total,
    total_pages: totalPages,
  };
}

function renderPaginationBar(containerId, meta, onPageChange) {
  const root = document.getElementById(containerId);
  if (!root) return;
  const total = Number(meta?.total || 0);
  if (!total) {
    root.innerHTML = "";
    return;
  }
  const pageSize = Math.max(1, Number(meta?.page_size || 10));
  const totalPages = Math.max(1, Number(meta?.total_pages || Math.ceil(total / pageSize)));
  const page = Math.min(Math.max(1, Number(meta?.page || 1)), totalPages);
  const startIdx = (page - 1) * pageSize + 1;
  const endIdx = Math.min(total, page * pageSize);

  let controlsHtml = "";
  if (totalPages > 1) {
    const pages = [];
    for (let p = 1; p <= totalPages; p++) {
      if (p === 1 || p === totalPages || Math.abs(p - page) <= 1) {
        pages.push(p);
      } else if (pages[pages.length - 1] !== "...") {
        pages.push("...");
      }
    }
    controlsHtml = `
      <nav class="pagination-controls" aria-label="Navigasi halaman">
        <button type="button" class="page-btn" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""} aria-label="Halaman sebelumnya">‹</button>
        ${pages
          .map((p) =>
            p === "..."
              ? `<span class="page-ellipsis" aria-hidden="true">…</span>`
              : `<button type="button" class="page-btn ${p === page ? "active" : ""}" data-page="${p}" ${p === page ? 'aria-current="page"' : ""}>${p}</button>`
          )
          .join("")}
        <button type="button" class="page-btn" data-page="${page + 1}" ${page >= totalPages ? "disabled" : ""} aria-label="Halaman berikutnya">›</button>
      </nav>
    `;
  }

  root.innerHTML = `
    <div class="pagination-bar">
      <div class="pagination-info">Menampilkan ${startIdx}–${endIdx} dari ${total}</div>
      ${controlsHtml}
    </div>
  `;

  if (typeof onPageChange === "function" && totalPages > 1) {
    root.querySelectorAll(".page-btn[data-page]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextPage = Number(btn.dataset.page);
        if (!btn.disabled && nextPage >= 1 && nextPage <= totalPages && nextPage !== page) {
          onPageChange(nextPage);
        }
      });
    });
  }
}

function renderLeaderboardRowsHtml(rankings) {
  if (!rankings || !rankings.length) {
    return `<tr><td colspan="6" class="muted">Belum ada data tenan pada kategori ini.</td></tr>`;
  }
  return rankings
    .map((item) => {
      const rankClass = item.rank_pos <= 3 ? `rank-num rank-${item.rank_pos}` : "rank-num";
      const globalScore = Number(item.global_score || 0).toFixed(1);
      const bayes = Number(item.bayesian_rating || 0).toFixed(2);
      const posC = Number(item.pos_count || 0);
      const negC = Number(item.neg_count || 0);
      return `
        <tr>
          <td><span class="${rankClass}">${item.rank_pos}</span></td>
          <td>
            <strong>${escapeHtml(item.product_name)}</strong>
            <div class="muted">${escapeHtml(item.stand_code)} • <span class="pill neutral" style="padding:1px 7px;font-size:0.72rem;">${escapeHtml(item.category)}</span></div>
          </td>
          <td>
            <span class="score-badge">${globalScore} / 100</span>
            <div class="muted">Skor Personal: ${Number(item.personal_bm25_score || 0).toFixed(1)}</div>
          </td>
          <td>
            <strong>${Number(item.avg_rating).toFixed(2)} / 10</strong>
            <div class="muted">Bayes: ${bayes}</div>
          </td>
          <td>
            <span class="pos-chip">+${posC}</span>
            <span class="neg-chip">-${negC}</span>
          </td>
          <td>${item.review_count} penilai</td>
        </tr>
      `;
    })
    .join("");
}

function renderLeaderboardWidget(containerId, snapshot, onAutoRefresh, options = {}) {
  const root = document.getElementById(containerId);
  if (!root || !snapshot) return;

  const isLive = Boolean(options.isLive);
  const state = _leaderboardStates[containerId] || {
    tab: _leaderboardActiveTabs[containerId] || "combined",
    page: 1,
    query: "",
  };
  _leaderboardStates[containerId] = state;
  const pageSize = Number(options.pageSize || 10);

  const lists = {
    combined: snapshot.rankings || [],
    is_capstone: snapshot.is_capstone_rankings || [],
    iot: snapshot.iot_rankings || [],
  };

  const terms = snapshot.global_query_terms || [];
  const termsHtml = terms.length
    ? `<div class="term-chips">
         <span class="muted" style="align-self:center; margin-right:4px;">Topik Ulasan Populer:</span>
         ${terms
           .slice(0, 8)
           .map(
             (t) =>
               `<span class="term-chip">${escapeHtml(t.term)} (${Math.round(
                 (t.tfidf_weight || 0) * 100
               )}%)</span>`
           )
           .join("")}
       </div>`
    : "";

  const headerRight = isLive
    ? `<div class="pill success"><span class="live-dot"></span> LIVE (${escapeHtml(formatDateTime(snapshot.generated_at))})</div>`
    : `<div class="pill warning">Update berikutnya: <span id="${containerId}-countdown">--:--</span></div>`;

  const subtitle = isLive
    ? `Perhitungan real-time langsung (Kontribusi ranking personal dari ${snapshot.eligible_personal_voters || 0} mahasiswa ≥10 tenan).`
    : `Snapshot <strong>1 jam sekali</strong> (Kontribusi personal: ${snapshot.eligible_personal_voters || 0} mahasiswa ≥10 tenan) • Terakhir: <strong>${escapeHtml(formatDateTime(snapshot.last_updated_at))}</strong>`;

  root.innerHTML = `
    <div class="card-header">
      <div>
        <h2 class="card-title">${isLive ? "Live Ranking (Pimpinan & Admin)" : "Papan Peringkat Global"}</h2>
        <p class="card-subtitle">${subtitle}</p>
      </div>
      ${headerRight}
    </div>
    <div class="tabs" style="margin-bottom: 12px;">
      <button type="button" class="tab-btn ${state.tab === "combined" ? "active" : ""}" data-tab="combined">Gabungan (${lists.combined.length})</button>
      <button type="button" class="tab-btn ${state.tab === "is_capstone" ? "active" : ""}" data-tab="is_capstone">IS Capstone (${lists.is_capstone.length})</button>
      <button type="button" class="tab-btn ${state.tab === "iot" ? "active" : ""}" data-tab="iot">IoT (${lists.iot.length})</button>
    </div>
    ${termsHtml}
    <div class="list-toolbar">
      <input type="search" id="${containerId}-search" value="${escapeHtml(state.query)}" placeholder="Cari nama produk atau kode stand..." aria-label="Cari peringkat tenan" />
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Tenan / Kategori</th>
            <th>Skor Global</th>
            <th>Rating (1–10)</th>
            <th>Sentimen</th>
            <th>Pengunjung</th>
          </tr>
        </thead>
        <tbody id="${containerId}-tbody"></tbody>
      </table>
    </div>
    <div id="${containerId}-pagination"></div>
  `;

  const renderPage = () => {
    const baseList = lists[state.tab] || [];
    const q = state.query.trim().toLowerCase();
    const filtered = q
      ? baseList.filter(
          (item) =>
            String(item.product_name || "").toLowerCase().includes(q) ||
            String(item.stand_code || "").toLowerCase().includes(q) ||
            String(item.category || "").toLowerCase().includes(q)
        )
      : baseList;
    const paged = paginateSlice(filtered, state.page, pageSize);
    state.page = paged.page;
    document.getElementById(`${containerId}-tbody`).innerHTML = renderLeaderboardRowsHtml(paged.items);
    renderPaginationBar(`${containerId}-pagination`, paged, (nextPage) => {
      state.page = nextPage;
      renderPage();
    });
  };

  renderPage();

  const searchInput = document.getElementById(`${containerId}-search`);
  if (searchInput) {
    searchInput.addEventListener("input", (e) => {
      state.query = e.target.value;
      state.page = 1;
      renderPage();
    });
  }

  root.querySelectorAll(".tab-btn[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      state.tab = tab;
      state.page = 1;
      _leaderboardActiveTabs[containerId] = tab;
      root.querySelectorAll(".tab-btn[data-tab]").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
      renderPage();
    });
  });

  if (!isLive) {
    if (_rankingCountdownTimer) {
      clearInterval(_rankingCountdownTimer);
    }
    const nextTime = new Date(snapshot.next_update_at).getTime();
    let refreshedOnce = false;

    const tick = () => {
      const el = document.getElementById(`${containerId}-countdown`);
      if (!el) return;
      const diffMs = nextTime - Date.now();
      if (diffMs <= 0) {
        el.textContent = "Memperbarui...";
        if (!refreshedOnce && typeof onAutoRefresh === "function") {
          refreshedOnce = true;
          clearInterval(_rankingCountdownTimer);
          onAutoRefresh();
        }
        return;
      }
      const totalSec = Math.floor(diffMs / 1000);
      const mins = Math.floor(totalSec / 60);
      const secs = totalSec % 60;
      el.textContent = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
    };

    tick();
    _rankingCountdownTimer = setInterval(tick, 1000);
  }
}

/* ---------------- Achievement Share Card ---------------- */

let _latestShareBlob = null;

async function openShareCardModal(profile, badges, visitedCount, totalPoints) {
  let modal = document.getElementById("achievement-share-modal");
  if (!modal) {
    modal = document.createElement("div");
    modal.id = "achievement-share-modal";
    modal.className = "modal-backdrop";
    modal.innerHTML = `
      <div class="modal-card" style="max-width: 460px;">
        <h2 style="margin: 0 0 6px;">Kartu Pencapaian ExpoQuest</h2>
        <p class="muted" style="margin: 0 0 12px;">Bagikan koleksi lencana &amp; progres pameranmu di Prodi SI UINSA!</p>
        <img id="share-card-preview" class="share-preview-img" alt="Kartu Pencapaian" />
        <div style="display: flex; gap: 8px; justify-content: center; flex-wrap: wrap; margin-top: 14px;">
          <button type="button" class="btn btn-success btn-sm" id="btn-share-native">${uiIcon("share", 14)} Bagikan</button>
          <a class="btn btn-primary btn-sm" id="btn-download-share" download="expoquest-lencana.png" href="#">${uiIcon("download", 14)} Simpan Gambar</a>
          <button type="button" class="btn btn-secondary btn-sm" id="btn-copy-share-text">${uiIcon("copy", 14)} Salin Teks</button>
          <button type="button" class="btn btn-secondary btn-sm" id="btn-close-share">Tutup</button>
        </div>
      </div>
    `;
    modal.addEventListener("click", (e) => {
      if (e.target === modal) modal.classList.remove("open");
    });
    document.body.appendChild(modal);
    document.getElementById("btn-close-share").addEventListener("click", () => modal.classList.remove("open"));
  }

  const unlocked = (badges || []).filter((b) => b.unlocked);
  const shareText =
    `Pencapaianku di ExpoQuest — Pameran Prodi SI UIN Sunan Ampel Surabaya!\n` +
    `Nama: ${profile.nama} (${profile.nim}) — ${profile.prodi}\n` +
    `Tenan dikunjungi: ${visitedCount}\n` +
    `Lencana terbuka: ${unlocked.length}/10 (${totalPoints} pts)`;

  const canvas = document.createElement("canvas");
  canvas.width = 720;
  canvas.height = 920;
  const ctx = canvas.getContext("2d");

  // Vibrant gradient card background
  const grad = ctx.createLinearGradient(0, 0, 720, 920);
  grad.addColorStop(0, "#10b981");
  grad.addColorStop(0.45, "#059669");
  grad.addColorStop(1, "#4f46e5");
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, 720, 920);

  // Inner white sheet
  ctx.fillStyle = "#ffffff";
  ctx.beginPath();
  ctx.roundRect(36, 36, 648, 848, 28);
  ctx.fill();

  // Top Banner
  ctx.fillStyle = "#ecfdf5";
  ctx.beginPath();
  ctx.roundRect(56, 56, 608, 185, 22);
  ctx.fill();

  ctx.fillStyle = "#047857";
  ctx.font = "bold 20px Segoe UI, Arial, sans-serif";
  ctx.fillText("EXPOQUEST • PRODI SI UINSA SURABAYA", 82, 102);

  // Avatar circle
  const drawRest = () => {
    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 30px Segoe UI, Arial, sans-serif";
    ctx.fillText(String(profile.nama || "").slice(0, 26), 196, 152);

    ctx.fillStyle = "#475569";
    ctx.font = "20px Segoe UI, Arial, sans-serif";
    ctx.fillText(`${profile.nim || ""} • ${profile.prodi || ""}`, 196, 188);

    // 3 Stat boxes
    const stats = [
      { label: "Tenan Dikunjungi", val: String(visitedCount), bg: "#eef2ff", fg: "#4338ca" },
      { label: "Lencana Terbuka", val: `${unlocked.length}/10`, bg: "#ecfdf5", fg: "#047857" },
      { label: "Total Poin", val: `${totalPoints}`, bg: "#fffbeb", fg: "#b45309" },
    ];
    stats.forEach((st, idx) => {
      const x = 56 + idx * 208;
      ctx.fillStyle = st.bg;
      ctx.beginPath();
      ctx.roundRect(x, 264, 192, 104, 18);
      ctx.fill();
      ctx.fillStyle = st.fg;
      ctx.font = "bold 36px Segoe UI, Arial, sans-serif";
      ctx.fillText(st.val, x + 22, 318);
      ctx.font = "bold 16px Segoe UI, Arial, sans-serif";
      ctx.fillStyle = "#475569";
      ctx.fillText(st.label, x + 22, 348);
    });

    ctx.fillStyle = "#0f172a";
    ctx.font = "bold 22px Segoe UI, Arial, sans-serif";
    ctx.fillText("Koleksi Lencana Saya", 60, 412);

    const gridBadges = (badges || []).slice(0, 10);
    gridBadges.forEach((b, i) => {
      const col = i % 2;
      const row = Math.floor(i / 2);
      const bx = 56 + col * 310;
      const by = 432 + row * 80;
      ctx.fillStyle = b.unlocked ? "#f0fdf4" : "#f8fafc";
      ctx.strokeStyle = b.unlocked ? "#6ee7b7" : "#e2e8f0";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.roundRect(bx, by, 298, 68, 14);
      ctx.fill();
      ctx.stroke();

      ctx.globalAlpha = b.unlocked ? 1 : 0.42;
      drawBadgeCanvasEmblem(ctx, b, bx + 34, by + 34, b.unlocked);
      ctx.textAlign = "left";
      ctx.fillStyle = "#0f172a";
      ctx.font = "bold 17px Segoe UI, Arial, sans-serif";
      ctx.fillText(b.name.slice(0, 22), bx + 60, by + 32);
      ctx.fillStyle = b.unlocked ? "#047857" : "#64748b";
      ctx.font = "14px Segoe UI, Arial, sans-serif";
      ctx.fillText(b.unlocked ? `Terbuka • +${b.points} pts` : b.progress, bx + 60, by + 54);
      ctx.globalAlpha = 1;
    });

    ctx.fillStyle = "#64748b";
    ctx.font = "16px Segoe UI, Arial, sans-serif";
    ctx.fillText(`Dicetak dari ExpoQuest • ${new Date().toLocaleDateString("id-ID")}`, 56, 860);

    const dataUrl = canvas.toDataURL("image/png");
    document.getElementById("share-card-preview").src = dataUrl;
    document.getElementById("btn-download-share").href = dataUrl;
    canvas.toBlob((blob) => {
      _latestShareBlob = blob;
    });
  };

  if (profile.avatar_url) {
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      ctx.save();
      ctx.beginPath();
      ctx.arc(128, 165, 48, 0, Math.PI * 2);
      ctx.clip();
      ctx.drawImage(img, 80, 117, 96, 96);
      ctx.restore();
      drawRest();
    };
    img.onerror = () => drawRest();
    img.src = profile.avatar_url;
  } else {
    ctx.fillStyle = "#4f46e5";
    ctx.beginPath();
    ctx.arc(128, 165, 48, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = "#ffffff";
    ctx.font = "bold 34px Segoe UI, Arial, sans-serif";
    ctx.fillText((profile.nama || "M")[0].toUpperCase(), 116, 177);
    drawRest();
  }

  document.getElementById("btn-copy-share-text").onclick = async () => {
    try {
      await navigator.clipboard.writeText(shareText);
      showToast("Teks pencapaian disalin!", "success");
    } catch (_) {
      showToast("Gagal menyalin teks.", "error");
    }
  };

  document.getElementById("btn-share-native").onclick = async () => {
    if (navigator.share) {
      try {
        const shareData = { title: "ExpoQuest Pencapaian", text: shareText };
        if (_latestShareBlob && navigator.canShare) {
          const file = new File([_latestShareBlob], "expoquest-lencana.png", { type: "image/png" });
          if (navigator.canShare({ files: [file] })) {
            shareData.files = [file];
          }
        }
        await navigator.share(shareData);
        return;
      } catch (_) {
        // Fallback to copy
      }
    }
    try {
      await navigator.clipboard.writeText(shareText);
      showToast("Browser tidak mendukung share langsung — teks disalin! Anda juga bisa klik Simpan Gambar.", "success");
    } catch (_) {
      showToast("Silakan klik Simpan Gambar untuk membagikan kartu.", "info");
    }
  };

  modal.classList.add("open");
}

function openBadgeDetailModal(badge, showProgress = true) {
  let modal = document.getElementById("badge-detail-modal");
  if (!modal) {
    modal = document.createElement("div");
    modal.id = "badge-detail-modal";
    modal.className = "modal-backdrop";
    modal.innerHTML = `
      <div class="modal-card" style="max-width: 390px;">
        <div id="bdm-icon" class="badge-emblem-lg"></div>
        <div style="display:flex; gap:8px; justify-content:center; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
          <span class="pill neutral" id="bdm-cat">Kategori</span>
          <span class="pill warning" id="bdm-pts">+10 pts</span>
        </div>
        <h2 id="bdm-name" style="margin: 0 0 6px;">Nama Lencana</h2>
        <p id="bdm-desc" style="margin: 0 0 10px; font-size: 0.94rem;"></p>
        <div id="bdm-howto" class="profile-kv" style="text-align:left;"></div>
        <div id="bdm-status" style="font-weight: 700; margin-bottom: 14px;"></div>
        <button type="button" class="btn btn-primary btn-sm" id="bdm-close" style="width:100%;">Tutup</button>
      </div>
    `;
    modal.addEventListener("click", (e) => {
      if (e.target === modal) modal.classList.remove("open");
    });
    document.body.appendChild(modal);
    document.getElementById("bdm-close").addEventListener("click", () => modal.classList.remove("open"));
  }

  const bdmIconEl = document.getElementById("bdm-icon");
  bdmIconEl.innerHTML = badgeIconSvg(badge, 64);
  document.getElementById("bdm-cat").textContent = badge.category || "Lencana";
  document.getElementById("bdm-pts").textContent = `+${badge.points || 0} pts`;
  document.getElementById("bdm-name").textContent = badge.name || "";
  document.getElementById("bdm-desc").textContent = badge.desc || "";

  const howToEl = document.getElementById("bdm-howto");
  if (badge.how_to) {
    howToEl.classList.remove("hidden");
    howToEl.innerHTML = `<strong>Cara Mendapatkan:</strong><br/>${escapeHtml(badge.how_to)}`;
  } else {
    howToEl.classList.add("hidden");
  }

  const statusEl = document.getElementById("bdm-status");
  if (showProgress) {
    statusEl.classList.remove("hidden");
    statusEl.style.color = badge.unlocked ? "#047857" : "#b45309";
    statusEl.textContent = badge.unlocked
      ? "Lencana Sudah Terbuka"
      : `Progres: ${badge.progress || "Belum terbuka"}`;
  } else {
    statusEl.classList.add("hidden");
  }

  modal.classList.add("open");
}

function renderBadgeGrid(containerId, badges, showProgress = true) {
  const root = document.getElementById(containerId);
  if (!root) return;
  const list = badges || [];
  root.innerHTML = list
    .map((b, idx) => {
      const stateCls = showProgress ? (b.unlocked ? "unlocked" : "locked") : "";
      const mobileIcon = showProgress
        ? (b.unlocked ? uiIcon("check", 12) : uiIcon("lock", 12))
        : uiIcon("info", 12);
      return `
        <div class="badge-card ${stateCls}" data-badge-idx="${idx}" tabindex="0" role="button" aria-label="${escapeHtml(b.name)}" title="Ketuk untuk detail lencana">
          <div class="badge-meta-top">
            <span class="pill neutral" style="font-size:0.7rem; padding:2px 8px;">${escapeHtml(b.category)}</span>
            <span class="muted" style="font-size:0.74rem; font-weight:700;">+${b.points} pts</span>
          </div>
          <div class="badge-icon">${badgeIconSvg(b, 44)}</div>
          <span class="badge-mobile-status">${mobileIcon}</span>
          <div class="badge-name">${escapeHtml(b.name)}</div>
          <div class="badge-sub">${escapeHtml(b.desc)}</div>
          ${
            showProgress
              ? `<div class="badge-sub" style="margin-top:8px; font-weight:700; color:${
                  b.unlocked ? "#047857" : "var(--muted)"
                };">${b.unlocked ? "Terbuka" : escapeHtml(b.progress)}</div>`
              : ""
          }
        </div>
      `;
    })
    .join("");

  root.querySelectorAll(".badge-card[data-badge-idx]").forEach((card) => {
    const open = () => {
      const b = list[Number(card.dataset.badgeIdx)];
      if (b) openBadgeDetailModal(b, showProgress);
    };
    card.addEventListener("click", open);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    });
  });
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    document.querySelectorAll(".modal-backdrop.open").forEach((m) => m.classList.remove("open"));
  }
});
