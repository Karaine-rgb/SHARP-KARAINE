// The app around the dashboard: install, sign-in, connection bar, and the phone's Back button. Loaded before app.js.

// ---------------------------------------------------------------------------
// Every request to the server passes here: a signed-out device goes to the sign-in page, and a lost connection is said out loud
// ---------------------------------------------------------------------------
let lastAnswerAt = null;

function connectionBar(lost) {
  const bar = document.getElementById("connection-bar");
  if (!bar) return;
  bar.classList.toggle("hidden", !lost);
  if (!lost) return;
  bar.textContent = lastAnswerAt
    ? `No connection to the server. The numbers on screen are from ${lastAnswerAt.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })} and are not updating.`
    : "No connection to the server. Odds are never saved on this device, so there is nothing to show yet. This page loads by itself once the connection is back.";
}

const plainFetch = window.fetch.bind(window);
window.fetch = async (input, options) => {
  const ours = new URL(typeof input === "string" ? input : input.url, location.href);
  if (ours.origin !== location.origin || !ours.pathname.startsWith("/api")) return plainFetch(input, options);
  let res;
  try {
    res = await plainFetch(input, options);
  } catch (err) {
    connectionBar(true);
    throw err;
  }
  if (res.status === 401) location.assign("/login");
  lastAnswerAt = new Date();
  connectionBar(false);
  return res;
};
window.addEventListener("offline", () => connectionBar(true));

// ---------------------------------------------------------------------------
// Install
// ---------------------------------------------------------------------------
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js").catch((err) => console.warn("app screens are not kept on this device:", err)));
}

const isInstalled = () => window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
let installOffer = null;

function showInstall() {
  const installed = isInstalled();
  document.querySelectorAll(".js-install").forEach((b) => b.classList.toggle("hidden", installed || !installOffer));
  document.getElementById("install-help").textContent = installed
    ? "You are using the installed app."
    : installOffer
      ? "Puts Sharp Karaine on this device with its own icon and window."
      : "To install: in Chrome on Android open the ⋮ menu and choose Install app or Add to Home screen. In Chrome or Edge on a computer use the install icon in the address bar. In Safari on iPhone tap Share, then Add to Home Screen.";
}
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  installOffer = e;
  showInstall();
});
window.addEventListener("appinstalled", () => {
  installOffer = null;
  showInstall();
});
document.querySelectorAll(".js-install").forEach((b) => {
  b.onclick = async () => {
    if (!installOffer) return;
    const offer = installOffer;
    installOffer = null; // an offer can be used once
    await offer.prompt();
    showInstall();
  };
});
showInstall();

// ---------------------------------------------------------------------------
// Password state
// ---------------------------------------------------------------------------
async function loadAppStatus() {
  const res = await fetch("/api/app/status");
  if (!res.ok) return;
  const s = await res.json();
  const bar = document.getElementById("password-bar");
  bar.classList.toggle("hidden", s.password_set && !s.password_short);
  bar.textContent = s.password_set
    ? "The password is short and could be guessed. Use at least 10 characters for APP_PASSWORD in Railway."
    : "No password is set: anyone who has this link can open and change everything here. Add a variable named APP_PASSWORD in Railway to lock it.";
  document.getElementById("sign-out").classList.toggle("hidden", !s.password_set);
}
loadAppStatus().catch(() => {});
window.addEventListener("online", () => loadAppStatus().catch(() => {}));

// ---------------------------------------------------------------------------
// Back on a phone (and Esc on a keyboard) closes the open window instead of leaving the app
// ---------------------------------------------------------------------------
if ("CloseWatcher" in window) {
  const closers = { drilldown: "dd-close", "modal-settings": "btn-settings-close", "modal-storage": "btn-storage-close", "modal-text": "text-close", "modal-confirm": "confirm-no", "modal-discovery": "btn-discovery-close" };
  for (const [id, closeId] of Object.entries(closers)) {
    const el = document.getElementById(id);
    let watcher = null;
    new MutationObserver(() => {
      const open = !el.classList.contains("hidden");
      if (open && !watcher) {
        watcher = new CloseWatcher();
        watcher.onclose = () => {
          watcher = null;
          const no = document.getElementById(closeId);
          (no.style.display === "none" ? document.getElementById("confirm-yes") : no).click(); // a message with only OK
        };
      } else if (!open && watcher) {
        watcher.destroy();
        watcher = null;
      }
    }).observe(el, { attributes: true, attributeFilter: ["class"] });
  }
}
