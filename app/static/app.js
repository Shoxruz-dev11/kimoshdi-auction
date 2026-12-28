const state = {
  token: localStorage.getItem("auction_token"),
  user: null,
  auctions: new Map(),
  sockets: new Map(),
  socketRetries: new Map(),
  registration: false,
  clockOffset: 0,
};
let activeFilter = "all";
let reconnectTimer;
const money = value => new Intl.NumberFormat("uz-UZ").format(value);
const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
const auctionsNode = document.querySelector("#auctions");
let toastTimer;

function formatApiError(detail, fallback) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const labels = {
      image_url: "Rasm manzili",
      title: "Lot nomi",
      start_price: "Boshlang‘ich narx",
      min_increment: "Minimal qadam",
      starts_at: "Boshlanish vaqti",
      ends_at: "Tugash vaqti",
      reserve_price: "Yashirin minimal narx",
      buy_now_price: "Darhol sotib olish narxi"
    };
    return detail.map(item => {
      const location = Array.isArray(item.loc) ? item.loc.filter(part => part !== "body") : [];
      const field = labels[location[location.length - 1]];
      const message = String(item.msg || "Noto‘g‘ri qiymat").replace(/^Value error,\s*/, "");
      let translated = message;
      if (message.includes("buy_now_price must be at least the start price")) {
        translated = "boshlang‘ich narxdan kam bo‘lmasligi kerak.";
      } else if (message.includes("reserve_price must be at least the start price")) {
        translated = "boshlang‘ich narxdan kam bo‘lmasligi kerak.";
      } else if (message.includes("reserve_price cannot exceed buy_now_price")) {
        translated = "darhol sotib olish narxidan oshmasligi kerak.";
      } else if (message.includes("ends_at must be later than starts_at")) {
        translated = "tugash vaqti boshlanish vaqtidan keyin bo‘lishi kerak.";
      } else if (message.includes("valid URL")) {
        translated = "to‘g‘ri http:// yoki https:// manzil kiriting.";
      } else if (message === "Field required") {
        translated = "maydonni to‘ldiring.";
      } else if (message.includes("valid integer")) {
        translated = "butun son kiriting.";
      } else if (message.includes("greater than 0")) {
        translated = "0 dan katta qiymat kiriting.";
      }
      if (!field && message.includes("buy_now_price must be at least the start price")) {
        translated = "Darhol sotib olish narxi boshlang‘ich narxdan kam bo‘lmasligi kerak.";
      } else if (!field && message.includes("reserve_price must be at least the start price")) {
        translated = "Yashirin minimal narx boshlang‘ich narxdan kam bo‘lmasligi kerak.";
      } else if (!field && message.includes("reserve_price cannot exceed buy_now_price")) {
        translated = "Yashirin minimal narx darhol sotib olish narxidan oshmasligi kerak.";
      } else if (!field && message.includes("ends_at must be later than starts_at")) {
        translated = "Tugash vaqti boshlanish vaqtidan keyin bo‘lishi kerak.";
      }
      return field ? `${field}: ${translated}` : translated;
    }).join(" ");
  }
  if (detail && typeof detail === "object") return JSON.stringify(detail);
  return fallback;
}

function storedUser() {
  try {
    const user = JSON.parse(localStorage.getItem("auction_user") || "null");
    return user && Number.isInteger(user.id) && typeof user.username === "string" ? user : null;
  } catch {
    return null;
  }
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
  if (options.body && !(options.body instanceof URLSearchParams)) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...options, headers });
  if (!response.ok) {
    const fallback = `So‘rov bajarilmadi (${response.status})`;
    let detail;
    try { detail = (await response.json()).detail; } catch {}
    const message = formatApiError(detail, fallback);
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

async function refreshBalance() {
  if (!state.token) return;
  try { setAuthenticated(await api("/me")); }
  catch (error) { showToast(error.message); }
}

function showToast(message) {
  const toast = document.querySelector("#toast");
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("show"), 3200);
}

function setAuthenticated(user) {
  state.user = user;
  document.querySelector("#auth-panel").classList.toggle("hidden", Boolean(user));
  document.querySelector("#hero").classList.toggle("hero-authenticated", Boolean(user));
  document.querySelector("#header-auth").classList.toggle("hidden", Boolean(user));
  document.querySelector("#header-create").classList.toggle("hidden", !user);
  document.querySelector("#account-menu").classList.toggle("hidden", !user);
  if (user) {
    document.querySelector("#account-label").textContent = `${user.username} · ${money(user.balance)} tanga`;
    document.querySelector(".account-avatar").textContent = user.username.slice(0, 1).toUpperCase();
    localStorage.setItem("auction_user", JSON.stringify(user));
  }
}

