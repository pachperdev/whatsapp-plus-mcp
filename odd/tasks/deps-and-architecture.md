# deps-and-architecture
Objective: update dependencies safely, then review and improve the architecture where justified.
Branch: `chore/deps-and-architecture` · Delivery: ask-on-risk · Runners: `go test -race ./...`, `uv run pytest -q`

## Specs
- S1: "veas las dependencias de este proyecto [...] descargues las actualizaciones verifiques que todo está correcto, actualizado"
- S2: "a ver si hay alguna novedad en la dependencia principal y actualices también el proyecto" (assumption: main dependency = whatsmeow)
- S3: "analices la arquitectura del proyecto a ver si tal como está planteado está correcto [...] qué opciones de mejora puedes hacer y brindarle una arquitectura superior [...] Si no tienes nada que mejorar, pues déjalo así."
- S4: "descarga [...] las dependencias de desarrollo que necesitamos para trabajar"

## Tasks
- [x] T1 (S4, inline): uv, golangci-lint, ffmpeg installed via Homebrew
- [x] T2 (S1, S2, inline): upgrade Go modules and adapt to whatsmeow changes
- [x] T3 (S1, inline): upgrade Python lockfile, keeping the deliberate `mcp<2` cap
- [x] T4 (S3, inline): architecture review and justified improvements

## Log
- L1 (2026-12-28, voice, verbatim): "Bien, entonces para probar lo que estamos haciendo, quiero que veas las dependencias de este proyecto, del MCP que estamos construyendo, descargues las actualizaciones verifiques que todo está correcto, actualizado, a ver si hay alguna novedad en la dependencia principal y actualices también el proyecto. También creo que analices la arquitectura del proyecto a ver si tal como está planteado está correcto sí, a ver qué opciones de mejora puedes hacer y brindarle una arquitectura superior. A la que tenemos. Si no tienes nada que mejorar, pues déjalo así. También descarga, sí, las dependencias de desarrollo que necesitamos para trabajar y vamos a empezar a trabajar en este proyecto y mejorarlo."
- Baseline before changes: Go suite green, 134 Python tests green.
- T2: whatsmeow a2381054887e -> 64f7de68a738. Live check with temporary stores: base build gets `405 Client outdated` and no QR; new build emits a QR.
- T3: 134 Python tests green, 67 tools registered, real transcription with faster-whisper OK. `mcp` 2.x available, cap kept.
- T4: two-process design kept. Fixed: single-instance lock, shutdown during QR, history text loss, replaced/outdated status. Split `supervisor.py` out of `bridge.py`.
- Not covered: anything needing a linked account (send, block, set status, real history sync).
- Open: `ensure_bridge_binary` never replaces an existing binary, so a new release does not reach installed plugins.
- Independent verification: one blocker (shutdown ignored while the initial connection hangs), reproduced RED in `main_test.go`, fixed GREEN. Also fixed: exit code when the HTTP server dies, stale `bridge.py` references, changelog accuracy.
- Known, not addressed: the lock is per address, not per session store. v1.1.0 (published) still ships the rejected whatsmeow, so a new release is needed.
- Native review: full range rejected before start (`lens_context_budget_exceeded`); must run on smaller commits.
- Native review of c14d7bb (resilience, reliability), user consent granted: approved and acknowledged. Follow-ups, non-blocking: the port lock is released before the WhatsApp session disconnects during shutdown; `connect` does not check for a prior cancellation before dialing; no test covers an HTTP server failure. cf6b166, c5a2727 and the docs commit were not natively reviewed; the independent verification covered them.
- 2026-12-28, user (voice, verbatim): "Sí, claro, haz todas esas mejoras y resuelve cualquier indicación que hayan hecho los revisores. Y ves trabajando sobre commits y ves enviando PRs." and "Tú sabes, quiero que este MCP quede totalmente actualizado con todo lo nuevo. Y haz las validaciones pertinentes." Push and PR creation authorized; merge and release stay with the user.
- Follow-up work, one branch per unit, stacked on this one: `fix/session-lock` (reviewer findings: per-store lock held until WhatsApp disconnects, no dial after a prior cancellation, `app.Serve` tests), `feat/bridge-auto-update` (the plugin replaces a bridge older than itself), `chore/mcp-2` (MCP SDK 2.x, CI actions).
- Evidence: two real bridges on one store and different ports, the second exits 1; a hand-over waits for the first. Published v1.1.0 stuck in QR login (405) replaced by 1.2.0 and connected, in an isolated HOME. Raw stdio comparison of SDK 1.30 and 2.4.1: same 67 tools, descriptions, annotations and input schemas. Suites: Go with `-race` and golangci-lint clean; 143 Python tests and ruff clean.
- Pending: a run with a linked account (send, block, history sync, reconnect), Windows update path, tag `v1.2.0` after merge.
- Independent verification of the three follow-up branches: R1 partly met, R2 not met, R3 met with one regression. All reproduced findings fixed with tests: concurrent MCP servers acting on a stale check (now one installer at a time across processes), binaries without a version marker, an offline case that stopped the bridge, `send_message` order under SDK 2.x, exit code while waiting for the lock, the kill step limited to a single match, contact index reloads, one transcription at a time. Re-run live: two servers over a stuck v1.1.0 give one bridge on 1.2.0; 100 pipelined sends in order.
- Native review of the auto-update commit (risk, resilience, readability, reliability), user consent granted: one CRITICAL (bridge left stopped when the binary swap fails after shutdown) corrected with tests, validated, approved and acknowledged. Its non-blocking warnings are addressed in the following commit, which was not natively reviewed. PRs: 8 to 13, stacked. The other commits flagged high risk (dependencies, supervisor split, docs, CI) were not natively reviewed.
- Linked-account run (2026-12-28, macOS, user scanned the QR): history sync stored 279 chats and 9,224 messages with captions; image, audio and sticker downloads match their size; restart reconnects without a QR; a 1.1.5 test build was updated to 1.2.0 keeping the session; one message sent to the user's own chat was accepted and stored. Still unverified: live incoming messages, block/unblock, set status, Windows and Linux. Follow-up: check whether the OS image viewer refreshes the QR when it rotates (the first scan failed; the bridge exits after about 3 minutes without a scan).
- 2026-12-28, user (verbatim): "Arreglar el arranque / El servidor levantará el bridge al abrir Claude; va al PR 13, sin integrar". Found after a real app restart: the bridge had stopped with the app and only `login_with_qr` started it again. RED 6 tests, GREEN 160. Live with the linked account: two servers opened at once, both with the bridge stopped and while it was stopping, end with one connected bridge in about 1.3 s, which survives closing them. Risk: item 4 (concurrency), covered by that run and `_login_lock`.
