const { useState, useEffect, useRef, useCallback } = React;
// Where the API answers: the address in <meta name="docket-api">, or port 8000 of whatever
// machine served this page. Never taken from the page's own URL, or a link could send the
// token somewhere else.
const API = document.querySelector('meta[name="docket-api"]')?.content.replace(/\/+$/, "")
    || `${location.protocol}//${location.hostname || "localhost"}:8000`;
const TOKEN_KEY = "caseforge_token";

// Mirrors models.VALID_TRANSITIONS; the server re-checks every transition regardless.
const TRANSITIONS = {
    NEW: ["IN_PROGRESS"],
    IN_PROGRESS: ["UNDER_REVIEW", "ESCALATED"],
    UNDER_REVIEW: ["RESOLVED", "ESCALATED", "CLOSED"],
    RESOLVED: ["REOPENED"],
    ESCALATED: ["CLOSED"],
    REOPENED: ["IN_PROGRESS"],
    CLOSED: [],
};
const ALL_STATUSES = ["NEW", "IN_PROGRESS", "UNDER_REVIEW", "RESOLVED", "ESCALATED", "CLOSED", "REOPENED"];

// -- identity ------------------------------------------------------------------------
// The token is kept in this tab only (sessionStorage), so two tabs can be two different people
// and closing the tab signs out. Never put it in the URL.
try { localStorage.removeItem(TOKEN_KEY); } catch (e) { /* earlier versions left a copy here */ }
function readToken() {
    try { return sessionStorage.getItem(TOKEN_KEY); }
    catch (e) { return null; }
}
function storeToken(token) {
    try { sessionStorage.setItem(TOKEN_KEY, token); }
    catch (e) { /* storage blocked: the token lasts until reload */ }
}
function authHeaders(extra = {}) {
    const token = readToken();
    return token ? { ...extra, Authorization: `Bearer ${token}` } : { ...extra };
}

// Every request carries the user's own bearer token. With none stored, the API accepts the
// request only in single-user local mode (CF_LOCAL_USER). A 401 shows the sign-in form; it is
// an in-page form rather than window.prompt, which some embedded browsers block outright.
function apiFetch(path, opts = {}) {
    return fetch(`${API}${path}`, { ...opts, headers: authHeaders(opts.headers) }).then(resp => {
        if (resp.status === 401) window.dispatchEvent(new Event("caseforge:unauthorized"));
        return resp;
    });
}
// What went wrong, in words, from any refused response.
async function reason(resp) {
    const body = await resp.json().catch(() => ({}));
    const d = body.detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d)) return d.map(e => `${(e.loc || []).slice(1).join(" ")}: ${e.msg}`).join("; ");
    return d?.message || `The server refused (${resp.status})`;
}
const NO_SERVER = "The server does not answer. What you see may be out of date.";
// The filters that are set, as a query. An unticked box is `undefined`, which must not be sent.
function filterParams(filters) {
    const params = new URLSearchParams();
    Object.entries(filters).forEach(([k, v]) => { if (v) params.set(k, v); });
    return params;
}
// -- deadlines -----------------------------------------------------------------------
// Worked out by the server, in the working hours of the office that answers for the case.
const DUE_LABEL = { late: "Late", soon: "Due soon", on_time: "On time", none: "No deadline", kept: "Kept", missed: "Missed" };
function hoursText(h) {
    if (h >= 72) return `${Math.round(h / 24)} days`;
    const minutes = Math.round(h * 60);
    if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"}`;
    const rounded = Math.round(h * 10) / 10;
    return `${rounded} hour${rounded === 1 ? "" : "s"}`;
}
function dueText(c) {
    const d = c.deadline;
    const when = d.local ? `${d.local} in ${c.desk}` : `${c.due_at?.slice(0, 16).replace("T", " ")} UTC`;
    if (d.state === "late") return `Late: was due ${when}`;
    if (d.state === "soon" || d.state === "on_time") return `Due ${when}${d.hours_left === null ? "" : `, ${hoursText(d.hours_left)} of working time left`}`;
    if (d.state === "none") return "No deadline: no office has this case";
    return `${DUE_LABEL[d.state]} its deadline, after ${hoursText(d.waited_hours)} by the clock`;
}
const ifMatch = c => ({ "If-Match": `"v${c.version}"` });

// -- live feed -----------------------------------------------------------------------
// Server-Sent Events read through fetch, not EventSource, because EventSource cannot send
// an Authorization header. Reconnects with backoff and sends Last-Event-ID, so the server
// replays exactly what was missed; a `resync` event means it could not, and we reload.
function useLiveFeed(onEvent) {
    const [status, setStatus] = useState("connecting");
    const handler = useRef(onEvent);
    handler.current = onEvent;

    useEffect(() => {
        let stopped = false;
        let lastEventId = null;
        let controller = null;
        let attempt = 0;

        async function connect() {
            while (!stopped) {
                controller = new AbortController();
                try {
                    const headers = authHeaders(lastEventId ? { "Last-Event-ID": lastEventId } : {});
                    const resp = await fetch(`${API}/api/events`, { headers, signal: controller.signal });
                    if (resp.status === 401) { setStatus("unauthorized"); return; }
                    if (!resp.ok || !resp.body) throw new Error(`stream ${resp.status}`);
                    const reader = resp.body.getReader();
                    const decoder = new TextDecoder();
                    let buffer = "";
                    while (!stopped) {
                        const { value, done } = await reader.read();
                        if (done) break;
                        buffer += decoder.decode(value, { stream: true });
                        let cut;
                        while ((cut = buffer.indexOf("\n\n")) >= 0) {
                            const block = buffer.slice(0, cut);
                            buffer = buffer.slice(cut + 2);
                            let id = null, data = "";
                            for (const line of block.split("\n")) {
                                if (line.startsWith("id: ")) id = line.slice(4);
                                else if (line.startsWith("data: ")) data += line.slice(6);
                            }
                            if (!data) continue; // heartbeat or retry hint
                            const event = JSON.parse(data);
                            if (id) lastEventId = id;
                            if (event.type === "hello") { attempt = 0; setStatus("live"); }
                            handler.current(event);
                        }
                    }
                } catch (e) {
                    if (stopped) return;
                }
                if (stopped) return;
                setStatus("reconnecting");
                attempt += 1;
                const delay = Math.min(15000, 500 * 2 ** Math.min(attempt, 5)) * (0.5 + Math.random() / 2);
                await new Promise(r => setTimeout(r, delay));
            }
        }
        connect();
        return () => { stopped = true; controller && controller.abort(); };
    }, []);

    return status;
}

