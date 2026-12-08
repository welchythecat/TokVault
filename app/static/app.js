/* TokVault client-side behaviour: proof of work, live job progress, carousel,
   transcript seeking, citation copy, and the offline shell. No dependencies. */
(function () {
  "use strict";

  // ---------------------------------------------------------------- proof of work
  // Finds a nonce whose SHA-256(challenge + ":" + nonce) starts with N zero bits.
  // The server sends "id:difficulty:expiresAt:signature" and verifies
  // SHA-256(id + ":" + nonce). Only the id is hashed, never the whole string.
  async function solveChallenge(challengeString, difficulty, onProgress) {
    const encoder = new TextEncoder();
    const challenge = challengeString.split(":")[0];
    const full = Math.floor(difficulty / 8);
    const remaining = difficulty % 8;
    const mask = remaining ? 0xff << (8 - remaining) : 0;
    let nonce = 0;
    while (true) {
      for (let i = 0; i < 2000; i++) {
        const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(challenge + ":" + nonce)));
        let ok = true;
        for (let b = 0; b < full; b++) { if (digest[b] !== 0) { ok = false; break; } }
        if (ok && remaining && (digest[full] & mask) !== 0) ok = false;
        if (ok) return String(nonce);
        nonce++;
      }
      if (onProgress) onProgress(nonce);
      await new Promise((r) => setTimeout(r, 0)); // keep the page responsive
    }
  }

  async function fetchChallenge() {
    const response = await fetch("/api/archive/challenge");
    if (!response.ok) throw new Error("could not obtain a challenge");
    return response.json();
  }

  function setupArchiveForm() {
    const form = document.querySelector("[data-archive-form]");
    if (!form) return;
    const input = form.querySelector("input[name=url]");
    const button = form.querySelector("button[type=submit]");
    const message = document.querySelector("[data-archive-message]");

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const url = input.value.trim();
      if (!url) return;
      button.disabled = true;
      const original = button.textContent;
      button.textContent = "Submitting…";
      try {
        if (message) message.textContent = "Verifying you are not a bot…";
        // A fresh challenge is issued for every submission: a solved one may have expired.
        const challenge = await fetchChallenge();
        const nonce = await solveChallenge(challenge.challenge, challenge.difficulty);
        const body = { url: url, pow_challenge: challenge.challenge, pow_nonce: nonce };
        if (form.dataset.recapture) body.recapture = true;
        if (form.dataset.mirror === "true") body.mirror = true;
        const response = await fetch("/api/archive", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
          if (message) { message.className = "notice bad"; message.textContent = data.detail || "Submission failed."; }
          return;
        }
        window.location.href = data.status_url || data.archive_url || "/";
      } catch (error) {
        if (message) { message.className = "notice bad"; message.textContent = String(error.message || error); }
      } finally {
        button.disabled = false;
        button.textContent = original;
      }
    });
  }

  // ---------------------------------------------------------------- live job progress
  function setupJobStatus() {
    const root = document.querySelector("[data-job-id]");
    if (!root) return;
    const jobId = root.dataset.jobId;
    const bar = root.querySelector("[data-progress-bar]");
    const label = root.querySelector("[data-progress-label]");
    const stages = root.querySelectorAll("[data-stage]");
    const result = root.querySelector("[data-job-result]");
    let lastStatus = null;

    async function poll() {
      try {
        const response = await fetch("/api/job/" + jobId);
        if (!response.ok) return;
        const job = await response.json();
        if (bar) bar.style.width = (job.progress || 0) + "%";
        if (label) label.textContent = job.status.replace(/_/g, " ");
        const order = Array.from(stages).map((el) => el.dataset.stage);
        const currentIndex = order.indexOf(job.status);
        stages.forEach((el, index) => {
          el.classList.remove("active", "done", "failed");
          if (job.status === "complete") el.classList.add("done");
          else if (job.status === "failed") { if (index === 0) el.classList.add("failed"); }
          else if (index < currentIndex) el.classList.add("done");
          else if (index === currentIndex) el.classList.add("active");
        });
        if (job.status !== lastStatus) {
          lastStatus = job.status;
          if (job.status === "complete" && job.archive_url) {
            if (result) result.innerHTML = '<div class="notice ok">Archived. <a href="' + job.archive_url + '">View the archive page</a>.</div>';
            setTimeout(() => { window.location.href = job.archive_url; }, 1200);
          } else if (job.status === "failed") {
            if (result) result.innerHTML = '<div class="notice bad">Archiving failed: ' + (job.error || "unknown error") + '</div>';
          }
        }
        if (job.status !== "complete" && job.status !== "failed") setTimeout(poll, 2000);
      } catch (error) {
        setTimeout(poll, 5000);
      }
    }
    poll();
  }

  // ---------------------------------------------------------------- carousel
  function setupCarousel() {
    const carousel = document.querySelector("[data-carousel]");
    if (!carousel) return;
    const slides = carousel.querySelector(".slides");
    const counter = carousel.querySelector("[data-carousel-counter]");
    const total = carousel.querySelectorAll(".slide").length;
    const audio = document.querySelector("[data-carousel-audio]");
    function current() {
      return Math.round(slides.scrollLeft / slides.clientWidth);
    }
    function update() {
      if (counter) counter.textContent = (current() + 1) + " / " + total;
    }
    slides.addEventListener("scroll", () => requestAnimationFrame(update));
    carousel.querySelectorAll("[data-carousel-nav]").forEach((button) => {
      button.addEventListener("click", () => {
        const delta = button.dataset.carouselNav === "next" ? 1 : -1;
        slides.scrollBy({ left: delta * slides.clientWidth, behavior: "smooth" });
      });
    });
    // TikTok-style behaviour: the music plays alongside the swipeable images.
    if (audio) {
      const start = () => { audio.play().catch(() => {}); };
      carousel.addEventListener("pointerdown", start, { once: true });
      audio.addEventListener("play", () => carousel.classList.add("playing"));
    }
    update();
  }

  // ---------------------------------------------------------------- transcript seeking
  function setupTranscript() {
    const video = document.querySelector("[data-player]");
    const audio = document.querySelector("[data-carousel-audio]");
    document.querySelectorAll("[data-seek]").forEach((button) => {
      button.addEventListener("click", () => {
        const time = parseFloat(button.dataset.seek || "0");
        const target = video || audio;
        if (!target) return;
        target.currentTime = time;
        target.play().catch(() => {});
        target.scrollIntoView({ block: "nearest", behavior: "smooth" });
      });
    });
  }

  // ---------------------------------------------------------------- copy buttons
  function setupCopy() {
    document.querySelectorAll("[data-copy]").forEach((button) => {
      button.addEventListener("click", async () => {
        const source = document.getElementById(button.dataset.copy);
        if (!source) return;
        const text = source.value !== undefined ? source.value : source.textContent;
        try {
          await navigator.clipboard.writeText(text);
          const original = button.textContent;
          button.textContent = "Copied";
          setTimeout(() => { button.textContent = original; }, 1400);
        } catch (error) {
          // Clipboard API needs a secure context; fall back to selection.
          const area = document.createElement("textarea");
          area.value = text;
          document.body.appendChild(area);
          area.select();
          document.execCommand("copy");
          area.remove();
        }
      });
    });
  }

  // ---------------------------------------------------------------- service worker
  function setupServiceWorker() {
    if (!("serviceWorker" in navigator)) return;
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  document.addEventListener("DOMContentLoaded", () => {
    setupArchiveForm();
    setupJobStatus();
    setupCarousel();
    setupTranscript();
    setupCopy();
    setupServiceWorker();
  });
})();
