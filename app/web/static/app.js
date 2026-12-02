document.querySelectorAll("form[data-confirm]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (!window.confirm(form.dataset.confirm || "ادامه می‌دهید؟")) {
      event.preventDefault();
    }
  });
});

const qr = document.querySelector("#wa-qr");
const qrCard = document.querySelector("#wa-qr-card");
const hint = document.querySelector("#wa-hint");
const live = document.querySelector("#live-status");
const TG_LABELS = {
  unconfigured: "پیکربندی نشده",
  needs_login: "نیاز به ورود",
  code_required: "منتظر کد ورود",
  password_required: "منتظر رمز دومرحله‌ای",
  connected: "متصل",
  error: "خطا",
};
const WA_LABELS = {
  stopped: "خاموش",
  starting: "در حال بالا آمدن",
  qr: "منتظر اسکن QR",
  connected: "متصل",
  disconnected: "قطع",
  error: "خطا",
  unknown: "نامشخص",
};

async function tick() {
  if (!qr && !live) return;
  const response = await fetch("/api/status", { headers: { Accept: "application/json" } });
  if (!response.ok) return;
  const data = await response.json();
  const tg = document.querySelector("#st-tg");
  const wa = document.querySelector("#st-wa");
  const queue = document.querySelector("#st-queue");
  const rss = document.querySelector("#st-rss");
  const tgLabel = TG_LABELS[data.telegram] || data.telegram;
  const waLabel = WA_LABELS[data.whatsapp] || data.whatsapp;
  if (tg) tg.textContent = tgLabel;
  if (wa) wa.textContent = waLabel;
  if (queue) queue.textContent = JSON.stringify(data.queue);
  if (rss && live) {
    rss.textContent = "پنل " + data.rss_python_mb + " مگابایت · مرورگر " + data.rss_browser_mb + " · جمع " + data.rss_total_mb;
  }
  if (hint) hint.textContent = "وضعیت: " + waLabel + " " + (data.whatsapp_detail || "");
  if (qr) {
    if (data.whatsapp === "qr") {
      qr.hidden = false;
      if (qrCard) qrCard.hidden = false;
      qr.src = "/whatsapp/qr.png?t=" + Date.now();
    } else {
      qr.hidden = true;
      if (qrCard) qrCard.hidden = true;
    }
  }
}

if (qr || live) {
  tick();
  setInterval(tick, 3000);
}

document.querySelectorAll("[data-cleanup-preview]").forEach((box) => {
  const button = box.querySelector("[data-preview-button]");
  const output = box.querySelector("[data-preview-output]");
  if (!button || !output) return;
  button.addEventListener("click", async (event) => {
    event.preventDefault();
    const form = box.closest("form");
    if (!form) return;
    const data = new FormData(form);
    const csrf = data.get("csrf") || "";
    output.hidden = false;
    output.textContent = "در حال پیش‌نمایش…";
    try {
      const response = await fetch("/routes/preview", {
        method: "POST",
        body: data,
        headers: { Accept: "application/json", "X-CSRF-Token": String(csrf) },
      });
      const body = await response.json();
      if (body && body.ok) {
        output.textContent = body.cleaned || "";
      } else {
        output.textContent = (body && body.error) || "پیش‌نمایش انجام نشد.";
      }
    } catch (err) {
      output.textContent = "پیش‌نمایش انجام نشد.";
    }
  });
});
