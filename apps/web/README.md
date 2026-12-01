# JARVIS Web Interface

The product surface is a single continuous timeline. The browser does not create or display separate sessions. `GET /api/timeline` reads the merged timestamp-ordered record and returns each row's timestamp and `source_channel`; `POST /api/timeline/chat` sends to the server-owned durable timeline identity. Existing `POST /api/chat` remains available for compatibility and keeps its legacy explicit-session semantics.

The page is a ChatGPT-style single column (max width 760 px): user messages are right-aligned bubbles, JARVIS replies are left-aligned text with a small round mark, and the composer is pinned at the bottom with Enter-to-send, Shift+Enter newline, and IME composition protection. A collapsible sidebar exposes the existing long-term-memory and 资料任务 panels. The avatar is no longer part of the main viewport; `avatar.js` is kept for compatibility but is not loaded by `index.html`.

Sending behavior:

- A user message and a “正在思考” row appear immediately.
- HTTP 200 renders the reply at once, then the authoritative `GET /api/timeline` refresh wins.
- HTTP 202 polls `GET /api/attempts/<id>` every 3 s for up to 150 s and renders `completed` results.
- Timeout or failure marks the message “没有送达 · 重发”; resend is always manual and uses a fresh UUID. Waiting can be stopped from the square button.
- `sessionStorage` pending is advisory only. On load the page looks once at any `jarvis.pending.timeline.v2` / `jarvis.pending.timeline.v1` / `jarvis.pending.v1` value, then clears it. It never disables the composer or send button.

Rendering is deliberately small and local: paragraphs, line breaks, bold, inline code, fenced code blocks, and ordered/unordered lists. All text is inserted with `textContent`; no untrusted HTML is parsed. The page follows `prefers-color-scheme`, uses only system fonts, and loads no external assets.

Static files are served from `apps/web/` by `packaging/web_server.py`; any new filename must also be added to its `STATIC` map. `favicon.svg` is registered there.

`test_avatar.mjs` covers the standalone `avatar.js` renderer. `verify_web.mjs` and `verify_avatar.mjs` describe the retired avatar-first layout and are not applicable to this UI.

The service still requires an explicit private config, key file or credential FD, and data root. Never put credentials in browser storage, URLs, logs, or evidence. Use `--acceptance-mode` with a disposable `/tmp/jarvis-acceptance-*` root for real-model checks.