function matchesAuctionFilters(auction) {
  const matchesFilter = activeFilter === "all"
    || (activeFilter === "open" && auction.status === "open")
    || (activeFilter === "scheduled" && auction.status === "scheduled")
    || (activeFilter === "sold" && ["sold", "unsold"].includes(auction.status));
  const search = document.querySelector("#auction-search").value.trim().toLocaleLowerCase();
  const matchesSearch = !search || `${auction.title} ${auction.description}`.toLocaleLowerCase().includes(search);
  return matchesFilter && matchesSearch;
}

function renderAuction(auction) {
  state.auctions.set(auction.id, auction);
  const card = document.querySelector(`[data-auction-id="${auction.id}"]`);
  if (!matchesAuctionFilters(auction)) {
    if (card) card.remove();
    return;
  }
  const image = auction.image_url
    ? `<img class="auction-image" src="${escapeHtml(auction.image_url)}" alt="${escapeHtml(auction.title)}" loading="lazy">`
    : `<div class="auction-image-placeholder" role="img" aria-label="${escapeHtml(auction.title)}"><span>◇</span><small>Lot rasmi</small></div>`;
  const isOpen = auction.status === "open";
  const isSeller = state.user && state.user.id === auction.seller_id;
  const minBid = auction.current_price + auction.min_increment;
  const stateLabel = auction.status === "sold" ? "Sotildi" : auction.status === "unsold" ? "Yakunlandi" : auction.status === "scheduled" ? "Kutilmoqda" : "Jonli";
  const auctionState = auction.status === "open"
    ? "Savdo ochiq"
    : auction.status === "scheduled"
      ? "Boshlanishini kutmoqda"
      : auction.status === "sold"
        ? "Sotildi"
        : "Savdo yakunlandi";
  const statusClass = isOpen ? "status-badge" : "status-badge closed";
  const timer = auction.status === "sold"
    ? "Sotilgan"
    : auction.status === "unsold"
      ? "Yakunlangan"
      : auction.status === "scheduled"
        ? `<span class="timer" data-starts="${escapeHtml(auction.starts_at)}"></span>`
        : `<span class="timer" data-ends="${escapeHtml(auction.ends_at)}"></span>`;
  const content = `
    ${image}
    <div class="auction-content">
      <div class="card-head"><span class="eyebrow">LOT #${auction.id}</span><span class="${statusClass}">${stateLabel}</span></div>
      <div class="card-foot timer-row"><span></span>${timer}</div>
      <h3>${escapeHtml(auction.title)}</h3>
      <p class="auction-description">${escapeHtml(auction.description || "Tavsif berilmagan.")}</p>
      <div class="price-box"><span><span class="price">${money(auction.current_price)}</span> <span class="currency">tanga</span></span></div>
      <div class="card-foot"><span class="leader">Yetakchi: ${escapeHtml(auction.leader_username || "Hozircha yo‘q")}</span><span class="status">Qadam ${money(auction.min_increment)}</span></div>
      ${state.user && isOpen && !isSeller ? `
        <form class="bid-form" data-action="bid" data-id="${auction.id}">
          <input name="amount" type="number" min="${minBid}" step="1" placeholder="Min. ${money(minBid)}" required>
          <button class="button primary" type="submit">Taklif</button>
        </form>
        <form class="auto-form" data-action="auto" data-id="${auction.id}">
          <input name="max_amount" type="number" min="${minBid}" step="1" placeholder="Avto taklif chegarasi" required>
          <button class="button secondary" type="submit">Avto</button>
        </form>
        ${auction.buy_now_price && auction.buy_now_price >= auction.current_price ? `<button class="button secondary buy-button" data-action="buy" data-id="${auction.id}">Darhol: ${money(auction.buy_now_price)} tanga</button>` : ""}
      ` : ""}
      ${!state.user && isOpen ? `<button class="button secondary guest-bid-cta" type="button" data-action="login">Taklif berish uchun kiring</button>` : ""}
      ${state.user && isSeller && isOpen ? `<p class="bid-notice">O‘z lotingizga taklif bera olmaysiz.</p>` : ""}
      <div class="auction-state"><span>${auction.leader_id ? "Narx yetakchisi" : "Boshlang‘ich narx"}</span><span>${auctionState}</span></div>
    </div>`;
  if (card) card.innerHTML = content;
  else {
    const element = document.createElement("article");
    element.className = "auction-card";
    element.dataset.auctionId = auction.id;
    element.innerHTML = content;
    auctionsNode.append(element);
  }
  const currentCard = card || document.querySelector(`[data-auction-id="${auction.id}"]`);
  const imageElement = currentCard?.querySelector("img.auction-image");
  if (imageElement && !imageElement.dataset.fallbackBound) {
    imageElement.dataset.fallbackBound = "true";
    imageElement.addEventListener("error", () => {
      const placeholder = document.createElement("div");
      placeholder.className = "auction-image-placeholder";
      placeholder.setAttribute("role", "img");
      placeholder.setAttribute("aria-label", "Rasm yuklanmadi");
      placeholder.innerHTML = "<span>◇</span><small>Rasm yuklanmadi</small>";
      imageElement.replaceWith(placeholder);
    }, { once: true });
  }
  connectAuction(auction.id);
}

