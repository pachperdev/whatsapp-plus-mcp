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
