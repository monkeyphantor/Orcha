    /* ---------- team roster (recruit / dismiss providers, choose models) ---------- */
    const roster = { data: null, busy: false, open: new Set(), filter: {}, asked: 0 };
    const PROVIDER_LOOK = { claude: ["#d97757", "✳️"], gemini: ["#4f8df7", "♊"], open_ai: ["#10a37f", "◎"], opencode: ["#a78bfa", "⌬"],
                            openrouter: ["#6366f1", "🔀"], local: ["#22c55e", "💻"], copilot: ["#8b5cf6", "🐙"], kimi: ["#0ea5e9", "🌙"], bedrock: ["#f59e0b", "☁️"], azure: ["#0078d4", "☁️"] };
    async function loadRoster(refresh) {
      try { roster.data = await Api.roster(); } catch (_) { return; }
      renderTeamRoster();
      // No snapshot yet, or an old one: ask the server for a fresh one (quietly; it answers in a moment).
      const stale = roster.data.fallback || roster.data.age == null || roster.data.age > 900;
      if ((refresh || stale) && Date.now() - roster.asked > 4000) {
        roster.asked = Date.now();
        await orchaPost("/api/command", { command: "roster", args: refresh ? "refresh" : "" });
        rosterPoll(refresh ? 14 : 6);
      }
    }
    function rosterPoll(n) {
      clearTimeout(roster.pollT);
      if (n <= 0) return;
      roster.pollT = setTimeout(async () => {
        const before = roster.data && roster.data.ts;
        try { roster.data = await Api.roster(); } catch (_) {}
        renderTeamRoster();
        if (!roster.data || roster.data.ts === before || roster.data.fallback) rosterPoll(n - 1);
      }, 1200);
    }
    async function rosterSet(change, label) {
      roster.busy = true;
      renderTeamRoster();
      const r = await orchaPost("/api/command", { command: "roster", args: "set " + JSON.stringify(change) });
      if (r && r.ok) { playSound("send"); toast(label, "info"); orcha.seen[r.id] = "sent"; }
      else toast(L("Could not send the change", "Änderung konnte nicht gesendet werden"), "error");
      roster.busy = false;
      rosterPoll(8);
    }
    function renderTeamRoster() {
      const box = document.getElementById("cc-roster");
      if (!box || !roster.data) return;
      const d = roster.data, act = d.active || [];
      const online = !!(ui.data && ui.data.orcha && ui.data.orcha.server);
      const note = document.getElementById("cc-roster-note");
      if (note && !online) note.textContent = L("Orcha - Server is not running: changes apply when it starts", "Orcha - Server läuft nicht: Änderungen greifen beim Start");
      const sig = JSON.stringify([d, [...roster.open], roster.filter, roster.busy, lang, online]);
      if (box.dataset.sig === sig) return;
      box.dataset.sig = sig;
      box.innerHTML = (d.providers || []).map(p => {
        const [color, glyph] = PROVIDER_LOOK[p.id] || ["#94a3b8", "•"];
        const ready = p.installed && !p.reason;
        const state = !p.installed ? ["off", L("not installed", "nicht installiert")]
          : p.active ? (ready ? ["ok", L("on the team", "im Team")] : ["warn", L("on the team · needs setup", "im Team · braucht Einrichtung")])
          : ["idle", L("on the bench", "auf der Bank")];
        const last = p.active && act.length <= 1;
        const models = p.models || [];
        const on = models.filter(m => m.on);
        const f = (roster.filter[p.id] || "").toLowerCase();
        const shown = models.filter(m => !f || m.id.toLowerCase().includes(f));
        const open = roster.open.has(p.id);
        const picker = p.model_key ? `<label class="ros-pick"><span>${escapeHtml(L("Default model", "Standardmodell"))}</span>
            <select data-pick="${escapeHtml(p.model_key)}" data-prov="${escapeHtml(p.id)}" ${roster.busy ? "disabled" : ""}>
              <option value="">${escapeHtml(p.id === "local" ? L("— choose —", "— wählen —") : L("automatic (best fit)", "automatisch (passendstes)"))}</option>
              ${on.concat(p.model && !on.some(m => m.id === p.model) ? [{ id: p.model }] : []).map(m =>
                `<option value="${escapeHtml(m.id)}" ${m.id === p.model ? "selected" : ""}>${escapeHtml(m.id)}</option>`).join("")}
              <option value="__custom">${escapeHtml(L("other model id…", "andere Modell-ID…"))}</option>
            </select></label>` : `<div class="ros-pick muted">${escapeHtml(L("Model: chosen by the CLI (its own settings)", "Modell: wählt die CLI (eigene Einstellungen)"))}</div>`;
        const chips = models.length ? `<div class="ros-models ${open ? "open" : ""}">
            <button class="ros-models-head" data-open="${p.id}" type="button">${open ? "▾" : "▸"} ${escapeHtml(L("Models", "Modelle"))}
              <b>${on.length}/${models.length}</b> ${escapeHtml(L("enabled", "aktiv"))}</button>
            ${open ? `${models.length > 10 ? `<input class="ros-filter" data-filter="${p.id}" placeholder="${escapeHtml(L("filter…", "filtern…"))}" value="${escapeHtml(roster.filter[p.id] || "")}">` : ""}
              <div class="ros-chips">${shown.map(m => `<button type="button" class="ros-chip ${m.on ? "on" : ""}" data-model="${escapeHtml(m.id)}"
                  title="${escapeHtml(m.on ? L("Click: never use this model", "Klick: dieses Modell nie nutzen") : L("Click: may be used again", "Klick: wieder erlauben"))}">
                  ${m.on ? "✓" : "✕"} ${escapeHtml(m.id.replace(/^(openrouter|opencode-go|opencode)\//, ""))}${m.tier ? `<i>${escapeHtml(m.tier)}</i>` : ""}</button>`).join("")
                || `<span class="muted">${escapeHtml(L("no match", "kein Treffer"))}</span>`}</div>` : ""}
          </div>` : "";
        return `<div class="ros-card ${p.active ? "active" : ""} ${p.installed ? "" : "missing"}" style="--pc:${color}">
          <div class="ros-top">
            <div class="ros-glyph">${glyph}</div>
            <div class="ros-name"><b>${escapeHtml(p.label || p.id)}</b>
              <span class="ros-state ${state[0]}"><i></i>${escapeHtml(state[1])}</span></div>
            <button class="fx-switch ${p.active ? "on" : ""}" role="switch" aria-checked="${p.active}" data-prov="${p.id}" type="button"
              ${(!p.installed && !p.active) || last || roster.busy ? "disabled" : ""}
              title="${escapeHtml(last ? L("At least one provider stays on the team", "Mindestens ein Anbieter bleibt im Team") : p.active ? L("Dismiss from the team", "Aus dem Team entlassen") : L("Recruit to the team", "Ins Team holen"))}">
              <span class="fx-track"><span class="fx-knob"></span></span></button>
          </div>
          <div class="ros-desc">${escapeHtml(p.desc || "")}${p.cli ? ` · <code>${escapeHtml(p.cli)}</code>` : ""}</div>
          ${p.reason ? `<div class="ros-reason">⚠️ ${escapeHtml(p.reason.replace(/`/g, ""))}</div>` : ""}
          ${p.installed ? picker + chips : ""}
        </div>`;
      }).join("") + (d.fallback ? `<div class="ros-wait">${escapeHtml(L("Asking Orcha - Server for installed CLIs and model lists…", "Frage Orcha - Server nach installierten CLIs und Modelllisten…"))}</div>` : "")
        + (d.active_default ? `<div class="ros-wait">${escapeHtml(L("No team saved yet: showing the default providers. Turn one on or off to save your team.", "Noch kein Team gespeichert: Standard-Anbieter werden gezeigt. Schalte einen ein oder aus, um dein Team zu speichern."))}</div>` : "");
      box.querySelectorAll(".fx-switch[data-prov]").forEach(b => b.onclick = () => {
        const id = b.dataset.prov, on = !b.classList.contains("on");
        b.classList.toggle("on", on); playSound(on ? "toggleOn" : "toggleOff");
        if (roster.data) {
          const cur = roster.data.active || [];
          const next = on ? cur.concat(cur.includes(id) ? [] : [id]) : cur.filter(x => x !== id);
          roster.data.active = next; roster.data.active_default = false;
          (roster.data.providers || []).forEach(p => { p.active = next.includes(p.id); });
        }
        rosterSet({ provider: id, on }, (on ? "🤝 " + L("Recruit ", "Rekrutiere ") : "👋 " + L("Dismiss ", "Entlasse ")) + id);
      });
      box.querySelectorAll("[data-pick]").forEach(sel => sel.onchange = () => {
        let v = sel.value;
        if (v === "__custom") {
          v = (prompt(L("Model id exactly as the CLI expects it:", "Modell-ID genau wie die CLI sie erwartet:"), "") || "").trim();
          if (!v) { renderTeamRoster(); return; }
        }
        rosterSet({ models: { [sel.dataset.pick]: v } }, "🎯 " + (v || L("automatic", "automatisch")));
      });
      box.querySelectorAll("[data-open]").forEach(b => b.onclick = () => {
        const id = b.dataset.open; roster.open.has(id) ? roster.open.delete(id) : roster.open.add(id); playSound("tap"); renderTeamRoster();
      });
      box.querySelectorAll("[data-model]").forEach(b => b.onclick = () => {
        const id = b.dataset.model, wasOn = b.classList.contains("on");
        const prov = (roster.data.providers || []).find(p => (p.models || []).some(m => m.id === id));
        if (prov && wasOn && prov.models.filter(m => m.on).length <= 1) { toast(L("Keep at least one model", "Mindestens ein Modell behalten"), "error"); return; }
        if (prov) prov.models.forEach(m => { if (m.id === id) m.on = !wasOn; });
        playSound(wasOn ? "toggleOff" : "toggleOn");
        rosterSet({ toggle_model: id }, (wasOn ? "🚫 " : "✅ ") + id);
      });
      box.querySelectorAll("[data-filter]").forEach(inp => inp.oninput = () => {
        roster.filter[inp.dataset.filter] = inp.value;
        const pos = inp.selectionStart; renderTeamRoster();
        const again = box.querySelector(`[data-filter="${inp.dataset.filter}"]`); if (again) { again.focus(); again.setSelectionRange(pos, pos); }
      });
      const rb = document.getElementById("cc-roster-refresh");
      if (rb) rb.onclick = () => { feedbackPulse(rb); loadRoster(true); };
    }

    function openCommandCenter() {
      const cc = document.getElementById("cmd-center");
      orcha.open = true;
      cc.hidden = false;
      requestAnimationFrame(() => cc.classList.add("show"));
      if (ui.data) renderCommandCenter(ui.data);
      loadRoster();
      playSound("unfold");
      setTimeout(() => document.getElementById("cc-brief-text").focus({ preventScroll: true }), 120);
    }
    function closeCommandCenter() {
      const cc = document.getElementById("cmd-center");
      if (!orcha.open) return;
      orcha.open = false;
      cc.classList.remove("show");
      setTimeout(() => { if (!orcha.open) cc.hidden = true; }, 260);
      playSound("fold");
    }