function describe(event) {
    const who = event.actor;
    const what = event.case?.product_id || event.product_id || "a case";
    const ch = event.change || {};
    switch (event.type) {
        case "case.created": return `${who} created ${what}`;
        case "case.deleted": return `${who} deleted ${what}`;
        case "cases.imported": return `${who} imported ${event.count} case${event.count === 1 ? "" : "s"}`;
        case "case.updated":
            if (ch.status) return `${who} moved ${what} ${ch.status[0]} → ${ch.status[1]}`;
            if (ch.note) return `${who} added a note to ${what}`;
            if (ch.fields) return `${who} edited ${ch.fields.join(", ")} on ${what}`;
            return `${who} updated ${what}`;
        default: return null;
    }
}

function SignIn({ onCancel }) {
    const [token, setToken] = useState("");
    function submit(e) {
        e.preventDefault();
        if (!token.trim()) return;
        storeToken(token.trim());
        window.location.reload();
    }
    return (
        <div className="max-w-sm mx-auto mt-32 card glow p-6 space-y-4 fade-in">
            <h1 className="text-accent font-semibold tracking-wide">Docket</h1>
            <p className="text-xs text-slate-400">Enter your API token. It identifies you on every request and is kept in this browser tab.</p>
            <form onSubmit={submit} className="space-y-3">
                <input type="password" autoFocus className="w-full" placeholder="API token" aria-label="API token" value={token} onChange={e => setToken(e.target.value)} />
                <div className="flex gap-2">
                    <button type="submit" className="btn-primary" disabled={!token.trim()}>Sign in</button>
                    {onCancel && <button type="button" onClick={onCancel} className="btn-ghost">Cancel</button>}
                </div>
            </form>
        </div>
    );
}

function App() {
    const [signIn, setSignIn] = useState(null); // null | "required" | "switch"
    useEffect(() => {
        const show = () => setSignIn(s => s || "required");
        window.addEventListener("caseforge:unauthorized", show);
        return () => window.removeEventListener("caseforge:unauthorized", show);
    }, []);
    if (signIn) return <SignIn onCancel={signIn === "switch" ? () => setSignIn(null) : null} />;
    return <Workspace onSwitchUser={() => setSignIn("switch")} />;
}