function connectAuction(auctionId) {
  if (!state.token || state.sockets.has(auctionId) || state.socketRetries.has(auctionId)) return;
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(`${scheme}//${location.host}/ws/auctions/${auctionId}?token=${encodeURIComponent(state.token)}`);
  state.sockets.set(auctionId, socket);
  socket.addEventListener("open", () => state.socketRetries.delete(auctionId));
  socket.addEventListener("message", event => {
    const payload = JSON.parse(event.data);
    if (payload.server_time) state.clockOffset = Date.parse(payload.server_time) - Date.now();
    if (payload.auction) renderAuction(payload.auction);
    if (state.user && payload.outbid_user_ids?.includes(state.user.id)) {
      showToast("Sizni oshirib yuborishdi — yangi taklif bering.");
      refreshBalance();
    }
    if (payload.type === "auction.sold") showToast("Auksion yakunlandi: g‘olib aniqlandi.");
  });
  socket.addEventListener("close", () => {
    state.sockets.delete(auctionId);
    if (!state.token || !state.auctions.has(auctionId)) return;
    const attempts = (state.socketRetries.get(auctionId)?.attempts || 0) + 1;
    const timeout = Math.min(30_000, 1000 * (2 ** Math.min(attempts - 1, 5)));
    const timer = setTimeout(() => {
      state.socketRetries.delete(auctionId);
      connectAuction(auctionId);
    }, timeout);
    state.socketRetries.set(auctionId, { attempts, timer });
  });
}

async function refreshAuctions() {
  const rows = await api("/auctions");
  const existing = new Set(rows.map(item => item.id));
  for (const [id, socket] of state.sockets) {
    if (!existing.has(id)) { socket.close(); state.sockets.delete(id); }
  }
  state.auctions.clear();
  rows.forEach(auction => state.auctions.set(auction.id, auction));
  applyFilter(rows);
}

function applyFilter(rows) {
  const filtered = rows.filter(matchesAuctionFilters);
  auctionsNode.replaceChildren();
  filtered.forEach(renderAuction);
  const status = document.querySelector("#market-status");
  status.textContent = filtered.length
    ? `${filtered.length} ta lot`
    : "Bu bo‘limda lotlar hozircha yo‘q.";
  if (!filtered.length) {
    const search = document.querySelector("#auction-search").value.trim();
    auctionsNode.innerHTML = `<div class="empty">${search ? "Qidiruvingiz bo‘yicha lot topilmadi. Boshqa so‘z bilan urinib ko‘ring." : "Bu bo‘limda lotlar hozircha yo‘q."}</div>`;
  }
  const titles = { all: "Ommabop lotlar", open: "Jonli auksionlar", scheduled: "Tez orada", sold: "Yakunlangan savdolar" };
  document.querySelector("#listing-title").textContent = titles[activeFilter];
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  document.querySelector("#market-status").textContent = "Ulanish tiklanmoqda… hisobingiz saqlanadi.";
  reconnectTimer = setTimeout(async () => {
    reconnectTimer = null;
    await loadProfile();
  }, 5000);
}

async function loadProfile() {
  const token = state.token;
  if (token) {
    const cached = storedUser();
    if (cached) setAuthenticated(cached);
    try {
      const user = await api("/me");
      if (state.token !== token) return;
      setAuthenticated(user);
    } catch (error) {
      if (error.status === 401) {
        localStorage.removeItem("auction_token");
        localStorage.removeItem("auction_user");
        state.token = null;
        setAuthenticated(null);
        document.querySelector("#auth-message").textContent = "Sessiya muddati tugadi. Qayta kiring.";
      } else {
        if (cached) setAuthenticated(cached);
        scheduleReconnect();
      }
    }
  } else {
    setAuthenticated(null);
  }
  try {
    await refreshAuctions();
  } catch {
    scheduleReconnect();
  }
}

