/* SkyLux Fare Finder v3 — фронтенд без сборки, EN/RU.
 * Все данные от API вставляются только через textContent (никакого innerHTML с данными).
 */
(() => {
  "use strict";

  const CFG = window.SKYLUX_CONFIG || {};
  const DICT = window.SKYLUX_I18N || {};
  const API = String(CFG.apiBase || "").replace(/\/+$/, "");
  const POLL_MS = CFG.pollIntervalMs || 2000;
  const KEY_STORE = "skylux.apiKey";
  const LANG_STORE = "skylux.lang";
  const MAX_HORIZON_DAYS = 361;
  const LOCALE = { en: "en-US", ru: "ru-RU" };

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = String(text);
    return n;
  };

  const RISK_ORDER = { none: 0, medium: 1, high: 2 };
  const CABIN = { ECONOMY: "Economy", PREMIUM_ECONOMY: "Premium", BUSINESS: "Business", FIRST: "First" };
  const SELF_RISKY = new Set(["extra_leg", "fake_return", "hidden_city"]);

  const state = {
    lang: "en", data: null, sort: "savings", polling: null, startedAt: 0,
    busy: false, progress: null, error: null, formErrorsShown: false,
  };

  // ---------------------------------------------------------------- storage
  const safeStore = (s) => ({
    get(k) { try { return s().getItem(k) || ""; } catch { return ""; } },
    set(k, v) { try { v ? s().setItem(k, v) : s().removeItem(k); } catch { /* приватный режим */ } },
  });
  const session = safeStore(() => sessionStorage);
  const local = safeStore(() => localStorage);

  // ------------------------------------------------------------------ i18n
  function t(key, vars) {
    const pick = (lang) => key.split(".").reduce((o, k) => (o == null ? o : o[k]), DICT[lang]);
    let v = pick(state.lang);
    if (v == null) v = pick("en");
    if (v == null) return key;
    if (typeof v === "string" && vars) v = v.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
    return v;
  }

  function applyStatic() {
    document.documentElement.lang = state.lang;
    document.querySelectorAll("[data-i18n]").forEach((n) => { n.textContent = t(n.dataset.i18n); });
    document.querySelectorAll("[data-i18n-aria]").forEach((n) => n.setAttribute("aria-label", t(n.dataset.i18nAria)));
    document.querySelectorAll("[data-i18n-title]").forEach((n) => n.setAttribute("title", t(n.dataset.i18nTitle)));
    document.querySelectorAll(".lang button").forEach((b) => {
      const on = b.dataset.lang === state.lang;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
    });
    $("apiBaseHint").textContent = t("apiHint", { url: API || t("apiMissing") });
    $("submitBtn").textContent = state.busy ? t("searching") : t("search");
  }

  function setLang(lang) {
    if (!DICT[lang]) return;
    state.lang = lang;
    local.set(LANG_STORE, lang);
    applyStatic();
    if (state.formErrorsShown) readForm(true);
    if (state.progress) showProgress(state.progress);
    if (state.error) showError(state.error);
    if (state.data) render(state.data);
  }

  // ------------------------------------------------------------------ utils
  const money = (v, cur) => {
    const n = Number(v);
    if (!Number.isFinite(n)) return "—";
    try { return new Intl.NumberFormat(LOCALE[state.lang], { style: "currency", currency: cur || "USD", maximumFractionDigits: 2 }).format(n); }
    catch { return `${n.toFixed(2)} ${cur || ""}`; }
  };
  const isoToday = () => new Date().toISOString().slice(0, 10);
  const addDays = (iso, d) => { const x = new Date(iso + "T00:00:00Z"); x.setUTCDate(x.getUTCDate() + d); return x.toISOString().slice(0, 10); };
  const fmtTime = (iso) => {
    if (!iso) return "";
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleString(LOCALE[state.lang], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  };
  const dayOf = (iso) => (iso ? Date.parse(String(iso).slice(0, 10) + "T00:00:00Z") : NaN);
  const flownSlices = (r) => r.slices.filter((s) => !s.unused);
  const routeTitle = (r) => flownSlices(r)
    .map((s) => [s.segments[0].origin, ...s.segments.map((x) => x.destination)].join(" → "))
    .join("  ·  ");

  // Описание варианта строим из структуры ответа, а не из серверного текста.
  function describe(r) {
    const unused = r.slices.filter((s) => s.unused);
    if (!unused.length) return r.hackType === "standard" ? t("descDirect") : t(`hack.${r.hackType}`);
    const start = dayOf(r.slices[0].segments[0].departureAt);
    const list = unused.map((s) => {
      const d = dayOf(s.segments[0].departureAt);
      const off = Number.isFinite(start) && Number.isFinite(d) ? Math.round((d - start) / 86400000) : null;
      return `${s.origin} → ${s.destination}` + (off != null ? ` (${t("plusDays", { n: off })})` : "");
    });
    return t("descUnused", { list: list.join(", ") });
  }

  function reasonsFor(r) {
    if (r.hackType === "standard" && !r.slices.some((s) => s.unused)) return [];
    const base = t(`reasons.${r.hackType}`);
    const list = Array.isArray(base) ? base.slice() : [];
    if (r.slices.some((s) => s.unused) && !SELF_RISKY.has(r.hackType)) list.unshift(t("reasons.unused"));
    return list;
  }

  // --------------------------------------------------------------- network
  class ApiError extends Error {
    constructor(status, payload) {
      const e = (payload && payload.error) || {};
      super(e.message || `HTTP ${status}`);
      this.status = status;
      this.code = e.code || "http_error";
      this.details = e.details || [];
      this.retryAfter = e.retryAfterSec;
    }
  }

  async function api(path, { method = "GET", body, raw = false } = {}) {
    const headers = { Accept: raw ? "text/csv" : "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const key = session.get(KEY_STORE);
    if (key) headers["X-API-Key"] = key;
    let resp;
    try {
      resp = await fetch(API + path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined });
    } catch {
      throw new ApiError(0, { error: { code: "network", message: "" } });
    }
    if (!resp.ok) {
      let payload = null;
      try { payload = await resp.json(); } catch { /* не JSON */ }
      throw new ApiError(resp.status, payload);
    }
    return raw ? resp.blob() : resp.json();
  }

  // ------------------------------------------------------------ validation
  function readForm(showErrors) {
    const v = (id) => $(id).value.trim();
    const req = {
      origin: v("origin").toUpperCase(),
      destination: v("destination").toUpperCase(),
      departDate: v("departDate"),
      returnDate: v("returnDate") || null,
      cabin: v("cabin"),
      adults: Number(v("adults")),
      children: Number(v("children")),
    };
    const errs = [];
    const mark = (id, bad) => $(id).setAttribute("aria-invalid", bad ? "true" : "false");
    const iata = /^[A-Z]{3}$/;
    for (const [id, label] of [["origin", "from"], ["destination", "to"]]) {
      const bad = !iata.test(req[id]);
      mark(id, bad);
      if (bad) errs.push(t("errIata", { field: t(label) }));
    }
    if (iata.test(req.origin) && req.origin === req.destination) { mark("destination", true); errs.push(t("errSame")); }
    const today = isoToday(), horizon = addDays(today, MAX_HORIZON_DAYS);
    const badDep = !req.departDate || req.departDate < today || req.departDate > horizon;
    mark("departDate", badDep); if (badDep) errs.push(t("errDepart", { max: horizon }));
    const badRet = req.returnDate && (req.returnDate < req.departDate || req.returnDate > horizon);
    mark("returnDate", !!badRet); if (badRet) errs.push(t("errReturn"));
    const badA = !Number.isInteger(req.adults) || req.adults < 1 || req.adults > 9;
    const badC = !Number.isInteger(req.children) || req.children < 0 || req.adults + req.children > 9;
    mark("adults", badA); mark("children", badC);
    if (badA || badC) errs.push(t("errPax"));

    if (showErrors) {
      const fe = $("formError");
      fe.textContent = errs.join(" ");
      fe.hidden = !errs.length;
      state.formErrorsShown = errs.length > 0;
    }
    return { req, errs };
  }

  // ---------------------------------------------------------------- search
  async function onSubmit(ev) {
    ev.preventDefault();
    const { req, errs } = readForm(true);
    if (errs.length) return;
    stopPolling();
    clearError();
    state.data = null;
    $("results").hidden = true;
    setBusy(true);
    showProgress({ completed: 0, total: 0 });
    try {
      const job = await api("/api/search/jobs", { method: "POST", body: req });
      state.startedAt = Date.now();
      poll(job.jobId);
    } catch (e) {
      setBusy(false);
      showError(e);
    }
  }

  function poll(jobId) {
    const tick = async () => {
      try {
        const st = await api(`/api/search/jobs/${encodeURIComponent(jobId)}`);
        showProgress(st);
        if (st.status === "done") { stopPolling(); setBusy(false); render(st.result); return; }
        if (st.status === "failed") { stopPolling(); setBusy(false); showError(new ApiError(502, { error: st.error })); return; }
      } catch (e) {
        stopPolling(); setBusy(false); showError(e); return;
      }
      state.polling = setTimeout(tick, POLL_MS);
    };
    tick();
  }
  function stopPolling() { if (state.polling) clearTimeout(state.polling); state.polling = null; }

  function setBusy(b) {
    state.busy = b;
    $("submitBtn").disabled = b;
    $("submitBtn").textContent = b ? t("searching") : t("search");
    $("progress").hidden = !b;
    if (!b) state.progress = null;
  }

  function showProgress(st) {
    state.progress = st;
    const total = st.total || 0, done = st.completed || 0;
    $("progressText").textContent = total ? t("progress", { done, total }) : t("progressStart");
    $("progressBar").style.width = total ? `${Math.round((done / total) * 100)}%` : "4%";
    const sec = state.startedAt ? Math.round((Date.now() - state.startedAt) / 1000) : 0;
    $("progressTime").textContent = sec ? t("seconds", { n: sec }) : "";
  }

  function clearError() { state.error = null; $("errorBox").hidden = true; }

  function showError(e) {
    state.error = e;
    const box = $("errorBox");
    box.replaceChildren();
    const titles = t("errTitle");
    box.append(el("strong", null, titles[e.code] || titles.default));
    if (e.code !== "network") box.append(" ", el("span", "muted", `(${e.code})`));
    if (e.retryAfter) box.append(el("div", null, t("retryIn", { n: Math.ceil(e.retryAfter) })));
    if (e.details && e.details.length) {
      const ul = el("ul");
      // Поле показываем по имени, текст сервера — как есть.
      e.details.forEach((d) => ul.append(el("li", null, `${(d.loc || []).slice(1).join(".")}: ${d.msg}`)));
      box.append(ul);
    }
    box.hidden = false;
  }

  // ---------------------------------------------------------------- render
  function render(data) {
    state.data = data;
    const meta = data.meta || {};
    const results = data.results || [];
    $("results").hidden = false;
    $("globalRisk").hidden = !results.some((r) => r.hackType !== "standard" || r.slices.some((s) => s.unused));

    const sum = $("summary");
    sum.replaceChildren();
    const best = results.reduce((m, r) => (r.savingsPct != null && r.savingsPct > (m ? m.savingsPct : -1) ? r : m), null);
    const stat = (label, value, cls) => { const s = el("div", "stat" + (cls ? " " + cls : "")); s.append(el("b", null, value), el("span", null, label)); return s; };
    sum.append(
      stat(t("statBaseline"), data.baseline ? money(data.baseline.price, data.baseline.currency) : t("statBaselineNone")),
      stat(t("statBest"), best ? `−${best.savingsPct}%` : "—", "best"),
      stat(t("statCheaper"), String(results.length)),
      stat(t("statScenarios"), `${meta.hypothesesSucceeded ?? 0} / ${meta.hypothesesTotal ?? 0}`),
      stat(t("statTime"), meta.elapsedMs != null ? t("seconds", { n: Math.round(meta.elapsedMs / 1000) }) : "—"),
    );

    const errs = meta.errors || [];
    const me = $("metaErrors");
    me.hidden = !errs.length && !meta.hypothesesSkipped;
    me.querySelector("summary").textContent = t("metaErrors", {
      failed: meta.hypothesesFailed || 0, skipped: meta.hypothesesSkipped || 0, guard: meta.rejectedByCabinGuard || 0,
    });
    me.querySelector("ul").replaceChildren(...errs.map((x) => el("li", null, `${x.hypothesisId}: ${x.code}`)));

    drawCards();
  }

  function sorted(results) {
    const by = {
      savings: (a, b) => (b.savingsPct ?? -1) - (a.savingsPct ?? -1) || Number(a.price) - Number(b.price),
      price: (a, b) => Number(a.price) - Number(b.price),
      risk: (a, b) => RISK_ORDER[a.riskLevel] - RISK_ORDER[b.riskLevel] || Number(a.price) - Number(b.price),
    }[state.sort];
    return results.slice().sort(by);
  }

  function drawCards() {
    const box = $("cards");
    box.replaceChildren();
    const data = state.data;
    if (!data) return;
    if (data.baseline) box.append(card(data.baseline, true));
    const list = sorted(data.results || []);
    if (!list.length) box.append(el("div", "empty", data.baseline ? t("emptyWithBase") : t("emptyNoBase")));
    list.forEach((r) => box.append(card(r, false)));
  }

  function card(r, isBaseline) {
    const node = $("cardTpl").content.firstElementChild.cloneNode(true);
    if (isBaseline) node.classList.add("baseline");
    node.querySelector(".tag.type").textContent = isBaseline ? t("baselineTag") : t(`hack.${r.hackType}`);
    const rt = node.querySelector(".tag.risk");
    rt.textContent = t(`risk.${r.riskLevel}`);
    rt.classList.add("risk-" + r.riskLevel);
    node.querySelector(".price").textContent = money(r.price, r.currency);
    node.querySelector(".save").textContent = r.savings != null
      ? t("savings", { amount: money(r.savings, r.currency), pct: r.savingsPct })
      : (isBaseline ? t("directNoTricks") : "");
    node.querySelector(".route").textContent = routeTitle(r);
    node.querySelector(".label").textContent = describe(r);

    // Обязательный Risk Warning для любой сложной конструкции.
    const complex = r.hackType !== "standard" || r.slices.some((s) => s.unused) || flownSlices(r).length > 2;
    node.querySelector(".card-risk").hidden = !complex;
    node.querySelector(".card-risk-text").textContent = t("cardRisk");

    const ol = node.querySelector(".slices");
    r.slices.forEach((s) => {
      const li = el("li", "slice" + (s.unused ? " unused" : ""));
      li.append(el("span", "od", `${s.origin} → ${s.destination}`));
      const flights = s.segments.map((x) => {
        const bits = [`${x.carrier} ${x.flightNumber}`, `${x.origin}–${x.destination}`];
        const tm = fmtTime(x.departureAt); if (tm) bits.push(tm);
        if (x.bookingCode) bits.push(t("bookingClass", { c: x.bookingCode }));
        return bits.join(" · ");
      }).join("  |  ");
      li.append(el("span", "flights", flights));
      const cabins = [...new Set(s.segments.map((x) => CABIN[x.cabin] || x.cabin || "?"))].join("/");
      li.append(el("span", "chip " + (s.unused ? "unused" : "flown"), s.unused ? `${t("unused")} · ${cabins}` : cabins));
      ol.append(li);
    });

    const reasons = reasonsFor(r);
    const det = node.querySelector(".reasons");
    det.hidden = !reasons.length;
    det.querySelector("summary").textContent = t("whyRisky");
    det.querySelector("ul").replaceChildren(...reasons.map((x) => el("li", null, x)));
    return node;
  }

  // ---------------------------------------------------------------- export
  async function exportCsv() {
    if (!state.data) return;
    const results = [state.data.baseline, ...sorted(state.data.results || [])]
      .filter(Boolean)
      .map((r) => ({ ...r, label: describe(r) })); // подпись на языке интерфейса
    try {
      const blob = await api("/api/export.csv", { method: "POST", body: { results }, raw: true });
      const a = el("a");
      a.href = URL.createObjectURL(blob);
      a.download = `skylux-${state.data.request.origin}-${state.data.request.destination}.csv`;
      document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { showError(e); }
  }

  // ------------------------------------------------------------------ init
  function init() {
    const saved = local.get(LANG_STORE);
    state.lang = DICT[saved] ? saved : "en";

    const today = isoToday();
    $("departDate").min = today; $("returnDate").min = today;
    $("departDate").max = $("returnDate").max = addDays(today, MAX_HORIZON_DAYS);
    if (!$("departDate").value) $("departDate").value = addDays(today, 30);

    $("searchForm").addEventListener("submit", onSubmit);
    $("swapBtn").addEventListener("click", () => {
      const o = $("origin").value; $("origin").value = $("destination").value; $("destination").value = o;
    });
    ["origin", "destination"].forEach((id) => $(id).addEventListener("input", (e) => {
      e.target.value = e.target.value.replace(/[^A-Za-z]/g, "").toUpperCase();
    }));
    $("departDate").addEventListener("change", () => { $("returnDate").min = $("departDate").value || today; });

    document.querySelectorAll(".seg button").forEach((b) => b.addEventListener("click", () => {
      document.querySelectorAll(".seg button").forEach((x) => x.classList.toggle("on", x === b));
      state.sort = b.dataset.sort;
      drawCards();
    }));
    document.querySelectorAll(".lang button").forEach((b) => b.addEventListener("click", () => setLang(b.dataset.lang)));
    $("exportBtn").addEventListener("click", exportCsv);

    $("settingsBtn").addEventListener("click", () => {
      const s = $("settings"); s.hidden = !s.hidden;
      $("settingsBtn").setAttribute("aria-expanded", String(!s.hidden));
    });
    $("apiKey").value = session.get(KEY_STORE);
    $("apiKey").addEventListener("change", (e) => session.set(KEY_STORE, e.target.value.trim()));

    applyStatic();
  }

  // Тестовые хуки: отрисовать сохранённый JSON без бэкенда и сменить язык.
  window.SkyLux = { load: render, setLang };

  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", init) : init();
})();
