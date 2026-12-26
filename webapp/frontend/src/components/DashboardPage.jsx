import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  Briefcase,
  Check,
  CheckCircle2,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Filter,
  Globe,
  LayoutDashboard,
  LogOut,
  Mail,
  Menu,
  Moon,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  Sparkles,
  Sun,
  X,
} from "lucide-react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api } from "../api.js";

const PIE_COLORS = ["#8b5cf6", "#22d3ee", "#10b981", "#f59e0b", "#fb7185", "#6366f1", "#94a3b8"];

const STATUS_OPTIONS = [
  "ALL",
  "APPLIED",
  "DIRECT_MATCH",
  "MANUAL_APPLY",
  "INTERVIEW",
  "ASSESSMENT",
  "SHORTLISTED",
  "VIEWED",
  "LINKEDIN_ALERT",
];

function safeUrl(url) {
  const s = String(url || "").trim();
  return s.startsWith("http://") || s.startsWith("https://") ? s : "";
}

function avatarInitials(company) {
  const parts = String(company || "?")
    .replace(/[^a-zA-Z0-9\s]/g, "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (!parts.length) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[1][0]).toUpperCase();
}

function StatusBadge({ status }) {
  const st = String(status || "UNKNOWN").toUpperCase();
  return <span className={`status-badge status-${st}`}>{st.replace(/_/g, " ")}</span>;
}

function exportRowsToCsv(rows) {
  const headers = ["Status", "Company", "Title", "Platform", "Job ID", "Date", "Resume", "URL", "Mail", "Note"];
  const esc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  const lines = [
    headers.map(esc).join(","),
    ...rows.map((r) =>
      [
        r.user_status || r.status,
        r.company,
        r.title,
        r.platform,
        r.job_id,
        r.time_display || r.timestamp,
        r.resume_name || "",
        r.url || "",
        r.mail_status || "",
        r.user_note || r.reason || "",
      ]
        .map(esc)
        .join(",")
    ),
  ];
  const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `jobtool-applications-${new Date().toISOString().slice(0, 10)}.csv`;
  link.click();
  URL.revokeObjectURL(link.href);
}

const OverviewCharts = React.memo(function OverviewCharts({ charts, theme }) {
  const chartAxisColor = theme === "dark" ? "#94a3b8" : "#475569";
  const tooltipStyle = useMemo(
    () => ({
      backgroundColor: theme === "dark" ? "#101524" : "#ffffff",
      border: "1px solid var(--border-strong)",
      borderRadius: 12,
      color: "var(--text)",
      fontSize: 12.5,
    }),
    [theme]
  );

  return (
    <>
      <section className="charts-grid">
        <div className="glass chart-card">
          <h3>Application Momentum</h3>
          <p className="chart-sub">Active applications vs queued/direct matches over recent days</p>
          <div style={{ width: "100%", height: 270 }}>
            <ResponsiveContainer>
              <AreaChart data={charts.timeline}>
                <defs>
                  <linearGradient id="gradApplied" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor="#8b5cf6" stopOpacity={0.45} />
                    <stop offset="95%" stopColor="#8b5cf6" stopOpacity={0} />
                  </linearGradient>
                  <linearGradient id="gradQueue" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor="#22d3ee" stopOpacity={0.35} />
                    <stop offset="95%" stopColor="#22d3ee" stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--chart-grid)" />
                <XAxis dataKey="date" stroke={chartAxisColor} fontSize={12} />
                <YAxis stroke={chartAxisColor} fontSize={12} allowDecimals={false} />
                <Tooltip contentStyle={tooltipStyle} />
                <Area type="monotone" dataKey="applied" name="Applied" stroke="#8b5cf6" fill="url(#gradApplied)" strokeWidth={2.2} isAnimationActive={false} />
                <Area type="monotone" dataKey="queued_or_matched" name="Matched / Manual" stroke="#22d3ee" fill="url(#gradQueue)" strokeWidth={2} isAnimationActive={false} />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="glass chart-card">
          <h3>Status Breakdown</h3>
          <p className="chart-sub">Current distribution across your pipeline</p>
          <div style={{ width: "100%", height: 210 }}>
            <ResponsiveContainer>
              <PieChart>
                <Pie
                  data={charts.by_status}
                  dataKey="value"
                  nameKey="name"
                  innerRadius={54}
                  outerRadius={86}
                  paddingAngle={3}
                  isAnimationActive={false}
                >
                  {charts.by_status.map((entry, idx) => (
                    <Cell key={entry.name} fill={PIE_COLORS[idx % PIE_COLORS.length]} />
                  ))}
                </Pie>
                <Tooltip contentStyle={tooltipStyle} />
              </PieChart>
            </ResponsiveContainer>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "6px 12px", marginTop: 8 }}>
            {charts.by_status.slice(0, 6).map((entry, idx) => (
              <span key={entry.name} style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 11.5, color: "var(--text-muted)" }}>
                <span style={{ width: 8, height: 8, borderRadius: 99, background: PIE_COLORS[idx % PIE_COLORS.length] }} />
                {entry.name.replace(/_/g, " ")} <strong className="font-mono" style={{ color: "var(--text)" }}>{entry.value}</strong>
              </span>
            ))}
          </div>
        </div>
      </section>

      <section className="charts-grid">
        <div className="glass chart-card">
          <h3>Top Companies (Active)</h3>
          <p className="chart-sub">Unique-company distribution (anti-spam guard targets 1 role/company)</p>
          <div style={{ width: "100%", height: 250 }}>
            <ResponsiveContainer>
              <BarChart data={charts.top_companies} layout="vertical" margin={{ left: 10, right: 16 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--chart-grid)" />
                <XAxis type="number" stroke={chartAxisColor} fontSize={12} allowDecimals={false} />
                <YAxis type="category" dataKey="name" stroke={chartAxisColor} fontSize={11.5} width={120} />
                <Tooltip contentStyle={tooltipStyle} />
                <Bar dataKey="count" name="Applications" fill="#6366f1" radius={[0, 8, 8, 0]} isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="glass chart-card">
          <h3>Response Funnel</h3>
          <p className="chart-sub">Conversion tracked by the read-only Gmail IMAP checker</p>
          <div style={{ width: "100%", height: 250 }}>
            <ResponsiveContainer>
              <BarChart data={charts.funnel}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--chart-grid)" />
                <XAxis dataKey="stage" stroke={chartAxisColor} fontSize={11.5} />
                <YAxis stroke={chartAxisColor} fontSize={12} allowDecimals={false} />
                <Tooltip contentStyle={tooltipStyle} />
                <Bar dataKey="count" name="Count" radius={[8, 8, 0, 0]} isAnimationActive={false}>
                  {charts.funnel.map((entry, idx) => (
                    <Cell key={entry.stage} fill={["#8b5cf6", "#22d3ee", "#f59e0b", "#10b981"][idx % 4]} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </section>
    </>
  );
});