document.querySelectorAll("[data-auth-mode]").forEach(button => {
  button.addEventListener("click", () => {
    state.registration = button.dataset.authMode === "register";
    document.querySelectorAll(".auth-tab").forEach(tab => tab.classList.toggle("active", tab === button));
    document.querySelector("#username-label").classList.toggle("hidden", !state.registration);
    document.querySelector("#email-label").classList.toggle("hidden", !state.registration);
    document.querySelector("#login-identifier-label").classList.toggle("hidden", state.registration);
    document.querySelector("input[name='username']").required = state.registration;
    document.querySelector("input[name='email']").required = state.registration;
    document.querySelector("input[name='login_identifier']").required = !state.registration;
    document.querySelector("#auth-submit").textContent = state.registration ? "Hisob yaratish" : "Hisobga kirish";
    document.querySelector("#auth-message").textContent = "";
  });
});

document.querySelector("#header-create").addEventListener("click", () => {
  const panel = document.querySelector("#create-panel");
  panel.classList.remove("hidden");
  panel.scrollIntoView({ behavior: "smooth", block: "center" });
});
document.querySelector("#header-auth").addEventListener("click", () => {
  document.querySelector("#auth-panel").scrollIntoView({ behavior: "smooth", block: "center" });
});
document.querySelector("#close-create").addEventListener("click", () => {
  document.querySelector("#create-panel").classList.add("hidden");
});

document.querySelectorAll("[data-filter]").forEach(button => {
  button.addEventListener("click", () => {
    activeFilter = button.dataset.filter;
    document.querySelectorAll(".category-link").forEach(tab => tab.classList.toggle("active", tab === button));
    applyFilter([...state.auctions.values()]);
    document.querySelector(".listings").scrollIntoView({ behavior: "smooth", block: "start" });
    refreshAuctions().catch(error => showToast(error.message));
  });
});
document.querySelector("#search-form").addEventListener("submit", event => {
  event.preventDefault();
  applyFilter([...state.auctions.values()]);
});
document.querySelector("#auction-search").addEventListener("input", () => {
  applyFilter([...state.auctions.values()]);
});

document.querySelector("#auth-form").addEventListener("submit", async event => {
  event.preventDefault();
  const authForm = event.currentTarget;
  const submitButton = document.querySelector("#auth-submit");
  const data = Object.fromEntries(new FormData(authForm));
  const message = document.querySelector("#auth-message");
  submitButton.disabled = true;
  message.textContent = "";
  try {
    if (state.registration) {
      await api("/auth/register", { method: "POST", body: JSON.stringify({ username: data.username, email: data.email, password: data.password }) });
    }
    const form = new URLSearchParams({
      username: state.registration ? data.email : data.login_identifier,
      password: data.password
    });
    const token = await api("/auth/login", { method: "POST", body: form });
    state.token = token.access_token;
    localStorage.setItem("auction_token", state.token);
    await loadProfile();
  } catch (error) { message.textContent = error.message; }
  finally { submitButton.disabled = false; }
});

document.querySelector("#account").addEventListener("click", event => {
  const dropdown = document.querySelector("#account-dropdown");
  const isOpen = dropdown.classList.toggle("hidden") === false;
  event.currentTarget.setAttribute("aria-expanded", String(isOpen));
});
document.addEventListener("click", event => {
  if (event.target.closest("#account-menu")) return;
  document.querySelector("#account-dropdown").classList.add("hidden");
  document.querySelector("#account").setAttribute("aria-expanded", "false");
});

document.querySelector("#logout").addEventListener("click", () => {
  for (const socket of state.sockets.values()) socket.close();
  state.sockets.clear();
  for (const retry of state.socketRetries.values()) clearTimeout(retry.timer);
  state.socketRetries.clear();
  clearTimeout(reconnectTimer);
  reconnectTimer = null;
  localStorage.removeItem("auction_token");
  localStorage.removeItem("auction_user");
  state.token = null;
  setAuthenticated(null);
  document.querySelector("#account-dropdown").classList.add("hidden");
  applyFilter([...state.auctions.values()]);
});

