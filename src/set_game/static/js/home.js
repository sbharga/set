/* Game entry: create a private or public room, open an invite code, or join
 * a listed public game. */

document.addEventListener("DOMContentLoaded", () => {
  const NICK_KEY = "set_nickname";
  const CODE_RE = /^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{10}$/;
  const gate = document.getElementById("nickname-gate");
  const picker = document.getElementById("lobby-picker");
  const nickInput = document.getElementById("nickname-input");
  const nickError = document.getElementById("nickname-error");
  const helloName = document.getElementById("hello-name");
  const lobbyError = document.getElementById("lobby-error");
  const codeError = document.getElementById("room-code-error");
  const continueBtn = document.getElementById("nickname-continue");
  const createRoomBtn = document.getElementById("create-room-btn");
  const createPublicRoomBtn = document.getElementById("create-public-room-btn");
  const publicGamesList = document.getElementById("public-games-list");
  const publicGamesEmpty = document.getElementById("public-games-empty");
  const codeInput = document.getElementById("room-code-input");
  const joinRoomBtn = document.getElementById("join-room-btn");
  const requestedRoom = new URLSearchParams(window.location.search)
    .get("room")
    ?.toUpperCase();

  function sessionGet(key) {
    try {
      return sessionStorage.getItem(key);
    } catch (_error) {
      return null;
    }
  }
  function sessionSet(key, value) {
    try {
      sessionStorage.setItem(key, value);
      return true;
    } catch (_error) {
      return false;
    }
  }
  function continueToInvite() {
    if (!requestedRoom || !CODE_RE.test(requestedRoom)) return false;
    window.location.href = `/room/${requestedRoom}`;
    return true;
  }

  function showPicker(name) {
    helloName.textContent = name;
    gate.hidden = true;
    picker.hidden = false;
    requestAnimationFrame(() => document.getElementById("ready-title").focus());
  }
  function showGate(prefill) {
    gate.hidden = false;
    picker.hidden = true;
    nickInput.value = prefill || "";
    nickInput.focus();
    continueBtn.disabled = !nickInput.value.trim();
  }
  function showLobbyError(message) {
    lobbyError.textContent = message;
    lobbyError.hidden = false;
  }

  const savedName = sessionGet(NICK_KEY);
  if (savedName) {
    if (continueToInvite()) return;
    showPicker(savedName);
  } else {
    showGate("");
  }

  function submitNickname() {
    const name = nickInput.value.trim();
    if (!name) {
      nickError.textContent = "Enter a nickname to continue.";
      nickError.hidden = false;
      nickInput.setAttribute("aria-invalid", "true");
      return;
    }
    nickError.hidden = true;
    nickInput.removeAttribute("aria-invalid");
    if (!sessionSet(NICK_KEY, name)) {
      nickError.textContent = "Session storage is unavailable in this browser. Enable it to play.";
      nickError.hidden = false;
      nickInput.setAttribute("aria-invalid", "true");
      return;
    }
    if (!continueToInvite()) showPicker(name);
  }

  nickInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submitNickname();
  });
  nickInput.addEventListener("input", () => {
    nickError.hidden = true;
    nickInput.removeAttribute("aria-invalid");
    continueBtn.disabled = !nickInput.value.trim();
  });
  continueBtn.addEventListener("click", submitNickname);
  document
    .getElementById("change-name")
    .addEventListener("click", () =>
      showGate(sessionGet(NICK_KEY)),
    );

  const socket = io({ transports: ["websocket", "polling"], tryAllTransports: true });
  let createTimeout = null;
  const hostButtons = [
    [createRoomBtn, "Host a private game", false],
    [createPublicRoomBtn, "Host a public game", true],
  ];
  function resetHostButtons() {
    for (const [button, label] of hostButtons) {
      button.textContent = label;
      button.disabled = !socket.connected;
    }
  }
  function setConnection(connected) {
    if (!connected) clearTimeout(createTimeout);
    if (connected) lobbyError.hidden = true;
    resetHostButtons();
  }
  socket.on("connect", () => {
    setConnection(true);
    socket.emit("watch_public_games");
  });
  socket.on("disconnect", () => setConnection(false));
  socket.on("connect_error", () => {
    setConnection(false);
    showLobbyError(
      !socket.active
        ? "Too many connections from your network. Close some SET tabs and try again."
        : "We can’t reach the game server yet. Check your connection and try again.",
    );
  });
  socket.on("action_error", (data) => {
    clearTimeout(createTimeout);
    resetHostButtons();
    showLobbyError(data.message);
  });
  socket.on("room_created", (data) => {
    clearTimeout(createTimeout);
    window.location.href = `/room/${data.room_code}`;
  });
  socket.on("public_games", (data) =>
    renderPublicGames(Array.isArray(data?.games) ? data.games : []),
  );

  function renderPublicGames(games) {
    const rows = [];
    for (const game of games) {
      if (!CODE_RE.test(game.room_code)) continue;
      const lobby = game.phase === "lobby";
      const title = lobby ? "Waiting for players" : "Match in progress";
      const bot = game.bot_difficulty
        ? ` · SET Bot (${game.bot_difficulty.charAt(0).toUpperCase()}${game.bot_difficulty.slice(1)})`
        : "";
      const meta = `${game.players} of ${game.max_players} players${bot}`;
      const label = lobby ? "Join" : "Watch";

      const row = document.createElement("li");
      const text = document.createElement("div");
      const titleEl = document.createElement("span");
      titleEl.className = "row-title";
      titleEl.textContent = title;
      const metaEl = document.createElement("span");
      metaEl.className = "row-meta";
      metaEl.textContent = meta;
      text.append(titleEl, metaEl);
      const link = document.createElement("a");
      link.className = "btn btn-secondary btn-sm";
      link.href = `/room/${game.room_code}`;
      link.textContent = label;
      link.setAttribute("aria-label", `${label} public game: ${title}, ${meta}`);
      row.append(text, link);
      rows.push(row);
    }
    publicGamesList.replaceChildren(...rows);
    publicGamesList.hidden = rows.length === 0;
    publicGamesEmpty.hidden = rows.length > 0;
  }

  async function createRoom(isPublic, button) {
    lobbyError.hidden = true;
    for (const [other] of hostButtons) other.disabled = true;
    button.textContent = "Checking you’re human…";
    let token = "";
    try {
      token = await SetHumanCheck.getToken("create_room");
    } catch (_error) {
      resetHostButtons();
      showLobbyError(
        "We couldn’t confirm you’re human. Check that nothing is blocking challenges.cloudflare.com and try again.",
      );
      return;
    }
    if (!socket.connected) {
      resetHostButtons();
      return;
    }
    button.textContent = "Creating your game…";
    socket.emit("create_room", {
      name: sessionGet(NICK_KEY),
      public: isPublic,
      turnstile_token: token,
    });
    clearTimeout(createTimeout);
    // Siteverify can take up to 10s server-side.
    createTimeout = setTimeout(() => {
      resetHostButtons();
      showLobbyError("Creating the game took too long. Please try again.");
    }, 15000);
  }
  for (const [button, , isPublic] of hostButtons) {
    button.addEventListener("click", (e) => {
      if (e.detail > 1) return;
      createRoom(isPublic, button);
    });
  }

  function joinByCode() {
    const code = codeInput.value.toUpperCase().replace(/[^A-Z0-9]/g, "");
    codeInput.value = code;
    if (!CODE_RE.test(code)) {
      codeError.textContent = "Enter the 10-character invite code from the host.";
      codeError.hidden = false;
      codeInput.setAttribute("aria-invalid", "true");
      codeInput.focus();
      return;
    }
    window.location.href = `/room/${code}`;
  }
  codeInput.addEventListener("input", () => {
    codeInput.value = codeInput.value.toUpperCase().replace(/[^A-Z0-9]/g, "");
    joinRoomBtn.disabled = !CODE_RE.test(codeInput.value);
    codeError.hidden = true;
    codeInput.removeAttribute("aria-invalid");
  });
  codeInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") joinByCode();
  });
  joinRoomBtn.addEventListener("click", joinByCode);
});