function Workspace({ onSwitchUser }) {
    const [view, setView] = useState("list");
    const [cases, setCases] = useState([]);
    const [total, setTotal] = useState(0);
    const [cursor, setCursor] = useState(null);
    const [listError, setListError] = useState(null);
    const [users, setUsers] = useState([]);
    const [stats, setStats] = useState(null);
    const [me, setMe] = useState(null);
    const [filters, setFilters] = useState({ sort: "due" });
    const [desks, setDesks] = useState([]);
    const [selectedId, setSelectedId] = useState(null);
    const [selectedCase, setSelectedCase] = useState(null);
    const [selectedNotice, setSelectedNotice] = useState(null);
    const [categories, setCategories] = useState([]);
    const [online, setOnline] = useState([]);
    const [toasts, setToasts] = useState([]);
    const [flashing, setFlashing] = useState({});
    const listAsOf = useRef(0);
    const shown = useRef(0); // how many cases are on screen, kept when the list reloads
    const lastLoad = useRef(0);
    shown.current = cases.length;
    const ownWrites = useRef(new Set()); // "case_id:version" this tab produced
    const meRef = useRef(null);
    const selectedRef = useRef(null);
    const filtersRef = useRef(filters);
    const timers = useRef({});
    filtersRef.current = filters;
    selectedRef.current = selectedId;

    useEffect(() => {
        const get = path => apiFetch(path).then(r => (r.ok ? r.json() : Promise.reject(r)));
        get(`/api/me`).then(m => { meRef.current = m; setMe(m); }).catch(() => {});
        get(`/api/categories`).then(setCategories).catch(() => {});
        get(`/api/users`).then(d => setUsers(d.users)).catch(() => {});
        get(`/api/desks`).then(setDesks).catch(() => {});
    }, []);

    const loadCases = useCallback(async (after = null) => {
        const params = filterParams(filtersRef.current);
        params.set("page_size", after ? 50 : Math.min(200, Math.max(50, shown.current)));
        if (after) params.set("cursor", after);
        const mine = ++lastLoad.current;
        try {
            const resp = await apiFetch(`/api/cases?${params}`);
            const error = resp.ok ? null : await reason(resp);
            const d = resp.ok ? await resp.json() : null;
            if (mine !== lastLoad.current) return; // a newer question was asked meanwhile
            setListError(error);
            if (!d) return;
            if (!after) listAsOf.current = d.as_of_event || 0;
            setCases(cs => (after ? [...cs, ...d.cases.filter(n => !cs.some(c => c.case_id === n.case_id))] : d.cases));
            setCursor(d.cursor); setTotal(d.total);
        } catch (e) { if (mine === lastLoad.current) setListError(NO_SERVER); }
    }, []);
    const loadStats = useCallback(() => apiFetch(`/api/stats`).then(r => (r.ok ? r.json() : null)).then(s => s && setStats(s)).catch(() => {}), []);

    useEffect(() => { loadCases(); }, [filters]);
    // A case becomes late without anybody touching it, so nothing arrives to say so. Ask again at
    // the next deadline on screen, and every five minutes for the hours that are left.
    useEffect(() => {
        const next = Math.min(...cases.filter(c => ["soon", "on_time"].includes(c.deadline?.state)).map(c => new Date(c.due_at) - Date.now() + 1000));
        const timer = setTimeout(() => {
            loadCases(); loadStats();
            const open = selectedRef.current;
            if (open) apiFetch(`/api/cases/${open}`).then(r => (r.ok ? r.json() : null)).then(c => c && c.case_id === selectedRef.current && setSelectedCase(prev => (prev && prev.version > c.version ? prev : c))).catch(() => {});
        }, Math.min(300000, Math.max(1000, next)));
        return () => clearTimeout(timer);
    }, [cases]);

    // Coalesce bursts (an import, a busy minute) into one reload.
    function soon(key, fn, ms = 400) {
        clearTimeout(timers.current[key]);
        timers.current[key] = setTimeout(fn, ms);
    }
    function toast(text) {
        const id = Math.random().toString(36).slice(2);
        setToasts(t => [...t.slice(-3), { id, text }]);
        setTimeout(() => setToasts(t => t.filter(x => x.id !== id)), 5000);
    }
    function flash(caseId) {
        setFlashing(f => ({ ...f, [caseId]: true }));
        setTimeout(() => setFlashing(f => { const n = { ...f }; delete n[caseId]; return n; }), 1600);
    }

    const status = useLiveFeed(event => {
        if (event.type === "hello") {
            setOnline(event.online);
            loadCases(); loadStats(); // anything before this connection is in the fresh list
            return;
        }
        if (event.type === "presence") { setOnline(event.online); return; }
        if (event.type === "resync") { loadCases(); loadStats(); return; }

        const mine = meRef.current && event.actor === meRef.current.user;
        if (!mine) { const text = describe(event); if (text) toast(text); }
        soon("stats", loadStats);

        if (event.case_id && event.case_id === selectedRef.current) {
            if (event.type === "case.deleted") {
                setSelectedNotice(`${event.actor} deleted this case.`);
            } else if (event.case) {
                setSelectedCase(prev => (!prev || event.case.version > prev.version ? event.case : prev));
                // Anything this tab did not write is news, even your own edit from another device.
                if (!ownWrites.current.has(`${event.case_id}:${event.version}`)) setSelectedNotice(describe(event));
            }
        }

        if (event.seq && event.seq <= listAsOf.current) return; // the list already includes it
        if (event.type === "case.updated") {
            setCases(cs => cs.map(c => (c.case_id === event.case_id && event.case.version > c.version ? event.case : c)));
            if (!mine) flash(event.case_id);
            // With a filter on, the change may have moved the case into or out of the list.
            // With "due first", it may have moved it to another place.
            if (filterParams(filtersRef.current).toString()) soon("list", loadCases);
        } else if (event.type === "case.deleted") {
            setCases(cs => cs.filter(c => c.case_id !== event.case_id));
            soon("list", loadCases);
        } else if (event.type === "case.created" || event.type === "cases.imported") {
            soon("list", loadCases); // the server applies the filters
        }
    });

    function canModify(c) { return me && (me.role === "admin" || c.assignee === me.user); }

    function openCase(c) {
        setSelectedId(c.case_id); setSelectedCase(c); setSelectedNotice(null); setView("detail");
        apiFetch(`/api/cases/${c.case_id}`).then(r => (r.ok ? r.json() : null)).then(fresh => fresh && setSelectedCase(fresh));
    }

    async function deleteCase(c) {
        if (!confirm(`Delete ${c.product_id}?`)) return;
        const resp = await apiFetch(`/api/cases/${c.case_id}`, { method: "DELETE", headers: ifMatch(c) });
        if (resp.status === 409) {
            toast(`${c.product_id} changed since you loaded it; not deleted. Review it and try again.`);
            loadCases();
        } else if (!resp.ok) toast(`${c.product_id} was not deleted. ${await reason(resp)}`);
    }

    async function exportData(format) {
        const params = filterParams(filters);
        params.set("format", format);
        // A plain link cannot carry the Authorization header, so download through fetch.
        const resp = await apiFetch(`/api/export?${params}`);
        if (!resp.ok) { toast(`Nothing exported. ${await reason(resp)}`); return; }
        const url = URL.createObjectURL(await resp.blob());
        const a = document.createElement("a");
        a.href = url;
        a.download = format === "json" ? "cases_export.json" : "cases_export.csv";
        a.click();
        URL.revokeObjectURL(url);
    }

    const others = online.filter(u => !me || u !== me.user);
    const liveLabel = { live: "Live", connecting: "Connecting…", reconnecting: "Reconnecting…", unauthorized: "Not signed in" }[status];

    return (
        <div className="max-w-6xl mx-auto px-6 py-10">
            <nav className="fixed top-0 left-0 right-0 z-50 nav-blur border-b border-white/5">
                <div className="max-w-6xl mx-auto px-6 h-14 flex items-center justify-between">
                    <div className="flex items-center gap-3">
                        <span className="text-accent font-semibold text-sm tracking-wide">Docket</span>
                        {me && <button onClick={onSwitchUser} title="Use a different token in this tab" className="text-[10px] font-mono text-slate-500 bg-white/5 px-2 py-0.5 rounded hover:text-slate-300">{me.user} ({me.role})</button>}
                        <span className={`live-dot live-${status}`} title={liveLabel}></span>
                        <span className="text-[10px] text-slate-500">{liveLabel}</span>
                        {others.length > 0 && (
                            <span className="text-[10px] text-slate-500" data-testid="online">
                                · also here: {others.map(u => <span key={u} className="presence-chip">{u}</span>)}
                            </span>
                        )}
                    </div>
                    <div className="flex gap-1">
                        {["list", "create", "import"].map(v => (
                            <button key={v} onClick={() => setView(v)} className={`text-[11px] px-3 py-1 rounded-lg transition ${view === v ? "bg-accent/10 text-accent" : "text-slate-500 hover:text-slate-300"}`}>
                                {v === "list" ? "Cases" : v === "create" ? "New" : "Import"}
                            </button>
                        ))}
                        <button onClick={() => exportData("csv")} className="text-[11px] px-3 py-1 rounded-lg text-slate-500 hover:text-slate-300">Export</button>
                    </div>
                </div>
            </nav>

            <div className="toasts" aria-live="polite">
                {toasts.map(t => <div key={t.id} className="toast fade-in">{t.text}</div>)}
            </div>

            <div className="pt-20">
                {stats && (
                    <div className="mb-6 fade-in space-y-2">
                        <div className="grid grid-cols-2 sm:grid-cols-6 gap-3">
                            <StatCard label="Late" value={stats.late} color={stats.late ? "red" : "accent"} />
                            <StatCard label="Due Soon" value={stats.due_soon} color="gold" />
                            <StatCard label="Open" value={stats.total_open} color="accent" />
                            <StatCard label="High Value Open" value={stats.high_value_open} color="gold" />
                            <StatCard label="Created Today" value={stats.created_today} color="blue" />
                            <StatCard label="Resolved Today" value={stats.resolved_today} color="green" />
                        </div>
                        <p className="text-[11px] text-slate-500">
                            {stats.kept + stats.missed > 0 && <>Deadlines kept: {stats.kept} of {stats.kept + stats.missed}. </>}
                            {stats.kept > 0 && <>The longest wait among those kept: {hoursText(stats.longest_kept_wait_hours)} by the clock. </>}
                            {stats.no_deadline > 0 && <>{stats.no_deadline} open case{stats.no_deadline === 1 ? " has" : "s have"} no office, so no deadline.</>}
                        </p>
                    </div>
                )}

                {view === "list" && (
                    <div className="fade-in space-y-4">
                        <SearchBar filters={filters} setFilters={setFilters} categories={categories} desks={desks} />
                        {listError && <div className="banner banner-error" role="alert"><span>{listError}</span><button onClick={() => loadCases()} className="btn-ghost">Try again</button></div>}
                        {!listError && <p className="text-[11px] text-slate-500">{cases.length < total ? `Showing the ${filters.sort === "due" ? "first" : "newest"} ${cases.length} of ${total} cases` : `${total} case${total === 1 ? "" : "s"}`}</p>}
                        <div className="space-y-2">
                            {cases.map(c => (
                                <div key={c.case_id} data-case={c.product_id} className={`card p-4 flex items-center justify-between cursor-pointer transition ${c.gms?.is_high_value ? "high-value" : ""} ${flashing[c.case_id] ? "flash" : ""}`} onClick={() => openCase(c)}>
                                    <div className="flex items-center gap-4">
                                        <span className={`text-[10px] font-semibold px-2 py-0.5 rounded-full status-${c.status.toLowerCase()}`}>{c.status}</span>
                                        <span className="text-sm font-mono text-slate-300">{c.product_id}</span>
                                        <span className="text-xs text-slate-500">{c.category}</span>
                                        <span className={`text-[11px] due-${c.deadline.state}`} title={c.desk ? `Office: ${c.desk}` : ""}>{dueText(c)}</span>
                                    </div>
                                    <div className="flex items-center gap-4">
                                        {c.notes?.length > 0 && <span className="text-[10px] text-slate-500">{c.notes.length} note{c.notes.length === 1 ? "" : "s"}</span>}
                                        {c.gms?.is_high_value && <span className="text-[9px] font-mono text-gold bg-gold/10 px-2 py-0.5 rounded">HV ${c.gms.t4w_gms.toLocaleString()}</span>}
                                        <span className="text-[11px] text-slate-500">{c.assignee}</span>
                                        {canModify(c) && <button onClick={e => { e.stopPropagation(); deleteCase(c); }} className="text-[10px] text-red-400 hover:text-red-300">Delete</button>}
                                    </div>
                                </div>
                            ))}
                            {cursor && <button onClick={() => loadCases(cursor)} className="btn-ghost w-full">Show more</button>}
                            {cases.length === 0 && !listError && <p className="text-sm text-slate-500 text-center py-8">No cases match your filters</p>}
                        </div>
                    </div>
                )}

                {view === "detail" && selectedCase && (
                    <CaseDetail
                        c={selectedCase}
                        users={users}
                        desks={desks}
                        notice={selectedNotice}
                        clearNotice={() => setSelectedNotice(null)}
                        canModify={canModify(selectedCase)}
                        onChanged={updated => {
                            ownWrites.current.add(`${updated.case_id}:${updated.version}`);
                            setSelectedCase(prev => (!prev || updated.version >= prev.version ? updated : prev));
                        }}
                        onBack={() => { setView("list"); setSelectedId(null); }}
                    />
                )}

                {view === "create" && (
                    <CreateForm categories={categories} desks={desks} onCreated={() => { setView("list"); loadCases(); loadStats(); }} />
                )}

                {view === "import" && <ImportView onDone={() => { setView("list"); loadCases(); loadStats(); }} />}
            </div>
        </div>
    );
}

