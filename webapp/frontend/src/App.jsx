import React, { useCallback, useEffect, useState } from "react";
import { flushSync } from "react-dom";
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

  const toggleTheme = useCallback((event) => {
    const next = theme === "dark" ? "light" : "dark";
    const root = document.documentElement;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

    if (!document.startViewTransition || reduced) {
      if (!reduced) {
        root.classList.add("theme-fade-fallback");
        window.setTimeout(() => root.classList.remove("theme-fade-fallback"), 420);
      }
      root.setAttribute("data-theme", next);
      localStorage.setItem("jt_theme", next);
      setTheme(next);
      return;
    }

    let x = window.innerWidth - 60;
    let y = 28;
    if (event?.currentTarget?.getBoundingClientRect) {
      const rect = event.currentTarget.getBoundingClientRect();
      x = rect.left + rect.width / 2;
      y = rect.top + rect.height / 2;
    } else if (typeof event?.clientX === "number" && event.clientX > 0) {
      x = event.clientX;
      y = event.clientY;
    }
    const endRadius = Math.hypot(
      Math.max(x, window.innerWidth - x),
      Math.max(y, window.innerHeight - y)
    );

    root.classList.add("theme-switching");
    const transition = document.startViewTransition(() => {
      flushSync(() => {
        root.setAttribute("data-theme", next);
        localStorage.setItem("jt_theme", next);
        setTheme(next);
      });
    });

    transition.ready
      .then(() => {
        root.animate(
          {
            clipPath: [
              `circle(0px at ${x}px ${y}px)`,
              `circle(${endRadius}px at ${x}px ${y}px)`,
            ],
          },
          {
            duration: 520,
            easing: "cubic-bezier(0.4, 0, 0.2, 1)",
            pseudoElement: "::view-transition-new(root)",
          }
        );
      })
      .catch(() => {
        // Rapid consecutive toggles cancel the prior transition cleanly.
      });

    transition.finished
      .catch(() => {})
      .finally(() => {
        root.classList.remove("theme-switching");
      });
  }, [theme]);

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
