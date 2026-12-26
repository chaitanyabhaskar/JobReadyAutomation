async function apiRequest(url, options = {}) {
  const res = await fetch(url, {
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  });
  let data = null;
  const text = await res.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  if (!res.ok) {
    const err = new Error((data && data.detail) || `Request failed (${res.status})`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

export const api = {
  getPortfolio: () => apiRequest("/api/public/portfolio"),
  getAuthStatus: () => apiRequest("/api/auth/status"),
  login: (username, password) =>
    apiRequest("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  logout: () => apiRequest("/api/auth/logout", { method: "POST" }),
  getDashboard: () => apiRequest("/api/dashboard"),
  saveApplicationNote: (jobId, payload) =>
    apiRequest(`/api/applications/${encodeURIComponent(jobId)}/note`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};