export default function DashboardPage({ username, theme, onToggleTheme, onLogout, onNavigate }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [tab, setTab] = useState("overview");
  const [sidebarOpen, setSidebarOpen] = useState(false);

  // Filters
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("ALL");
  const [platformFilter, setPlatformFilter] = useState("ALL");
  const [sortBy, setSortBy] = useState("newest");
  const [skipQuery, setSkipQuery] = useState("");
  const [visibleLimit, setVisibleLimit] = useState(60);

  // Drawer + note editor
  const [selected, setSelected] = useState(null);
  const [noteText, setNoteText] = useState("");
  const [overrideStatus, setOverrideStatus] = useState("");
  const [savingNote, setSavingNote] = useState(false);
  const [copiedLink, setCopiedLink] = useState(false);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const payload = await api.getDashboard();
      setData(payload);
    } catch (err) {
      if (err.status === 401) {
        onLogout();
        return;
      }
      setError(err.message || "Could not load dashboard.");
    } finally {
      setLoading(false);
    }
  }, [onLogout]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const rows = useMemo(() => data?.rows || [], [data]);
  const skippedRows = useMemo(() => data?.skipped_rows || [], [data]);
  const queueItems = useMemo(() => data?.manual_queue || [], [data]);
  const followUps = useMemo(() => data?.follow_ups || [], [data]);
  const recentRuns = useMemo(() => data?.recent_runs || [], [data]);
  const kpis = data?.kpis || {};
  const charts = data?.charts || { timeline: [], by_status: [], by_platform: [], top_companies: [], funnel: [] };

  const platforms = useMemo(() => {
    const s = new Set(rows.map((r) => String(r.platform || "").toLowerCase()).filter(Boolean));
    return ["ALL", ...Array.from(s).sort()];
  }, [rows]);

  const filteredRows = useMemo(() => {
    const q = query.trim().toLowerCase();
    const out = rows.filter((r) => {
      const effStatus = String(r.user_status || r.status || "").toUpperCase();
      if (statusFilter !== "ALL" && effStatus !== statusFilter) return false;
      if (platformFilter !== "ALL" && String(r.platform || "").toLowerCase() !== platformFilter) return false;
      if (!q) return true;
      return [r.company, r.title, r.job_id, r.platform, r.hirer_email, r.reason, r.user_note]
        .some((v) => String(v || "").toLowerCase().includes(q));
    });
    if (sortBy === "company") {
      out.sort((a, b) => String(a.company || "").localeCompare(String(b.company || "")));
    } else if (sortBy === "oldest") {
      out.sort((a, b) => String(a.timestamp || "").localeCompare(String(b.timestamp || "")));
    } else {
      out.sort((a, b) => String(b.timestamp || "").localeCompare(String(a.timestamp || "")));
    }
    return out;
  }, [rows, query, statusFilter, platformFilter, sortBy]);

  const filteredSkipped = useMemo(() => {
    const q = skipQuery.trim().toLowerCase();
    if (!q) return skippedRows;
    return skippedRows.filter((r) =>
      [r.company, r.title, r.job_id, r.reason, r.status].some((v) => String(v || "").toLowerCase().includes(q))
    );
  }, [skippedRows, skipQuery]);

  const mailRows = useMemo(
    () => rows.filter((r) => r.mail_confirmed || r.mail_replied || r.mail_rejected || r.hirer_email || r.follow_up_status),
    [rows]
  );

  const openDetail = (row) => {
    setSelected(row);
    setNoteText(row.user_note || "");
    setOverrideStatus(row.user_status || "");
  };

  const handleSaveNote = async () => {
    if (!selected) return;
    setSavingNote(true);
    try {
      const res = await api.saveApplicationNote(selected.job_id, {
        status: overrideStatus || undefined,
        note: noteText,
      });
      setData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          rows: prev.rows.map((r) =>
            r.job_id === selected.job_id
              ? { ...r, user_note: res.override.note ?? r.user_note, user_status: res.override.status ?? r.user_status }
              : r
          ),
        };
      });
      setSelected((prev) =>
        prev ? { ...prev, user_note: res.override.note ?? prev.user_note, user_status: res.override.status ?? prev.user_status } : null
      );
    } catch (err) {
      setError(err.message || "Failed to save note.");
    } finally {
      setSavingNote(false);
    }
  };

  const copyPublicPortfolio = async () => {
    try {
      await navigator.clipboard.writeText(`${window.location.origin}/portfolio`);
      setCopiedLink(true);
      setTimeout(() => setCopiedLink(false), 1800);
    } catch {
      // ignore
    }
  };

  const visibleRows = useMemo(() => filteredRows.slice(0, visibleLimit), [filteredRows, visibleLimit]);

  const navItems = [
    { id: "overview", label: "Overview", icon: LayoutDashboard, count: null },
    { id: "applications", label: "Applications", icon: Briefcase, count: rows.length },
    { id: "queue", label: "ATS & Queue", icon: Sparkles, count: queueItems.length },
    { id: "mail", label: "Email Signals", icon: Mail, count: mailRows.length + followUps.length },
    { id: "skipped", label: "Audit Log", icon: ShieldAlert, count: skippedRows.length },
    { id: "runs", label: "Run History", icon: Activity, count: recentRuns.length },
  ];

  return (
    <div className="dash-shell">
      <aside className={`dash-sidebar ${sidebarOpen ? "open" : ""}`}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", padding: "0 4px" }}>
          <button
            type="button"
            className="brand-mark"
            style={{ background: "none", border: 0, color: "inherit", cursor: "pointer", padding: 0 }}
            onClick={() => onNavigate("/portfolio")}
          >
            <span className="monogram">CC</span>
            <div style={{ textAlign: "left" }}>
              <div style={{ fontSize: 14, lineHeight: 1.15 }}>JobTool</div>
              <div style={{ fontSize: 11, color: "var(--text-dim)", fontWeight: 500 }}>Command Center</div>
            </div>
          </button>
          <button type="button" className="icon-btn mobile-menu-btn" onClick={() => setSidebarOpen(false)}>
            <X size={16} />
          </button>
        </div>

        <nav className="dash-nav">
          {navItems.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                type="button"
                className={`dash-nav-btn ${tab === item.id ? "active" : ""}`}
                onClick={() => {
                  setTab(item.id);
                  setSidebarOpen(false);
                }}
              >
                <span className="dash-nav-left">
                  <Icon size={16} />
                  <span>{item.label}</span>
                </span>
                {item.count !== null && <span className="dash-count">{item.count}</span>}
              </button>
            );
          })}
        </nav>

        <div style={{ marginTop: "auto", display: "grid", gap: 8 }}>
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => onNavigate("/portfolio")}>
            <Globe size={14} /> Public Portfolio
          </button>
          <button type="button" className="btn btn-ghost btn-sm" onClick={onLogout} style={{ justifyContent: "center" }}>
            <LogOut size={14} /> Sign Out ({username})
          </button>
        </div>
      </aside>

      <main className="dash-main">
        <header className="dash-topbar">
          <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            <button type="button" className="icon-btn mobile-menu-btn" onClick={() => setSidebarOpen(true)}>
              <Menu size={17} />
            </button>
            <div>
              <h1 style={{ margin: 0, fontSize: "1.6rem" }}>
                {navItems.find((n) => n.id === tab)?.label || "Dashboard"}
              </h1>
              <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 4, flexWrap: "wrap" }}>
                <span className="pill">
                  <span className="pill-live-dot" />
                  {data?.data_source === "local"
                    ? "LIVE LOCAL DATA"
                    : data?.data_source === "neon"
                    ? "NEON POSTGRES LIVE"
                    : data?.data_source === "snapshot"
                    ? "RENDER SNAPSHOT"
                    : "WAITING FOR DATA"}
                </span>
                {data?.generated_at && (
                  <span style={{ fontSize: 12, color: "var(--text-dim)" }}>
                    Updated {Number.isNaN(Date.parse(data.generated_at)) ? data.generated_at : new Date(data.generated_at).toLocaleString()}
                  </span>
                )}
              </div>
            </div>
          </div>

          <div className="dash-topbar-actions">
            <button type="button" className="btn btn-secondary btn-sm" onClick={copyPublicPortfolio}>
              {copiedLink ? <Check size={14} color="var(--accent-emerald)" /> : <Copy size={14} />}
              {copiedLink ? "Copied /portfolio" : "Portfolio Link"}
            </button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={loadData} disabled={loading}>
              <RefreshCw size={14} className={loading ? "spin" : ""} /> Refresh
            </button>
            <button type="button" className="icon-btn" onClick={onToggleTheme} aria-label="Toggle theme">
              {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
            </button>
          </div>
        </header>

        {error && <div className="alert-error">{error}</div>}

        {loading && !data ? (
          <div className="glass" style={{ padding: 48, borderRadius: 20, textAlign: "center", color: "var(--text-muted)" }}>
            Loading live telemetry…
          </div>
        ) : (
          <>
            {/* OVERVIEW TAB */}
            {tab === "overview" && (
              <div className="fade-up">
                <section className="kpi-grid">
                  <div className="glass kpi-card accent-indigo">
                    <div className="kpi-top"><span>Active Applied</span><Briefcase size={15} /></div>
                    <div className="kpi-value" style={{ color: "var(--accent-indigo)" }}>{kpis.active_applied ?? 0}</div>
                    <span style={{ fontSize: 12, color: "var(--text-dim)" }}>{kpis.unique_companies ?? 0} unique companies</span>
                  </div>
                  <div className="glass kpi-card">
                    <div className="kpi-top"><span>Direct ATS Matches</span><Sparkles size={15} /></div>
                    <div className="kpi-value" style={{ color: "var(--accent-violet)" }}>{kpis.direct_matches ?? 0}</div>
                    <span style={{ fontSize: 12, color: "var(--text-dim)" }}>Greenhouse / Lever / Ashby</span>
                  </div>
                  <div className="glass kpi-card">
                    <div className="kpi-top"><span>Manual Apply</span><Filter size={15} /></div>
                    <div className="kpi-value" style={{ color: "var(--accent-amber)" }}>{kpis.manual_apply ?? 0}</div>
                    <span style={{ fontSize: 12, color: "var(--text-dim)" }}>Queued for agent or review</span>
                  </div>
                  <div className="glass kpi-card">
                    <div className="kpi-top"><span>Confirmed / Replied</span><Mail size={15} /></div>
                    <div className="kpi-value" style={{ color: "var(--accent-cyan)" }}>{kpis.replied ?? 0}</div>
                    <span style={{ fontSize: 12, color: "var(--text-dim)" }}>
                      {kpis.confirmed ?? 0} {(kpis.confirmed ?? 0) === 1 ? "confirmation" : "confirmations"} logged
                    </span>
                  </div>
                  <div className="glass kpi-card">
                    <div className="kpi-top"><span>Assessments / Int.</span><CheckCircle2 size={15} /></div>
                    <div className="kpi-value" style={{ color: "var(--accent-emerald)" }}>{kpis.assessment_interview ?? 0}</div>
                    <span style={{ fontSize: 12, color: "var(--text-dim)" }}>{kpis.rejected ?? 0} rejected</span>
                  </div>
                  <div className="glass kpi-card">
                    <div className="kpi-top"><span>Noise Filtered</span><ShieldAlert size={15} /></div>
                    <div className="kpi-value" style={{ color: "var(--text-muted)" }}>{kpis.skipped_total ?? 0}</div>
                    <span style={{ fontSize: 12, color: "var(--text-dim)" }}>Spam / level / agency guards</span>
                  </div>
                </section>

                <OverviewCharts charts={charts} theme={theme} />
              </div>
            )}

            {/* APPLICATIONS TAB */}
            {tab === "applications" && (
              <div className="fade-up">
                <div className="toolbar">
                  <div style={{ position: "relative", flex: "1 1 260px" }}>
                    <Search
                      size={15}
                      style={{ position: "absolute", left: 12, top: "50%", transform: "translateY(-50%)", color: "var(--text-dim)" }}
                    />
                    <input
                      className="input"
                      style={{ paddingLeft: 36 }}
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      placeholder="Search company, role, job ID, recruiter email, notes…"
                    />
                  </div>
                  <select className="input" style={{ width: 175 }} value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
                    {STATUS_OPTIONS.map((st) => (
                      <option key={st} value={st}>{st === "ALL" ? "All Statuses" : st.replace(/_/g, " ")}</option>
                    ))}
                  </select>
                  <select className="input" style={{ width: 145 }} value={platformFilter} onChange={(e) => setPlatformFilter(e.target.value)}>
                    {platforms.map((pl) => (
                      <option key={pl} value={pl}>{pl === "ALL" ? "All Sources" : pl.toUpperCase()}</option>
                    ))}
                  </select>
                  <select className="input" style={{ width: 145 }} value={sortBy} onChange={(e) => setSortBy(e.target.value)}>
                    <option value="newest">Newest First</option>
                    <option value="oldest">Oldest First</option>
                    <option value="company">Company A–Z</option>
                  </select>
                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => exportRowsToCsv(filteredRows)}>
                    <Download size={14} /> Export CSV
                  </button>
                </div>

                <div className="glass table-card">
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Company & Role</th>
                          <th>Status</th>
                          <th>Platform</th>
                          <th>Date & Time</th>
                          <th>Job ID</th>
                          <th>Resume</th>
                          <th>Link</th>
                        </tr>
                      </thead>
                      <tbody>
                        {visibleRows.map((r) => {
                          const effStatus = r.user_status || r.status;
                          const href = safeUrl(r.url);
                          return (
                            <tr key={`${r.platform}-${r.job_id}`} onClick={() => openDetail(r)}>
                              <td>
                                <div className="company-cell">
                                  <span className="co-avatar">{avatarInitials(r.company)}</span>
                                  <div>
                                    <div style={{ fontWeight: 600 }}>{r.company || "Unknown"}</div>
                                    <div style={{ fontSize: 12.5, color: "var(--text-muted)" }}>{r.title}</div>
                                  </div>
                                </div>
                              </td>
                              <td><StatusBadge status={effStatus} /></td>
                              <td><span className="pill">{String(r.platform || "").toUpperCase()}</span></td>
                              <td className="font-mono" style={{ fontSize: 12, color: "var(--text-muted)", whiteSpace: "nowrap" }}>
                                {r.time_display || r.timestamp}
                              </td>
                              <td className="font-mono" style={{ fontSize: 12, color: "var(--text-dim)" }}>
                                {String(r.job_id || "").slice(0, 18)}
                              </td>
                              <td onClick={(e) => e.stopPropagation()}>
                                {r.resume_href ? (
                                  <a className="btn btn-secondary btn-sm" href={r.resume_href}>
                                    <FileText size={13} /> .docx
                                  </a>
                                ) : (
                                  <span style={{ fontSize: 12, color: "var(--text-dim)" }}>{r.resume_name || "—"}</span>
                                )}
                              </td>
                              <td onClick={(e) => e.stopPropagation()}>
                                {href ? (
                                  <a className="btn btn-ghost btn-sm" href={href} target="_blank" rel="noreferrer">
                                    Open <ExternalLink size={13} />
                                  </a>
                                ) : "—"}
                              </td>
                            </tr>
                          );
                        })}
                        {filteredRows.length === 0 && (
                          <tr>
                            <td colSpan={7} style={{ textAlign: "center", padding: 36, color: "var(--text-muted)" }}>
                              No matching applications found.
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                  {filteredRows.length > visibleRows.length && (
                    <div style={{ padding: "14px 18px", display: "flex", justifyContent: "space-between", alignItems: "center", borderTop: "1px solid var(--border)" }}>
                      <span style={{ fontSize: 12.5, color: "var(--text-muted)" }}>
                        Showing {visibleRows.length} of {filteredRows.length} applications
                      </span>
                      <div style={{ display: "flex", gap: 8 }}>
                        <button type="button" className="btn btn-secondary btn-sm" onClick={() => setVisibleLimit((n) => n + 60)}>
                          Load 60 more
                        </button>
                        <button type="button" className="btn btn-ghost btn-sm" onClick={() => setVisibleLimit(filteredRows.length)}>
                          Show all
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* MANUAL & ATS QUEUE TAB */}
            {tab === "queue" && (
              <div className="fade-up queue-grid">
                {queueItems.map((it) => {
                  const href = safeUrl(it.url);
                  const filledCount = Object.keys(it.filled_fields || {}).length;
                  const unansCount = (it.unanswered_fields || []).length;
                  return (
                    <article key={it.job_id} className="glass queue-card">
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                        <StatusBadge status={it.status} />
                        <span className="pill">{String(it.source || "").toUpperCase()}</span>
                      </div>
                      <div>
                        <div style={{ fontWeight: 700, fontSize: 15 }}>{it.company}</div>
                        <div style={{ color: "var(--text-muted)", fontSize: 13.5, marginTop: 2 }}>{it.title}</div>
                      </div>
                      <div className="chip-row">
                        <span className="tech-chip">filled: {filledCount}</span>
                        <span className="tech-chip">unanswered: {unansCount}</span>
                        {it.captcha_detected && <span className="status-badge status-CAPTCHA_BLOCKED">CAPTCHA</span>}
                      </div>
                      {it.note && <p style={{ margin: 0, fontSize: 12.5, color: "var(--text-muted)" }}>{it.note}</p>}
                      <div style={{ marginTop: "auto", display: "flex", gap: 8, paddingTop: 6 }}>
                        {href && (
                          <a href={href} target="_blank" rel="noreferrer" className="btn btn-primary btn-sm">
                            Open Listing <ExternalLink size={13} />
                          </a>
                        )}
                      </div>
                    </article>
                  );
                })}
                {queueItems.length === 0 && (
                  <div className="glass" style={{ padding: 36, borderRadius: 18, color: "var(--text-muted)" }}>
                    Queue is empty. Run <code className="font-mono">python -m jobtool.ats_scan</code> locally to populate.
                  </div>
                )}
              </div>
            )}

            {/* EMAIL & FOLLOW-UPS TAB */}
            {tab === "mail" && (
              <div className="fade-up" style={{ display: "grid", gap: 18 }}>
                <div className="glass table-card">
                  <div style={{ padding: "18px 20px", borderBottom: "1px solid var(--border)" }}>
                    <h3 style={{ margin: 0 }}>Application Email Signals ({mailRows.length})</h3>
                  </div>
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Company</th>
                          <th>Role</th>
                          <th>Signal</th>
                          <th>Hirer Contact</th>
                          <th>Last Email</th>
                        </tr>
                      </thead>
                      <tbody>
                        {mailRows.map((r) => (
                          <tr key={`m-${r.job_id}`} onClick={() => openDetail(r)}>
                            <td style={{ fontWeight: 600 }}>{r.company}</td>
                            <td>{r.title}</td>
                            <td>
                              {r.mail_rejected ? (
                                <StatusBadge status="REJECTED" />
                              ) : r.mail_replied ? (
                                <StatusBadge status="INTERVIEW" />
                              ) : (
                                <StatusBadge status="APPLIED" />
                              )}
                            </td>
                            <td className="font-mono" style={{ fontSize: 12 }}>{r.hirer_email || "—"}</td>
                            <td style={{ fontSize: 12.5, color: "var(--text-muted)" }}>
                              {r.last_email_subject || r.last_email_date || "—"}
                            </td>
                          </tr>
                        ))}
                        {mailRows.length === 0 && (
                          <tr><td colSpan={5} style={{ textAlign: "center", padding: 30, color: "var(--text-muted)" }}>No matched recruiter emails yet.</td></tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>

                <div className="glass table-card">
                  <div style={{ padding: "18px 20px", borderBottom: "1px solid var(--border)" }}>
                    <h3 style={{ margin: 0, display: "flex", alignItems: "center", gap: 8 }}>
                      <Send size={16} /> Follow-Up Drafts & Log ({followUps.length})
                    </h3>
                  </div>
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Time</th>
                          <th>Company</th>
                          <th>To</th>
                          <th>Subject</th>
                          <th>Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {followUps.map((f, i) => (
                          <tr key={`${f.job_id}-${i}`}>
                            <td className="font-mono" style={{ fontSize: 12 }}>{f.time_display}</td>
                            <td style={{ fontWeight: 600 }}>{f.company}</td>
                            <td className="font-mono" style={{ fontSize: 12 }}>{f.to_email}</td>
                            <td>{f.subject}</td>
                            <td><span className="pill">{f.status}</span></td>
                          </tr>
                        ))}
                        {followUps.length === 0 && (
                          <tr><td colSpan={5} style={{ textAlign: "center", padding: 30, color: "var(--text-muted)" }}>No follow-ups drafted or sent yet.</td></tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            )}

            {/* SKIPPED / AUDIT TAB */}
            {tab === "skipped" && (
              <div className="fade-up">
                <div className="toolbar">
                  <div style={{ position: "relative", flex: "1 1 280px" }}>
                    <Search
                      size={15}
                      style={{ position: "absolute", left: 12, top: "50%", transform: "translateY(-50%)", color: "var(--text-dim)" }}
                    />
                    <input
                      className="input"
                      style={{ paddingLeft: 36 }}
                      value={skipQuery}
                      onChange={(e) => setSkipQuery(e.target.value)}
                      placeholder="Filter skipped roles by company, title, or Gemini reason…"
                    />
                  </div>
                </div>
                <div className="glass table-card">
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Company</th>
                          <th>Role</th>
                          <th>Status</th>
                          <th>Reason</th>
                          <th>Time</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredSkipped.slice(0, 60).map((r) => (
                          <tr key={`s-${r.job_id}-${r.timestamp}`}>
                            <td style={{ fontWeight: 600 }}>{r.company || "—"}</td>
                            <td>{r.title || "—"}</td>
                            <td><StatusBadge status={r.status} /></td>
                            <td style={{ fontSize: 12.5, color: "var(--text-muted)", maxWidth: 420 }}>{r.reason || "—"}</td>
                            <td className="font-mono" style={{ fontSize: 12 }}>{r.time_display || r.timestamp}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            )}

            {/* RUN HISTORY TAB */}
            {tab === "runs" && (
              <div className="fade-up glass table-card">
                <div className="table-scroll">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Finished At</th>
                        <th>Scanned</th>
                        <th>Applied</th>
                        <th>Skipped</th>
                        <th>Degraded</th>
                      </tr>
                    </thead>
                    <tbody>
                      {recentRuns.map((run, idx) => (
                        <tr key={`${run.time}-${idx}`}>
                          <td className="font-mono" style={{ fontSize: 12.5 }}>{run.time}</td>
                          <td className="font-mono">{run.scanned}</td>
                          <td className="font-mono" style={{ color: "var(--accent-emerald)", fontWeight: 700 }}>{run.applied}</td>
                          <td className="font-mono">{run.skipped}</td>
                          <td className="font-mono" style={{ color: "var(--text-muted)" }}>{run.degraded || "[]"}</td>
                        </tr>
                      ))}
                      {recentRuns.length === 0 && (
                        <tr><td colSpan={5} style={{ textAlign: "center", padding: 30, color: "var(--text-muted)" }}>No run logs available yet.</td></tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </>
        )}
      </main>

      {/* Slide-Over Detail Drawer */}
      {selected && (
        <div className="drawer-backdrop" onClick={() => setSelected(null)}>
          <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12 }}>
              <div>
                <StatusBadge status={selected.user_status || selected.status} />
                <h2 style={{ margin: "10px 0 4px", fontSize: "1.35rem" }}>{selected.company}</h2>
                <div style={{ color: "var(--text-muted)", fontSize: 14 }}>{selected.title}</div>
              </div>
              <button type="button" className="icon-btn" onClick={() => setSelected(null)} aria-label="Close">
                <X size={17} />
              </button>
            </div>

            <div className="detail-kv">
              <span>Job ID</span><strong className="font-mono">{selected.job_id}</strong>
              <span>Platform</span><strong>{String(selected.platform || "").toUpperCase()}</strong>
              <span>Logged At</span><strong className="font-mono">{selected.time_display || selected.timestamp}</strong>
              <span>Resume</span><strong>{selected.resume_name || "—"}</strong>
              <span>Hirer Email</span><strong className="font-mono">{selected.hirer_email || "—"}</strong>
              <span>Mail Signal</span><strong>{selected.last_email_subject || selected.last_email_type || "No response yet"}</strong>
            </div>

            {selected.reason && (
              <div style={{ fontSize: 13.5, color: "var(--text-muted)", lineHeight: 1.55 }}>
                <strong style={{ color: "var(--text)" }}>Pipeline / Agent note:</strong> {selected.reason}
              </div>
            )}

            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              {safeUrl(selected.url) && (
                <a className="btn btn-primary btn-sm" href={safeUrl(selected.url)} target="_blank" rel="noreferrer">
                  Open Job Listing <ExternalLink size={14} />
                </a>
              )}
              {selected.resume_href && (
                <a className="btn btn-secondary btn-sm" href={selected.resume_href}>
                  <Download size={14} /> Download Tailored Resume
                </a>
              )}
            </div>

            <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16 }}>
              <h4 style={{ margin: "0 0 10px" }}>Track Personal Status & Notes</h4>
              <div className="field-group">
                <label htmlFor="ov-status">Override Status (optional)</label>
                <select
                  id="ov-status"
                  className="input"
                  value={overrideStatus}
                  onChange={(e) => setOverrideStatus(e.target.value)}
                >
                  <option value="">Use tracker status ({selected.status})</option>
                  {["APPLIED", "INTERVIEW", "ASSESSMENT", "SHORTLISTED", "REJECTED", "SUBMITTED", "SKIPPED"].map((s) => (
                    <option key={s} value={s}>{s}</option>
                  ))}
                </select>
              </div>
              <div className="field-group">
                <label htmlFor="ov-note">Notes</label>
                <textarea
                  id="ov-note"
                  className="input"
                  rows={4}
                  value={noteText}
                  onChange={(e) => setNoteText(e.target.value)}
                  placeholder="Add referral name, interview date, follow-up reminder…"
                />
              </div>
              <button type="button" className="btn btn-primary btn-sm" onClick={handleSaveNote} disabled={savingNote}>
                {savingNote ? "Saving…" : "Save Note"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
