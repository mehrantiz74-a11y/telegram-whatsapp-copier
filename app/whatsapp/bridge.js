/* Injected after wa-js. Returns plain JSON only. Never reports success without a message id. */
(function () {
  if (window.__copier) return;

  function messageId(result) {
    if (!result) return null;
    if (typeof result.id === "string" && result.id) return result.id;
    if (result.id && result.id._serialized) return String(result.id._serialized);
    if (result.id && result.id.toString) {
      const text = String(result.id.toString());
      if (text && text !== "[object Object]") return text;
    }
    return null;
  }

  function confirm(result) {
    const id = messageId(result);
    if (!id) {
      return { ok: false, error: "send_unconfirmed: WhatsApp returned no message id" };
    }
    return { ok: true, id: id };
  }

  function simplify(msg) {
    if (!msg) return null;
    const id = messageId(msg) || "";
    const remote =
      (msg.from && (msg.from._serialized || msg.from)) ||
      (msg.id && msg.id.remote && (msg.id.remote._serialized || msg.id.remote)) ||
      "";
    const type = msg.type || "";
    return {
      id: String(id),
      remote: String(remote),
      timestamp: Number(msg.t || msg.timestamp || 0),
      type: String(type),
      body: msg.body || "",
      caption: msg.caption || "",
      mimetype: msg.mimetype || "",
      filename: msg.filename || "",
      size: typeof msg.size === "number" ? msg.size : msg.fileSize || null,
    };
  }


  function inviteCodeOf(chat) {
    const md = (chat && (chat.newsletterMetadata || chat.__x_newsletterMetadata)) || {};
    const candidates = [
      md.inviteCode,
      md.__x_inviteCode,
      md.inviteLink,
      md.__x_inviteLink,
      chat && chat.inviteCode,
      chat && chat.__x_inviteCode,
    ];
    for (let i = 0; i < candidates.length; i += 1) {
      const item = candidates[i];
      if (!item) continue;
      const parts = String(item).split("/").filter(Boolean);
      const last = parts[parts.length - 1];
      if (last) return last;
    }
    return "";
  }

  function summarize(chat) {
    const id = (chat.id && (chat.id._serialized || String(chat.id))) || "";
    const md = chat.newsletterMetadata || chat.__x_newsletterMetadata || {};
    const membership = String(
      md.membershipType || md.__x_membershipType || chat.membershipType || "unknown"
    );
    const lowered = membership.toLowerCase();
    const canPost = lowered.indexOf("owner") >= 0 || lowered.indexOf("admin") >= 0;
    return {
      id: String(id),
      title: chat.name || chat.formattedTitle || String(id),
      membership: membership,
      canPost: canPost,
      canRead: true,
      username: md.handle || md.__x_handle || null,
      inviteCode: inviteCodeOf(chat),
    };
  }

  async function ready() {
    if (!window.WPP) throw new Error("wa-js is not loaded");
    if (WPP.loader && WPP.loader.onReady) {
      await WPP.loader.onReady();
    }
    if (WPP.isReady === false) {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("wa-js ready timeout")), 20000);
        const done = () => {
          clearTimeout(timer);
          resolve();
        };
        if (WPP.on) WPP.on("ready", done);
        else done();
      });
    }
  }

  function installEvents() {
    if (window.__copierEventsInstalled || !window.WPP || !WPP.on) return;
    window.__copierEventsInstalled = true;
    window.__copierQueue = window.__copierQueue || [];
    WPP.on("chat.new_message", (msg) => {
      try {
        const item = simplify(msg);
        if (!item || !item.id) return;
        window.__copierQueue.push(item);
        if (window.__copierQueue.length > 300) window.__copierQueue.shift();
      } catch (err) {
        /* keep the page alive; Python polls history as well */
      }
    });
  }

  async function blobFrom(payload) {
    if (payload.dataBase64) {
      let raw = String(payload.dataBase64);
      if (raw.indexOf("data:") === 0) {
        const parts = raw.split(",", 2);
        raw = parts.length > 1 ? parts[1] : "";
      }
      const binary = atob(raw);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
      return new Blob([bytes], { type: payload.mime || "application/octet-stream" });
    }
    if (!payload.url) throw new Error("media_missing");
    try {
      const response = await fetch(payload.url, { mode: "cors" });
      if (!response.ok) throw new Error("media_fetch_" + response.status);
      return response.blob();
    } catch (err) {
      const msg = String((err && err.message) || err);
      if (msg.indexOf("media_fetch_") === 0) throw err;
      throw new Error("media_fetch_failed: " + msg);
    }
  }

  async function call(method, payload) {
    payload = payload || {};
    try {
      if (method === "auth") {
        let authenticated = false;
        try {
          authenticated = !!(window.WPP && WPP.conn && WPP.conn.isAuthenticated && WPP.conn.isAuthenticated());
        } catch (err) {
          authenticated = false;
        }
        if (!authenticated && document.querySelector("#pane-side")) authenticated = true;
        return { ok: true, authenticated: authenticated, hasWpp: !!window.WPP, wppReady: !!(window.WPP && WPP.isReady) };
      }
      if (method === "qr") {
        let dataUrl = null;
        try {
          if (window.WPP && WPP.conn && typeof WPP.conn.getQRCode === "function") {
            const code = await WPP.conn.getQRCode();
            if (typeof code === "string") dataUrl = code;
          }
        } catch (err) {
          dataUrl = null;
        }
        const canvas = document.querySelector("canvas");
        if (!dataUrl && canvas && canvas.toDataURL) {
          try {
            dataUrl = canvas.toDataURL("image/png");
          } catch (err) {
            dataUrl = null;
          }
        }
        return { ok: true, dataUrl: dataUrl };
      }
      if (method === "installEvents") {
        await ready();
        installEvents();
        return { ok: true };
      }
      if (method === "drain") {
        const queue = window.__copierQueue || [];
        window.__copierQueue = [];
        return { ok: true, messages: queue };
      }
      if (method === "list") {
        await ready();
        const chats = await WPP.chat.list({ onlyNewsletter: true });
        return { ok: true, channels: (chats || []).map(summarize) };
      }
      if (method === "resolve") {
        await ready();
        const wantedJid = String((payload && payload.jid) || "");
        const wantedInvite = String((payload && payload.invite) || "");
        const chats = await WPP.chat.list({ onlyNewsletter: true });
        const listed = chats || [];
        async function enrich(chat) {
          const info = summarize(chat);
          if (info.inviteCode) return info;
          const jid = info.id;
          try {
            if (window.WPP && WPP.whatsapp && typeof WPP.whatsapp.queryNewsletterMetadataByJid === "function") {
              const meta = await WPP.whatsapp.queryNewsletterMetadataByJid(jid, {
                picture: false,
                description: false,
                name: true,
                state: false,
                creationTime: false,
              });
              const code =
                meta &&
                meta.newsletterInviteLinkMetadataMixin &&
                meta.newsletterInviteLinkMetadataMixin.inviteCode;
              if (code) info.inviteCode = String(code);
            }
          } catch (err) {
            /* listing is enough when metadata is already present */
          }
          return info;
        }
        for (let i = 0; i < listed.length; i += 1) {
          const info = await enrich(listed[i]);
          if (wantedJid && info.id === wantedJid) {
            return { ok: true, jid: info.id, title: info.title, invite: info.inviteCode || "", username: info.username };
          }
          if (wantedInvite && info.inviteCode && info.inviteCode === wantedInvite) {
            return { ok: true, jid: info.id, title: info.title, invite: info.inviteCode, username: info.username };
          }
        }
        if (wantedJid) {
          return { ok: true, jid: wantedJid, title: null, invite: "", username: null };
        }
        return { ok: false, error: "کانال واتساپ در حساب متصل پیدا نشد. ابتدا کانال را در واتساپ باز کنید یا از کشف کانال‌ها استفاده کنید." };
      }
      if (method === "history") {
        await ready();
        const msgs = await WPP.chat.getMessages(payload.jid, {
          count: payload.count || 30,
          id: payload.anchor || undefined,
          direction: payload.direction || "before",
        });
        return { ok: true, messages: (msgs || []).map(simplify).filter(Boolean) };
      }
      if (method === "download") {
        await ready();
        const media = await WPP.chat.downloadMedia(payload.id);
        if (typeof media === "string") return { ok: true, dataUrl: media };
        if (media && media.data) return { ok: true, dataUrl: media.data, mimetype: media.mimetype || "" };
        return { ok: false, error: "empty_media" };
      }
      if (method === "sendText") {
        await ready();
        const result = await WPP.chat.sendTextMessage(payload.jid, payload.text || "", { createChat: true });
        return confirm(result);
      }
      if (method === "sendFile") {
        await ready();
        const blob = await blobFrom(payload);
        const file = new File([blob], payload.filename || "file", { type: payload.mime || blob.type });
        const result = await WPP.chat.sendFileMessage(payload.jid, file, {
          type: payload.waType || "image",
          caption: payload.caption || "",
          filename: payload.filename || "file",
          mimetype: payload.mime || blob.type,
          createChat: true,
        });
        return confirm(result);
      }
      return { ok: false, error: "unknown_method" };
    } catch (err) {
      return { ok: false, error: String((err && err.message) || err) };
    }
  }

  window.__copier = { call: call };
})();
