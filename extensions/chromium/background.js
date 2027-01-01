"use strict";

const api = globalThis.browser || globalThis.chrome;
const MEDIA_PATTERN = /\.(m3u8|mpd|mp4|m4v|webm|mov|mp3|m4a|aac|ogg|opus|flac)(?:[?#]|$)/i;
const MANIFEST_PATTERN = /\.(?:m3u8|mpd)(?:[?#]|$)|[?&](?:format=(?:m3u8|mpd|hls|dash)|mime=application(?:%2f|\/)(?:vnd\.apple\.mpegurl|x-mpegurl|dash\+xml))/i;
const SEGMENT_PATTERN = /\.(?:ts|m4s|aac|vtt)(?:[?#]|$)|\/seg-\d+(?:[./_-]|$)/i;
const MANIFEST_CONTENT_TYPES = new Set([
  "application/vnd.apple.mpegurl",
  "application/x-mpegurl",
  "application/dash+xml",
  "audio/mpegurl",
  "audio/x-mpegurl"
]);
const MAX_MEDIA = 30;
const NATIVE_HOST = "com.ayadseghairi.omnipull";
const HANDED_OFF_STATUSES = new Set(["confirmation_opened", "launched"]);
const EXTRACTOR_DOMAINS = [
  "youtube.com", "youtu.be", "music.youtube.com", "tiktok.com", "instagram.com",
  "x.com", "twitter.com", "facebook.com", "vimeo.com", "twitch.tv", "soundcloud.com",
  "reddit.com", "open.spotify.com"
];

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

function isNoiseMediaUrl(value, pageUrl = "") {
  try {
    const url = new URL(value);
    const hostname = url.hostname.toLowerCase();
    const rawCdn = hostname === "googlevideo.com"
      || hostname.endsWith(".googlevideo.com")
      || hostname === "fbcdn.net"
      || hostname.endsWith(".fbcdn.net");
    return rawCdn || SEGMENT_PATTERN.test(`${url.pathname}${url.search}`);
  } catch {
    return true;
  }
}

function cleanPageTitle(value) {
  return String(value || "").replace(/\s*-\s*YouTube(?:\s+Music)?\s*$/i, "").trim();
}

// Session storage is cleared with the browser, so no browsing history stays on disk.
const session = api.storage.session || api.storage.local;

async function rememberMedia(url, tabId, metadata = {}) {
  if (isNoiseMediaUrl(url, metadata.pageUrl || metadata.referer)) return;
  const { detectedMedia = [] } = await session.get("detectedMedia");
  const previous = detectedMedia.find((item) => item.url === url) || {};
  const remaining = detectedMedia.filter((item) => item.url !== url);
  const { tabContexts = {} } = await session.get("tabContexts");
  const context = tabContexts[String(tabId)] || {};
  const manifest = Boolean(
    metadata.is_manifest || previous.is_manifest || MANIFEST_PATTERN.test(url)
  );
  remaining.unshift({
    ...previous,
    ...context,
    ...metadata,
    url,
    tabId,
    title: cleanPageTitle(metadata.title || context.title),
    referer: metadata.pageUrl || metadata.referer || context.pageUrl || "",
    pageUrl: metadata.pageUrl || context.pageUrl || metadata.referer || "",
    user_agent: metadata.user_agent || context.user_agent || "",
    is_manifest: manifest,
    firstFoundAt: previous.tabId === tabId && previous.firstFoundAt || Date.now(),
    foundAt: Date.now()
  });
  remaining.sort((left, right) =>
    Number(Boolean(right.is_manifest)) - Number(Boolean(left.is_manifest))
    || Number(right.foundAt || 0) - Number(left.foundAt || 0)
  );
  await session.set({ detectedMedia: remaining.slice(0, MAX_MEDIA) });
}

async function rememberPageContext(message, tabId) {
  if (!Number.isInteger(tabId) || tabId < 0 || !/^https?:/i.test(String(message.url || ""))) {
    return;
  }
  const { tabContexts = {} } = await session.get("tabContexts");
  tabContexts[String(tabId)] = {
    pageUrl: String(message.url).slice(0, 4096),
    referer: String(message.url).slice(0, 4096),
    title: cleanPageTitle(message.title).slice(0, 512),
    user_agent: String(message.user_agent || "").replace(/[\r\n]/g, "").slice(0, 1024),
    updatedAt: Date.now()
  };
  await session.set({ tabContexts });
}

async function rememberExtractorPage(url, tabId, title, userAgent = "") {
  if (!isExtractorPage(url)) return;
  const { detectedMedia = [] } = await session.get("detectedMedia");
  const remaining = detectedMedia.filter(
    (item) => item.tabId !== tabId || !isNoiseMediaUrl(item.url, item.referer)
  );
  remaining.unshift({
    url,
    tabId,
    title: cleanPageTitle(title),
    referer: url,
    pageUrl: url,
    user_agent: String(userAgent || "").replace(/[\r\n]/g, "").slice(0, 1024),
    is_manifest: false,
    extractorPage: true,
    foundAt: Date.now()
  });
  await session.set({ detectedMedia: remaining.slice(0, MAX_MEDIA) });
}

function requestNative(message) {
  return new Promise((resolve, reject) => {
    if (globalThis.browser?.runtime === api.runtime) {
      api.runtime.sendNativeMessage(NATIVE_HOST, message).then(
        resolve,
        (error) => {
          const failure = new Error(error?.message || String(error));
          failure.nativeHostNotRegistered = true;
          reject(failure);
        }
      );
      return;
    }
    api.runtime.sendNativeMessage(NATIVE_HOST, message, (reply) => {
      const error = api.runtime.lastError;
      if (error) {
        const failure = new Error(`Native host not registered: ${error.message}`);
        failure.nativeHostNotRegistered = true;
        reject(failure);
      } else if (reply) {
        resolve(reply);
      } else {
        reject(new Error("Native host returned no response"));
      }
    });
  });
}

async function requestDesktop(message) {
  try {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch("http://127.0.0.1:49152/api/confirm", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-OmniPull-Extension-Id": api.runtime.id
        },
        body: JSON.stringify(message),
        signal: controller.signal
      });
      if (response.ok) {
        const result = await response.json();
        if (result?.ok) return result;
      }
    } finally {
      clearTimeout(timeout);
    }
  } catch {
    // The Native Messaging host is the recovery path if the GUI/RPC listener is closed.
  }
  try {
    const result = await requestNative(message);
    if (result?.ok === false) {
      return { ok: false, error: result.error || "OmniPull could not open this request." };
    }
    return result || { ok: false, error: "Native host returned no response" };
  } catch (error) {
    return {
      ok: false,
      setupRequired: Boolean(error && error.nativeHostNotRegistered),
      error: error?.message || String(error)
    };
  }
}

function sendToNative(url, title = "", metadata = {}) {
  return requestDesktop({
    action: "confirm",
    url,
    title,
    referer: metadata.referer || "",
    page_url: metadata.pageUrl || metadata.page_url || metadata.referer || "",
    user_agent: String(metadata.user_agent || "").replace(/[\r\n]/g, "").slice(0, 1024),
    is_manifest: Boolean(metadata.is_manifest),
    size_bytes: Number.isSafeInteger(metadata.size_bytes) ? metadata.size_bytes : 0,
    resumable: Boolean(metadata.resumable)
  });
}

async function findTabStreams(tabId, pageUrl, manifestsOnly = false) {
  if (!Number.isInteger(tabId) || tabId < 0) return [];
  let pageOrigin;
  try {
    pageOrigin = new URL(pageUrl).origin;
  } catch {
    return [];
  }
  const { detectedMedia = [] } = await session.get("detectedMedia");
  return detectedMedia.filter(
    (item) => {
      if (item.tabId !== tabId || !/^https?:/i.test(item.url)) return false;
      if (manifestsOnly && !item.is_manifest && !MANIFEST_PATTERN.test(item.url)) return false;
      try {
        return new URL(item.pageUrl || item.referer).origin === pageOrigin;
      } catch {
        return false;
      }
    }
  ).sort((left, right) =>
    Number(Boolean(right.is_manifest)) - Number(Boolean(left.is_manifest))
    || Number(right.foundAt || 0) - Number(left.foundAt || 0)
  );
}

async function findTabStream(tabId, pageUrl) {
  return (await findTabStreams(tabId, pageUrl))[0] || null;
}

// A page can hold several players. Prefer streams of the clicked player's frame,
// then the first manifest requested after that player started loading.
function pickStream(streams, frameId, loadStartedAt) {
  const sameFrame = streams.filter((item) => item.frameId === frameId);
  const candidates = sameFrame.length ? sameFrame : streams;
  if (loadStartedAt) {
    const after = candidates
      .filter((item) => item.firstFoundAt >= loadStartedAt - 3000)
      .sort((left, right) => left.firstFoundAt - right.firstFoundAt);
    if (after.length) return after[0];
  }
  return candidates[0] || null;
}

api.tabs.onRemoved.addListener(async (tabId) => {
  const { detectedMedia = [], tabContexts = {} } = await session.get([
    "detectedMedia", "tabContexts"
  ]);
  delete tabContexts[String(tabId)];
  await session.set({
    tabContexts,
    detectedMedia: detectedMedia.filter((item) => item.tabId !== tabId)
  });
});

api.runtime.onInstalled.addListener(() => {
  // Earlier versions kept visited page addresses on disk.
  if (api.storage.session) api.storage.local.remove(["detectedMedia", "tabContexts"]);
  api.contextMenus.create({
    id: "omnipull-download-link",
    title: "Download link with OmniPull",
    contexts: ["link", "video", "audio"]
  });
});

api.contextMenus.onClicked.addListener(async (info, tab) => {
  const pageUrl = tab?.url || info.pageUrl || "";
  const extractorPage = isExtractorPage(pageUrl);
  const url = extractorPage ? pageUrl : info.linkUrl || info.srcUrl;
  if (!url) return;
  try {
    await sendToNative(
      url,
      extractorPage ? cleanPageTitle(tab?.title) : info.selectionText || tab?.title || "",
      {
        referer: extractorPage ? pageUrl : info.pageUrl || tab?.url || ""
      }
    );
  } catch (error) {
    console.warn("OmniPull native host:", error.message);
  }
});

api.webRequest.onHeadersReceived.addListener(
  async (details) => {
    if (isNoiseMediaUrl(details.url)) return;
    const responseHeaders = details.responseHeaders || [];
    const contentType = String(responseHeaders.find(
      (header) => String(header.name).toLowerCase() === "content-type"
    )?.value || "").split(";", 1)[0].trim().toLowerCase();
    const isManifest = MANIFEST_PATTERN.test(details.url)
      || MANIFEST_CONTENT_TYPES.has(contentType);
    if (!isManifest && !MEDIA_PATTERN.test(details.url)) return;
    if (!isManifest && SEGMENT_PATTERN.test(details.url)) return;
    const contentLength = responseHeaders.find(
      (header) => String(header.name).toLowerCase() === "content-length"
    )?.value;
    const acceptRanges = responseHeaders.find(
      (header) => String(header.name).toLowerCase() === "accept-ranges"
    )?.value;
    const size = Number.parseInt(String(contentLength || ""), 10);
    await rememberMedia(details.url, details.tabId, {
      is_manifest: isManifest,
      frameId: details.frameId,
      size_bytes: Number.isSafeInteger(size) && size > 0 ? size : 0,
      resumable: /bytes/i.test(String(acceptRanges || ""))
    });
  },
  { urls: ["http://*/*", "https://*/*"] },
  ["responseHeaders"]
);

api.webRequest.onCompleted.addListener(
  async (details) => {
    const isManifest = MANIFEST_PATTERN.test(details.url);
    if (isNoiseMediaUrl(details.url) || (!isManifest && !MEDIA_PATTERN.test(details.url))) return;
    if (!isManifest && SEGMENT_PATTERN.test(details.url)) return;
    await rememberMedia(details.url, details.tabId, {
      is_manifest: isManifest,
      frameId: details.frameId
    });
  },
  { urls: ["http://*/*", "https://*/*"] }
);

// Chromium shows its own download bubble for every download. Hide it while OmniPull
// takes the downloads over, except for those that stay in the browser.
async function updateDownloadUi(change = {}) {
  if (!api.downloads.setUiOptions) return;
  const { interceptDownloads = false } = await api.storage.local.get("interceptDownloads");
  const stored = await session.get("browserDownloads");
  const kept = new Set(stored.browserDownloads || []);
  if (change.keep !== undefined) kept.add(change.keep);
  if (change.ended !== undefined) kept.delete(change.ended);
  await session.set({ browserDownloads: [...kept] });
  await api.downloads.setUiOptions({ enabled: !interceptDownloads || kept.size > 0 });
}

let uiUpdates = Promise.resolve();
function refreshDownloadUi(change) {
  uiUpdates = uiUpdates
    .then(() => updateDownloadUi(change))
    .catch((error) => console.warn("Download UI:", error.message));
}

// Returns true when OmniPull owns the download and the browser copy is gone.
async function handOffDownload(item) {
  const { interceptDownloads = false } = await api.storage.local.get("interceptDownloads");
  if (!interceptDownloads) return false;
  if (!/^https?:/i.test(item.url) || isNoiseMediaUrl(item.url)) {
    refreshDownloadUi({ keep: item.id });
    return false;
  }
  try {
    const filename = String(item.filename || "").split(/[\\/]/).pop();
    const decision = await sendToNative(item.url, filename, {
      referer: item.referrer || "",
      size_bytes: Number.isSafeInteger(item.fileSize) && item.fileSize > 0 ? item.fileSize : 0,
      resumable: false
    });
    if (decision?.ok && HANDED_OFF_STATUSES.has(decision.status)) {
      // Keeping the browser copy would download the file twice.
      await api.downloads.cancel(item.id);
      await api.downloads.erase({ id: item.id }).catch(() => {});
      return true;
    }
  } catch (error) {
    console.warn("OmniPull native host:", error.message);
  }
  refreshDownloadUi({ keep: item.id });
  return false;
}

if (api.downloads.onDeterminingFilename) {
  // Chromium waits for suggest() before it opens a "Save as" window.
  api.downloads.onDeterminingFilename.addListener((item, suggest) => {
    handOffDownload(item).then(
      (owned) => { if (!owned) suggest(); },
      () => suggest()
    );
    return true;
  });
} else {
  api.downloads.onCreated.addListener(async (item) => {
    const { interceptDownloads = false } = await api.storage.local.get("interceptDownloads");
    if (!interceptDownloads) return;
    const paused = await api.downloads.pause(item.id).then(() => true, () => false);
    if (!await handOffDownload(item) && paused) {
      await api.downloads.resume(item.id).catch((error) => {
        console.warn("Could not resume browser download:", error.message);
      });
    }
  });
}

api.downloads.onChanged.addListener((delta) => {
  if (["complete", "interrupted"].includes(delta.state?.current)) {
    refreshDownloadUi({ ended: delta.id });
  }
});
api.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.interceptDownloads) refreshDownloadUi();
});
refreshDownloadUi();

