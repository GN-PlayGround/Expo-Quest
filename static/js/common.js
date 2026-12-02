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

function renderStarsText(rating) {
  const r = Math.max(0, Math.min(5, Math.round(Number(rating) || 0)));
  return "★".repeat(r) + "☆".repeat(5 - r);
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
  }, 4200);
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
    throw err;
  }
  return data;
}

async function requireSession(expectedRole) {
  try {
    const { user } = await apiFetch("/api/me");
    if (expectedRole && user.role !== expectedRole) {
      redirectByRole(user.role);
      return null;
    }
    return user;
  } catch (err) {
    const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.href = `/index.html?next=${nextUrl}`;
    return null;
  }
}

function redirectByRole(role) {
  if (role === "visitor") {
    window.location.href = "/visitor.html";
  } else if (role === "owner") {
    window.location.href = "/owner.html";
  } else if (role === "admin") {
    window.location.href = "/admin.html";
  }
}

async function logoutUser() {
  try {
    await apiFetch("/api/logout", { method: "POST", body: "{}" });
  } catch (_) {
    // ignore
  }
  window.location.href = "/index.html";
}

let _rankingCountdownTimer = null;

function renderLeaderboardWidget(containerId, snapshot, onAutoRefresh) {
  const root = document.getElementById(containerId);
  if (!root || !snapshot) return;

  const rankings = snapshot.rankings || [];
  const terms = snapshot.global_query_terms || [];
  const termsHtml = terms.length
    ? `<div class="term-chips" title="Kata kunci global diekstrak otomatis oleh TF-IDF dari korpus stand & ulasan">
         <span class="muted" style="align-self:center; margin-right:4px;">Kata Kunci TF-IDF:</span>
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

  const rowsHtml = rankings.length
    ? rankings
        .map((item) => {
          const rankClass =
            item.rank_pos <= 3 ? `rank-num rank-${item.rank_pos}` : "rank-num";
          const globalScore = Number(item.global_score || 0).toFixed(1);
          const bayes = Number(item.bayesian_rating || 0).toFixed(2);
          const bm25fVal = Number(item.bm25f_score || 0).toFixed(2);
          return `
            <tr>
              <td><span class="${rankClass}">${item.rank_pos}</span></td>
              <td>
                <strong>${escapeHtml(item.badge_icon)} ${escapeHtml(item.product_name)}</strong>
                <div class="muted">${escapeHtml(item.stand_code)} • ${escapeHtml(item.category)}</div>
              </td>
              <td>
                <span class="score-badge">${globalScore} / 100</span>
                <div class="muted">BM25F: ${bm25fVal}</div>
              </td>
              <td>
                <span class="stars-text">${renderStarsText(item.avg_rating)}</span>
                <strong>${Number(item.avg_rating).toFixed(2)}</strong>
                <div class="muted">Bayes: ${bayes} ★</div>
              </td>
              <td>${item.review_count} penilai</td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="5" class="muted">Belum ada data produk.</td></tr>`;

  root.innerHTML = `
    <div class="card-header">
      <div>
        <h2 class="card-title">🏆 Papan Peringkat Karya Terbaik (TF-IDF + BM25F)</h2>
        <p class="card-subtitle">
          Bobot: BM25F 40% • Informativitas TF-IDF 20% • Rating Bayesian 25% • Kunjungan 15%.
          Update <strong>1 jam sekali</strong> — Terakhir: <strong id="rank-last-updated">${escapeHtml(formatDateTime(snapshot.last_updated_at))}</strong>
        </p>
      </div>
      <div class="pill warning">
        ⏳ Update berikutnya: <span id="rank-countdown">--:--</span>
      </div>
    </div>
    ${termsHtml}
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Produk / Stand</th>
            <th>Skor Global</th>
            <th>Rating</th>
            <th>Penilai</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>
  `;

  if (_rankingCountdownTimer) {
    clearInterval(_rankingCountdownTimer);
  }

  const nextTime = new Date(snapshot.next_update_at).getTime();
  let refreshedOnce = false;

  const tick = () => {
    const el = document.getElementById("rank-countdown");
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
