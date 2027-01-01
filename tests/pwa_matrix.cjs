// Reproducible production-build PWA verification matrix using synthetic fixtures only.
// Usage:
//   bunx nx run web:build
//   NODE_PATH=/path/to/playwright/node_modules node tests/pwa_matrix.cjs
// PWA_MATRIX_SCREENSHOTS=<dir> also saves the touch screenshots case 5b takes (light and dark).
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const path = require("node:path");
const { setTimeout: sleep } = require("node:timers/promises");

const WORKSPACE = path.resolve(__dirname, "..");
const OUTPUT_DIR = path.join(WORKSPACE, "apps/web/.output");

const IDS = {
  account1: "00000000-0000-4000-8000-000000000011",
  mail1: "00000000-0000-4000-8000-000000000101",
  conv1: "00000000-0000-4000-8000-000000000201",
  ctx1: "00000000-0000-4000-8000-000000000291",
  occ1: "00000000-0000-4000-8000-000000000301",
  calSource1: "00000000-0000-4000-8000-000000000311",
  task1: "00000000-0000-4000-8000-000000000401",
  prompt1: "00000000-0000-4000-8000-000000000501",
  pref1: "00000000-0000-4000-8000-000000000601",
};

const PRIVATE_SENTINEL = "Vertrauliche Synthetik-Abrechnung 2026";
// Case 6 bounds, each counted from its own start: until the in-flight sync request has reached the
// API, until the browser has requested the v2 service worker, from then until each tab has
// received controllerchange, and from the release of the sync request until its response.
const SYNC_ARRIVAL_WAIT_MS = 10000;
const SW_UPDATE_WAIT_MS = 15000;
const SW_CONTROLLER_WAIT_MS = 15000;
const SYNC_RESPONSE_WAIT_MS = 10000;

function formatControllerChangeFailure(tab1Change, workers1, tab2Change, workers2, v2RequestsAtWaitEnd) {
  const changeDetail = (tab, name, workers) =>
    `${name}: ${tab.changed ? "controller changed" : tab.updateFailure || (tab.candidateRedundant ? "candidate became redundant" : `no controllerchange within ${tab.waited} ms`)} (registration workers ${JSON.stringify(workers)})`;
  return `${changeDetail(tab1Change, "tab 1", workers1)}; ${changeDetail(tab2Change, "tab 2", workers2)}; v2 worker requests at end of wait: ${v2RequestsAtWaitEnd}`;
}

