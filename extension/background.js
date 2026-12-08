// TokVault extension — background service worker.
//
// Adds a right-click menu item on TikTok pages. The item is only shown on post pages
// (video or photo); it is hidden on profiles, search, tags and the home feed.

const POST_PATH = /\/(video|photo)\/\d{15,22}/;

function isPostUrl(url) {
  try {
    const parsed = new URL(url);
    if (!/(^|\.)tiktok\.com$/.test(parsed.hostname)) return false;
    return POST_PATH.test(parsed.pathname);
  } catch {
    return false;
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "tokvault-archive-page",
    title: "Archive this post with TokVault",
    contexts: ["page", "link"],
    documentUrlPatterns: ["https://*.tiktok.com/*"],
  });
  chrome.contextMenus.create({
    id: "tokvault-archive-link",
    title: "Archive the linked post with TokVault",
    contexts: ["link"],
    targetUrlPatterns: ["https://*.tiktok.com/*", "https://vm.tiktok.com/*", "https://vt.tiktok.com/*"],
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.menuItemId === "tokvault-archive-link" ? info.linkUrl : info.pageUrl || (tab && tab.url);
  if (!url) return;
  // The popup's submit() does the work; it is opened through the action so the user
  // sees the result (job progress or the existing archive page).
  await chrome.storage.session.set({ pendingUrl: url });
  if (chrome.action && chrome.action.openPopup) {
    try {
      await chrome.action.openPopup();
      return;
    } catch {
      // openPopup is not available everywhere; fall back to a tab.
    }
  }
  chrome.tabs.create({ url: chrome.runtime.getURL("popup.html?url=" + encodeURIComponent(url)) });
});

// Keeps the action badge in sync with the current tab.
chrome.tabs.onUpdated.addListener((tabId, _change, tab) => {
  if (!tab.url) return;
  chrome.action.setBadgeText({ tabId, text: isPostUrl(tab.url) ? "TV" : "" });
});
