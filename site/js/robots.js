// robotmd.dev /robots/: the registry list. A file, not an inline script, because the
// site's CSP (script-src 'self') blocks inline scripts.
(function() {
  // The registry of record since 2026-11-28 (rcan-spec #252): rcan.dev no longer issues RRNs.
  const API = "https://robotregistryfoundation.org/v2/robots/register";
  const grid = document.getElementById("grid");
  const summary = document.getElementById("summary");
  const state = document.getElementById("state");

  function escape(s) {
    if (s === undefined || s === null) return "";
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Tier values are part of the registry format and stay as they are. The labels say
  // what the registry does: owners request upgrades with an evidence URL, and nothing
  // reviews the evidence. None of the tiers is a certification or an accreditation.
  const TIER_LABELS = { certified: "owner evidence", accredited: "owner evidence, unreviewed" };
  function tierLabel(t) { return TIER_LABELS[t] || t; }

  function fmtDate(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      return d.toISOString().slice(0, 10); // YYYY-MM-DD
    } catch (e) { return iso; }
  }

  function card(r) {
    const rrn = escape(r.rrn);
    const resolver = `https://robotregistryfoundation.org/r/${rrn}`;
    const name = escape(r.name || r.device_id || r.model || "unnamed");
    const model = escape([r.manufacturer, r.model, r.firmware_version || r.version].filter(Boolean).join(" · "));
    const desc = escape(r.description || "No description provided.");
    const tier = escape((r.verification_tier || r.verification_status || "community").toLowerCase());
    const registered = escape(fmtDate(r.registered_at));

    return `
      <article class="card">
        <a class="cover" href="${resolver}" aria-label="View ${name}"></a>
        <div class="rrn">${rrn}</div>
        <h2>${name}</h2>
        <div class="model">${model}</div>
        <div class="desc">${desc}</div>
        <span class="tier ${tier}">${escape(tierLabel(tier))}</span>
        <div class="meta">
          <span>registered ${registered}</span>
          <span class="arrow">→</span>
        </div>
      </article>
    `;
  }

  fetch(API, { headers: { "Accept": "application/json" } })
    .then(r => {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    })
    .then(data => {
      const robots = Array.isArray(data.robots) ? data.robots : [];
      const total = data.total ?? robots.length;

      if (robots.length === 0) {
        state.textContent = "No robots registered yet. Be the first: " +
          "pip install robot-md && robot-md init my-bot --preset so-arm101 --register";
        summary.innerHTML = `<span><b>0</b> robots</span>`;
        return;
      }

      // Filter out obvious test entries for the homepage view.
      const real = robots.filter(r => {
        const m = (r.manufacturer || "").toLowerCase();
        const d = (r.description || "").trim();
        return m !== "test" && d !== "" || (r.verification_tier || r.verification_status) !== "community";
      });
      const display = real.length > 0 ? real : robots;

      const tiers = {};
      display.forEach(r => {
        const t = (r.verification_tier || r.verification_status || "community").toLowerCase();
        tiers[t] = (tiers[t] || 0) + 1;
      });
      const tierStr = Object.entries(tiers)
        .map(([t, n]) => `${n} ${escape(tierLabel(t))}`).join(" · ");

      summary.innerHTML = `
        <span><b>${display.length}</b> robots shown</span>
        <span><b>${total}</b> total registered</span>
        <span>${tierStr}</span>
      `;

      grid.innerHTML = display.map(card).join("");
    })
    .catch(err => {
      grid.innerHTML = "";
      state.textContent = "Failed to load registry: " + err.message;
      state.classList.add("err");
      grid.appendChild(state);
      summary.innerHTML = `<span>Registry unreachable</span>`;
    });
})();
