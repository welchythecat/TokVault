// TokVault extension — settings page.

const $ = (id) => document.getElementById(id);

document.addEventListener("DOMContentLoaded", async () => {
  const stored = await chrome.storage.sync.get(["instanceUrl", "apiKey"]);
  $("instanceUrl").value = stored.instanceUrl || "http://localhost:8000";
  $("apiKey").value = stored.apiKey || "";

  $("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const instanceUrl = $("instanceUrl").value.trim().replace(/\/+$/, "");
    const apiKey = $("apiKey").value.trim();
    await chrome.storage.sync.set({ instanceUrl, apiKey });
    const status = $("status");
    status.textContent = "Saved.";
    status.className = "ok";
    setTimeout(() => { status.textContent = ""; }, 2000);
  });
});
