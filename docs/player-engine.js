/**
 * Courses 404 — Shared Player Engine & Progress State
 * Handles AES-256-CTR WebCrypto decryption, course metadata parsing,
 * banner generation, and persistent progress tracking.
 */
"use strict";

(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.CourseEngine = factory();
  }
})(typeof window !== "undefined" ? window : globalThis, function () {

  const KDF_ITER = 600000;
  const PROGRESS_KEY = "courses404_progress_v2";
  const VIDEO_EXT = ["webm", "mp4", "mov", "m4v", "mkv", "ogv"];
  const IMAGE_EXT = ["png", "jpg", "jpeg", "webp", "gif", "svg"];

  /* ═══════════════ LOCAL STORAGE PROGRESS ENGINE ═══════════════ */

  function loadAllProgress() {
    try {
      const raw = localStorage.getItem(PROGRESS_KEY);
      return raw ? JSON.parse(raw) : {};
    } catch (e) {
      console.warn("Could not read progress from localStorage", e);
      return {};
    }
  }

  function saveAllProgress(data) {
    try {
      localStorage.setItem(PROGRESS_KEY, JSON.stringify(data));
    } catch (e) {
      console.warn("Could not save progress to localStorage", e);
    }
  }

  function getCourseProgress(courseTag) {
    const all = loadAllProgress();
    const courseData = all[courseTag] || {};
    return {
      completed: Array.isArray(courseData.completed) ? courseData.completed : [],
      lastLesson: courseData.lastLesson || null,
      lastTime: courseData.lastTime || 0,
      updatedAt: courseData.updatedAt || null
    };
  }

  function setLessonCompleted(courseTag, assetName, isCompleted) {
    const all = loadAllProgress();
    if (!all[courseTag]) {
      all[courseTag] = { completed: [], lastLesson: assetName, lastTime: 0, updatedAt: Date.now() };
    }
    const list = new Set(all[courseTag].completed || []);
    if (isCompleted) {
      list.add(assetName);
    } else {
      list.delete(assetName);
    }
    all[courseTag].completed = Array.from(list);
    all[courseTag].updatedAt = Date.now();
    saveAllProgress(all);
    return all[courseTag];
  }

  function setLastPlayed(courseTag, assetName, currentTime) {
    const all = loadAllProgress();
    if (!all[courseTag]) {
      all[courseTag] = { completed: [], lastLesson: null, lastTime: 0 };
    }
    all[courseTag].lastLesson = assetName;
    if (typeof currentTime === "number") {
      all[courseTag].lastTime = Math.max(0, currentTime);
    }
    all[courseTag].updatedAt = Date.now();
    saveAllProgress(all);
  }

  function calculateCourseStats(courseTag, totalLessonsCount) {
    const prog = getCourseProgress(courseTag);
    const completedCount = prog.completed.length;
    const total = totalLessonsCount || 1;
    const percent = Math.min(100, Math.round((completedCount / total) * 100));
    return {
      completedCount: completedCount,
      totalCount: totalLessonsCount,
      percent: percent,
      isStarted: completedCount > 0 || !!prog.lastLesson,
      isCompleted: totalLessonsCount > 0 && completedCount >= totalLessonsCount,
      lastLesson: prog.lastLesson,
      lastTime: prog.lastTime
    };
  }

  function getOverallLearningStats(sections) {
    const all = loadAllProgress();
    let totalCourses = sections.length;
    let coursesInProgress = 0;
    let coursesCompleted = 0;
    let totalCompletedLessons = 0;

    for (const sec of sections) {
      const secStats = calculateCourseStats(sec.tag, sec.videos.length);
      totalCompletedLessons += secStats.completedCount;
      if (secStats.isCompleted) {
        coursesCompleted++;
      } else if (secStats.isStarted) {
        coursesInProgress++;
      }
    }

    return {
      totalCourses,
      coursesInProgress,
      coursesCompleted,
      totalCompletedLessons
    };
  }

  /* ═══════════════ WEBCRYPTO DECRYPTION (AES-256-CTR) ═══════════════ */

  async function decryptEnc(buf, pass) {
    const u8 = new Uint8Array(buf);
    if (u8.length < 32 || String.fromCharCode.apply(null, u8.subarray(0, 8)) !== "Salted__") {
      throw new Error("not a valid lesson file (missing Salted__ prefix)");
    }
    const salt = u8.subarray(8, 16);
    const ct = u8.subarray(16);
    const km = await crypto.subtle.importKey(
      "raw",
      new TextEncoder().encode(pass),
      "PBKDF2",
      false,
      ["deriveBits"]
    );
    const bits = new Uint8Array(
      await crypto.subtle.deriveBits(
        { name: "PBKDF2", salt: salt, iterations: KDF_ITER, hash: "SHA-256" },
        km,
        384
      )
    );
    const key = await crypto.subtle.importKey(
      "raw",
      bits.subarray(0, 32),
      "AES-CTR",
      false,
      ["decrypt"]
    );
    return await crypto.subtle.decrypt(
      { name: "AES-CTR", counter: bits.subarray(32, 48), length: 64 },
      key,
      ct
    );
  }

  function isWebM(buf) {
    const u8 = new Uint8Array(buf, 0, Math.min(4, buf.byteLength));
    return u8[0] === 0x1a && u8[1] === 0x45 && u8[2] === 0xdf && u8[3] === 0xa3;
  }

  function isMP4(buf) {
    if (!buf || buf.byteLength < 12) return false;
    const u8 = new Uint8Array(buf, 0, 12);
    return u8[4] === 0x66 && u8[5] === 0x74 && u8[6] === 0x79 && u8[7] === 0x70;
  }

  function detectVideoFormat(buf, filename) {
    if (isWebM(buf)) return { valid: true, mime: "video/webm" };
    if (isMP4(buf)) return { valid: true, mime: "video/mp4" };
    const lower = String(filename || "").toLowerCase();
    if (/\.mp4(\.enc)?$/.test(lower)) return { valid: false, mime: "video/mp4" };
    return { valid: false, mime: "video/webm" };
  }

  const blobCache = new Map(); // key -> { url, size }
  const inFlightDecrypts = new Map(); // key -> Promise<string>
  const VIDEO_DB_NAME = "courses404_video_cache";
  const VIDEO_STORE_NAME = "videos";
  const VIDEO_DB_MAX_ITEMS = 20;

  function cachePut(key, blob) {
    if (blobCache.has(key)) {
      const hit = blobCache.get(key);
      blobCache.delete(key);
      blobCache.set(key, hit);
      return hit.url;
    }
    const url = URL.createObjectURL(blob);
    blobCache.set(key, { url: url, size: blob.size });
    while (blobCache.size > VIDEO_DB_MAX_ITEMS) {
      const oldest = blobCache.keys().next().value;
      try {
        URL.revokeObjectURL(blobCache.get(oldest).url);
      } catch (e) {}
      blobCache.delete(oldest);
    }
    return url;
  }

  function openVideoDb() {
    return new Promise(function (resolve) {
      if (typeof indexedDB === "undefined") {
        resolve(null);
        return;
      }
      try {
        const req = indexedDB.open(VIDEO_DB_NAME, 1);
        req.onupgradeneeded = function () {
          const db = req.result;
          if (!db.objectStoreNames.contains(VIDEO_STORE_NAME)) {
            const store = db.createObjectStore(VIDEO_STORE_NAME, { keyPath: "key" });
            store.createIndex("updatedAt", "updatedAt", { unique: false });
          }
        };
        req.onsuccess = function () { resolve(req.result); };
        req.onerror = function () { resolve(null); };
      } catch (e) {
        resolve(null);
      }
    });
  }

  async function getCachedVideoUrl(key) {
    if (blobCache.has(key)) {
      const hit = blobCache.get(key);
      blobCache.delete(key);
      blobCache.set(key, hit);
      return hit.url;
    }
    const db = await openVideoDb();
    if (!db) return null;
    return await new Promise(function (resolve) {
      try {
        const tx = db.transaction(VIDEO_STORE_NAME, "readonly");
        const req = tx.objectStore(VIDEO_STORE_NAME).get(key);
        req.onsuccess = function () {
          const rec = req.result;
          if (rec && rec.blob) {
            resolve(cachePut(key, rec.blob));
          } else {
            resolve(null);
          }
        };
        req.onerror = function () { resolve(null); };
      } catch (e) {
        resolve(null);
      }
    });
  }

  async function putCachedVideoBlob(key, blob) {
    const url = cachePut(key, blob);
    const db = await openVideoDb();
    if (!db) return url;
    await new Promise(function (resolve) {
      try {
        const tx = db.transaction(VIDEO_STORE_NAME, "readwrite");
        const store = tx.objectStore(VIDEO_STORE_NAME);
        store.put({ key: key, blob: blob, updatedAt: Date.now() });
        tx.oncomplete = function () { resolve(); };
        tx.onerror = function () { resolve(); };
      } catch (e) {
        resolve();
      }
    });
    // Trim oldest entries beyond VIDEO_DB_MAX_ITEMS
    try {
      const tx2 = db.transaction(VIDEO_STORE_NAME, "readwrite");
      const store2 = tx2.objectStore(VIDEO_STORE_NAME);
      const countReq = store2.count();
      countReq.onsuccess = function () {
        let excess = (countReq.result || 0) - VIDEO_DB_MAX_ITEMS;
        if (excess <= 0) return;
        const idx = store2.index("updatedAt");
        idx.openCursor().onsuccess = function (ev) {
          const cursor = ev.target.result;
          if (cursor && excess > 0) {
            store2.delete(cursor.primaryKey);
            excess--;
            cursor.continue();
          }
        };
      };
    } catch (e) {}
    return url;
  }

  async function getOrDecryptAsset(asset, creds, proxyUrl, onProgress) {
    if (!asset) throw new Error("Missing lesson asset");
    if (!asset.enc) return asset.browser_download_url;
    const key = asset.name + "|" + asset.browser_download_url;

    const existing = await getCachedVideoUrl(key);
    if (existing) return existing;

    if (inFlightDecrypts.has(key)) {
      return await inFlightDecrypts.get(key);
    }

    const job = (async function () {
      if (!proxyUrl || !creds || !asset.browser_download_url || asset.browser_download_url === "#") {
        throw new Error("Proxy or encryption key missing");
      }
      const buf = await fetchWithProgress(
        proxyUrl + "?url=" + encodeURIComponent(asset.browser_download_url),
        function (pct) {
          if (onProgress) onProgress(pct, "downloading");
        }
      );
      if (onProgress) onProgress(99, "decrypting");
      const plain = await decryptEnc(buf, creds);
      const fmt = detectVideoFormat(plain, asset.name);
      if (!fmt.valid) throw new Error("Corrupted or invalid decrypted video file");
      const blob = new Blob([plain], { type: fmt.mime });
      return await putCachedVideoBlob(key, blob);
    })();

    inFlightDecrypts.set(key, job);
    try {
      return await job;
    } finally {
      inFlightDecrypts.delete(key);
    }
  }

  async function fetchWithProgress(url, onPct) {
    const res = await fetch(url);
    if (!res.ok) throw new Error("HTTP " + res.status);
    const total = parseInt(res.headers.get("content-length") || "0", 10);
    if (!res.body || !total) return await res.arrayBuffer();
    const reader = res.body.getReader();
    const chunks = [];
    let got = 0;
    for (;;) {
      const r = await reader.read();
      if (r.done) break;
      chunks.push(r.value);
      got += r.value.length;
      if (total && onPct) onPct(Math.min(99, Math.round((got * 100) / total)));
    }
    const out = new Uint8Array(got);
    let off = 0;
    for (const c of chunks) {
      out.set(c, off);
      off += c.length;
    }
    if (onPct) onPct(100);
    return out.buffer;
  }

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const u8 = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
    return u8.buffer;
  }

  /* ═══════════════ FORMATTING & STRING HELPERS ═══════════════ */

  function formatBytes(n) {
    if (!isFinite(n) || n <= 0) return "0 B";
    const u = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(u.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    return (n / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 1) + " " + u[i];
  }

  function formatDate(iso) {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  }

  function splitAssetName(name) {
    const i = name.lastIndexOf("__");
    if (i > 0 && i < name.length - 2) {
      return { folder: name.slice(0, i), title: name.slice(i + 2) };
    }
    return { folder: "", title: name };
  }

  function isEncryptedName(name) {
    return /\.(webm|mp4)\.enc$/i.test(name || "");
  }

  function prettyTitle(name) {
    const parts = splitAssetName(name);
    return parts.title
      .replace(/\.(webm|mp4)\.enc$/i, "")
      .replace(/\.[a-z0-9]{2,4}$/i, "")
      .replace(/_+/g, " ")
      .replace(/^[0-9]+[.\-\s]+/i, function (m) {
        return m.replace(/-+/g, " ");
      })
      .replace(/\s+/g, " ")
      .trim();
  }

  function normalizeCourseTitle(title) {
    return String(title || "")
      .normalize("NFKC")
      .toLowerCase()
      .replace(/ahm7tech\.vercel\.app|ahm7tech/gi, " ")
      .replace(/\bgoogle\s+drive(?:\s+google)?\b/gi, " ")
      .replace(/\bgoogle\s*\.?\s*$/gi, " ")
      .replace(/[^\p{L}\p{N}]+/gu, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function cleanCourseTitle(title) {
    if (!title) return "Untitled Course";
    return title.trim();
  }

  /**
   * Intelligently parses instructor, category, and badge from course title.
   */
  function extractCourseMeta(title) {
    const raw = title || "";
    let instructor = "";
    let category = "General";
    let icon = "🎓";
    let badgeColor = "#0d6b4f";

    const byMatch = raw.match(/\b(?:by|By)\s+([A-Za-z0-9\s&]+?)(?:[❤🦋🎶📚☀️🤖🎀🌜😎🔖❤]|$)/);
    if (byMatch && byMatch[1]) {
      instructor = byMatch[1].trim();
    } else {
      const dashMatch = raw.match(/[-—–]\s*([A-Za-z0-9\s&]{3,24})/);
      if (dashMatch && dashMatch[1] && !/batch|cohort|course|part|module/i.test(dashMatch[1])) {
        instructor = dashMatch[1].trim();
      }
    }

    const t = raw.toLowerCase();
    if (t.includes("youtube") || t.includes("video") || t.includes("davinci") || t.includes("premiere") || t.includes("editing")) {
      category = "Video & YouTube";
      icon = "🎥";
      badgeColor = "#c0392b";
    } else if (t.includes("ai ") || t.includes("sora") || t.includes("framer") || t.includes("visual") || t.includes("cartoon")) {
      category = "AI & Production";
      icon = "🤖";
      badgeColor = "#7952b3";
    } else if (t.includes("tiktok") || t.includes("faceless") || t.includes("automation")) {
      category = "Automation & Growth";
      icon = "⚡";
      badgeColor = "#e67e22";
    } else if (t.includes("marketing") || t.includes("ad coaching") || t.includes("startup") || t.includes("profit")) {
      category = "Digital Marketing";
      icon = "📈";
      badgeColor = "#16a085";
    } else if (t.includes("amazon") || t.includes("money") || t.includes("passive income") || t.includes("excel")) {
      category = "Business & Income";
      icon = "💼";
      badgeColor = "#2980b9";
    }

    return {
      instructor: instructor || "Featured Instructor",
      category,
      icon,
      badgeColor
    };
  }

  /**
   * Generates a dynamic palette for the course banner
   */
  function generateBannerStyle(title) {
    const palettes = [
      { bg: "linear-gradient(135deg, #0f2027 0%, #203a43 50%, #2c5364 100%)", accent: "#00c6ff" },
      { bg: "linear-gradient(135deg, #141e30 0%, #243b55 100%)", accent: "#4ca1af" },
      { bg: "linear-gradient(135deg, #1f1c2c 0%, #928dab 100%)", accent: "#e0c3fc" },
      { bg: "linear-gradient(135deg, #0d1b2a 0%, #1b263b 50%, #415a77 100%)", accent: "#778da9" },
      { bg: "linear-gradient(135deg, #1a2a6c 0%, #b21f1f 50%, #fdbb2d 100%)", accent: "#fdbb2d" },
      { bg: "linear-gradient(135deg, #11998e 0%, #38ef7d 100%)", accent: "#38ef7d" },
      { bg: "linear-gradient(135deg, #3a1c71 0%, #d76d77 50%, #ffaf7b 100%)", accent: "#ffaf7b" },
      { bg: "linear-gradient(135deg, #2b5876 0%, #4e4376 100%)", accent: "#5ee7df" },
      { bg: "linear-gradient(135deg, #000428 0%, #004e92 100%)", accent: "#00c6ff" }
    ];
    let hash = 0;
    const str = title || "course";
    for (let i = 0; i < str.length; i++) {
      hash = str.charCodeAt(i) + ((hash << 5) - hash);
    }
    const idx = Math.abs(hash) % palettes.length;
    return palettes[idx];
  }

  function wrapCanvasText(ctx, text, maxWidth, maxLines) {
    const words = String(text || "").split(/\s+/).filter(Boolean);
    const lines = [];
    let current = "";
    for (let i = 0; i < words.length; i++) {
      const test = current ? current + " " + words[i] : words[i];
      if (ctx.measureText(test).width <= maxWidth) {
        current = test;
      } else {
        if (current) lines.push(current);
        current = words[i];
        if (lines.length === maxLines - 1) {
          // Last allowed line: append remaining words and truncate if needed
          const rest = [current].concat(words.slice(i + 1)).join(" ");
          let clipped = rest;
          while (clipped.length > 3 && ctx.measureText(clipped + "…").width > maxWidth) {
            clipped = clipped.slice(0, -1).trim();
          }
          lines.push(clipped !== rest ? clipped + "…" : clipped);
          return lines;
        }
      }
    }
    if (current) lines.push(current);
    return lines.length ? lines : ["Untitled Course"];
  }

  function drawRoundedRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + r);
    ctx.lineTo(x + w, y + h - r);
    ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    ctx.lineTo(x + r, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - r);
    ctx.lineTo(x, y + r);
    ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  /**
   * Automatically generates a 16:9 PNG title card image from course metadata.
   */
  function generateCourseCardImage(course, meta, palette) {
    const width = 1200;
    const height = 675;
    const info = meta || extractCourseMeta(course && course.title);
    const pal = palette || generateBannerStyle(course && course.title);
    const title = cleanCourseTitle(course && course.title);
    const lectures = (course && Array.isArray(course.videos)) ? course.videos.length : 0;
    const sizeText = formatBytes(course && course.total ? course.total : 0);

    try {
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      if (!ctx) throw new Error("2D context unavailable");

      // Extract hex stops from CSS linear-gradient if present
      const hexMatches = String(pal.bg || "").match(/#[0-9a-fA-F]{6}/g) || ["#0f2027", "#203a43", "#2c5364"];
      const grad = ctx.createLinearGradient(0, 0, width, height);
      grad.addColorStop(0, hexMatches[0]);
      grad.addColorStop(0.55, hexMatches[Math.min(1, hexMatches.length - 1)]);
      grad.addColorStop(1, hexMatches[hexMatches.length - 1]);
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, width, height);

      // Subtle dark scrim for crisp text contrast
      ctx.fillStyle = "rgba(10, 14, 20, 0.34)";
      ctx.fillRect(0, 0, width, height);

      // Decorative radial glow
      const glow = ctx.createRadialGradient(width * 0.85, height * 0.2, 20, width * 0.85, height * 0.2, 420);
      glow.addColorStop(0, "rgba(255, 255, 255, 0.14)");
      glow.addColorStop(1, "rgba(255, 255, 255, 0)");
      ctx.fillStyle = glow;
      ctx.fillRect(0, 0, width, height);

      // Subtle dot pattern
      ctx.fillStyle = "rgba(255, 255, 255, 0.06)";
      for (let gx = 60; gx < width; gx += 48) {
        for (let gy = 60; gy < height; gy += 48) {
          ctx.beginPath();
          ctx.arc(gx, gy, 1.5, 0, Math.PI * 2);
          ctx.fill();
        }
      }

      const pad = 72;

      // Top-left category badge
      const catText = (info.category || "Course").toUpperCase();
      ctx.font = "600 22px system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
      const catW = ctx.measureText(catText).width + 44;
      drawRoundedRect(ctx, pad, 62, catW, 48, 24);
      ctx.fillStyle = "rgba(255, 255, 255, 0.14)";
      ctx.fill();
      ctx.strokeStyle = pal.accent || "#ffffff";
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.fillStyle = "#ffffff";
      ctx.textBaseline = "middle";
      ctx.fillText(catText, pad + 22, 87);

      // Top-right brand mark
      const brandText = "COURSES 404";
      ctx.font = "700 20px system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
      const brandW = ctx.measureText(brandText).width;
      ctx.fillStyle = "rgba(255, 255, 255, 0.72)";
      ctx.fillText(brandText, width - pad - brandW, 87);

      // Main course title
      const fontSize = title.length > 52 ? 48 : 56;
      const lineHeight = fontSize * 1.24;
      ctx.font = "700 " + fontSize + "px system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
      const lines = wrapCanvasText(ctx, title, width - pad * 2, 3);
      const blockH = lines.length * lineHeight;
      let startY = Math.max(175, (height - blockH) / 2 + 12);

      ctx.fillStyle = "#ffffff";
      ctx.textBaseline = "top";
      ctx.shadowColor = "rgba(0, 0, 0, 0.35)";
      ctx.shadowBlur = 12;
      for (let i = 0; i < lines.length; i++) {
        ctx.fillText(lines[i], pad, startY + i * lineHeight);
      }
      ctx.shadowBlur = 0;

      // Bottom divider
      const footerY = height - 122;
      ctx.strokeStyle = "rgba(255, 255, 255, 0.2)";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(pad, footerY);
      ctx.lineTo(width - pad, footerY);
      ctx.stroke();

      // Bottom metadata
      ctx.font = "500 24px system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
      ctx.fillStyle = "rgba(255, 255, 255, 0.9)";
      ctx.textBaseline = "middle";
      const metaParts = [
        info.instructor ? "By " + info.instructor : "Featured Course",
        lectures + " lecture" + (lectures === 1 ? "" : "s"),
        sizeText
      ].filter(Boolean);
      ctx.fillText(metaParts.join("   •   "), pad, footerY + 52);

      // Bottom-right FREE pill
      const freeText = "FREE";
      ctx.font = "700 20px system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
      const freeW = ctx.measureText(freeText).width + 36;
      drawRoundedRect(ctx, width - pad - freeW, footerY + 32, freeW, 40, 20);
      ctx.fillStyle = pal.accent || "#38ef7d";
      ctx.fill();
      ctx.fillStyle = "#0e1419";
      ctx.fillText(freeText, width - pad - freeW + 18, footerY + 53);

      return canvas.toDataURL("image/png");
    } catch (e) {
      // Fallback SVG data URI if Canvas is unavailable
      const safeTitle = title.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      const safeCat = (info.category || "Course").replace(/&/g, "&amp;").replace(/</g, "&lt;");
      const svg =
        "<svg xmlns='http://www.w3.org/2000/svg' width='1200' height='675' viewBox='0 0 1200 675'>" +
        "<rect width='1200' height='675' fill='#1b263b'/>" +
        "<text x='72' y='96' fill='#778da9' font-family='sans-serif' font-size='26' font-weight='bold'>" + safeCat + "</text>" +
        "<text x='72' y='320' fill='#ffffff' font-family='sans-serif' font-size='48' font-weight='bold'>" + safeTitle.slice(0, 42) + "</text>" +
        "<text x='72' y='590' fill='#cbd5e1' font-family='sans-serif' font-size='26'>" + lectures + " lectures • " + sizeText + "</text>" +
        "</svg>";
      return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
    }
  }

  /* ═══════════════ CURRICULUM STRUCTURING ═══════════════ */

  function structureCurriculum(videos) {
    const sectionMap = new Map();

    for (let i = 0; i < videos.length; i++) {
      const v = videos[i];
      const parts = splitAssetName(v.name);
      const folderName = parts.folder ? parts.folder.replace(/_+/g, " ").trim() : "Course Lessons";

      if (!sectionMap.has(folderName)) {
        sectionMap.set(folderName, []);
      }
      sectionMap.get(folderName).push({
        asset: v,
        index: i + 1,
        title: prettyTitle(v.name),
        sizeText: formatBytes(v.size),
        rawFolder: parts.folder
      });
    }

    const sections = [];
    let sectionIdx = 1;
    for (const [title, items] of sectionMap.entries()) {
      sections.push({
        id: "section-" + sectionIdx,
        index: sectionIdx,
        title: title,
        items: items
      });
      sectionIdx++;
    }
    return sections;
  }

  /* ═══════════════ GITHUB MODEL BUILDER ═══════════════ */

  function buildCourseModel(releases) {
    const rawSections = [];
    for (const r of releases) {
      if (r.draft) continue;
      const assets = (r.assets || []).filter(function (a) { return a.state !== "draft"; });
      if (!assets.length) continue;
      const videos = [], others = [], images = [];
      for (const a of assets) {
        const name = a.name || "";
        const ext = (name.split(".").pop() || "").toLowerCase();

        if (isEncryptedName(name)) {
          a.enc = true;
          videos.push(a);
        } else if (VIDEO_EXT.indexOf(ext) >= 0) {
          a.enc = false;
          videos.push(a);
        } else if (IMAGE_EXT.indexOf(ext) >= 0) {
          images.push(a);
        } else {
          others.push(a);
        }
      }
      if (!videos.length) continue;
      videos.sort(function (a, b) {
        return a.name.localeCompare(b.name, undefined, { numeric: true });
      });
      const total = videos.reduce(function (s, a) { return s + (a.size || 0); }, 0);
      rawSections.push({
        tag: r.tag_name || "",
        title: r.name || r.tag_name || "Release",
        date: r.created_at || "",
        videos: videos,
        others: others,
        images: images,
        total: total
      });
    }

    const byTitle = new Map();
    const sections = [];
    for (const s of rawSections) {
      const normKey = normalizeCourseTitle(s.title) || (s.title || "").trim().toLowerCase();
      if (!byTitle.has(normKey)) {
        byTitle.set(normKey, s);
        sections.push(s);
      } else {
        const existing = byTitle.get(normKey);
        const existingNames = new Set(existing.videos.map(function (v) { return v.name; }));
        for (const v of s.videos) {
          if (!existingNames.has(v.name)) {
            existing.videos.push(v);
            existingNames.add(v.name);
          }
        }
        for (const img of s.images) {
          if (!existing.images.some(function (x) { return x.name === img.name; })) {
            existing.images.push(img);
          }
        }
        for (const o of s.others) {
          if (!existing.others.some(function (x) { return x.name === o.name; })) {
            existing.others.push(o);
          }
        }
        existing.videos.sort(function (a, b) {
          return a.name.localeCompare(b.name, undefined, { numeric: true });
        });
        existing.total = existing.videos.reduce(function (tot, a) { return tot + (a.size || 0); }, 0);
        if (new Date(s.date) > new Date(existing.date)) {
          existing.date = s.date;
          existing.tag = s.tag;
        }
      }
    }

    sections.sort(function (a, b) { return new Date(b.date) - new Date(a.date); });
    return sections;
  }

  /* ═══════════════ REPO DETECTION ═══════════════ */

  function detectRepo(loc) {
    if (typeof window.SITE_REPO === "object" && window.SITE_REPO &&
        window.SITE_REPO.owner && window.SITE_REPO.repo) {
      return { owner: window.SITE_REPO.owner, repo: window.SITE_REPO.repo };
    }
    const m = String(loc.hostname || "").match(/^([^.]+)\.github\.io$/i);
    if (m && m[1].toLowerCase() !== "pages") {
      const repo = (loc.pathname || "/").split("/")[1];
      if (repo) return { owner: m[1], repo: decodeURIComponent(repo).replace(/\.html$/, "").replace(/\/$/, "") };
    }
    return null;
  }

  return {
    KDF_ITER,
    PROGRESS_KEY,
    VIDEO_EXT,
    loadAllProgress,
    saveAllProgress,
    getCourseProgress,
    setLessonCompleted,
    setLastPlayed,
    calculateCourseStats,
    getOverallLearningStats,
    decryptEnc,
    isWebM,
    isMP4,
    detectVideoFormat,
    cachePut,
    getCachedVideoUrl,
    putCachedVideoBlob,
    getOrDecryptAsset,
    blobCache,
    fetchWithProgress,
    b64ToBytes,
    formatBytes,
    formatDate,
    splitAssetName,
    isEncryptedName,
    prettyTitle,
    cleanCourseTitle,
    normalizeCourseTitle,
    extractCourseMeta,
    generateBannerStyle,
    generateCourseCardImage,
    structureCurriculum,
    buildCourseModel,
    detectRepo
  };
});
