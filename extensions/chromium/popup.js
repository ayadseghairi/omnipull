"use strict";

const api = globalThis.browser || globalThis.chrome;
const form = document.getElementById("add-form");
const input = document.getElementById("url");
const status = document.getElementById("status");
const list = document.getElementById("media-list");
const queueList = document.getElementById("queue-list");
const intercept = document.getElementById("intercept");
const extensionId = document.getElementById("extension-id");
const registerCommand = document.getElementById("register-command");

extensionId.textContent = api.runtime.id;
registerCommand.textContent = `omnipull --register-browser ${api.runtime.id}`;

function showStatus(message, failed = false) {
  status.textContent = message;
  status.classList.toggle("error", failed);
}

async function send(url, title = "", metadata = {}) {
  const response = await api.runtime.sendMessage({ action: "confirm", url, title, ...metadata });
  if (response?.setupRequired) showStatus("Native messaging setup is required.", true);
  if (response?.ok === false) throw new Error(response.error || "Could not queue link");
  return response;
}

function decisionMessage(response) {
  if (response?.status === "confirmation_cancelled") return "Download canceled";
  return response?.action === "now" ? "Download started in OmniPull" : "Added to OmniPull queue";
}

async function renderMedia() {
  const { detectedMedia = [] } = await api.storage.local.get("detectedMedia");
  list.replaceChildren();
  if (!detectedMedia.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "No media streams detected on this tab.";
    list.append(empty);
    return;
  }
  for (const media of detectedMedia) {
    const row = document.createElement("li");
    const address = document.createElement("span");
    address.className = "media-url";
    address.textContent = media.url;
    address.title = media.url;
    const button = document.createElement("button");
    button.className = "queue";
    button.type = "button";
    button.textContent = "Queue";
    button.addEventListener("click", async () => {
      try {
        const response = await send(media.url, "", media);
        showStatus(decisionMessage(response));
      } catch (error) {
        showStatus(error.message, true);
      }
    });
    row.append(address, button);
    list.append(row);
  }
}

async function renderQueue() {
  queueList.replaceChildren();
  try {
    const result = await api.runtime.sendMessage({ action: "queue" });
    if (result?.setupRequired || result?.ok === false) {
      throw new Error(result.error || "Native messaging setup is required.");
    }
    const downloads = result?.downloads || [];
    if (!downloads.length) {
      const empty = document.createElement("li");
      empty.className = "empty";
      empty.textContent = "Queue is empty.";
      queueList.append(empty);
      return;
    }
    for (const item of downloads) {
      const row = document.createElement("li");
      row.textContent = `${item.status}: ${item.title || item.url}`;
      queueList.append(row);
    }
  } catch (error) {
    const failed = document.createElement("li");
    failed.className = "empty";
    failed.textContent = error.message;
    queueList.append(failed);
    showStatus("Native messaging setup is required.", true);
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const response = await send(input.value.trim());
    input.value = "";
    showStatus(decisionMessage(response));
  } catch (error) {
    showStatus(error.message, true);
  }
});

intercept.addEventListener("change", () => api.storage.local.set({ interceptDownloads: intercept.checked }));
document.getElementById("refresh").addEventListener("click", () => {
  renderMedia();
  renderQueue();
});
api.storage.local.get("interceptDownloads").then(({ interceptDownloads = false }) => {
  intercept.checked = interceptDownloads;
});
document.getElementById("copy-id").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(api.runtime.id);
    showStatus("Extension ID copied.");
  } catch (error) {
    showStatus(`Could not copy the extension ID: ${error.message}`, true);
  }
});
renderMedia();
renderQueue();