function StatCard({ label, value, color }) {
    const colorMap = { accent: "text-accent", green: "text-green-400", blue: "text-blue-400", gold: "text-amber-400", red: "text-red-400" };
    return (
        <div className="card p-4 text-center">
            <div className={`text-2xl font-bold ${colorMap[color] || "text-white"}`}>{value}</div>
            <div className="text-[10px] text-slate-500 uppercase tracking-wider mt-1">{label}</div>
        </div>
    );
}

// Every box shows the filter that is really on, also after coming back from another view.
function SearchBar({ filters, setFilters, categories, desks }) {
    const box = "px-3 py-1.5 text-xs";
    const field = key => ({ value: filters[key] || "", onChange: e => setFilters(f => ({ ...f, [key]: e.target.value })) });
    return (
        <div className="card p-4 flex flex-wrap gap-3 items-center">
            <input placeholder="Product ID" className={`${box} w-32`} {...field("product_id")} />
            <input placeholder="Assignee" className={`${box} w-28`} {...field("assignee")} />
            <input placeholder="Description" className={`${box} w-36`} {...field("description_contains")} />
            <input placeholder="Market" className={`${box} w-20`} {...field("marketplace")} />
            <select aria-label="Category" className={`${box} w-40`} {...field("category")}>
                <option value="">All categories</option>
                {categories.map(c => <option key={c} value={c}>{c}</option>)}
            </select>
            <select aria-label="Status" className={box} {...field("status")}>
                <option value="">All Status</option>
                {ALL_STATUSES.map(s => <option key={s} value={s}>{s}</option>)}
            </select>
            <select aria-label="Office" className={box} {...field("desk")}>
                <option value="">All offices</option>
                {desks.map(d => <option key={d.name} value={d.name}>{d.name}</option>)}
            </select>
            <select aria-label="Deadline" className={box} {...field("due")}>
                <option value="">Any deadline</option>
                <option value="late,soon">Late or due soon</option>
                {Object.entries(DUE_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
            </select>
            <select aria-label="Order" className={box} {...field("sort")}>
                <option value="due">Due first</option>
                <option value="newest">Newest first</option>
            </select>
            <label className="flex items-center gap-1 text-[11px] text-slate-400">
                <input type="checkbox" className="accent-amber-400" checked={!!filters.is_high_value} onChange={e => setFilters(f => ({ ...f, is_high_value: e.target.checked || undefined }))} />
                High Value Only
            </label>
        </div>
    );
}

function CaseDetail({ c, users, desks, notice, clearNotice, canModify, onChanged, onBack }) {
    const [noteText, setNoteText] = useState("");
    const [editing, setEditing] = useState(false);
    const [draft, setDraft] = useState(c.description);
    const [conflict, setConflict] = useState(null);
    const [error, setError] = useState(null);
    const [busy, setBusy] = useState(false);
    // The version the draft is based on. Live updates keep advancing `c`, so pinning `c.version`
    // at save time would quietly accept whatever changed underneath the draft. The edit must be
    // checked against what the user saw when they started typing.
    const [baseVersion, setBaseVersion] = useState(null);

    // A change arriving while we edit is shown, never merged into the draft.
    const editingStale = editing && conflict === null && baseVersion !== null && c.version !== baseVersion;

    function startEditing() {
        setDraft(c.description); setBaseVersion(c.version); setConflict(null); setEditing(true);
    }

    // `version`: the case version this action was decided on (sent as If-Match), or null for
    // actions that cannot be invalidated by a concurrent change (adding a note).
    async function send(path, opts, { version }) {
        setBusy(true); setError(null);
        try {
            const resp = await apiFetch(path, {
                ...opts,
                headers: { "Content-Type": "application/json", ...(version !== null ? { "If-Match": `"v${version}"` } : {}) },
            });
            const body = await resp.json().catch(() => ({}));
            if (resp.status === 409 && body.detail?.current) {
                const current = body.detail.current;
                onChanged(current);
                setConflict({ message: body.detail.message, description: current.description });
                // The banner shows the latest saved text, so a second Save is an informed one.
                if (editing) setBaseVersion(current.version);
                return null;
            }
            if (!resp.ok) { setError(await reason({ status: resp.status, json: async () => body })); return null; }
            setConflict(null); clearNotice();
            const updated = body.case || body;
            onChanged(updated);
            return updated;
        } catch (e) {
            setError("Not saved: the server does not answer.");
            return null;
        } finally { setBusy(false); }
    }

    // The buttons render from the live case, so the version on screen is the one decided on.
    const transition = to => send(`/api/cases/${c.case_id}/status`, { method: "POST", body: JSON.stringify({ new_status: to }) }, { version: c.version });
    const change = fields => send(`/api/cases/${c.case_id}`, { method: "PATCH", body: JSON.stringify(fields) }, { version: c.version });
    async function addNote() {
        if (!noteText.trim()) return;
        if (await send(`/api/cases/${c.case_id}/notes`, { method: "POST", body: JSON.stringify({ text: noteText }) }, { version: null })) setNoteText("");
    }
    async function saveDescription() {
        if (await send(`/api/cases/${c.case_id}`, { method: "PATCH", body: JSON.stringify({ description: draft }) }, { version: baseVersion })) {
            setEditing(false); setBaseVersion(null);
        }
    }

    return (
        <div className="fade-in space-y-4">
            <button onClick={onBack} className="text-xs text-slate-500 hover:text-accent">← Back to list</button>

            {notice && !editing && (
                <div className="banner banner-info" role="status">
                    <span>Live update: {notice}</span>
                    <button onClick={clearNotice} className="text-[10px] opacity-70 hover:opacity-100">dismiss</button>
                </div>
            )}
            {editingStale && (
                <div className="banner banner-warn" role="status">
                    <span>This case changed while you were editing (v{baseVersion} → v{c.version}){notice ? `: ${notice}` : ""}. Saving now will be refused so you can review the change first.</span>
                </div>
            )}
            {conflict && (
                <div className="banner banner-warn" role="alert">
                    <span>
                        Not saved. {conflict.message}{" "}
                        {editing
                            ? <>The latest saved description is <q className="text-slate-200">{conflict.description}</q>. Your draft is kept; save again to replace it.</>
                            : "The case below is the latest; review it and try again."}
                    </span>
                    <button onClick={() => setConflict(null)} className="text-[10px] opacity-70 hover:opacity-100">dismiss</button>
                </div>
            )}
            {error && <div className="banner banner-error" role="alert"><span>{error}</span></div>}

            <div className="card glow p-6 space-y-4">
                <div className="flex justify-between items-start">
                    <div>
                        <div className="flex items-center gap-3">
                            <span className={`text-[10px] font-semibold px-2 py-0.5 rounded-full status-${c.status.toLowerCase()}`}>{c.status}</span>
                            <h2 className="text-lg font-semibold font-mono">{c.product_id}</h2>
                            <span className="text-[10px] font-mono text-slate-600" title="Version: every change increments it">v{c.version}</span>
                        </div>
                        <p className="text-xs text-slate-500 mt-1">{c.category} · {c.marketplace?.join(", ")}</p>
                    </div>
                    {c.gms?.is_high_value && <span className="text-xs font-mono text-gold bg-gold/10 px-3 py-1 rounded-lg">HIGH VALUE — ${c.gms.t4w_gms.toLocaleString()}</span>}
                </div>

                {editing ? (
                    <div className="space-y-2">
                        <textarea className="w-full" rows={3} value={draft} onChange={e => setDraft(e.target.value)} />
                        <div className="flex gap-2">
                            <button disabled={busy} onClick={saveDescription} className="btn-primary">Save</button>
                            <button onClick={() => { setEditing(false); setBaseVersion(null); setDraft(c.description); setConflict(null); }} className="btn-ghost">Cancel</button>
                        </div>
                    </div>
                ) : (
                    <div className="flex items-start justify-between gap-4">
                        <p className="text-sm text-slate-300">{c.description}</p>
                        {canModify && <button onClick={startEditing} className="btn-ghost shrink-0">Edit</button>}
                    </div>
                )}

                <div className="text-[12px] space-y-1">
                    <p className={`due-${c.deadline.state}`}>{dueText(c)}</p>
                    {["late", "soon", "on_time"].includes(c.deadline.state) && <p className="text-[11px] text-slate-500">Promised within {hoursText(c.due_hours)} of working time. Waiting for {hoursText(c.deadline.waited_hours)} by the clock.</p>}
                </div>

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 text-[11px]">
                    <div><span className="text-slate-500">Office:</span>{" "}
                        {canModify && desks.length > 0 ? (
                            <select aria-label="Office" disabled={busy} value={c.desk || ""} title="Handing a case over does not move its deadline" onChange={e => e.target.value && change({ desk: e.target.value })}>
                                {!c.desk && <option value="">Choose…</option>}
                                {[...new Set([...(c.desk ? [c.desk] : []), ...desks.map(d => d.name)])].map(d => <option key={d} value={d}>{d}</option>)}
                            </select>
                        ) : <span className="text-slate-300">{c.desk || "none"}</span>}
                    </div>
                    <div><span className="text-slate-500">Assignee:</span>{" "}
                        {canModify && users.length > 1 ? (
                            <select aria-label="Assignee" disabled={busy} value={c.assignee} onChange={e => change({ assignee: e.target.value })}>
                                {[...new Set([c.assignee, ...users])].map(u => <option key={u} value={u}>{u}</option>)}
                            </select>
                        ) : <span className="text-slate-300">{c.assignee}</span>}
                    </div>
                    <div><span className="text-slate-500">Source:</span> <span className="text-slate-300">{c.source}</span></div>
                    <div><span className="text-slate-500">Updated:</span> <span className="text-slate-300 font-mono">{c.updated_at?.slice(0, 16).replace("T", " ")}</span></div>
                </div>

                {canModify && (TRANSITIONS[c.status] || []).length > 0 && (
                    <div className="flex flex-wrap items-center gap-2 pt-2 border-t border-white/5">
                        <span className="text-[10px] uppercase tracking-wider text-slate-500 mr-1">Move to</span>
                        {TRANSITIONS[c.status].map(to => (
                            <button key={to} disabled={busy} onClick={() => transition(to)} className={`text-[11px] px-3 py-1 rounded-lg status-${to.toLowerCase()} hover:brightness-125 disabled:opacity-40`}>{to}</button>
                        ))}
                    </div>
                )}
            </div>

            <div className="card p-5 space-y-3">
                <h3 className="text-[10px] uppercase tracking-wider text-slate-500">Notes</h3>
                {(c.notes || []).map((n, i) => (
                    <div key={i} className="bg-white/3 rounded-lg p-3">
                        <p className="text-xs text-slate-300">{n.text}</p>
                        <p className="text-[10px] text-slate-600 mt-1">{n.author} · {n.timestamp?.slice(0, 16).replace("T", " ")}</p>
                    </div>
                ))}
                <div className="flex gap-2">
                    <input className="flex-1" placeholder="Add a note (append-only)" value={noteText} onChange={e => setNoteText(e.target.value)} onKeyDown={e => e.key === "Enter" && addNote()} />
                    <button disabled={busy || !noteText.trim()} onClick={addNote} className="btn-primary">Add</button>
                </div>
            </div>

            {c.status_history?.length > 0 && (
                <div className="card p-5">
                    <h3 className="text-[10px] uppercase tracking-wider text-slate-500 mb-3">Status Timeline</h3>
                    <div className="space-y-2">
                        {c.status_history.map((h, i) => (
                            <div key={i} className="flex items-center gap-3 text-[11px]">
                                <span className="w-1.5 h-1.5 rounded-full bg-accent"></span>
                                <span className="text-slate-400">{h.from || "—"} → {h.to}</span>
                                <span className="text-slate-600 font-mono">{h.timestamp?.slice(0, 16).replace("T", " ")}</span>
                                <span className="text-slate-600">{h.changed_by}</span>
                            </div>
                        ))}
                    </div>
                </div>
            )}

            {c.edit_history?.length > 0 && (
                <div className="card p-5">
                    <h3 className="text-[10px] uppercase tracking-wider text-slate-500 mb-3">Edit History</h3>
                    <div className="space-y-2">
                        {c.edit_history.map((h, i) => (
                            <div key={i} className="text-[11px] text-slate-400">
                                <span className="text-slate-300">{h.changed_by}</span> changed <span className="font-mono">{h.field}</span>: <del className="text-slate-600">{h.old_value}</del> → <span className="text-slate-300">{h.new_value}</span>
                                <span className="text-slate-600 font-mono"> · {h.timestamp?.slice(0, 16).replace("T", " ")}</span>
                            </div>
                        ))}
                    </div>
                </div>
            )}
        </div>
    );
}

function CreateForm({ categories, desks, onCreated }) {
    const [form, setForm] = useState({ product_id: "", category: "", marketplace: "US", description: "", source: "manual", gms: {} });
    const [promise, setPromise] = useState({ desk: "", due_hours: "8", received_at: "" });
    const [preview, setPreview] = useState(null);
    // Only what was filled in. An empty box is not a value.
    const promised = promise.desk ? Object.fromEntries(Object.entries(promise).filter(([, v]) => v)) : {};
    useEffect(() => {
        setPreview(null);
        if (!promise.desk) return;
        let stale = false;
        const params = new URLSearchParams({ desk: promise.desk });
        if (promise.due_hours) params.set("hours", promise.due_hours);
        if (promise.received_at) params.set("received_at", promise.received_at);
        apiFetch(`/api/deadline?${params}`)
            .then(async r => (r.ok ? r.json() : { error: await reason(r) }))
            .then(p => { if (!stale) setPreview(p); })
            .catch(() => { if (!stale) setPreview({ error: NO_SERVER }); });
        return () => { stale = true; };
    }, [promise]);
    const [catSearch, setCatSearch] = useState("");
    const [gmsTotal, setGmsTotal] = useState(0);

    function updateGms(field, value) {
        const gms = { ...form.gms, [field]: parseFloat(value) || 0 };
        const total = ((gms.shipped_units || 0) * (gms.unit_price || 0)) + (gms.shipping_charge || 0) + (gms.gift_wrap_charge || 0) + 0 - Math.abs(gms.price_discount || 0) - Math.abs(gms.shipping_discount || 0) - Math.abs(gms.gift_wrap_discount || 0);
        setForm(f => ({ ...f, gms }));
        setGmsTotal(total);
    }

    const [error, setError] = useState(null);
    const [busy, setBusy] = useState(false);

    async function submit() {
        setBusy(true); setError(null);
        try { await create(); }
        catch (e) { setError("Not created: the server does not answer. Nothing you typed is lost."); }
        finally { setBusy(false); }
    }
    async function create() {
        const resp = await apiFetch(`/api/cases`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ...form, ...promised, marketplace: form.marketplace.split(",") }),
        });
        if (resp.ok) onCreated();
        else setError(await reason(resp));
    }

    const filteredCats = categories.filter(c => c.toLowerCase().includes(catSearch.toLowerCase())).slice(0, 8);

    return (
        <div className="fade-in card glow p-6 space-y-5">
            <h2 className="text-lg font-semibold">Create Case</h2>
            <div className="grid grid-cols-2 gap-4">
                <div>
                    <label className="text-[10px] uppercase tracking-wider text-slate-500 block mb-1">Product ID *</label>
                    <input value={form.product_id} onChange={e => setForm(f => ({ ...f, product_id: e.target.value }))} className="w-full bg-white/3 border border-white/8 rounded-xl px-4 py-2.5 text-sm font-mono outline-none focus:border-accent/40" />
                </div>
                <div className="relative">
                    <label className="text-[10px] uppercase tracking-wider text-slate-500 block mb-1">Category *</label>
                    <input value={catSearch || form.category} onChange={e => { setCatSearch(e.target.value); setForm(f => ({ ...f, category: "" })); }} placeholder="Search categories..." className="w-full bg-white/3 border border-white/8 rounded-xl px-4 py-2.5 text-sm outline-none focus:border-accent/40" />
                    {catSearch && !form.category && (
                        <div className="absolute z-10 mt-1 w-full bg-[#0f1629] border border-white/10 rounded-xl overflow-hidden shadow-xl">
                            {filteredCats.map(c => (
                                <button key={c} onClick={() => { setForm(f => ({ ...f, category: c })); setCatSearch(""); }} className="block w-full text-left px-4 py-2 text-xs hover:bg-accent/10 text-slate-300">{c}</button>
                            ))}
                        </div>
                    )}
                </div>
            </div>
            <div>
                <label className="text-[10px] uppercase tracking-wider text-slate-500 block mb-1">Marketplaces * (codes with commas between them)</label>
                <input value={form.marketplace} onChange={e => setForm(f => ({ ...f, marketplace: e.target.value }))} placeholder="US, CA, DE" className="w-full" />
            </div>
            <div>
                <label className="text-[10px] uppercase tracking-wider text-slate-500 block mb-1">Description *</label>
                <textarea value={form.description} onChange={e => setForm(f => ({ ...f, description: e.target.value }))} rows={3} className="w-full bg-white/3 border border-white/8 rounded-xl px-4 py-2.5 text-sm outline-none focus:border-accent/40 resize-none" />
            </div>

            <div>
                <div className="grid grid-cols-3 gap-4">
                    <label className="text-[10px] uppercase tracking-wider text-slate-500">Office that answers
                        <select className="w-full mt-1 px-3 py-2 text-xs" value={promise.desk} onChange={e => setPromise(p => ({ ...p, desk: e.target.value }))}>
                            <option value="">None: no deadline</option>
                            {desks.map(d => <option key={d.name} value={d.name}>{d.name} ({d.hours})</option>)}
                        </select>
                    </label>
                    <label className="text-[10px] uppercase tracking-wider text-slate-500">Within working hours
                        <input type="number" min="0.5" step="0.5" className="w-full mt-1 px-3 py-2 text-xs" disabled={!promise.desk} value={promise.due_hours} onChange={e => setPromise(p => ({ ...p, due_hours: e.target.value }))} />
                    </label>
                    <label className="text-[10px] uppercase tracking-wider text-slate-500">Came in (that office's time; empty: now)
                        <input type="datetime-local" className="w-full mt-1 px-3 py-2 text-xs" disabled={!promise.desk} value={promise.received_at} onChange={e => setPromise(p => ({ ...p, received_at: e.target.value }))} />
                    </label>
                </div>
                {preview?.error && <p className="text-xs text-red-400 mt-2" role="alert">{preview.error}</p>}
                {preview?.local && (
                    <p className="text-xs text-slate-400 mt-2" data-testid="preview">
                        Due <span className="text-accent">{preview.local}</span> in {preview.desk}. For whoever is waiting, {hoursText(preview.working_hours)} of working time take {hoursText(preview.wait_hours)}.
                        {preview.closed.length > 0 && <> Closed: {preview.closed.join(", ")}.</>}
                    </p>
                )}
            </div>

            <div>
                <div className="flex justify-between items-center mb-2">
                    <label className="text-[10px] uppercase tracking-wider text-slate-500">GMS Components (T4W)</label>
                    <div className="flex items-center gap-2">
                        <span className="text-sm font-mono text-slate-300">${gmsTotal.toFixed(2)}</span>
                        {gmsTotal >= 1000 && <span className="text-[9px] font-semibold text-gold bg-gold/10 px-2 py-0.5 rounded-full">HIGH VALUE</span>}
                    </div>
                </div>
                <div className="grid grid-cols-4 gap-2">
                    {[["shipped_units", "Units"], ["unit_price", "Price ($)"], ["shipping_charge", "Ship $"], ["gift_wrap_charge", "Gift $"], ["price_discount", "Price Disc −"], ["shipping_discount", "Ship Disc −"], ["gift_wrap_discount", "Gift Disc −"]].map(([field, label]) => (
                        <div key={field}>
                            <label className="text-[9px] text-slate-600 block">{label}</label>
                            <input type="number" step="0.01" min="0" aria-label={label} onChange={e => updateGms(field, e.target.value)} className="w-full bg-white/3 border border-white/8 rounded-lg px-2 py-1.5 text-[11px] font-mono outline-none focus:border-accent/40" />
                        </div>
                    ))}
                </div>
            </div>

            {error && <div className="banner banner-error" role="alert"><span>{error}</span></div>}
            <button onClick={submit} disabled={busy || !form.product_id || !form.category || !form.description} className="w-full bg-accent hover:bg-accent/90 text-surface font-semibold text-sm py-3 rounded-xl transition shadow-[0_0_20px_-5px_rgba(0,212,170,0.3)] disabled:opacity-40">
                Create Case
            </button>
        </div>
    );
}