document.querySelector("#auction-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const raw = Object.fromEntries(new FormData(form));
  const startPrice = Number(raw.start_price);
  const reservePrice = raw.reserve_price ? Number(raw.reserve_price) : null;
  const buyNowPrice = raw.buy_now_price ? Number(raw.buy_now_price) : null;
  const startTime = new Date(raw.starts_at).getTime();
  const endTime = new Date(raw.ends_at).getTime();
  const message = document.querySelector("#create-message");
  message.textContent = "";
  if (raw.image_url && !/^https?:\/\//i.test(raw.image_url)) {
    message.textContent = "Rasm manzili http:// yoki https:// bilan boshlanishi kerak.";
    return;
  }
  if (endTime <= startTime) {
    message.textContent = "Tugash vaqti boshlanish vaqtidan keyin bo‘lishi kerak.";
    return;
  }
  if (buyNowPrice !== null && buyNowPrice < startPrice) {
    message.textContent = "Darhol sotib olish narxi boshlang‘ich narxdan kam bo‘lmasligi kerak.";
    return;
  }
  if (reservePrice !== null && reservePrice < startPrice) {
    message.textContent = "Yashirin minimal narx boshlang‘ich narxdan kam bo‘lmasligi kerak.";
    return;
  }
  if (reservePrice !== null && buyNowPrice !== null && reservePrice > buyNowPrice) {
    message.textContent = "Yashirin minimal narx darhol sotib olish narxidan oshmasligi kerak.";
    return;
  }
  const payload = {
    title: raw.title,
    description: raw.description,
    image_url: raw.image_url || null,
    start_price: Number(raw.start_price),
    min_increment: Number(raw.min_increment),
    starts_at: new Date(raw.starts_at).toISOString(),
    ends_at: new Date(raw.ends_at).toISOString(),
    reserve_price: reservePrice,
    buy_now_price: buyNowPrice
  };
  try {
    await api("/auctions", { method: "POST", body: JSON.stringify(payload) });
    form.reset();
    document.querySelector("#create-message").textContent = "Lot e’lon qilindi.";
    await refreshAuctions();
  } catch (error) { message.textContent = error.message; }
});
document.querySelector("#auction-form").addEventListener("input", () => {
  document.querySelector("#create-message").textContent = "";
});

auctionsNode.addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target;
  const action = form.dataset.action;
  const id = form.dataset.id;
  const data = Object.fromEntries(new FormData(form));
  const submitButton = form.querySelector("button[type='submit']");
  submitButton.disabled = true;
  try {
    if (action === "bid") {
      await api(`/auctions/${id}/bids`, {
        method: "POST",
        headers: { "Idempotency-Key": crypto.randomUUID() },
        body: JSON.stringify({ amount: Number(data.amount) })
      });
      form.reset();
      refreshBalance();
    } else if (action === "auto") {
      await api(`/auctions/${id}/autobid`, { method: "PUT", body: JSON.stringify({ max_amount: Number(data.max_amount) }) });
      form.reset();
      showToast("Avtomatik taklif chegarasi saqlandi.");
      refreshBalance();
    }
  } catch (error) { showToast(error.message); }
  finally { submitButton.disabled = false; }
});

auctionsNode.addEventListener("error", event => {
  if (event.target instanceof HTMLImageElement) {
    event.target.replaceWith(Object.assign(document.createElement("div"), {
      className: "auction-image",
      role: "img",
      ariaLabel: "Rasm mavjud emas",
    }));
  }
}, true);

auctionsNode.addEventListener("click", async event => {
  const loginButton = event.target.closest('[data-action="login"]');
  if (loginButton) {
    document.querySelector("#auth-panel").scrollIntoView({ behavior: "smooth", block: "center" });
    document.querySelector("input[name='login_identifier']").focus({ preventScroll: true });
    return;
  }
  const button = event.target.closest('[data-action="buy"]');
  if (!button) return;
  if (!confirm("Darhol sotib olishni tasdiqlaysizmi?")) return;
  try {
    await api(`/auctions/${button.dataset.id}/buy`, { method: "POST" });
    refreshBalance();
  }
  catch (error) { showToast(error.message); }
});

function updateTimers() {
  document.querySelectorAll("[data-ends], [data-starts]").forEach(node => {
    const startsAt = node.dataset.starts;
    const target = new Date(startsAt || node.dataset.ends).getTime();
    const seconds = Math.max(0, Math.floor((target - Date.now() - state.clockOffset) / 1000));
    if (startsAt) {
      node.textContent = seconds === 0
        ? "Boshlanmoqda"
        : `Boshlanishiga ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
    } else {
      node.textContent = seconds === 0
        ? "Yakunlanmoqda"
        : `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
    }
  });
}
setInterval(updateTimers, 1000);
loadProfile().catch(error => showToast(error.message));
