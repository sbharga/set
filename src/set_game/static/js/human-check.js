/* Cloudflare Turnstile helper. Exposes window.SetHumanCheck:
 *   enabled           -- false when the server has no Turnstile site key
 *   getToken(action)  -- resolves with a fresh single-use token (or "" when
 *                        disabled); rejects if the challenge can't complete.
 * Callers must not run two getToken calls at once. */
(() => {
  const siteKey = document.body.dataset.turnstileSiteKey || "";
  if (!siteKey) {
    window.SetHumanCheck = { enabled: false, getToken: () => Promise.resolve("") };
    return;
  }

  // Cloudflare forbids caching or proxying api.js, so it is neither
  // versioned nor self-hosted.
  const scriptLoaded = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.async = true;
    script.onload = resolve;
    script.onerror = () => reject(new Error("Turnstile failed to load"));
    document.head.appendChild(script);
  });
  // A rejection nobody has awaited yet isn't an error.
  scriptLoaded.catch(() => {});

  async function getToken(action) {
    await scriptLoaded;
    const container = document.getElementById("human-check");
    container.hidden = false;
    return new Promise((resolve, reject) => {
      let settled = false;
      let widgetId = null;
      const settle = (error, token) => {
        if (settled) return;
        settled = true;
        container.hidden = true;
        if (widgetId !== null) {
          const id = widgetId;
          setTimeout(() => window.turnstile.remove(id), 0);
        }
        if (error) reject(new Error(error));
        else resolve(token);
      };
      widgetId = window.turnstile.render(container, {
        sitekey: siteKey,
        action,
        appearance: "interaction-only",
        callback: (token) => settle(null, token),
        "error-callback": () => {
          settle("Turnstile error");
          return true; // handled: don't let Turnstile retry on its own
        },
        "expired-callback": () => settle("Turnstile token expired"),
        "timeout-callback": () => settle("Turnstile timed out"),
      });
      // A callback may have fired synchronously, before widgetId was set.
      if (settled) setTimeout(() => window.turnstile.remove(widgetId), 0);
    });
  }

  window.SetHumanCheck = { enabled: true, getToken };
})();
