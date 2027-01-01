"use strict";

(() => {
  const api = globalThis.browser || globalThis.chrome;
  if (!api?.runtime?.sendMessage) return;
  const EXTRACTOR_DOMAINS = [
    "youtube.com", "youtu.be", "music.youtube.com", "tiktok.com", "instagram.com",
    "x.com", "twitter.com", "facebook.com", "vimeo.com", "twitch.tv", "soundcloud.com",
    "reddit.com", "open.spotify.com"
  ];
  const SEGMENT_URL_PATTERN = /\.(?:ts|m4s|aac|vtt)(?:[?#]|$)|\/seg-\d+(?:[./_-]|$)/i;
  const overlays = new WeakMap();
  const videoSet = new Set();
  const observedRoots = new WeakSet();
  let updatePending = false;

  function isExtractorPage(value) {
    try {
      const hostname = new URL(value).hostname.toLowerCase();
      return EXTRACTOR_DOMAINS.some(
        (domain) => hostname === domain || hostname.endsWith(`.${domain}`)
      );
    } catch {
      return false;
    }
  }

  function cleanPageTitle(value) {
    return String(value || "").replace(/\s*-\s*YouTube(?:\s+Music)?\s*$/i, "").trim();
  }

  function usableVideo(video) {
    if (!video.isConnected) return false;
    const rect = video.getBoundingClientRect();
    return rect.width >= 220 && rect.height >= 130
      && rect.bottom > 0 && rect.right > 0
      && rect.top < window.innerHeight && rect.left < window.innerWidth;
  }

  function downloadUrl(video) {
    if (isExtractorPage(window.location.href)) return window.location.href;
    for (const candidate of [video.currentSrc, video.src]) {
      try {
        const url = new URL(candidate, window.location.href);
        const hostname = url.hostname.toLowerCase();
        const rawCdn = hostname === "googlevideo.com"
          || hostname.endsWith(".googlevideo.com")
          || hostname === "fbcdn.net"
          || hostname.endsWith(".fbcdn.net");
        if (
          (url.protocol === "http:" || url.protocol === "https:")
          && !rawCdn
          && !SEGMENT_URL_PATTERN.test(`${url.pathname}${url.search}`)
        ) return url.href;
      } catch {
        continue;
      }
    }
    return window.location.href;
  }

  function scheduleUpdate() {
    if (updatePending) return;
    updatePending = true;
    requestAnimationFrame(() => {
      updatePending = false;
      for (const video of [...videoSet]) {
        const overlay = overlays.get(video);
        if (!video.isConnected) {
          overlay?.host.remove();
          videoSet.delete(video);
          continue;
        }
        positionOverlay(video, overlay);
      }
    });
  }

  function positionOverlay(video, overlay) {
    if (!usableVideo(video)) {
      overlay.host.style.display = "none";
      return;
    }
    const rect = video.getBoundingClientRect();
    const visible = overlay.hovered || overlay.button.matches(":hover");
    overlay.host.style.display = visible ? "block" : "none";
    overlay.host.style.opacity = visible ? "1" : "0";
    overlay.host.style.pointerEvents = visible ? "auto" : "none";
    if (!visible) return;
    const width = overlay.host.offsetWidth || 188;
    overlay.host.style.left = `${Math.max(4, Math.min(window.innerWidth - width - 4, rect.right - width - 12))}px`;
    overlay.host.style.top = `${Math.max(4, rect.top + 12)}px`;
  }

  function attach(video) {
    if (overlays.has(video)) return;
    const host = document.createElement("div");
    host.setAttribute("aria-label", "OmniPull video download action");
    host.style.cssText = "all:initial;position:fixed;display:none;opacity:0;z-index:2147483647;pointer-events:none;transition:opacity 180ms ease;";
    const shadow = host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = `
      :host { all: initial; }
      button {
        align-items: center;
        background: rgba(12, 10, 9, .86);
        -webkit-backdrop-filter: blur(12px);
        backdrop-filter: blur(12px);
        border: 1px solid rgba(239, 68, 68, .45);
        border-radius: 999px;
        box-shadow: 0 8px 24px rgba(220, 38, 38, .35);
        color: #fff7ed;
        cursor: pointer;
        display: inline-flex;
        font: 700 13px/1.2 Inter, system-ui, sans-serif;
        gap: 9px;
        padding: 7px 12px 7px 7px;
        pointer-events: auto;
        white-space: nowrap;
        transition: background 160ms ease, box-shadow 160ms ease, transform 160ms ease;
      }
      button:hover {
        background: rgba(24, 16, 14, .94);
        box-shadow: 0 10px 28px rgba(220, 38, 38, .43);
        transform: translateY(-1px);
      }
      button:focus-visible { outline: 2px solid #fff7ed; outline-offset: 2px; }
      .badge {
        align-items: center;
        background: linear-gradient(135deg, #DC2626, #F97316);
        border-radius: 50%;
        box-shadow: 0 0 12px rgba(249, 115, 22, .48);
        display: inline-flex;
        height: 32px;
        justify-content: center;
        width: 32px;
      }
      .badge svg { height: 18px; width: 18px; }
      .chevron { height: 12px; opacity: .78; width: 12px; }
    `;
    const button = document.createElement("button");
    button.type = "button";
    button.title = "Send this video to OmniPull";
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.setAttribute("aria-hidden", "true");
    badge.innerHTML = '<svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M12 2.8 4.5 6.1v5.1c0 4.7 3.2 8.3 7.5 10 4.3-1.7 7.5-5.3 7.5-10V6.1L12 2.8Z" fill="#fff"/><path d="M12 7v7m0 0 3-3m-3 3-3-3" stroke="#EF4444" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M8.5 17h7" stroke="#F97316" stroke-width="1.8" stroke-linecap="round"/></svg>';
    const label = document.createElement("span");
    label.textContent = navigator.language.toLowerCase().startsWith("ar") ? "تحميل" : "Download";
    const chevron = document.createElement("span");
    chevron.className = "chevron";
    chevron.setAttribute("aria-hidden", "true");
    chevron.innerHTML = '<svg viewBox="0 0 12 12" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="m3 4.5 3 3 3-3" stroke="#fff7ed" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    button.append(badge, label, chevron);
    shadow.append(style, button);
    document.documentElement.append(host);

    const overlay = {
      host, button, label, hovered: video.matches(":hover"), hideTimer: 0, loadStartedAt: 0
    };
    overlays.set(video, overlay);
    videoSet.add(video);
    video.addEventListener("pointerenter", () => {
      overlay.hovered = true;
      scheduleUpdate();
    });
    video.addEventListener("pointerleave", () => {
      window.clearTimeout(overlay.hideTimer);
      overlay.hideTimer = window.setTimeout(() => {
        overlay.hovered = false;
        scheduleUpdate();
      }, 2500);
    });
    video.addEventListener("loadstart", () => { overlay.loadStartedAt = Date.now(); });
    video.addEventListener("play", scheduleUpdate);
    video.addEventListener("pause", scheduleUpdate);
    host.addEventListener("pointerenter", () => {
      window.clearTimeout(overlay.hideTimer);
      overlay.hovered = true;
      scheduleUpdate();
    });
    host.addEventListener("pointerleave", () => {
      overlay.hideTimer = window.setTimeout(() => {
        overlay.hovered = false;
        scheduleUpdate();
      }, 2500);
    });
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      event.stopPropagation();
      button.disabled = true;
      label.textContent = navigator.language.toLowerCase().startsWith("ar") ? "جارٍ الفتح…" : "Opening…";
      try {
        const pageUrl = window.location.href;
        // A player with its own file address needs no guessing.
        const direct = downloadUrl(video);
        const streams = direct !== pageUrl ? null : await api.runtime.sendMessage({
          action: "GET_TAB_STREAMS",
          pageUrl,
          loadStartedAt: overlay.loadStartedAt
        });
        const stream = streams?.streams?.[0] || null;
        const response = await api.runtime.sendMessage({
          action: "confirm",
          url: isExtractorPage(pageUrl) ? pageUrl : stream?.url || direct,
          title: cleanPageTitle(stream?.title || document.title),
          pageUrl,
          referer: pageUrl,
          user_agent: stream?.user_agent || navigator.userAgent,
          is_manifest: Boolean(stream?.is_manifest)
        });
        if (response?.ok === false) throw new Error(response.error || "OmniPull could not open the confirmation dialog.");
        label.textContent = response?.status === "confirmation_cancelled"
          ? (navigator.language.toLowerCase().startsWith("ar") ? "أُلغي التنزيل" : "Canceled")
          : response?.status === "launched"
            ? (navigator.language.toLowerCase().startsWith("ar") ? "تم فتح OmniPull" : "Opened OmniPull")
            : (navigator.language.toLowerCase().startsWith("ar") ? "أُرسل إلى OmniPull" : "Sent to OmniPull");
      } catch (error) {
        label.textContent = error.message;
        button.title = error.message;
      } finally {
        button.disabled = false;
        window.setTimeout(() => {
          label.textContent = navigator.language.toLowerCase().startsWith("ar") ? "تحميل" : "Download";
          button.title = "Send this video to OmniPull";
        }, 4000);
      }
    });
    positionOverlay(video, overlay);
  }

  const observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (node.nodeType === Node.ELEMENT_NODE) scan(node);
      }
    }
  });

  function scan(root = document) {
    const pendingRoots = [root];
    const visited = new Set();
    while (pendingRoots.length) {
      const current = pendingRoots.pop();
      if (!current || visited.has(current)) continue;
      visited.add(current);
      if (current instanceof HTMLVideoElement) attach(current);
      if (current.querySelectorAll) {
        current.querySelectorAll("video").forEach(attach);
        current.querySelectorAll("*").forEach((element) => {
          if (element.shadowRoot) pendingRoots.push(element.shadowRoot);
        });
      }
      if (!observedRoots.has(current)) {
        observedRoots.add(current);
        observer.observe(current, { childList: true, subtree: true });
      }
    }
    scheduleUpdate();
  }

  window.addEventListener("resize", scheduleUpdate, { passive: true });
  window.addEventListener("scroll", scheduleUpdate, { passive: true, capture: true });
  window.setInterval(() => scan(), 5000);
  if (window.top === window) {
    const pageContext = {
      url: window.location.href,
      title: cleanPageTitle(document.title),
      user_agent: navigator.userAgent
    };
    api.runtime.sendMessage({
      action: "rememberPageContext",
      ...pageContext
    }).catch((error) => console.warn("OmniPull page context:", error.message));
    if (isExtractorPage(window.location.href)) {
      api.runtime.sendMessage({
        action: "rememberExtractorPage",
        ...pageContext
      }).catch((error) => console.warn("OmniPull media page detection:", error.message));
    }
  }
  scan();
})();
