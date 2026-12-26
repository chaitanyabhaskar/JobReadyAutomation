import React, { useEffect, useMemo, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Award,
  Check,
  Cloud,
  Code2,
  Copy,
  Database,
  ExternalLink,
  Github,
  GraduationCap,
  Linkedin,
  Lock,
  MapPin,
  Moon,
  Server,
  Sparkles,
  Sun,
  Terminal,
} from "lucide-react";
import { api } from "../api.js";

const ICON_MAP = {
  code: Code2,
  server: Server,
  database: Database,
  sparkles: Sparkles,
  cloud: Cloud,
  activity: Activity,
};

const ROTATING_LINES = [
  "Java & Spring Boot · Multi-Tenant SaaS",
  "Distributed Systems & SQL/JVM Performance",
  "LLM Integration & MCP Agent Workflows",
  "Production Reliability · 90% SLA Engineering",
];

export default function PortfolioPage({ theme, onToggleTheme, authenticated, onNavigate }) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState("");
  const [projFilter, setProjFilter] = useState("All");
  const [lineIdx, setLineIdx] = useState(0);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    api
      .getPortfolio()
      .then(setData)
      .catch((e) => setErr(e.message || "Failed to load portfolio."));
  }, []);

  useEffect(() => {
    const id = setInterval(() => setLineIdx((i) => (i + 1) % ROTATING_LINES.length), 3200);
    return () => clearInterval(id);
  }, []);

  const categories = useMemo(() => {
    if (!data?.projects) return ["All"];
    return ["All", ...new Set(data.projects.map((p) => p.category))];
  }, [data]);

  const filteredProjects = useMemo(() => {
    if (!data?.projects) return [];
    if (projFilter === "All") return data.projects;
    return data.projects.filter((p) => p.category === projFilter);
  }, [data, projFilter]);

  const copyPortfolioLink = async () => {
    const url = `${window.location.origin}/portfolio`;
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // ignore
    }
  };

  if (err) {
    return (
      <div className="login-shell">
        <div className="glass login-card">
          <div className="alert-error">{err}</div>
        </div>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="login-shell">
        <p style={{ color: "var(--text-muted)" }}>Loading portfolio…</p>
      </div>
    );
  }

  return (
    <div>
      <header className="pf-nav">
        <div className="pf-nav-inner">
          <a href="#top" className="brand-mark">
            <span className="monogram">{data.initials}</span>
            <span>{data.name}</span>
          </a>

          <nav className="pf-links" aria-label="Portfolio sections">
            <a href="#impact">Impact</a>
            <a href="#experience">Experience</a>
            <a href="#projects">Projects</a>
            <a href="#skills">Skills</a>
            <a href="#education">Education</a>
          </nav>

          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <button
              type="button"
              className="icon-btn"
              onClick={copyPortfolioLink}
              title="Copy public portfolio link"
              aria-label="Copy public portfolio link"
            >
              {copied ? <Check size={16} color="var(--accent-emerald)" /> : <Copy size={16} />}
            </button>
            <button
              type="button"
              className="icon-btn"
              onClick={onToggleTheme}
              title="Toggle theme"
              aria-label="Toggle theme"
            >
              {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => onNavigate(authenticated ? "/dashboard" : "/login")}
            >
              <Lock size={14} /> {authenticated ? "Dashboard" : "Private Login"}
            </button>
          </div>
        </div>
      </header>

      <main id="top" className="pf-container">
        {/* Hero */}
        <section className="pf-hero">
          <div className="fade-up">
            <div className="pill">
              <span className="pill-live-dot" />
              <span>{data.availability}</span>
            </div>
            <h1>
              Hi, I&apos;m <span className="gradient-text">{data.name}</span>
            </h1>
            <div className="pf-role font-mono">{ROTATING_LINES[lineIdx]}</div>
            <p className="pf-lead">{data.tagline}</p>

            <div className="pf-cta-row">
              <a href="#projects" className="btn btn-primary">
                Explore Projects <ArrowUpRight size={16} />
              </a>
              <a href={data.links.linkedin} target="_blank" rel="noreferrer" className="btn btn-secondary">
                <Linkedin size={16} /> LinkedIn
              </a>
              <a href={data.links.github} target="_blank" rel="noreferrer" className="btn btn-secondary">
                <Github size={16} /> GitHub
              </a>
              <a href={data.links.leetcode} target="_blank" rel="noreferrer" className="btn btn-secondary">
                <Terminal size={16} /> LeetCode
              </a>
            </div>
          </div>

          <aside className="glass pf-telemetry fade-up" style={{ animationDelay: "0.08s" }}>
            <div className="telemetry-head">
              <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                <MapPin size={14} /> {data.location}
              </span>
              <span className="font-mono" style={{ color: "var(--accent-emerald)" }}>● ACTIVE</span>
            </div>
            <div className="telemetry-grid">
              <div className="telemetry-row">
                <span>Current Platform</span>
                <strong>Infor WMS (Spring Boot)</strong>
              </div>
              <div className="telemetry-row">
                <span>Core Stack</span>
                <strong>Java · SQL · Python · Kafka</strong>
              </div>
              <div className="telemetry-row">
                <span>AI Focus</span>
                <strong>LLM Agents · MCP Tooling</strong>
              </div>
              <div className="telemetry-row">
                <span>Reliability Track</span>
                <strong>150+ Issues · 90% SLA</strong>
              </div>
              <div className="telemetry-row">
                <span>Academics</span>
                <strong>MVGR · 9.0/10 GPA</strong>
              </div>
            </div>
          </aside>
        </section>

        {/* Impact Metrics Bento */}
        <section id="impact" className="metrics-bento fade-up">
          {data.metrics.map((m) => (
            <div key={m.label} className={`glass metric-card accent-${m.accent}`}>
              <div className="metric-val">{m.value}</div>
              <div className="metric-lbl">{m.label}</div>
            </div>
          ))}
        </section>

        {/* Experience */}
        <section id="experience" className="pf-section">
          <div className="section-kicker">Experience</div>
          <h2 className="section-title">Shipping Reliable Enterprise Systems</h2>
          <p className="section-sub">{data.summary}</p>

          {data.experience.map((exp) => (
            <article key={exp.company} className="glass exp-card">
              <div className="exp-head">
                <div>
                  <h3 style={{ margin: 0, fontSize: "1.4rem" }}>
                    {exp.role} · <span className="gradient-text">{exp.company}</span>
                  </h3>
                  <div style={{ color: "var(--text-muted)", fontSize: 13.5, marginTop: 4 }}>
                    {exp.subtitle} · {exp.location}
                  </div>
                  <div className="pill" style={{ marginTop: 10 }}>{exp.product}</div>
                </div>
                <span className="font-mono pill">{exp.period}</span>
              </div>

              <ul className="exp-bullets">
                {exp.highlights.map((h) => (
                  <li key={h}>{h}</li>
                ))}
              </ul>

              <div className="chip-row">
                {exp.tags.map((t) => (
                  <span key={t} className="tech-chip">{t}</span>
                ))}
              </div>
            </article>
          ))}
        </section>

        {/* Projects */}
        <section id="projects" className="pf-section">
          <div className="section-kicker">Selected Work</div>
          <h2 className="section-title">Featured Engineering Projects</h2>
          <p className="section-sub">
            Hands-on backend architectures, fintech microservices, and production-minded LLM automation pipelines.
          </p>

          <div className="filter-tabs" role="tablist">
            {categories.map((cat) => (
              <button
                key={cat}
                type="button"
                className={`filter-tab ${projFilter === cat ? "active" : ""}`}
                onClick={() => setProjFilter(cat)}
              >
                {cat}
              </button>
            ))}
          </div>

          <div className="projects-grid">
            {filteredProjects.map((p) => (
              <article key={p.id} className="glass proj-card">
                <div className="proj-top">
                  <span className="pill">{p.category}</span>
                  <span className="font-mono" style={{ fontSize: 12, color: "var(--text-dim)" }}>{p.year}</span>
                </div>
                <h3>{p.title}</h3>
                <p className="proj-tagline">{p.tagline}</p>

                <ul className="proj-bullets" style={{ fontSize: 13.5 }}>
                  {p.highlights.map((h) => (
                    <li key={h}>{h}</li>
                  ))}
                </ul>

                <div className="proj-footer">
                  <div className="chip-row">
                    {p.tech.map((t) => (
                      <span key={t} className="tech-chip">{t}</span>
                    ))}
                  </div>
                  <a
                    href={p.repo}
                    target="_blank"
                    rel="noreferrer"
                    className="btn btn-secondary btn-sm"
                    style={{ alignSelf: "flex-start" }}
                  >
                    View GitHub <ExternalLink size={14} />
                  </a>
                </div>
              </article>
            ))}
          </div>
        </section>

        {/* Skills */}
        <section id="skills" className="pf-section">
          <div className="section-kicker">Capabilities</div>
          <h2 className="section-title">Technical Stack & Domains</h2>
          <div className="skills-grid">
            {data.skill_groups.map((grp) => {
              const Icon = ICON_MAP[grp.icon] || Code2;
              return (
                <div key={grp.category} className="glass skill-card">
                  <div className="skill-card-head">
                    <span className="skill-icon"><Icon size={18} /></span>
                    <h3 style={{ margin: 0, fontSize: "1.05rem" }}>{grp.category}</h3>
                  </div>
                  <div className="chip-row">
                    {grp.items.map((item) => (
                      <span key={item} className="tech-chip">{item}</span>
                    ))}
                  </div>
                </div>
              );
            })}
          </div>
        </section>

        {/* Education & Certifications */}
        <section id="education" className="pf-section">
          <div className="section-kicker">Foundation</div>
          <h2 className="section-title">Education & Certifications</h2>
          <div className="edu-grid">
            <div className="glass edu-card">
              <div className="skill-card-head">
                <span className="skill-icon" style={{ background: "rgba(34,211,238,0.14)", color: "var(--accent-cyan)" }}>
                  <GraduationCap size={19} />
                </span>
                <div>
                  <h3 style={{ margin: 0, fontSize: "1.15rem" }}>{data.education.degree}</h3>
                  <div style={{ fontSize: 13, color: "var(--text-muted)" }}>{data.education.period}</div>
                </div>
              </div>
              <p style={{ margin: "10px 0 6px", fontWeight: 600 }}>{data.education.institution}</p>
              <p style={{ margin: 0, color: "var(--text-muted)", fontSize: 14 }}>{data.education.location}</p>
              <div className="chip-row" style={{ marginTop: 16 }}>
                <span className="status-badge status-SHORTLISTED">{data.education.score}</span>
                <span className="status-badge status-DIRECT_MATCH">{data.education.honor}</span>
              </div>
            </div>

            <div className="glass cert-card">
              <div className="skill-card-head">
                <span className="skill-icon" style={{ background: "rgba(245,158,11,0.14)", color: "var(--accent-amber)" }}>
                  <Award size={19} />
                </span>
                <h3 style={{ margin: 0, fontSize: "1.15rem" }}>Certifications</h3>
              </div>
              <div className="cert-list">
                {data.certifications.map((c) => (
                  <div key={c.title} className="cert-item">
                    <span style={{ fontWeight: 600, fontSize: 14 }}>{c.title}</span>
                    <span className="pill">{c.issuer}</span>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </section>
      </main>

      <footer className="pf-footer">
        <div className="pf-container pf-footer-inner">
          <span>© {new Date().getFullYear()} {data.name} · Built with React & FastAPI</span>
          <div style={{ display: "flex", gap: 14, flexWrap: "wrap", alignItems: "center" }}>
            <a href={data.links.linkedin} target="_blank" rel="noreferrer">LinkedIn</a>
            <a href={data.links.github} target="_blank" rel="noreferrer">GitHub</a>
            <a href={data.links.leetcode} target="_blank" rel="noreferrer">LeetCode</a>
            <button type="button" className="btn btn-ghost btn-sm" onClick={copyPortfolioLink}>
              {copied ? "Link Copied" : "Share Portfolio"}
            </button>
          </div>
        </div>
      </footer>
    </div>
  );
}
