// Nucleus V3 — CLI/TUI shell. Owns the single interaction model for every
// page: a status header, a scrollable list, and fixed ▲ ▼ ENTER / BACK.
// Pages are declared in app.js (PAGES); this file renders their `items`
// model, drives the cursor/focus, maps keyboard + buttons, and refreshes
// dynamic pages without moving the cursor or interrupting an edit.

(function () {
  const view = document.getElementById("view");
  const cEnter = document.getElementById("c-enter");
  const cBack = document.getElementById("c-back");
  const cHelp = document.getElementById("c-help");

  const state = {
    page: "home",     // current page key
    params: null,     // reserved for parameterised pages
    items: [],        // resolved item model for the current page
    sel: 0,           // cursor index into `items`
    editing: false,   // true while a field row is in edit mode
    stack: [],        // nav history for BACK: [{page, params}]
    timer: null,      // dynamic-refresh interval id
    building: false,  // guards overlapping refreshes
    buildSeq: 0,      // newest build; an older one finishing late is discarded
    stickJump: false, // one-shot: force stickBottom pages to the newest line
    help: false,      // ? panel open on the current page
  };

  // ── Help panel (?) ───────────────────────────────────────────
  // A page's `help` (app.js) names a manual page, optionally "#<heading>".
  // The API returns that page's `## Quick help` (or the named `##` section)
  // from the manual copy install.sh puts on the node. Cached per help key.
  const helpCache = {};  // key -> rendered HTML

  function helpKey() { return (PAGES[state.page] || {}).help || ""; }

  async function loadHelp(key) {
    if (helpCache[key]) return;
    const [page, section] = key.split("#");
    let url = "/api/v1/manual/" + encodeURIComponent(page);
    if (section) url += "?section=" + encodeURIComponent(section);
    let html;
    try {
      const r = await fetch(url);
      if (r.ok) html = mdToHtml((await r.json()).markdown || "");
      else html = `<div class="off">help not installed for this page (run install.sh)</div>`;
    } catch (e) {
      return;  // network blip: leave uncached so the next toggle retries
    }
    helpCache[key] = html;
  }

  async function toggleHelp() {
    if (state.help) { state.help = false; return render(true); }
    const key = helpKey();
    if (!key) return S.msg("no help for this page", false);
    state.help = true;
    await loadHelp(key);
    if (state.help && helpKey() === key) render(true);
  }

  // Minimal markdown for the manual's Quick help: paragraphs, "- " lists,
  // "| a | b |" tables, ### subheads, **bold**, `code`. Links keep their text
  // only (manual-relative URLs don't resolve in the UI). Escaped first.
  function mdInline(t) {
    return escHtml(t)
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  }
  function mdToHtml(md) {
    const out = [];
    let para = [], list = null, table = null;
    const flush = () => {
      if (para.length) out.push(`<p>${mdInline(para.join(" "))}</p>`);
      if (list) out.push(`<ul>${list.map((li) => `<li>${mdInline(li)}</li>`).join("")}</ul>`);
      if (table) {
        const rows = table.filter((r) => !/^\s*\|?\s*:?-+/.test(r));
        const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|");
        out.push("<table>" + rows.map((r, i) => "<tr>" + cells(r).map((c) =>
          (i ? "<td>" : "<th>") + mdInline(c.trim()) + (i ? "</td>" : "</th>")).join("") +
          "</tr>").join("") + "</table>");
      }
      para = []; list = null; table = null;
    };
    for (const line of md.split("\n")) {
      if (!line.trim()) { flush(); continue; }
      if (/^#{3,} /.test(line)) { flush(); out.push(`<p><b>${mdInline(line.replace(/^#+ /, ""))}</b></p>`); continue; }
      if (/^\s*\|/.test(line)) { if (!table) flush(); table = table || []; table.push(line); continue; }
      const li = /^\s*[-*] (.*)$/.exec(line);
      if (li) { if (!list) flush(); list = list || []; list.push(li[1]); continue; }
      if (list && /^\s+\S/.test(line)) { list[list.length - 1] += " " + line.trim(); continue; }
      if (list || table) flush();
      para.push(line.trim());
    }
    flush();
    return out.join("");
  }

  // Shell helpers handed to page actions.
  const S = {
    msg(text, ok = true) {
      const m = document.getElementById("shell-msg");
      if (!m) return;
      m.textContent = text || "";
      m.className = "msg " + (text ? (ok ? "ok" : "err") : "");
    },
    reload() { return build(true); },
    // Repaint the current item model without rebuilding it. For live readouts
    // that mutate an item's html from an async handler while a field is being
    // edited (build(true) is refused mid-edit).
    redraw() { render(true); },
    // Remove the highlight. It stays away over refreshes until a row is tapped
    // or the cursor is moved; ENTER does nothing meanwhile.
    deselect() { state.sel = -1; render(true); },
    // Replace the item model right now, cursor on the item with key `selKey`.
    // Unlike reload() it is never refused: a refresh that is still running is
    // dropped, so it can't swallow the tap or undo it.
    show(items, selKey) {
      state.buildSeq++;
      state.building = false;
      applyItems(items, true, selKey);
    },
    // Scroll the item with this key into view, e.g. rows that just appeared.
    reveal(key) { scrollIdxIntoView(state.items.findIndex((x) => x.key === key)); },
    // Navigate to another page, optionally passing params (read as
    // state.params in the target page's build()).
    go(pageKey, params = null) { return go(pageKey, true, params); },
    // Pop to the previous page (same as the Back control), or with a page key,
    // back past everything opened since that page.
    back(to = null) { return back(to); },
  };
  window.__shell = S;

  const selectable = (it) => it && it.type !== "content" && it.type !== "compose";
  function firstSelectable() {
    for (let i = 0; i < state.items.length; i++) if (selectable(state.items[i])) return i;
    return -1;
  }

  function escHtml(s) {
    return String(s ?? "").replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  }
  function escAttr(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // ── Rendering ────────────────────────────────────────────────
  const dock = document.getElementById("compose-dock");

  // keepScroll: a refresh (timer / WS push / reload), not a cursor move. Keep
  // the viewport where the operator parked it instead of snapping back to the
  // selected row.
  function render(keepScroll = false) {
    const title = (PAGES[state.page] || {}).title;
    let html = title ? `<div class="page-title">${title}</div>` : "";
    if (state.help) {
      html += `<div class="content help-panel">` +
        (helpCache[helpKey()] || `<div class="off">loading help…</div>`) + `</div>`;
    }
    html += `<div id="shell-msg" class="msg"></div>`;
    let composeIdx = -1;
    state.items.forEach((it, idx) => {
      if (it.type === "content") { html += it.html || ""; return; }
      if (it.type === "compose") { composeIdx = idx; return; }  // rendered in dock
      const sel = idx === state.sel;
      const editing = sel && state.editing;
      // Per-type class so CSS can distinguish section headers, command buttons
      // and editable variable rows (fselect/fnum/ftext) at a glance.
      const cls = "row row-" + it.type + (it.section ? " row-section" : "") +
        (it.cls ? " " + it.cls : "") + (sel ? " sel" : "") + (editing ? " editing" : "");
      const cur = sel ? "&gt;" : "";
      let valHtml = "";
      if (it.type === "fselect" || it.type === "fnum" || it.type === "ftext") {
        if (editing && it.type === "ftext") {
          valHtml = `<span class="val"><input id="edit-input" value="${escAttr(it.value)}"` +
            (it.max ? ` maxlength="${it.max}"` : "") + `></span>`;
        } else {
          const empty = (it.value === "" || it.value == null);
          const shown = empty ? (it.placeholder || "—") : it.value;
          const ph = empty && it.placeholder ? " placeholder" : "";
          valHtml = `<span class="val${ph}">${escHtml(shown)}${editing ? " ◂▸" : ""}</span>`;
        }
      }
      // Optional inline action button at the row's right end (it.action = {label,
      // onRun}). The rest of the row still activates normally; only the button
      // runs the action. A keyboard → on the selected row triggers it too.
      let actHtml = "";
      if (it.action) {
        const actCls = "row-act" + (it.action.cls ? " " + it.action.cls : "");
        actHtml = `<button class="${actCls}" data-act="${idx}">` +
          `${escHtml(it.action.label || "GO")}</button>`;
      }
      const leadHtml = it.lead ? `<span class="lead">${escHtml(it.lead)}</span>` : "";
      const tagHtml = it.tag ? `<span class="tag">${escHtml(it.tag)}</span>` : "";
      const subHtml = it.sub ? `<span class="sub">${escHtml(it.sub)}</span>` : "";
      const badgeHtml = it.badge ? `<span class="badge">${escHtml(it.badge)}</span>` : "";
      const right = it.rightHtml || escHtml(it.right || "");
      const rightHtml = right || badgeHtml
        ? `<span class="right ${it.rightCls || ""}">${right}${badgeHtml}</span>` : "";
      html += `<div class="row-wrap${it.half ? " row-half" : ""}" data-idx="${idx}"><div class="${cls}">` +
        `<span class="cur">${cur}</span>${leadHtml}${tagHtml}` +
        `<span class="label">${escHtml(it.label || "")}${subHtml}</span>` +
        `${rightHtml}${valHtml}${actHtml}</div></div>`;
    });

    // Preserve focus + caret across rebuilds (dynamic refresh / WS push) so a
    // live message arriving never interrupts what the operator is typing.
    const ae = document.activeElement;
    const composeWasFocused = ae && ae.id === "compose-input";
    const caret = composeWasFocused ? ae.selectionStart : null;

    // Log pages (stickBottom) keep the newest line in view: if the viewport was
    // already at the bottom — or a jump was forced (page entry / just sent) —
    // pin it there after the rebuild; otherwise leave the scroll where the
    // operator parked it so reading history isn't yanked down by a new message.
    const stick = (PAGES[state.page] || {}).stickBottom;
    // Bottom-anchor the log (newest line sits directly above the compose box)
    // so a keyboard pushing the page up never hides it off the top.
    view.classList.toggle("stick-bottom", !!stick);
    const wasAtBottom =
      view.scrollHeight - view.scrollTop - view.clientHeight < 24;
    const prevScroll = view.scrollTop;

    view.innerHTML = html;
    renderDock(composeIdx, composeWasFocused, caret);

    if (stick) {
      if (state.stickJump || wasAtBottom) view.scrollTop = view.scrollHeight;
      else view.scrollTop = prevScroll;
    } else if (keepScroll) {
      view.scrollTop = prevScroll;
    }
    state.stickJump = false;

    // Row taps: links open on the first tap. Buttons and fields select first,
    // then activate/edit, so a stray tap can't transmit, reboot or change a value.
    view.querySelectorAll(".row-wrap").forEach((el) => {
      const idx = parseInt(el.getAttribute("data-idx"), 10);
      el.addEventListener("click", (ev) => {
        const t = ev.target.tagName;
        if (t === "INPUT" || t === "SELECT" || t === "TEXTAREA" || t === "BUTTON") return;
        if (state.sel === idx && !state.editing) return activate();
        state.editing = false;
        state.sel = idx;
        if (state.items[idx].type === "nav") return activate();
        render();
      });
    });

    const tapItem = state.items.find((it) => it.onTap);
    if (tapItem) view.querySelectorAll("[data-tap]").forEach((el) =>
      el.addEventListener("click", () => tapItem.onTap(S, el.getAttribute("data-tap"))));

    // Inline row-action buttons run their own handler, not the row's activate.
    view.querySelectorAll(".row-act").forEach((btn) => {
      const idx = parseInt(btn.getAttribute("data-act"), 10);
      btn.addEventListener("click", (ev) => { ev.stopPropagation(); runRowAction(idx); });
    });

    if (state.editing) {
      const inp = document.getElementById("edit-input");
      if (inp) { inp.focus(); inp.select && inp.select(); }
    }
    if (!keepScroll) scrollSelIntoView();
  }

  // Render the pinned compose dock outside the scrolling viewport. When the
  // page has no compose item the dock is emptied and hidden.
  function renderDock(composeIdx, wasFocused, caret) {
    if (!dock) return;
    if (composeIdx < 0) { dock.innerHTML = ""; dock.style.display = "none"; return; }
    const it = state.items[composeIdx];
    dock.style.display = "";
    // Who it goes to stands right above the text, with the result of the last send.
    const head =
      (it.to ? `<div class="compose-to"><span>${escHtml(it.to)}</span>` +
        (it.toAction ? `<button class="compose-act compose-to-act">${escHtml(it.toAction.label)}</button>` : "") +
        (it.action ? `<button class="compose-act">${escHtml(it.action.label)}</button>` : "") + `</div>` : "") +
      (it.note ? `<div class="compose-note ${it.noteCls || ""}">${escHtml(it.note)}</div>` : "");
    const wireAct = () => {
      const near = dock.querySelector(".compose-to-act");
      if (near) near.addEventListener("click", () => it.toAction.onRun(S));
      const act = dock.querySelector(".compose-act:not(.compose-to-act)");
      if (act) act.addEventListener("click", () => it.action.onRun(S));
    };
    if (it.off) {
      dock.innerHTML = head + `<div class="compose-row compose-off"><span>${escHtml(it.off)}</span></div>`;
      return wireAct();
    }
    dock.innerHTML = head +
      `<div class="compose-row">` +
      `<input id="compose-input" class="compose-input"` +
      ` value="${escAttr(it.value)}"` + (it.max ? ` maxlength="${it.max}"` : "") +
      ` placeholder="${escAttr(it.placeholder || "")}">` +
      `<button class="compose-send">${escHtml(it.sendLabel || "Send")}</button></div>`;
    wireAct();
    const compose = document.getElementById("compose-input");
    compose.addEventListener("input", () => {
      it.value = compose.value;
      it.onChange && it.onChange(compose.value);
    });
    compose.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault(); ev.stopPropagation(); submitCompose(it);
      }
    });
    const btn = dock.querySelector(".compose-send");
    if (btn) btn.addEventListener("click", () => submitCompose(it));
    if (wasFocused) {
      compose.focus();
      if (caret != null) try { compose.setSelectionRange(caret, caret); } catch (e) {}
    }
  }

  // ── Keep log pages pinned while the on-screen keyboard opens ──
  // Opening the mobile keyboard shrinks/pans the viewport without re-rendering,
  // so render()'s stickBottom pin never runs and the newest lines drop below
  // the compose box. Track whether the log is parked at the bottom and re-pin
  // on viewport resizes and when the compose input takes focus.
  let viewPinned = true;
  view.addEventListener("scroll", () => {
    viewPinned = view.scrollHeight - view.scrollTop - view.clientHeight < 24;
  }, { passive: true });

  function repinLog() {
    if (!(PAGES[state.page] || {}).stickBottom) return;
    const ae = document.activeElement;
    const composing = ae && ae.id === "compose-input";
    if (!viewPinned && !composing) return;  // operator is reading history
    requestAnimationFrame(() => { view.scrollTop = view.scrollHeight; });
  }
  window.addEventListener("resize", repinLog);
  if (window.visualViewport) window.visualViewport.addEventListener("resize", repinLog);
  dock && dock.addEventListener("focusin", (ev) => {
    if (ev.target && ev.target.id !== "compose-input") return;
    viewPinned = true;
    repinLog();
    // Some browsers finish the keyboard animation without a resize event.
    setTimeout(repinLog, 350);
  });

  function scrollSelIntoView() { scrollIdxIntoView(state.sel); }
  function scrollIdxIntoView(idx) {
    const rows = Array.from(view.querySelectorAll(".row-wrap"));
    const el = rows.find((r) => parseInt(r.getAttribute("data-idx"), 10) === idx);
    if (el && el.scrollIntoView) el.scrollIntoView({ block: "nearest" });
  }

  // A refresh redraws every row, so one landing between finger-down and
  // finger-up would drop the tap or put another row under it. Hold refreshes
  // while a finger is down (time-limited, in case the release is never seen).
  let touchUntil = 0;
  [view, dock].forEach((el) =>
    el.addEventListener("pointerdown", () => { touchUntil = Date.now() + 1500; }));
  ["pointerup", "pointercancel"].forEach((ev) =>
    window.addEventListener(ev, () => { touchUntil = 0; }));

  // A tap on the list area that hits no row, button or link: the page's
  // onBlank(S). Rows may have redrawn already; closest() still works on them.
  view.addEventListener("click", (ev) => {
    if (ev.target.closest(".row, .row-wrap, [data-tap], button, a, input")) return;
    const page = PAGES[state.page];
    if (page && page.onBlank) page.onBlank(S);
  });

  function applyItems(items, isRefresh, selKey) {
    const prevSel = state.sel;
    const prevKey = selKey || (state.items[prevSel] || {}).key;
    // No highlight although there were rows to put it on: deselect() was used.
    const cleared = isRefresh && !selKey && prevSel < 0 && state.items.some(selectable);
    state.items = items || [];
    if (cleared) {
      state.sel = -1;
    } else if (!isRefresh) {
      state.sel = firstSelectable();
      state.editing = false;
      state.stickJump = true;  // land on the newest line when opening a log page
    } else {
      // Follow the same item when rows are added or removed above it.
      const i = prevKey ? state.items.findIndex((x) => x.key === prevKey) : -1;
      state.sel = i >= 0 ? i : selectable(state.items[prevSel]) ? prevSel : firstSelectable();
    }
    render(isRefresh);
    if (!isRefresh && (PAGES[state.page] || {}).openAtTop) view.scrollTop = 0;
  }

  // ── Build (fetch a page's item model) ────────────────────────
  async function build(isRefresh) {
    const page = PAGES[state.page];
    if (!page) return;
    // Never rebuild under the cursor mid-edit on a dynamic refresh. Only
    // refreshes yield to a running build: navigation must always build its page.
    if (isRefresh && (state.building || state.editing)) return;
    const seq = ++state.buildSeq;
    state.building = true;
    try {
      const model = await page.build(state.params);
      if (seq !== state.buildSeq) return;  // navigated away meanwhile
      if (isRefresh && Date.now() < touchUntil) return;
      applyItems(model.items, isRefresh);
    } catch (e) {
      if (seq !== state.buildSeq) return;
      view.innerHTML = `<div class="content off">page error: ${escHtml(e.message)}</div>`;
    } finally {
      if (seq === state.buildSeq) state.building = false;
    }
  }

  function startTimer() {
    stopTimer();
    const ms = (PAGES[state.page] || {}).dynamic;
    if (ms) state.timer = setInterval(() => build(true), ms);
  }
  function stopTimer() {
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
  }

  async function go(pageKey, push = true, params = null) {
    if (!PAGES[pageKey]) return;
    // Tear down the page we're leaving (close sockets, etc.).
    const leaving = PAGES[state.page];
    if (leaving && leaving.onLeave) { try { leaving.onLeave(S); } catch (e) {} }
    if (push && pageKey !== state.page) state.stack.push({ page: state.page, params: state.params });
    state.page = pageKey;
    state.params = params;
    state.sel = 0;
    state.editing = false;
    state.help = false;
    stopTimer();
    await build(false);
    if (state.page !== pageKey) return;  // navigated on while building
    startTimer();
    // Spin up the page we're entering (open sockets, subscribe, etc.).
    const entering = PAGES[state.page];
    if (entering && entering.onEnter) { try { entering.onEnter(S); } catch (e) {} }
  }

  function back(to = null) {
    if (state.editing) { commitEdit(); return; }
    if (state.help) { state.help = false; render(true); return; }
    // A page may close something of its own first: onBack(S) returns true.
    const page = PAGES[state.page];
    if (page && page.onBack && page.onBack(S)) return;
    let prev = state.stack.pop();
    while (to && prev && prev.page !== to) prev = state.stack.pop();
    if (prev) go(prev.page, false, prev.params);
    else go("home", false);
  }

  // ── Cursor + activation ──────────────────────────────────────
  function move(delta) {
    if (state.editing) {
      // In edit mode ▲▼ change the value. For a numeric field, ▲ (delta -1,
      // "up") must INCREASE the number, so invert; fselect keeps its cycle order.
      const it = state.items[state.sel];
      return adjust(it && it.type === "fnum" ? -delta : delta);
    }
    if (!state.items.length) return;
    let i = state.sel < 0 && delta < 0 ? 0 : state.sel;  // no highlight: up = last row
    for (let n = 0; n < state.items.length; n++) {
      i = (i + delta + state.items.length) % state.items.length;
      if (selectable(state.items[i])) { state.sel = i; break; }
    }
    render();
  }

  function activate() {
    const it = state.items[state.sel];
    if (!it) return;
    // nav normally just navigates to it.to; an onEnter (e.g. to pass params)
    // takes precedence when present.
    if (it.type === "nav") return it.onEnter ? it.onEnter(S) : go(it.to);
    if (it.type === "button") { S.msg(""); return it.onEnter && it.onEnter(S); }
    if (state.editing) return commitEdit();
    state.editing = true;
    render();
  }

  // Run an inline row-action button (it.action.onRun). Selects the row first so
  // the operator sees which one fired, then invokes the handler with the shell.
  function runRowAction(idx) {
    const it = state.items[idx];
    if (!it || !it.action || !it.action.onRun) return;
    state.editing = false;
    state.sel = idx;
    S.msg("");
    render();
    return it.action.onRun(S);
  }

  // In-edit value change for fselect (cycle) / fnum (step).
  function adjust(delta) {
    const it = state.items[state.sel];
    if (!it) return;
    if (it.type === "fselect") {
      const opts = it.options || [];
      let i = Math.max(0, opts.indexOf(it.value));
      i = (i + delta + opts.length) % opts.length;
      it.value = opts[i];
      it.onChange && it.onChange(it.value);
    } else if (it.type === "fnum") {
      let v = parseInt(it.value, 10);
      if (Number.isNaN(v)) v = it.min ?? 0;
      v += delta;
      if (it.min != null) v = Math.max(it.min, v);
      if (it.max != null) v = Math.min(it.max, v);
      it.value = v;
      it.onChange && it.onChange(v);
    }
    render();
  }

  function commitEdit() {
    const it = state.items[state.sel];
    if (it && it.type === "ftext") {
      const inp = document.getElementById("edit-input");
      if (inp) { it.value = inp.value; it.onChange && it.onChange(inp.value); }
    }
    state.editing = false;
    render();
  }

  // Submit a compose row: fire onSubmit with the trimmed text, then clear.
  function submitCompose(it) {
    if (!it || it.type !== "compose") return;
    const text = (it.value || "").trim();
    it.value = "";
    it.onChange && it.onChange("");
    const inp = document.getElementById("compose-input");
    if (inp) { inp.value = ""; inp.focus(); }
    // Sending is an explicit "take me to the newest line" action.
    state.stickJump = true;
    if (text && it.onSubmit) it.onSubmit(S, text);
  }

  // ── Controls: buttons + keyboard + hold-to-repeat ────────────
  cEnter.addEventListener("click", activate);
  cBack.addEventListener("click", () => back());
  if (cHelp) cHelp.addEventListener("click", toggleHelp);

  // Hold-to-repeat on ▲ ▼ so long lists don't need many taps.
  function holdRepeat(btn, fn) {
    let t1, t2;
    const start = (e) => {
      e.preventDefault();
      fn();
      t1 = setTimeout(() => { t2 = setInterval(fn, 120); }, 400);
    };
    const stop = () => { clearTimeout(t1); clearInterval(t2); };
    btn.addEventListener("mousedown", start);
    btn.addEventListener("touchstart", start, { passive: false });
    ["mouseup", "mouseleave", "touchend", "touchcancel"].forEach((ev) =>
      btn.addEventListener(ev, stop));
  }
  holdRepeat(document.getElementById("c-up"), () => move(-1));
  holdRepeat(document.getElementById("c-down"), () => move(1));

  document.addEventListener("keydown", (e) => {
    // While typing in a text field, only Enter/Escape are shell actions.
    const t = e.target && e.target.tagName;
    const typing = t === "INPUT" || t === "TEXTAREA" || t === "SELECT";
    if (typing && e.key !== "Enter" && e.key !== "Escape") return;
    switch (e.key) {
      case "ArrowUp": e.preventDefault(); move(-1); break;
      case "ArrowDown": e.preventDefault(); move(1); break;
      case "ArrowLeft": if (state.editing) { e.preventDefault(); adjust(-1); } break;
      case "ArrowRight":
        if (state.editing) { e.preventDefault(); adjust(1); }
        else if (state.items[state.sel] && state.items[state.sel].action) {
          e.preventDefault(); runRowAction(state.sel);
        }
        break;
      case "Enter": e.preventDefault(); activate(); break;
      case "Escape": e.preventDefault(); back(); break;
      case "h": case "?":
        if (!typing && !state.editing) { e.preventDefault(); toggleHelp(); }
        break;
    }
  });

  // ── Boot ─────────────────────────────────────────────────────
  refreshHeaderOnce();
  setInterval(refreshHeader, 5000);
  go("home", false);
})();

