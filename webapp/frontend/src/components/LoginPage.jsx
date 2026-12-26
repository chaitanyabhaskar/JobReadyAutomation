import React, { useState } from "react";
import { ArrowLeft, Lock, Moon, Sun } from "lucide-react";
import { api } from "../api.js";

export default function LoginPage({ authConfigured, theme, onToggleTheme, onSuccess, onBack }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSubmitting(true);
    try {
      const res = await api.login(username.trim(), password);
      onSuccess(res.username);
    } catch (err) {
      setError(err.message || "Sign-in failed.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="login-shell">
      <div className="glass login-card fade-up">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 22 }}>
          <button type="button" className="btn btn-ghost btn-sm" onClick={onBack}>
            <ArrowLeft size={15} /> Public Portfolio
          </button>
          <button type="button" className="icon-btn" onClick={onToggleTheme} aria-label="Toggle theme">
            {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
          </button>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 14 }}>
          <div className="monogram" style={{ width: 44, height: 44, borderRadius: 13 }}>
            <Lock size={19} />
          </div>
          <div>
            <h1 style={{ margin: 0, fontSize: "1.45rem" }}>Command Center</h1>
            <p style={{ margin: "2px 0 0", color: "var(--text-muted)", fontSize: 13 }}>
              Private JobTool dashboard · sign in required
            </p>
          </div>
        </div>

        {!authConfigured && (
          <div className="alert-error">
            Dashboard credentials are not configured yet on this server. Set{" "}
            <code className="font-mono">DASHBOARD_ADMIN_USER</code> and{" "}
            <code className="font-mono">DASHBOARD_ADMIN_PASS</code> in Render environment variables.
          </div>
        )}

        {error && <div className="alert-error">{error}</div>}

        <form onSubmit={handleSubmit}>
          <div className="field-group">
            <label htmlFor="jt-user">Username</label>
            <input
              id="jt-user"
              className="input"
              type="text"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="Enter username"
              required
            />
          </div>
          <div className="field-group">
            <label htmlFor="jt-pass">Password</label>
            <input
              id="jt-pass"
              className="input"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="Enter password"
              required
            />
          </div>
          <button
            type="submit"
            className="btn btn-primary"
            style={{ width: "100%", marginTop: 6, padding: "12px 18px" }}
            disabled={submitting}
          >
            {submitting ? "Signing in…" : "Unlock Dashboard"}
          </button>
        </form>

        <p style={{ margin: "18px 0 0", fontSize: 12, color: "var(--text-dim)", textAlign: "center" }}>
          Signed HttpOnly session cookie · portfolio remains publicly viewable at{" "}
          <span className="font-mono">/portfolio</span>
        </p>
      </div>
    </div>
  );
}