function describeTabWorkers(tab, timeoutMs = 500) {
  return tab.evaluate(async ms => {
    const describe = worker => {
      if (!worker) return Promise.resolve(null);
      return new Promise(resolve => {
        const channel = new MessageChannel();
        const finish = ver => { clearTimeout(timer); channel.port1.close(); resolve(`${worker.state}/${ver}`); };
        const timer = setTimeout(() => finish("unknown"), ms);
        channel.port1.onmessage = e => finish(e.data === "v1" || e.data === "v2" ? e.data : "unknown");
        try { worker.postMessage("matrix-version", [channel.port2]); } catch { finish("unknown"); }
      });
    };
    const diagnostics = (async () => {
      const reg = await navigator.serviceWorker.getRegistration();
      if (!reg) return null;
      const [installing, waiting, active] = await Promise.all([describe(reg.installing), describe(reg.waiting), describe(reg.active)]);
      return { installing, waiting, active };
    })();
    return Promise.race([diagnostics, new Promise(resolve => setTimeout(() => resolve("unknown"), Math.max(ms * 2, 1000)))]);
  }, timeoutMs).catch(() => "unknown");
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

async function waitForHttp(url) {
  for (let i = 0; i < 60; i++) {
    try {
      const r = await fetch(url);
      if (r.status > 0) return;
    } catch {}
    await new Promise(r => setTimeout(r, 100));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

function startNitro(serverEntry, port) {
  const child = spawn("node", [serverEntry], {
    cwd: path.dirname(path.dirname(serverEntry)),
    env: {
      ...process.env,
      NODE_ENV: "production",
      HOST: "127.0.0.1",
      PORT: String(port),
      APP_NAME: "liam-e",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let logs = "";
  child.stdout.on("data", d => { logs = (logs + d).slice(-4000); });
  child.stderr.on("data", d => { logs = (logs + d).slice(-4000); });
  return { child, logs: () => logs };
}

function createSyntheticApiHandler() {
  const now = "2026-11-21T09:00:00Z";
  let syncHold = null;
  let navigationFixture = false;
  const handler = (req, res) => {
    const u = new URL(req.url, "http://127.0.0.1");
    const p = u.pathname;
    const json = (status, data) => {
      res.writeHead(status, {
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify(data));
    };

    if (p === "/api/health") return json(200, { status: "ok", deps: { database: { reachable: true }, mistral: { configured: false } } });
    if (p === "/api/v1/settings/ui") {
      return json(200, { locale: "browser", revision: 1, swipe_left: "archive", swipe_right: "toggle_read", updated_at: now });
    }
    if (p === "/api/v1/settings") {
      return json(200, { personalization: { use_preferences: false, suggest_preferences: false, version: 1 } });
    }
    if (p === "/api/v1/settings/chat") return json(200, { account_ids: [IDS.account1], version: 1 });
    if (p === "/api/v1/settings/calendar") return json(200, { default_source_id: IDS.calSource1, version: 1 });
    if (p === "/api/v1/mail/summary") {
      return json(200, {
        accounts: [{
          id: IDS.account1,
          display_name: "Privat",
          email_address: "privat@example.org",
          provider: navigationFixture ? "google" : "imap",
          connection: navigationFixture ? "oauth" : "imap",
          state: "ok",
          error_code: "",
          last_sync_at: now,
          unread: 1,
          color_index: 0,
        }],
        unread_total: 1,
        newsletter_senders: 1,
        last_sync_at: now,
        mail_scope_version: 1,
      });
    }
    if (p === "/api/v1/mail/sync") {
      if (u.searchParams.get("hold") === "1" && syncHold) {
        syncHold(() => json(200, { queued: 0 }));
        return;
      }
      return json(200, { queued: 0 });
    }
    if (p === "/api/v1/mail/accounts") {
      return json(200, [{
        id: IDS.account1,
        auth_type: "imap_password",
        chat_eligibility: "eligible",
        color_index: 0,
        connection: "imap",
        created_at: now,
        display_name: "Privat",
        email_address: "privat@example.org",
        error_code: "",
        is_active: true,
        last_sync_at: now,
        message_count: 1,
        provider: "imap",
        state: "ok",
        unread: 1,
        updated_at: now,
      }]);
    }
    if (p === "/api/v1/mail/accounts/options") {
      return json(200, { gmail_connector: false, google_oauth: false, microsoft_oauth: false, outlook_connector: false, imap_presets: [] });
    }
    if (p === "/api/v1/mail/connectors") return json(200, []);
    if (p === "/api/v1/mail/folders" && navigationFixture) {
      return json(200, [{ id: "app-projects", name: "Ablage", kind: "folder" }]);
    }
    if (p === "/api/v1/mail/navigation") {
      return json(200, { accounts: { [IDS.account1]: {} }, app: navigationFixture ? { "app-projects": 1 } : {} });
    }
    if (p === `/api/v1/mail/navigation/${IDS.account1}`) {
      const nodes = navigationFixture ? [
        { id: "Label_1", target: "Label_1", name: "Projekte", path: "Projekte", kind: "label", unread: 1 },
        { id: "Label_2", target: "Label_2", parent_id: "Label_1", name: "Frühling", path: "Projekte/Frühling", kind: "label", unread: 1 },
        { id: "Label_3", target: "Label_3", parent_id: "Label_1", name: "Sommer", path: "Projekte/Sommer", kind: "label", unread: 0 },
      ] : [];
      return json(200, { status: "ready", nodes, unread: nodes.length ? 1 : 0 });
    }
    if (p === "/api/v1/mail/messages") {
      return json(200, {
        items: [{
          id: IDS.mail1,
          account_id: IDS.account1,
          color_index: 0,
          deadline: "2026-11-28",
          folder: "INBOX",
          has_attachments: true,
          internal_date: now,
          is_flagged: true,
          is_read: false,
          needs_reply: true,
          sender_address: "absender@example.com",
          sender_name: "Test Absender",
          snippet: PRIVATE_SENTINEL,
          subject: PRIVATE_SENTINEL,
        }],
        next_cursor: null,
      });
    }
    if (p === `/api/v1/mail/messages/${IDS.mail1}/actions` && req.method === "POST") {
      return json(200, {
        action_id: "00000000-0000-4000-8000-000000000701",
        message: {
          id: IDS.mail1, account_id: IDS.account1, color_index: 0, has_attachments: false, internal_date: now,
          is_flagged: false, is_read: true, needs_reply: false, sender_address: "absender@example.com",
          sender_name: "Test Absender", snippet: PRIVATE_SENTINEL, subject: PRIVATE_SENTINEL,
        },
      });
    }
    if (p === `/api/v1/mail/messages/${IDS.mail1}`) {
      return json(200, {
        id: IDS.mail1,
        account_id: IDS.account1,
        attachments: [{ name: "Beleg.pdf", size: 12345, content_type: "application/pdf" }],
        body_text: `${PRIVATE_SENTINEL}\n\nDies ist eine rein synthetische Test-Mail fuer die PWA-Matrix.`,
        can_show_original: false,
        can_unsubscribe: false,
        cc: [],
        color_index: 0,
        deadline: "2026-11-28",
        folder: "inbox",
        has_attachments: true,
        internal_date: now,
        is_flagged: true,
        is_read: false,
        local_reference_only: false,
        needs_reply: true,
        reply_to: [],
        sender_address: "absender@example.com",
        sender_name: "Test Absender",
        snippet: PRIVATE_SENTINEL,
        subject: PRIVATE_SENTINEL,
        thread_id: "seed-thread-1",
        to: ["privat@example.org"],
      });
    }
    if (p === `/api/v1/mail/messages/${IDS.mail1}/insight`) {
      return json(200, {
        created_at: now,
        deadline: "2026-11-28",
        followups: ["Antwort entwerfen"],
        model: "mistral-small-latest",
        needs_reply: true,
        points: ["Synthetischer Pruefpunkt eins."],
      });
    }
    if (p === "/api/v1/chat/conversations") {
      return json(200, [{
        id: IDS.conv1,
        account_scope_json: JSON.stringify({ account_ids: [IDS.account1], selection: null }),
        created_at: now,
        model: "mistral-small-latest",
        prompt_revision_id: null,
        title: "Synthetische Unterhaltung mit einem sehr langen Titel zum Testen der Kopfzeile",
        updated_at: now,
        version: 1,
      }]);
    }
    if (p === "/api/v1/chat/history") {
      const context = {
        id: IDS.ctx1,
        account_scope_json: JSON.stringify({ account_ids: [IDS.account1], selection: null }),
        app_prompt_version: "8",
        calendar_scope_json: JSON.stringify([IDS.calSource1]),
        calendar_sources_replaced: false,
        mail_scope_version: 1,
        preference_revision_id: null,
        preference_revision_ids_json: "[]",
        preferences_enabled: false,
        prompt_hash: null,
        prompt_revision_id: null,
        revoked: false,
        task_scope_json: JSON.stringify({ source: "none" }),
      };
      return json(200, [
        {
          id: "00000000-0000-4000-8000-000000000211",
          conversation_id: IDS.conv1,
          role: "user",
          content: "Fasse meine Test-Mails zusammen.",
          created_at: now,
          context,
          extras: {},
          proposal: null,
          proposal_status: "",
          stopped: false,
          tool_name: "",
        },
        {
          id: "00000000-0000-4000-8000-000000000212",
          conversation_id: IDS.conv1,
          role: "assistant",
          content: "Hier ist deine synthetische Zusammenfassung fuer die PWA-Pruefung.",
          created_at: now,
          context,
          extras: { model: "mistral-small-latest", suggestions: ["Mehr Details zeigen"] },
          proposal: null,
          proposal_status: "",
          stopped: false,
          tool_name: "",
        },
      ]);
    }
    if (p === "/api/v1/chat/models") {
      return json(200, [{ id: "mistral-small-latest", label: "Mistral Small", description: "Schnell", is_default: true, recommended: true, availability: "available", group: "general" }]);
    }
    if (p === "/api/v1/prompts") {
      return json(200, [{ id: IDS.prompt1, name: "Kurzantwort", text: "Antworte kurz.", revision_id: "00000000-0000-4000-8000-000000000511", content_hash: "abc", version: 1, updated_at: now }]);
    }
    if (p === `/api/v1/prompts/${IDS.prompt1}`) {
      return json(200, { id: IDS.prompt1, name: "Kurzantwort", text: "Antworte kurz.", revision_id: "00000000-0000-4000-8000-000000000511", content_hash: "abc", version: 1, updated_at: now, revisions: [] });
    }
    if (p === "/api/v1/preferences") {
      return json(200, [{ id: IDS.pref1, key: "answer_length", scope: "*", value: "Kurz", status: "active", source: "manual", revision_id: "00000000-0000-4000-8000-000000000611", version: 1, confirmed_at: now }]);
    }
    if (p === "/api/v1/preferences/candidates") return json(200, []);
    if (p === "/api/v1/skills") return json(200, [{
      id: "skill-test", slug: "test_skill", origin: "custom", status: "active",
      name: "Synthetisches Morgen-Briefing fuer den Posteingang", description: "Synthetic skill", version: 1, revision_id: "skill-rev-test",
      instructions: "Synthetic instructions", content_hash: "synthetic", updated_at: now,
      workflow_steps: [{ id: "step", title: "Test step", description: "Synthetic step", tool_names: [] }],
      allowed_tools: [],
    }]);
    if (p === "/api/v1/audio/capabilities") return json(200, { stt: { status: "disabled", formats: [] }, tts: { status: "disabled", formats: [] } });
    if (p === "/api/v1/calendar/sources") {
      return json(200, [{
        id: IDS.calSource1,
        name: "Testkalender",
        provider: "google",
        is_active: true,
        capabilities: ["read"],
        chat_access: "read_only",
        coverage_start: "2026-10-01",
        coverage_end: "2027-05-01",
        incomplete: false,
        last_success_at: now,
        last_checked_at: now,
        last_error: null,
        data_revision: 1,
      }]);
    }
    if (p === "/api/v1/calendar/occurrences") {
      return json(200, {
        items: [{
          id: IDS.occ1,
          event_id: "evt-1",
          source_id: IDS.calSource1,
          title: "Synthetischer Termin",
          start_at: "2026-11-21T10:00:00Z",
          end_at: "2026-11-21T11:00:00Z",
          start_date: null,
          end_date: null,
          timezone: "Europe/Berlin",
          editable: false,
        }],
        next_cursor: null,
      });
    }
    if (p === `/api/v1/calendar/occurrences/${IDS.occ1}/live`) {
      return json(200, {
        occurrence_id: IDS.occ1,
        source_id: IDS.calSource1,
        title: "Synthetischer Termin",
        start_at: "2026-11-21T10:00:00Z",
        end_at: "2026-11-21T11:00:00Z",
        timezone: "Europe/Berlin",
        editable: false,
        reason: "calendar_not_writable",
      });
    }
    if (p === "/api/v1/tasks") {
      return json(200, {
        items: [{
          id: IDS.task1,
          title: "Synthetische Aufgabe",
          description: "Pruefaufgabe",
          archived: false,
          complete: true,
          version: 1,
          source_account_id: null,
          source_message_id: null,
          schedule: { timezone: "Europe/Berlin", rrule: null },
        }],
        next_cursor: null,
        window: { due_from: "2026-11-01", due_to: "2026-12-31" },
      });
    }
    if (p === "/api/v1/tasks/occurrences") {
      return json(200, {
        items: [{
          id: "00000000-0000-4000-8000-000000000411",
          series_id: IDS.task1,
          revision_id: "00000000-0000-4000-8000-000000000412",
          occurrence_key: "2026-11-21",
          due_local: "2026-11-21",
          due_at: null,
          status: "open",
          version: 1,
        }],
        next_cursor: null,
      });
    }
    if (p === `/api/v1/tasks/${IDS.task1}`) {
      return json(200, {
        series: {
          id: IDS.task1,
          title: "Synthetische Aufgabe",
          description: "Pruefaufgabe",
          archived: false,
          complete: true,
          version: 1,
          source_account_id: null,
          source_message_id: null,
          schedule: { timezone: "Europe/Berlin", rrule: null },
        },
        occurrences: {
          items: [{
            id: "00000000-0000-4000-8000-000000000411",
            series_id: IDS.task1,
            revision_id: "00000000-0000-4000-8000-000000000412",
            occurrence_key: "2026-11-21",
            due_local: "2026-11-21",
            due_at: null,
            status: "open",
            version: 1,
          }],
          next_cursor: null,
        },
        window: { due_from: "2026-11-01", due_to: "2026-12-31" },
      });
    }
    if (p === "/api/v1/tasks/reconcile") {
      return json(200, { series_id: IDS.task1, revision_id: "00000000-0000-4000-8000-000000000412", cursor: "done", target: "2026-12-31", complete: true });
    }
    return json(404, { detail: { code: "not_found" } });
  };
  // Keeps the next `?hold=1` sync request open until the test releases it. `arrived` settles once
  // the request has reached this handler.
  handler.holdSync = () => {
    let answer;
    const arrived = new Promise(resolve => {
      syncHold = respond => {
        syncHold = null;
        answer = respond;
        resolve();
      };
    });
    return { arrived, release: () => answer?.() };
  };
  handler.setNavigationFixture = enabled => { navigationFixture = enabled; };
  return handler;
}

async function run() {
  const { chromium } = require("playwright");
  assert.ok(fs.existsSync(path.join(OUTPUT_DIR, "server/index.mjs")), "apps/web/.output missing; run bunx nx run web:build first");

  const assetsDir = path.join(OUTPUT_DIR, "public/assets");
  const scripts = fs.readdirSync(assetsDir).filter(f => f.endsWith(".js"));
  const scriptText = new Map(scripts.map(f => [f, fs.readFileSync(path.join(assetsDir, f), "utf8")]));
  // The /tasks route chunk is the `tasks-<hash>.js` file loaded through a dynamic import. A shared
  // task module carries the same prefix but is imported statically.
  const lazyTasks = /import\(\s*[`'"]\.\/(tasks-[A-Za-z0-9_-]+\.js)[`'"]\s*\)/;
  const v1TasksChunk = scripts.map(f => scriptText.get(f).match(lazyTasks)?.[1]).find(Boolean);
  assert.ok(v1TasksChunk && scripts.includes(v1TasksChunk), "the build has no lazily imported tasks route chunk");
  // A real rebuild that changes a chunk also changes the hash of every chunk importing it, so v2
  // renames the route chunk and its transitive importers. Renaming only the route chunk would let
  // the browser reuse an immutable cached v1 importer that still names the removed file.
  const renamed = new Set([v1TasksChunk]);
  for (let grew = true; grew;) {
    grew = false;
    for (const f of scripts) {
      if (!renamed.has(f) && [...renamed].some(name => scriptText.get(f).includes(name))) {
        renamed.add(f);
        grew = true;
      }
    }
  }
  const v2Names = new Map([...renamed].map(f => [f, f.replace(/\.js$/, "V2.js")]));
  const v1Names = new Map([...v2Names].map(([v1, v2]) => [v2, v1]));
  const byLength = [...v2Names.keys()].sort((a, b) => b.length - a.length);
  const toV2 = text => byLength.reduce((out, name) => out.replaceAll(name, v2Names.get(name)), text);
  const v1SwText = fs.readFileSync(path.join(OUTPUT_DIR, "public/service-worker.js"), "utf8");

  const webPort = await freePort();
  const proxyPort = await freePort();
  let version = "v1";
  // Only Case 6 tags /service-worker.js with a diagnostic version handler; Cases 1-5 and 7 serve
  // Nitro's unmodified built response verbatim so headers and content are checked as built.
  let swTag = null;
  let v2WorkerRequests = 0;

  const nitro = startNitro(path.join(OUTPUT_DIR, "server/index.mjs"), webPort);
  const apiHandler = createSyntheticApiHandler();

  const proxy = http.createServer((req, res) => {
    if (req.url === "/api" || req.url.startsWith("/api/")) return apiHandler(req, res);

    const reqVersion = version;
    const reqSwTag = req.url === "/service-worker.js" ? swTag : null;
    if (reqSwTag === "v2") v2WorkerRequests++;

    const assetName = req.url.startsWith("/assets/") ? req.url.slice("/assets/".length) : null;
    if (reqVersion === "v2" && assetName && v2Names.has(assetName)) {
      res.writeHead(404, { "Content-Type": "text/plain" });
      res.end("stale v1 chunk gone in v2");
      return;
    }

    let upstreamPath = req.url;
    if (reqVersion === "v2" && assetName && v1Names.has(assetName)) {
      upstreamPath = `/assets/${v1Names.get(assetName)}`;
    }

    const fwdHeaders = { ...req.headers };
    if (reqVersion === "v2" || reqSwTag !== null) {
      delete fwdHeaders["accept-encoding"];
      delete fwdHeaders["if-none-match"];
      delete fwdHeaders["if-modified-since"];
    }

    const upstream = http.request(
      { host: "127.0.0.1", port: webPort, method: req.method, path: upstreamPath, headers: fwdHeaders },
      incoming => {
        const ct = incoming.headers["content-type"] || "";
        if (reqSwTag !== null) {
          const chunks = [];
          incoming.on("data", c => chunks.push(c));
          incoming.on("end", () => {
            const text = Buffer.concat(chunks).toString("utf8") +
              `\n/* matrix-${reqSwTag} */\nself.addEventListener("message", e => { if (e.data === "matrix-version" && e.ports[0]) e.ports[0].postMessage("${reqSwTag}"); });\n`;
            const headers = { ...incoming.headers, "content-length": String(Buffer.byteLength(text)) };
            delete headers["content-encoding"];
            delete headers["etag"];
            delete headers["last-modified"];
            res.writeHead(incoming.statusCode, headers);
            res.end(text);
          });
          return;
        }
        if (reqVersion === "v2" && (ct.includes("text/html") || ct.includes("javascript"))) {
          const chunks = [];
          incoming.on("data", c => chunks.push(c));
          incoming.on("end", () => {
            const text = toV2(Buffer.concat(chunks).toString("utf8"));
            const headers = { ...incoming.headers, "content-length": String(Buffer.byteLength(text)) };
            delete headers["content-encoding"];
            res.writeHead(incoming.statusCode, headers);
            res.end(text);
          });
          return;
        }
        res.writeHead(incoming.statusCode, incoming.headers);
        incoming.pipe(res);
      }
    );
    upstream.on("error", err => res.destroy(err));
    req.pipe(upstream);
  });

  await new Promise(resolve => proxy.listen(proxyPort, "127.0.0.1", resolve));
  const origin = `http://localhost:${proxyPort}`;

  let browser;
  const pass = (name, detail = "") => console.log(`[PASS] ${name}${detail ? ` :: ${detail}` : ""}`);

  try {
    await waitForHttp(`http://127.0.0.1:${webPort}/`);

    // 1 + 2. Static PWA routes, headers, HTML tags, manifest
    const swHeadRes = await fetch(`${origin}/service-worker.js`);
    assert.equal(swHeadRes.status, 200);
    assert.ok((swHeadRes.headers.get("content-type") || "").includes("javascript"));
    assert.equal(swHeadRes.headers.get("cache-control"), "no-cache");
    assert.equal(await swHeadRes.text(), v1SwText, "case 1 must check Nitro's unmodified built service worker");

    const manifestRes = await fetch(`${origin}/manifest.webmanifest`);
    assert.equal(manifestRes.status, 200);
    assert.equal(manifestRes.headers.get("content-type"), "application/manifest+json");
    assert.equal(manifestRes.headers.get("cache-control"), "no-cache");
    const manifest = await manifestRes.json();
    assert.equal(manifest.display, "standalone");
    assert.equal(manifest.start_url, "/");
    assert.equal(manifest.scope, "/");
    assert.ok(manifest.icons.every(i => !i.purpose.includes(" ")));

    for (const icon of ["/app-180.png", "/app-192.png", "/app-512.png", "/favicon.svg"]) {
      const r = await fetch(`${origin}${icon}`);
      assert.equal(r.status, 200, icon);
    }
    const html = await (await fetch(`${origin}/`, { headers: { "Accept-Language": "de-DE,de;q=0.9" } })).text();
    assert.ok(html.includes("viewport-fit=cover"));
    assert.ok(html.includes("interactive-widget=resizes-content"));
    assert.ok(html.includes('name="apple-mobile-web-app-capable"'));
    assert.ok(html.includes('name="apple-mobile-web-app-title"'));
    assert.ok(html.includes('crossorigin="use-credentials"'));
    pass("1+2 Static PWA routes, headers & HTML head");

    // 2. Chromium installability & SW scope
    browser = await chromium.launch({ executablePath: process.env.PWA_MATRIX_CHROMIUM, headless: true });
    const context = await browser.newContext({
      locale: "de-DE",
      viewport: { width: 390, height: 844 },
      hasTouch: true,
      isMobile: true,
      serviceWorkers: "allow",
    });
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    await page.goto(`${origin}/`, { waitUntil: "networkidle" });

    // A real layout at the narrowest phone width catches selectors that no longer match the chips.
    await page.setViewportSize({ width: 320, height: 844 });
    const composer = page.locator(".le-composer textarea");
    await composer.fill("/test_skill");
    await page.getByRole("option", { name: /Synthetisches Morgen-Briefing/ }).click();
    const actions = page.locator(".le-composer-active-actions");
    const short = actions.locator(".le-steps-short");
    const full = actions.locator(".le-steps-full");
    await short.waitFor({ state: "visible" });
    assert.equal(await short.innerText(), "1");
    assert.equal(await full.isVisible(), false, "full steps label is hidden at 320 px");
    const chips = actions.locator("button.le-chip");
    assert.equal(await chips.count(), 2);
    const first = await chips.nth(0).boundingBox();
    const second = await chips.nth(1).boundingBox();
    assert.ok(first && second && Math.abs(first.y - second.y) < 1 && first.x + first.width <= second.x + 1,
      "duration and steps chips share a row at 320 px");

    // Rendered proof for #282: at 640 px and wider the banner uses its single-row grid, restores
    // the full steps label, and keeps both chips on one row beside the tag and close button.
    // Wait for the tablet sidebar to mount after the 640 px breakpoint change and capture all four
    // boxes in one frame so the resize re-render cannot land between separate boundingBox() calls.
    await page.setViewportSize({ width: 640, height: 844 });
    await Promise.all([
      full.waitFor({ state: "visible" }),
      page.locator(".le-app > .le-side").waitFor({ state: "visible" }),
    ]);
    assert.equal(await short.isVisible(), false, "compact steps label is hidden at 640 px");
    const { tagWide, firstWide, secondWide, closeWide } = await page.evaluate(() => {
      const box = el => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { x: r.x, y: r.y, width: r.width, height: r.height };
      };
      const rowChips = document.querySelectorAll(".le-composer-active-actions button.le-chip");
      return {
        tagWide: box(document.querySelector(".le-composer-active-row > .le-tag")),
        firstWide: box(rowChips[0]),
        secondWide: box(rowChips[1]),
        closeWide: box(document.querySelector(".le-composer-active-close")),
      };
    });
    assert.ok(firstWide && secondWide && Math.abs(firstWide.y - secondWide.y) < 1 && firstWide.x + firstWide.width <= secondWide.x + 1,
      "duration and steps chips share a row at 640 px");
    assert.ok(tagWide && closeWide && tagWide.x + tagWide.width <= firstWide.x + 1 && secondWide.x + secondWide.width <= closeWide.x + 1,
      "tag, chips and close button share the desktop row at 640 px");

    await page.reload({ waitUntil: "networkidle" });
    await page.setViewportSize({ width: 390, height: 844 });
    pass("Composer skill chips fit on one row at 320 px and 640 px");

    const cdp = await context.newCDPSession(page);
    const cdpManifest = await cdp.send("Page.getAppManifest");
    assert.deepEqual(cdpManifest.errors, []);
    const installability = await cdp.send("Page.getInstallabilityErrors").catch(() => ({ installabilityErrors: [] }));
    assert.deepEqual(installability.installabilityErrors, []);
    pass("1 Chromium installability", cdpManifest.url);

    const swReg = await page.evaluate(async () => {
      const reg = await navigator.serviceWorker.ready;
      return {
        scope: reg.scope,
        updateViaCache: reg.updateViaCache,
        scriptURL: reg.active?.scriptURL,
        controller: Boolean(navigator.serviceWorker.controller),
      };
    });
    assert.equal(swReg.scope, `${origin}/`);
    assert.equal(swReg.updateViaCache, "none");
    assert.equal(swReg.scriptURL, `${origin}/service-worker.js`);
    assert.equal(swReg.controller, true);
    // Negative check (#286): the unmodified built worker has no matrix-version handler, so the
    // diagnostic probe must report it as "unknown", never mislabel a non-responding worker as "v1".
    assert.deepEqual(await describeTabWorkers(page, 150), { installing: null, waiting: null, active: "activated/unknown" });
    pass("2 SW registration, scope & immediate claim");

    // 3. Home-screen start, theme before paint & locale
    await page.evaluate(() => localStorage.setItem("liam-e-theme", "dark"));
    await page.reload({ waitUntil: "networkidle" });
    const startInfo = await page.evaluate(() => ({
      dataTheme: document.documentElement.getAttribute("data-theme"),
      title: document.title,
      lang: document.documentElement.lang,
    }));
    assert.equal(startInfo.dataTheme, "dark");
    assert.equal(startInfo.title, "liam-e");
    assert.equal(startInfo.lang, "de");
    await page.evaluate(() => localStorage.removeItem("liam-e-theme"));
    pass("3 Standalone start_url, theme & locale");

    // 4. Deep links & return without browser chrome
    const deepLinks = [
      { url: `/mail/${IDS.mail1}`, expectText: PRIVATE_SENTINEL, backSelector: 'button[aria-label="Zurück zum Posteingang"]', backPath: "/mail" },
      { url: `/calendar/${IDS.occ1}`, expectText: "Synthetischer Termin", backSelector: "a.le-calendar-back", backPath: "/calendar" },
      { url: `/tasks/${IDS.task1}`, expectText: "Synthetische Aufgabe", backSelector: 'a[href="/tasks"]', backPath: "/tasks" },
      { url: `/settings/prompts/${IDS.prompt1}`, expectText: "Vorlage bearbeiten", backSelector: 'a[href="/settings/prompts"]', backPath: "/settings/prompts" },
      { url: `/settings/preferences/${IDS.pref1}`, expectText: "Bearbeiten", backSelector: 'a[href="/settings/preferences"]', backPath: "/settings/preferences" },
      { url: "/nicht-vorhanden", expectText: "Diese Seite gibt es nicht", backSelector: 'a[href="/"]', backPath: "/" },
    ];
    for (const dl of deepLinks) {
      await page.goto(`${origin}${dl.url}`, { waitUntil: "networkidle" });
      await page.getByText(dl.expectText, { exact: false }).first().waitFor();
      await page.locator(dl.backSelector).first().click();
      await page.waitForFunction(expected => location.pathname === expected, dl.backPath);
    }
    await page.goto(`${origin}/chat/${IDS.conv1}`, { waitUntil: "networkidle" });
    await page.locator(".le-composer textarea").waitFor();
    await page.getByRole("button", { name: "Menü öffnen" }).click();
    await page.getByRole("dialog", { name: "Menü" }).getByRole("link", { name: /Posteingang/ }).click();
    await page.waitForFunction(() => location.pathname === "/mail");
    pass("4 Deep links & standalone return paths");

    // 5. Portrait, compact, keyboard-open and landscape viewports + floating menu + touch targets
    for (const vp of [
      { width: 390, height: 844 },
      { width: 320, height: 568 },
      { width: 390, height: 420 },
      { width: 844, height: 390 },
    ]) {
      await page.setViewportSize(vp);
      for (const route of ["/", `/chat/${IDS.conv1}`, "/mail", "/calendar", "/tasks", "/accounts", "/settings/language"]) {
        await page.goto(`${origin}${route}`, { waitUntil: "networkidle" });
        const metrics = await page.evaluate(() => {
          const doc = document.documentElement;
          const composer = document.querySelector(".le-composer textarea")?.getBoundingClientRect();
          const send = document.querySelector(".le-send")?.getBoundingClientRect();
          const topbar = document.querySelector(".le-topbar")?.getBoundingClientRect();
          return {
            overflowX: doc.scrollWidth > window.innerWidth,
            composerClipped: composer ? composer.bottom > window.innerHeight + 1 || composer.right > window.innerWidth + 1 : false,
            sendClipped: send ? send.bottom > window.innerHeight + 1 || send.right > window.innerWidth + 1 : false,
            topbarHidden: topbar ? topbar.top < 0 : false,
          };
        });
        assert.equal(metrics.overflowX, false, `overflowX on ${route} ${vp.width}x${vp.height}`);
        assert.equal(metrics.composerClipped, false, `composerClipped on ${route} ${vp.width}x${vp.height}`);
        assert.equal(metrics.sendClipped, false, `sendClipped on ${route} ${vp.width}x${vp.height}`);
        assert.equal(metrics.topbarHidden, false, `topbarHidden on ${route} ${vp.width}x${vp.height}`);
      }
    }
    await page.setViewportSize({ width: 320, height: 568 });
    await page.goto(`${origin}/`, { waitUntil: "networkidle" });
    await page.locator(".le-model-control button").first().click();
    const menuRect = await page.locator(".le-menu").boundingBox();
    assert.ok(menuRect && menuRect.x >= 0 && menuRect.y >= 0 && menuRect.x + menuRect.width <= 320 && menuRect.y + menuRect.height <= 568);
    pass("5 Portrait, compact, keyboard-open & landscape viewports + menu bounds");

    // Folder links and disclosure buttons are independently operable at both layouts.
    apiHandler.setNavigationFixture(true);
    for (const mobile of [false, true]) {
      const navContext = await browser.newContext({
        locale: "de-DE", hasTouch: mobile, isMobile: mobile, serviceWorkers: "block",
        viewport: { width: mobile ? 390 : 1280, height: 844 },
      });
      try {
        const navPage = await navContext.newPage();
        const drawer = navPage.getByRole("dialog", { name: "Menü" });
        const openDrawer = async () => {
          await navPage.getByRole("button", { name: "Menü öffnen" }).tap();
          // A fractional translation during the slide can round a 44 px bounding box below 44.
          await drawer.evaluate(element => Promise.all(element.getAnimations().map(animation => animation.finished)));
        };
        for (const theme of ["light", "dark"]) {
          await navPage.goto(`${origin}/mail`, { waitUntil: "networkidle" });
          await navPage.evaluate(mode => localStorage.setItem("liam-e-theme", mode), theme);
          await navPage.reload({ waitUntil: "networkidle" });
          assert.equal(await navPage.locator("html").getAttribute("data-theme"), theme);
          if (mobile) await openDrawer();
          await navPage.getByRole("link", { name: "Ablage 1 ungelesen" }).waitFor();
          const account = navPage.getByRole("group", { name: "Privat" });
          const parent = account.getByRole("link", { name: /^Projekte 1 ungelesen/ });
          const expand = account.getByRole("button", { name: "Projekte aufklappen" });
          const child = account.getByRole("link", { name: "Frühling 1 ungelesen" });
          assert.equal(await expand.getAttribute("aria-expanded"), "false");
          assert.equal(await child.isVisible(), false);
          const initial = navPage.url();
          if (mobile) {
            const box = await expand.boundingBox();
            assert.ok(box && box.width >= 44 && box.height >= 44,
              `folder toggle must be at least 44 × 44 px at 390 px (${theme}): ${JSON.stringify(box)}`);
            await expand.tap();
          } else {
            await expand.focus();
            await expand.press("Enter");
            assert.equal(await account.getByRole("button", { name: "Projekte zuklappen" })
              .evaluate(button => button.matches(":focus-visible")), true);
          }
          await child.waitFor();
          assert.equal(await expand.count(), 0);
          assert.equal(navPage.url(), initial);
          assert.ok(await account.getByRole("link", { name: "Sommer nichts ungelesen" }).isVisible());
          assert.equal(await navPage.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
          if (mobile) {
            if (process.env.PWA_MATRIX_SCREENSHOTS) {
              fs.mkdirSync(process.env.PWA_MATRIX_SCREENSHOTS, { recursive: true });
              await drawer.screenshot({
                path: path.join(process.env.PWA_MATRIX_SCREENSHOTS, `mail-navigation-${theme}.png`),
              });
            }
            await child.tap();
          } else {
            await child.focus();
            await child.press("Enter");
          }
          await navPage.waitForFunction(() => new URL(location.href).searchParams.get("provider_label") === "Label_2");
          if (mobile) await openDrawer();
          assert.equal(await child.getAttribute("aria-current"), "page");
          assert.equal(await parent.getAttribute("aria-current"), null);
          const collapse = account.getByRole("button", { name: "Projekte zuklappen" });
          if (mobile) await collapse.tap();
          else await collapse.press("Space");
          await child.waitFor({ state: "hidden" });
          assert.equal(new URL(navPage.url()).searchParams.get("provider_label"), "Label_2");
        }
      } finally {
        await navContext.close();
      }
    }
    apiHandler.setNavigationFixture(false);
    pass("Mail navigation tree on desktop and at 390 px, light and dark");

    // 5b. Notice links with a coarse pointer (#373): the 44 px hit area must not move the drawn
    // label, must take taps over its whole height, and the "Letzte Aktionen" menu must not cover
    // it. Archive the synthetic mail, then measure the toast's "Rückgängig" against its text, in the
    // light and the dark theme; then mark it read and archive it, and open the menu of both actions.
    await page.setViewportSize({ width: 390, height: 844 });
    const settle = () => page.evaluate(() => Promise.all(document.getAnimations().map(animation => animation.finished)));
    const rowAction = async name => {
      await page.getByRole("button", { name: /^Weitere Aktionen zu / }).first().click();
      await page.getByRole("menuitem", { name }).click();
    };
    // Whether every point down the middle of the target, edge to edge, hits the target itself.
    const takesTaps = selector => page.evaluate(selector => {
      const target = document.querySelector(selector);
      const hit = target.getBoundingClientRect();
      const x = hit.left + hit.width / 2;
      const points = [hit.top + 0.5, hit.top + hit.height / 2, hit.bottom - 0.5];
      return points.every(y => target.contains(document.elementFromPoint(x, y)));
    }, selector);
    for (const theme of ["light", "dark"]) {
      await page.goto(`${origin}/mail`, { waitUntil: "networkidle" });
      await page.evaluate(value => localStorage.setItem("liam-e-theme", value), theme);
      await page.reload({ waitUntil: "networkidle" });
      await rowAction("Archivieren");
      await page.locator(".le-inbox-toast .le-notice .le-link").first().waitFor();
      await settle();
      const toast = await page.evaluate(() => {
        const link = document.querySelector(".le-inbox-toast .le-notice .le-link");
        const text = document.querySelector(".le-inbox-toast .le-notice .le-inbox-toast-text");
        const notice = link.closest(".le-notice");
        const label = document.createRange();
        label.selectNodeContents(link);
        const centre = rect => rect.top + rect.height / 2;
        const hit = link.getBoundingClientRect();
        const box = notice.getBoundingClientRect();
        const lineHeight = parseFloat(getComputedStyle(text).lineHeight);
        const padding = parseFloat(getComputedStyle(notice).paddingTop) + parseFloat(getComputedStyle(notice).paddingBottom);
        return {
          coarse: matchMedia("(pointer: coarse)").matches,
          offset: Math.abs(centre(label.getBoundingClientRect()) - centre(text.getBoundingClientRect())),
          hit: [hit.width, hit.height],
          oneLine: Math.abs(box.height - (lineHeight + padding)) < 1,
          inside: box.left >= 0 && box.right <= window.innerWidth && box.top >= 0 && box.bottom <= window.innerHeight,
        };
      });
      if (process.env.PWA_MATRIX_SCREENSHOTS) {
        // Optional evidence for UI pull requests: the toast as a phone shows it.
        fs.mkdirSync(process.env.PWA_MATRIX_SCREENSHOTS, { recursive: true });
        await page.locator(".le-inbox-toast").screenshot({ path: path.join(process.env.PWA_MATRIX_SCREENSHOTS, `toast-${theme}.png`) });
      }
      assert.equal(toast.coarse, true, `coarse pointer (${theme})`);
      assert.ok(toast.offset <= 2, `undo label ${toast.offset.toFixed(1)} px off the toast text (${theme})`);
      assert.ok(toast.hit[0] >= 44 - 0.01 && toast.hit[1] >= 44 - 0.01, `undo hit area ${toast.hit.join(" x ")} (${theme})`);
      assert.equal(await takesTaps(".le-inbox-toast .le-notice .le-link"), true, `undo takes taps over its full height (${theme})`);
      assert.equal(toast.oneLine, true, `toast keeps one text line (${theme})`);
      assert.equal(toast.inside, true, `toast inside the viewport (${theme})`);

      // Two actions: the toast offers "Letzte Aktionen (2)", whose menu opens above it.
      await page.reload({ waitUntil: "networkidle" });
      await rowAction("Als gelesen markieren");
      await page.locator(".le-inbox-toast .le-notice .le-link").first().waitFor();
      await rowAction("Archivieren");
      const recent = page.getByRole("button", { name: "Letzte Aktionen (2)" });
      await recent.waitFor();
      // The toast rises in with a scale (`le-rise`), which makes its box a little smaller while it
      // runs: measure only after every animation on it has ended.
      await page.evaluate(() => Promise.all(document.querySelector(".le-inbox-toast").getAnimations({ subtree: true }).map(animation => animation.finished.catch(() => undefined))));
      const recentHit = await recent.boundingBox();
      assert.ok(recentHit && recentHit.width >= 44 - 0.01 && recentHit.height >= 44 - 0.01, `recent-actions hit area ${recentHit ? `${recentHit.width} x ${recentHit.height}` : "missing"} (${theme})`);
      assert.equal(await takesTaps('.le-inbox-toast .le-link[aria-haspopup="menu"]'), true, `recent-actions takes taps over its full height (${theme})`);
      await recent.click();
      await page.getByRole("menu").waitFor();
      await settle();
      const overlap = await page.evaluate(() => {
        const trigger = [...document.querySelectorAll(".le-inbox-toast .le-link")].find(link => link.getAttribute("aria-haspopup") === "menu").getBoundingClientRect();
        const menu = document.querySelector('[role="menu"]').getBoundingClientRect();
        return Math.max(0, Math.min(trigger.bottom, menu.bottom) - Math.max(trigger.top, menu.top));
      });
      assert.equal(overlap, 0, `the recent-actions menu covers ${overlap.toFixed(1)} px of its trigger (${theme})`);
      await page.keyboard.press("Escape");
    }
    await page.evaluate(() => localStorage.removeItem("liam-e-theme"));
    pass("5b Notice links: label on the text line, 44 px hit area taking taps, menu clear of it, light and dark");

    // 6. Update v1 -> v2 across multiple open tabs (SW skipWaiting + no reload during typing/requests + stale chunk recovery)
    // Uses its own browser context with tagged v1/v2 workers so Cases 1-5 and 7 keep the unmodified built SW.
    swTag = "v1";
    const swUpdateCtx = await browser.newContext({
      locale: "de-DE",
      viewport: { width: 390, height: 844 },
      hasTouch: true,
      isMobile: true,
      serviceWorkers: "allow",
    });
    try {
      const firstTab = await swUpdateCtx.newPage();
      firstTab.setDefaultTimeout(10000);
      await firstTab.goto(`${origin}/`, { waitUntil: "networkidle" });
      await firstTab.evaluate(() => navigator.serviceWorker.ready);
      assert.deepEqual(await describeTabWorkers(firstTab), { installing: null, waiting: null, active: "activated/v1" });
      const draftText = "Unvollendeter Entwurf waehrend SW-Update";
      await firstTab.locator(".le-composer textarea").fill(draftText);

      const secondTab = await swUpdateCtx.newPage();
      secondTab.setDefaultTimeout(10000);
      await secondTab.goto(`${origin}/mail`, { waitUntil: "networkidle" });
      await secondTab.getByRole("button", { name: "Suchen" }).click();
      await secondTab.locator(".le-inbox-search input").fill("Synthetik");
      await secondTab.waitForURL(url => url.searchParams.get("q") === "Synthetik");

      let tab1Loads = 0;
      let tab2Loads = 0;
      firstTab.on("load", () => { tab1Loads++; });
      secondTab.on("load", () => { tab2Loads++; });

      // Each tab listens from before the update, so controllerchange cannot fire unobserved. The
      // bounded wait for it starts only once the browser has requested the v2 worker.
      // The first worker that starts installing is the v2 candidate. If it turns redundant before the
      // controller changes, its install failed, and the update check fails with it (#236).
      const armTab = (tab, token) => tab.evaluate(async aliveToken => {
        window.__stayAliveToken = aliveToken;
        let changed = false;
        window.__swChanged = new Promise(resolve => {
          navigator.serviceWorker.addEventListener("controllerchange", () => { changed = true; resolve(true); }, { once: true });
        });
        window.__swCandidate = null;
        const reg = await navigator.serviceWorker.getRegistration();
        window.__swCandidateRedundant = new Promise(resolve => {
          const watch = worker => {
            if (!worker || window.__swCandidate) return;
            window.__swCandidate = worker;
            const check = () => { if (worker.state === "redundant" && !changed) resolve("redundant"); };
            worker.addEventListener("statechange", check);
            check();
          };
          if (!reg) return;
          reg.addEventListener("updatefound", () => watch(reg.installing));
          watch(reg.installing || reg.waiting);
        });
      }, token);
      await Promise.all([armTab(firstTab, "tab-1-alive"), armTab(secondTab, "tab-2-alive")]);

      // The sync request stays open from before the update until both tabs have the v2 controller,
      // however long the update takes. The proxy switches to v2 only once the request has arrived, so
      // no update, not even one Chromium starts on its own, can serve v2 before the request is open.
      const syncHold = apiHandler.holdSync();
      // Settles to the status or to the error, never rejects: if a later step fails, the browser closes
      // under the open fetch, and an unhandled rejection would hide that step's own message.
      const inFlightSync = firstTab.evaluate(() =>
        fetch("/api/v1/mail/sync?hold=1", { method: "POST" }).then(r => ({ ok: r.ok, status: r.status }))
      ).catch(error => ({ error: error.message }));
      const syncArrived = await Promise.race([syncHold.arrived.then(() => true), sleep(SYNC_ARRIVAL_WAIT_MS, false, { ref: false })]);
      assert.equal(syncArrived, true, `the in-flight sync request did not reach the API within ${SYNC_ARRIVAL_WAIT_MS} ms`);
      assert.equal(v2WorkerRequests, 0, "the proxy served the v2 service worker before the sync request was open");
      version = "v2";
      swTag = "v2";
      // Chromium runs its own update check after navigations. If one is still fetching the v1 worker,
      // update() joins that job and resolves without requesting v2, so no tab would get a new
      // controller (#208). Repeat update() until the proxy has served v2 to the browser.
      const updateDeadline = Date.now() + SW_UPDATE_WAIT_MS;
      for (let calls = 0; v2WorkerRequests === 0; calls++) {
        const remaining = updateDeadline - Date.now();
        assert.ok(remaining > 0, `the browser requested no v2 service worker within ${SW_UPDATE_WAIT_MS} ms (${calls} update() calls)`);
        // The check's outcome stays on the page: if the timer wins while it is still pending, the
        // controller wait below still fails on its later rejection.
        await firstTab.evaluate(ms => navigator.serviceWorker.getRegistration().then(reg => {
          if (!reg) throw new Error("no service worker registration");
          window.__swUpdate = reg.update().then(() => ({ ok: true }), error => ({ ok: false, message: error?.message ?? String(error) }));
          return Promise.race([
            window.__swUpdate.then(result => { if (!result.ok) throw new Error(`update() rejected: ${result.message}`); }),
            new Promise(resolve => setTimeout(resolve, ms)),
          ]);
        }), remaining);
      }
      // A request counted above can come from an update check that never installs v2 (for example one
      // that joined an older job). So tab 1 keeps calling update() until a candidate worker starts
      // installing, and only until then: a candidate that turns redundant before the controller changes
      // (a failed install) fails the check instead of being retried away (#236). Every wait stays
      // bounded. On a timeout the message reports each tab's registration workers.
      const controllerChange = (tab, retryUpdate) => tab.evaluate(async ({ ms, retry }) => {
        const started = performance.now();
        let done = false;
        const changedPromise = window.__swChanged.then(value => { done = true; return value; });
        // Only an update check that resolves without producing a candidate is retried (#208, #236).
        // A rejected check fails the case, and no new check starts while one is still pending.
        let failUpdate;
        const updateRejected = new Promise(resolve => { failUpdate = resolve; });
        // Every check, including one still pending from before this wait, is awaited before the next
        // one starts, and its rejection fails the case.
        const retryLoop = async () => {
          while (retry && !done && performance.now() - started < ms) {
            if (window.__swUpdate) {
              const result = await window.__swUpdate;
              if (!result.ok) {
                if (!done) failUpdate(`update-rejected: ${result.message}`);
                return;
              }
            }
            if (done || window.__swCandidate) return;
            const reg = await navigator.serviceWorker.getRegistration();
            if (reg && !reg.installing && !reg.waiting && !window.__swCandidate) {
              window.__swUpdate = reg.update().then(() => ({ ok: true }), error => ({ ok: false, message: error?.message ?? String(error) }));
            }
            await new Promise(resolve => setTimeout(resolve, 500));
          }
        };
        retryLoop();
        const outcome = await Promise.race([
          changedPromise,
          window.__swCandidateRedundant,
          updateRejected,
          new Promise(resolve => setTimeout(() => resolve(false), ms)),
        ]);
        done = true;
        const changed = outcome === true;
        const candidateRedundant = outcome === "redundant";
        const updateFailure = typeof outcome === "string" && outcome.startsWith("update-rejected") ? outcome : null;
        return { changed, candidateRedundant, updateFailure, waited: Math.round(performance.now() - started) };
      }, { ms: SW_CONTROLLER_WAIT_MS, retry: retryUpdate });
      const [tab1Change, tab2Change] = await Promise.all([controllerChange(firstTab, true), controllerChange(secondTab, false)]);
      const v2RequestsAtWaitEnd = v2WorkerRequests;
      if (!tab1Change.changed || !tab2Change.changed) {
        // Diagnostics must not prevent the original failure from being reported.
        const [workers1, workers2] = await Promise.all([describeTabWorkers(firstTab), describeTabWorkers(secondTab)]);
        assert.fail(formatControllerChangeFailure(tab1Change, workers1, tab2Change, workers2, v2RequestsAtWaitEnd));
      }
      syncHold.release();
      const syncResult = await Promise.race([inFlightSync, sleep(SYNC_RESPONSE_WAIT_MS, null, { ref: false })]);
      assert.deepEqual(syncResult, { ok: true, status: 200 }, `the in-flight sync request did not complete with 200 within ${SYNC_RESPONSE_WAIT_MS} ms after its release`);
      assert.equal(tab1Loads, 0, "tab 1 must not auto-reload while typing");
      assert.equal(tab2Loads, 0, "tab 2 must not auto-reload while searching");
      assert.equal(await firstTab.evaluate(() => window.__stayAliveToken), "tab-1-alive");
      assert.equal(await secondTab.evaluate(() => window.__stayAliveToken), "tab-2-alive");
      assert.equal(await firstTab.locator(".le-composer textarea").inputValue(), draftText);
      assert.equal(await secondTab.locator(".le-inbox-search input").inputValue(), "Synthetik");
      const regAfterUpdate = await firstTab.evaluate(async () => {
        const reg = await navigator.serviceWorker.getRegistration();
        if (reg?.active && reg.active.state !== "activated") {
          await new Promise(resolve => {
            const timer = setTimeout(resolve, 2000);
            reg.active.addEventListener("statechange", () => {
              if (reg.active?.state === "activated") {
                clearTimeout(timer);
                resolve();
              }
            });
          });
        }
        return { waiting: reg?.waiting?.state ?? null, active: reg?.active?.state ?? null };
      });
      assert.equal(regAfterUpdate.waiting, null);
      assert.equal(regAfterUpdate.active, "activated");
      assert.deepEqual(await describeTabWorkers(firstTab), { installing: null, waiting: null, active: "activated/v2" });
    } finally {
      swTag = null;
      await swUpdateCtx.close();
    }

    version = "v1";
    const ctxUpdate = await browser.newContext({ locale: "de-DE", viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, serviceWorkers: "allow" });
    const pUpdate = await ctxUpdate.newPage();
    await pUpdate.goto(`${origin}/`, { waitUntil: "networkidle" });
    version = "v2";
    await pUpdate.getByRole("button", { name: "Menü öffnen" }).click();
    await pUpdate.getByRole("dialog", { name: "Menü" }).getByRole("link", { name: "Aufgaben" }).click();
    await pUpdate.getByText("Synthetische Aufgabe", { exact: false }).waitFor({ timeout: 10000 });
    await ctxUpdate.close();
    pass("6 Update v1 -> v2 (multi-tab SW skipWaiting without auto-reload & stale chunk recovery)");

    // 7. Offline navigation, offline SPA lazy-chunk error, English locale & empty CacheStorage
    version = "v1";
    const offlineCtx = await browser.newContext({ locale: "de-DE", viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, serviceWorkers: "allow" });
    const offlinePage = await offlineCtx.newPage();
    await offlinePage.goto(`${origin}/mail/${IDS.mail1}`, { waitUntil: "networkidle" });
    await offlinePage.getByText(PRIVATE_SENTINEL, { exact: false }).first().waitFor();
    assert.deepEqual(await offlinePage.evaluate(() => caches.keys()), []);

    await offlineCtx.setOffline(true);
    let offlineStatus = 0;
    try {
      const resp = await offlinePage.goto(`${origin}/mail/${IDS.mail1}`, { waitUntil: "domcontentloaded" });
      offlineStatus = resp ? resp.status() : 0;
    } catch {}
    assert.equal(offlineStatus, 503);
    const offlineInfo = await offlinePage.evaluate(() => ({
      lang: document.documentElement.lang,
      viewport: document.querySelector('meta[name="viewport"]')?.getAttribute("content"),
      text: document.body.innerText,
    }));
    assert.equal(offlineInfo.lang, "de");
    assert.ok(offlineInfo.viewport?.includes("viewport-fit=cover"));
    assert.ok(offlineInfo.text.includes("Du bist offline"));
    assert.equal(offlineInfo.text.includes(PRIVATE_SENTINEL), false);

    const apiFail = await offlinePage.evaluate(async () => {
      try {
        await fetch("/api/v1/mail/summary");
        return false;
      } catch {
        return true;
      }
    });
    assert.equal(apiFail, true);

    await offlineCtx.setOffline(false);
    await offlinePage.locator('a[href=""]').click();
    await offlinePage.getByText(PRIVATE_SENTINEL, { exact: false }).first().waitFor();

    // Offline SPA navigation to an unloaded lazy route (/tasks) shows offline message without reloading.
    await offlinePage.goto(`${origin}/mail`, { waitUntil: "networkidle" });
    await offlinePage.evaluate(() => { window.__offlineStayAlive = "stay"; });
    let offlineSpaLoads = 0;
    offlinePage.on("load", () => { offlineSpaLoads++; });
    await offlineCtx.setOffline(true);
    await offlinePage.getByRole("button", { name: "Menü öffnen" }).click();
    await offlinePage.getByRole("dialog", { name: "Menü" }).getByRole("link", { name: "Aufgaben" }).click();
    await offlinePage.getByText("Du bist offline", { exact: true }).waitFor();
    assert.equal(await offlinePage.getByText("liam-e wurde aktualisiert").count(), 0);
    assert.equal(offlineSpaLoads, 0);
    assert.equal(await offlinePage.evaluate(() => window.__offlineStayAlive), "stay");

    // Coming back online and clicking Retry loads /tasks cleanly.
    await offlineCtx.setOffline(false);
    await offlinePage.getByRole("button", { name: "Erneut versuchen", exact: true }).click();
    await offlinePage.getByText("Synthetische Aufgabe", { exact: false }).waitFor({ timeout: 10000 });
    assert.deepEqual(await offlinePage.evaluate(() => caches.keys()), []);
    await offlineCtx.close();

    // Verify English offline fallback via LOCALE_COOKIE/Accept-Language
    const enCtx = await browser.newContext({ locale: "en-US", viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, serviceWorkers: "allow" });
    const enPage = await enCtx.newPage();
    await enPage.goto(`${origin}/`, { waitUntil: "networkidle" });
    await enCtx.setOffline(true);
    try { await enPage.goto(`${origin}/`, { waitUntil: "domcontentloaded" }); } catch {}
    assert.equal(await enPage.evaluate(() => document.documentElement.lang), "en");
    assert.ok((await enPage.evaluate(() => document.body.innerText)).includes("You’re offline"));
    assert.deepEqual(await enPage.evaluate(() => caches.keys()), []);
    await enCtx.close();
    pass("7 Offline navigation, offline SPA lazy-chunk message, EN/DE locale & empty CacheStorage");
  } finally {
    await browser?.close().catch(() => {});
    proxy.closeAllConnections?.();
    await new Promise(r => { proxy.close(r); setTimeout(r, 500); });
    nitro.child.kill("SIGKILL");
  }
}

module.exports = { describeTabWorkers, formatControllerChangeFailure };

if (require.main === module) {
  run().then(() => process.exit(0)).catch(err => {
    console.error(err);
    process.exit(1);
  });
}
