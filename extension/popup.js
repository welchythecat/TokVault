// TokVault extension — popup.
//
// Talks to the same public API as the web app and the PWA:
//   POST /api/archive          submit a URL (optionally with an API key)
//   GET  /api/job/{id}         poll progress
// With an API key the proof of work is skipped; without one, the popup solves the
// challenge in the browser, exactly as the website does.

const $ = (id) => document.getElementById(id);
const DEFAULT_INSTANCE = "http://localhost:8000";

async function settings() {
  const stored = await chrome.storage.sync.get(["instanceUrl", "apiKey"]);
  return {
    instanceUrl: (stored.instanceUrl || DEFAULT_INSTANCE).replace(/\/+$/, ""),
    apiKey: stored.apiKey || "",
  };
}

function setStatus(message, kind) {
  const el = $("status");
  el.textContent = message;
  el.className = kind || "";
}

async function solveChallenge(challengeString, difficulty) {
  const encoder = new TextEncoder();
  const challenge = challengeString.split(":")[0]; // only the id is hashed
  const full = Math.floor(difficulty / 8);
  const remaining = difficulty % 8;
  const mask = remaining ? 0xff << (8 - remaining) : 0;
  let nonce = 0;
  for (;;) {
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(challenge + ":" + nonce)));
    let ok = true;
    for (let b = 0; b < full; b++) {
      if (digest[b] !== 0) { ok = false; break; }
    }
    if (ok && remaining && (digest[full] & mask) !== 0) ok = false;
    if (ok) return String(nonce);
    nonce++;
    if (nonce % 5000 === 0) await new Promise((r) => setTimeout(r, 0)); // stay responsive
  }
}

async function submit(url, recapture) {
  const { instanceUrl, apiKey } = await settings();
  const headers = { "Content-Type": "application/json" };
  if (apiKey) headers["Authorization"] = "Bearer " + apiKey;

  const body = { url, recapture };
  if (!apiKey) {
    setStatus("Verifying you are not a bot…");
    const challenge = await (await fetch(instanceUrl + "/api/archive/challenge")).json();
    body.pow_challenge = challenge.challenge;
    body.pow_nonce = await solveChallenge(challenge.challenge, challenge.difficulty);
  }

  const response = await fetch(instanceUrl + "/api/archive", {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || "Submission failed (" + response.status + ")");
  return { data, instanceUrl };
}

async function poll(jobId, instanceUrl) {
  $("result").hidden = false;
  for (;;) {
    const job = await (await fetch(instanceUrl + "/api/job/" + jobId)).json();
    $("bar").style.width = (job.progress || 0) + "%";
    $("stage").textContent = "Stage: " + job.status.replace(/_/g, " ");
    if (job.status === "complete") {
      $("open").href = instanceUrl + job.archive_url;
      $("open").hidden = false;
      setStatus("Archived.", "ok");
      return;
    }
    if (job.status === "failed") {
      setStatus("Archiving failed: " + (job.error || "unknown error"), "error");
      return;
    }
    await new Promise((r) => setTimeout(r, 2000));
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  const { instanceUrl } = await settings();
  $("instance").textContent = instanceUrl;
  $("options-link").addEventListener("click", (event) => {
    event.preventDefault();
    chrome.runtime.openOptionsPage();
  });

  // Prefer the active tab's URL when it is a TikTok post; fall back to a URL handed
  // over by the context menu, then to the query string.
  const params = new URLSearchParams(location.search);
  const pending = (await chrome.storage.session.get("pendingUrl")).pendingUrl;
  let url = params.get("url") || pending || "";
  if (!url) {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && /tiktok\.com\/(video|photo)\/\d{15,22}/.test(tab.url)) url = tab.url;
  }
  await chrome.storage.session.remove("pendingUrl");
  $("url").value = url;

  $("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("submit");
    button.disabled = true;
    $("result").hidden = true;
    $("open").hidden = true;
    try {
      const { data, instanceUrl: instance } = await submit($("url").value.trim(), $("recapture").checked);
      if (data.job_id) {
        setStatus("Queued.", "ok");
        await poll(data.job_id, instance);
      } else {
        setStatus(data.message || "Already archived.", "ok");
        $("open").href = instance + data.archive_url;
        $("open").hidden = false;
      }
    } catch (error) {
      setStatus(String(error.message || error), "error");
    } finally {
      button.disabled = false;
    }
  });
});
