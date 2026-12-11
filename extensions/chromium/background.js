"use strict";

const api = globalThis.browser || globalThis.chrome;
const MEDIA_PATTERN = /\.(m3u8|mpd|mp4|m4v|webm|mov|mp3|m4a|aac|ogg|opus|flac)(?:[?#]|$)/i;
const MAX_MEDIA = 30;

async function rememberMedia(url, tabId, metadata = {}) {
  const { detectedMedia = [] } = await api.storage.local.get("detectedMedia");
  const previous = detectedMedia.find((item) => item.url === url) || {};
  const remaining = detectedMedia.filter((item) => item.url !== url);
  remaining.unshift({ ...previous, ...metadata, url, tabId, foundAt: Date.now() });
  await api.storage.local.set({ detectedMedia: remaining.slice(0, MAX_MEDIA) });
}

function requestNative(message) {
  return new Promise((resolve, reject) => {
    let port;
    try {
      port = api.runtime.connectNative("com.ayadseghairi.omnipull");
      port.onMessage.addListener((reply) => {
        port.disconnect();
        if (reply && reply.ok) resolve(reply);
        else reject(new Error(reply?.error || "OmniPull rejected this link"));
      });
      port.onDisconnect.addListener(() => {
        const error = api.runtime.lastError;
        if (error) reject(new Error(error.message));
      });
      port.postMessage(message);
    } catch (error) {
      reject(error);
    }
  });
}

async function requestDesktop(message) {
  try {
    return await requestNative(message);
  } catch (nativeError) {
    try {
      const response = await fetch("http://127.0.0.1:49152/api/intercept", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-OmniPull-Extension-Id": api.runtime.id
        },
        body: JSON.stringify({
          url: message.url,
          title: message.title,
          referer: message.referer,
          size_bytes: message.size_bytes,
          resumable: message.resumable
        })
      });
      const result = await response.json();
      if (!response.ok || !result?.ok) {
        throw new Error(result?.error || `Local OmniPull bridge returned HTTP ${response.status}`);
      }
      return result;
    } catch (fallbackError) {
      return {
        ok: false,
        setupRequired: true,
        error: `Native host unavailable (${nativeError.message}); local bridge unavailable (${fallbackError.message}).`
      };
    }
  }
}

function sendToNative(url, title = "", metadata = {}) {
  return requestDesktop({
    action: "confirm",
    url,
    title,
    referer: metadata.referer || "",
    size_bytes: Number.isSafeInteger(metadata.size_bytes) ? metadata.size_bytes : 0,
    resumable: Boolean(metadata.resumable)
  });
}

async function findTabStream(tabId, pageUrl) {
  if (!Number.isInteger(tabId) || tabId < 0) return null;
  let pageOrigin;
  try {
    pageOrigin = new URL(pageUrl).origin;
  } catch {
    return null;
  }
  const { detectedMedia = [] } = await api.storage.local.get("detectedMedia");
  return detectedMedia.find(
    (item) => {
      if (item.tabId !== tabId || !/^https?:/i.test(item.url)) return false;
      try {
        return new URL(item.referer).origin === pageOrigin;
      } catch {
        return false;
      }
    }
  ) || null;
}

api.runtime.onInstalled.addListener(() => {
  api.contextMenus.create({
    id: "omnipull-download-link",
    title: "Download link with OmniPull",
    contexts: ["link", "video", "audio"]
  });
});

api.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl;
  if (!url) return;
  try {
    await sendToNative(url, info.selectionText || tab?.title || "", {
      referer: info.pageUrl || tab?.url || ""
    });
  } catch (error) {
    console.warn("OmniPull native host:", error.message);
  }
});

api.webRequest.onHeadersReceived.addListener(
  async (details) => {
    if (!MEDIA_PATTERN.test(details.url)) return;
    const responseHeaders = details.responseHeaders || [];
    const contentLength = responseHeaders.find(
      (header) => String(header.name).toLowerCase() === "content-length"
    )?.value;
    const acceptRanges = responseHeaders.find(
      (header) => String(header.name).toLowerCase() === "accept-ranges"
    )?.value;
    const size = Number.parseInt(String(contentLength || ""), 10);
    await rememberMedia(details.url, details.tabId, {
      referer: details.initiator || details.originUrl || "",
      size_bytes: Number.isSafeInteger(size) && size > 0 ? size : 0,
      resumable: /bytes/i.test(String(acceptRanges || ""))
    });
  },
  { urls: ["http://*/*", "https://*/*"] },
  ["responseHeaders"]
);

api.webRequest.onCompleted.addListener(
  async (details) => {
    if (MEDIA_PATTERN.test(details.url)) {
      await rememberMedia(details.url, details.tabId, {
        referer: details.initiator || details.originUrl || ""
      });
    }
  },
  { urls: ["http://*/*", "https://*/*"] }
);

api.downloads.onCreated.addListener(async (item) => {
  const { interceptDownloads = false } = await api.storage.local.get("interceptDownloads");
  if (!interceptDownloads || !/^https?:/i.test(item.url)) return;
  let paused = false;
  try {
    await api.downloads.pause(item.id);
    paused = true;
    const decision = await sendToNative(item.url, item.filename || item.url, {
      referer: item.referrer || "",
      size_bytes: Number.isSafeInteger(item.fileSize) && item.fileSize > 0 ? item.fileSize : 0,
      resumable: false
    });
    if (decision.status === "confirmation_accepted") {
      await api.downloads.cancel(item.id);
      return;
    }
    await api.downloads.resume(item.id);
  } catch (error) {
    if (paused) {
      try {
        await api.downloads.resume(item.id);
      } catch (resumeError) {
        console.warn("Could not resume browser download:", resumeError.message);
      }
    }
    console.warn("OmniPull native host:", error.message);
  }
});

api.runtime.onMessage.addListener((message, sender) => {
  if (message?.action === "confirm" && typeof message.url === "string") {
    return (async () => {
      if (message.pageUrl && message.url === message.pageUrl) {
        const stream = await findTabStream(sender?.tab?.id, message.pageUrl);
        if (stream) {
          return sendToNative(
            stream.url,
            String(message.title || ""),
            { ...message, ...stream, referer: message.referer || message.pageUrl }
          );
        }
      }
      return sendToNative(message.url, String(message.title || ""), message);
    })();
  }
  if (message?.action === "queue") {
    return requestNative({ action: "queue" }).catch((error) => ({
      ok: false,
      setupRequired: true,
      error: error.message
    }));
  }
  return undefined;
});