function ImportView({ onDone }) {
    const [result, setResult] = useState(null);
    const fileRef = useRef(null);

    async function handleUpload(file) {
        const formData = new FormData();
        formData.append("file", file);
        setResult(null);
        try {
            const resp = await apiFetch(`/api/import`, { method: "POST", body: formData });
            setResult(resp.ok ? await resp.json() : { imported: 0, errors: [], refused: await reason(resp) });
        } catch (e) {
            setResult({ imported: 0, errors: [], refused: "The server stopped answering. Look at the list before you try again: some cases may have been saved." });
        }
        fileRef.current.value = ""; // so the corrected file can be chosen again
    }

    return (
        <div className="fade-in card glow p-6 space-y-4">
            <h2 className="text-lg font-semibold">Import Cases from CSV</h2>
            <div className="text-center py-8 cursor-pointer" onClick={() => fileRef.current?.click()}
                onDragOver={e => e.preventDefault()}
                onDrop={e => { e.preventDefault(); e.dataTransfer.files[0] && handleUpload(e.dataTransfer.files[0]); }}>
                <div className="text-accent text-2xl mb-2">⬆</div>
                <p className="text-sm text-slate-300">Drop CSV or click to browse</p>
                <p className="text-[10px] text-slate-500 mt-1">Columns: product_id, category, marketplace, description, shipped_units, unit_price, ... For a deadline also desk (the office), due_hours and received_at.</p>
            </div>
            <input ref={fileRef} type="file" accept=".csv" className="hidden" onChange={e => e.target.files[0] && handleUpload(e.target.files[0])} />
            {result && (
                <div className="bg-white/3 rounded-xl p-4">
                    <p className="text-sm text-accent">{result.imported} cases imported</p>
                    {result.refused && <p className="text-xs text-red-400 mt-1">{result.refused}</p>}
                    {result.errors?.length > 0 && (
                        <div className="text-xs text-red-400 mt-2">
                            <p>{result.errors.length} row{result.errors.length === 1 ? " was" : "s were"} not imported:</p>
                            <ul className="mt-1 max-h-48 overflow-auto">{result.errors.map((e, i) => <li key={i}>Line {e.row}: {e.error}</li>)}</ul>
                        </div>
                    )}
                    <button onClick={onDone} className="text-xs text-accent mt-3">← Back to list</button>
                </div>
            )}
        </div>
    );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
