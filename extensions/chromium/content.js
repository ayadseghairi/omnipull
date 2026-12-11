"use strict";

(() => {
  const api = globalThis.browser || globalThis.chrome;
  if (!api?.runtime?.sendMessage) return;
  const overlays = new WeakMap();
  const videoSet = new Set();
  let updatePending = false;

  function usableVideo(video) {
    return video.isConnected && video.offsetWidth >= 200 && video.offsetHeight >= 120;
  }

  function downloadUrl(video) {
    for (const candidate of [video.currentSrc, video.src]) {
      try {
        const url = new URL(candidate, window.location.href);
        if (url.protocol === "http:" || url.protocol === "https:") return url.href;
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
    const visible = !video.paused || overlay.hovered || overlay.button.matches(":hover");
    overlay.host.style.display = visible ? "block" : "none";
    if (!visible) return;
    const width = overlay.host.offsetWidth || 188;
    overlay.host.style.left = `${Math.max(4, Math.min(window.innerWidth - width - 4, rect.right - width - 12))}px`;
    overlay.host.style.top = `${Math.max(4, rect.top + 12)}px`;
  }

  function attach(video) {
    if (overlays.has(video)) return;
    const host = document.createElement("div");
    host.setAttribute("aria-label", "OmniPull video download action");
    host.style.cssText = "all:initial;position:fixed;display:none;z-index:2147483647;pointer-events:none;";
    const shadow = host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = `
      :host { all: initial; }
      button {
        align-items: center;
        background: linear-gradient(105deg, rgba(28, 12, 12, .96), rgba(38, 20, 15, .96));
        border: 1px solid rgba(249, 115, 22, .82);
        border-radius: 999px;
        box-shadow: 0 5px 22px rgba(0, 0, 0, .45), 0 0 18px rgba(239, 68, 68, .28);
        color: #fff7ed;
        cursor: pointer;
        display: inline-flex;
        font: 600 13px/1.2 system-ui, sans-serif;
        gap: 7px;
        padding: 8px 13px 8px 9px;
        pointer-events: auto;
        white-space: nowrap;
      }
      button:hover { background: linear-gradient(105deg, #dc2626, #f97316); }
      button:focus-visible { outline: 2px solid #fff7ed; outline-offset: 2px; }
      img { height: 20px; object-fit: contain; width: 20px; }
    `;
    const button = document.createElement("button");
    button.type = "button";
    button.title = "Send this video to OmniPull";
    const icon = document.createElement("img");
    icon.src = apiUrl("icons/icon-48.png");
    icon.alt = "";
    const label = document.createElement("span");
    label.textContent = "🔥 Download Video";
    button.append(icon, label);
    shadow.append(style, button);
    document.documentElement.append(host);

    const overlay = { host, button, label, hovered: video.matches(":hover") };
    overlays.set(video, overlay);
    videoSet.add(video);
    video.addEventListener("pointerenter", () => {
      overlay.hovered = true;
      scheduleUpdate();
    });
    video.addEventListener("pointerleave", () => {
      window.setTimeout(() => {
        overlay.hovered = host.matches(":hover");
        scheduleUpdate();
      }, 120);
    });
    video.addEventListener("play", scheduleUpdate);
    video.addEventListener("pause", scheduleUpdate);
    host.addEventListener("pointerenter", () => {
      overlay.hovered = true;
      scheduleUpdate();
    });
    host.addEventListener("pointerleave", () => {
      overlay.hovered = false;
      scheduleUpdate();
    });
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      event.stopPropagation();
      button.disabled = true;
      label.textContent = "Opening OmniPull…";
      try {
        const response = await api.runtime.sendMessage({
          action: "confirm",
          url: downloadUrl(video),
          title: document.title,
          pageUrl: window.location.href,
          referer: window.location.href
        });
        if (response?.ok === false) throw new Error(response.error || "OmniPull could not open the confirmation dialog.");
        label.textContent = response?.status === "confirmation_cancelled"
          ? "Download canceled"
          : "Sent to OmniPull";
      } catch (error) {
        label.textContent = "OmniPull setup required";
        button.title = error.message;
      } finally {
        button.disabled = false;
        window.setTimeout(() => {
          label.textContent = "🔥 Download Video";
          button.title = "Send this video to OmniPull";
        }, 4000);
      }
    });
    positionOverlay(video, overlay);
  }

  function apiUrl(path) {
    return globalThis.browser?.runtime?.getURL(path)
      || globalThis.chrome?.runtime?.getURL(path)
      || path;
  }

  function scan(root = document) {
    if (root instanceof HTMLVideoElement) attach(root);
    if (root.querySelectorAll) {
      root.querySelectorAll("video").forEach(attach);
    }
    scheduleUpdate();
  }

  const observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (node.nodeType === Node.ELEMENT_NODE) scan(node);
      }
    }
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });
  window.addEventListener("resize", scheduleUpdate, { passive: true });
  window.addEventListener("scroll", scheduleUpdate, { passive: true, capture: true });
  scan();
})();