function handleMessage(message, sender) {
  if (message?.action === "GET_TAB_STREAMS") {
    const pageUrl = sender?.tab?.url || message.pageUrl || "";
    return findTabStreams(sender?.tab?.id, pageUrl, true).then((streams) => {
      const stream = pickStream(streams, sender?.frameId, Number(message.loadStartedAt) || 0);
      return {
        ok: true,
        streams: stream ? [{
          ...stream,
          title: cleanPageTitle(sender?.tab?.title || stream.title),
          pageUrl,
          referer: pageUrl
        }] : []
      };
    });
  }
  if (message?.action === "rememberExtractorPage") {
    const pageUrl = sender?.tab?.url || message.url;
    return rememberExtractorPage(
      pageUrl,
      sender?.tab?.id,
      sender?.tab?.title || message.title,
      message.user_agent
    ).then(() => ({ ok: true }));
  }
  if (message?.action === "rememberPageContext") {
    return rememberPageContext(message, sender?.tab?.id).then(() => ({ ok: true }));
  }
  if (message?.action === "confirm" && typeof message.url === "string") {
    return (async () => {
      if (isExtractorPage(sender?.tab?.url || "")) {
        const pageUrl = sender.tab.url;
        return sendToNative(pageUrl, cleanPageTitle(sender.tab.title || message.title), {
          ...message,
          referer: pageUrl
        });
      }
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
      const metadata = { ...message, referer: message.referer || message.pageUrl || "" };
      return sendToNative(message.url, String(message.title || ""), metadata);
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
}

api.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const pending = handleMessage(message, sender);
  if (!pending) return false;
  // Returning a promise is not supported by every Chromium version.
  pending.then(sendResponse, (error) => {
    sendResponse({ ok: false, error: error?.message || String(error) });
  });
  return true;
});
