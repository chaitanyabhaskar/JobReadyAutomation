import React, { useEffect, useState } from "react";
import { api } from "./api.js";
import PortfolioPage from "./components/PortfolioPage.jsx";
import LoginPage from "./components/LoginPage.jsx";
import DashboardPage from "./components/DashboardPage.jsx";

function normalizeRoute(pathname) {
  if (pathname.startsWith("/dashboard")) return "/dashboard";
  if (pathname.startsWith("/login")) return "/login";
  return "/portfolio";
}

export default function App() {
  const [route, setRoute] = useState(() => normalizeRoute(window.location.pathname));
  const [theme, setTheme] = useState(() => localStorage.getItem("jt_theme") || "dark");
  const [auth, setAuth] = useState({ loading: true, authenticated: false, username: "", auth_configured: true });

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("jt_theme", theme);
  }, [theme]);

  useEffect(() => {
    const onPop = () => setRoute(normalizeRoute(window.location.pathname));
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const refreshAuth = async () => {
    try {
      const st = await api.getAuthStatus();
      setAuth({ loading: false, ...st });
      return st;
    } catch {
      setAuth({ loading: false, authenticated: false, username: "", auth_configured: false });
      return { authenticated: false };
    }
  };

  useEffect(() => {
    refreshAuth();
  }, []);

  const navigate = (path) => {
    if (window.location.pathname !== path) {
      window.history.pushState({}, "", path);
    }
    setRoute(normalizeRoute(path));
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  const toggleTheme = () => setTheme((prev) => (prev === "dark" ? "light" : "dark"));

  const handleLoginSuccess = (username) => {
    setAuth((prev) => ({ ...prev, loading: false, authenticated: true, username }));
    navigate("/dashboard");
  };

  const handleLogout = async () => {
    try {
      await api.logout();
    } catch {
      // ignore
    }
    setAuth((prev) => ({ ...prev, authenticated: false, username: "" }));
    navigate("/portfolio");
  };

  return (
    <>
      <div className="aurora-bg" aria-hidden="true">
        <div className="aurora-orb aurora-orb-1" />
        <div className="aurora-orb aurora-orb-2" />
        <div className="aurora-orb aurora-orb-3" />
      </div>
      <div className="grid-overlay" aria-hidden="true" />

      {route === "/portfolio" && (
        <PortfolioPage
          theme={theme}
          onToggleTheme={toggleTheme}
          authenticated={auth.authenticated}
          onNavigate={navigate}
        />
      )}

      {route === "/login" && (
        <LoginPage
          authConfigured={auth.auth_configured}
          theme={theme}
          onToggleTheme={toggleTheme}
          onSuccess={handleLoginSuccess}
          onBack={() => navigate("/portfolio")}
        />
      )}

      {route === "/dashboard" && (
        auth.loading ? (
          <div className="login-shell">
            <div className="glass login-card" style={{ textAlign: "center" }}>
              <p style={{ color: "var(--text-muted)", margin: 0 }}>Checking session…</p>
            </div>
          </div>
        ) : auth.authenticated ? (
          <DashboardPage
            username={auth.username}
            theme={theme}
            onToggleTheme={toggleTheme}
            onLogout={handleLogout}
            onNavigate={navigate}
          />
        ) : (
          <LoginPage
            authConfigured={auth.auth_configured}
            theme={theme}
            onToggleTheme={toggleTheme}
            onSuccess={handleLoginSuccess}
            onBack={() => navigate("/portfolio")}
          />
        )
      )}
    </>
  );
}
