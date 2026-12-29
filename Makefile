# Raw Memory — Unified Engineering & Release Makefile (inspired by yetone/magpie)
# Run from repo root: `make check-all`, `make test-ui`, `make app`, `make deploy-local`

.PHONY: check-integrity lint shell-check import-gate test test-ui guard check-all wheel app app-install deploy-local ext-test edge-test clean-dist

WORKBENCH_JS := $(wildcard packages/eval/src/context_eval/workbench_assets/*.js)
SIGN_IDENTITY ?= -
LOCAL_SIGN_IDENTITY ?= auto

lint:
	uv run ruff check .

shell-check:
	bash -n scripts/*.sh native/RawMemoryApp/scripts/build_app.sh

import-gate:
	uv run python scripts/check_wheel_runtime_imports.py

test:
	uv run pytest -q

check-integrity:
	uv run pytest -q tests/test_integrity_e2e.py tests/test_delivery_witness.py tests/test_fts_owner_cli.py \
		tests/test_plugin_receipts.py tests/test_bundled_capture_receipt.py \
		tests/test_bundled_connector_delivery.py tests/test_capture_chain.py \
		tests/test_capture_chain_repair.py tests/test_raw_chunks_fts_and_snippets.py \
		tests/test_capture_manifest.py tests/test_capture_to_agent_acceptance.py \
		tests/test_capture_coverage.py tests/test_capture_audit.py

guard:
	uv run pytest tests/test_engineering_guards.py -q

test-ui:
	@for f in $(WORKBENCH_JS); do node --check "$$f" || exit 1; done
	uv run pytest tests/test_connector_plugins.py tests/test_engineering_guards.py -q

ext-test:
	cd extensions/browser && npm test && npm run build

edge-test:
	cd packages/remote-mcp-edge && npm run check && npm test

check-all: lint shell-check import-gate test-ui edge-test test

wheel:
	rm -f dist/deliverables/python/*.whl dist/deliverables/python/*.whl.sha256
	uv build --wheel --out-dir dist/deliverables/python

app:
	SIGN_IDENTITY="$(SIGN_IDENTITY)" bash native/RawMemoryApp/scripts/build_app.sh

app-install:
	@EXPLICIT_ORIGIN="$(origin SIGN_IDENTITY)"; \
	if [ "$$EXPLICIT_ORIGIN" = "command line" ] || [ "$$EXPLICIT_ORIGIN" = "environment" ] || [ "$$EXPLICIT_ORIGIN" = "environment override" ]; then \
	  SIGN_ID="$(SIGN_IDENTITY)"; \
	else \
	  SIGN_ID="$(LOCAL_SIGN_IDENTITY)"; \
	fi; \
	if [ "$$SIGN_ID" = "auto" ]; then \
	  DEV_ID="$$(security find-identity -v -p codesigning 2>/dev/null | awk '/Developer ID Application:/ {print $$2; exit}')"; \
	  if [ -z "$$DEV_ID" ]; then \
	    DEV_ID="$$(security find-identity -v -p codesigning 2>/dev/null | awk '/Apple Development:/ {print $$2; exit}')"; \
	  fi; \
	  if [ -n "$$DEV_ID" ]; then \
	    echo "[app-install] Auto-selected stable signing identity: $$DEV_ID"; \
	    SIGN_ID="$$DEV_ID"; \
	  else \
	    SIGN_ID="-"; \
	  fi; \
	fi; \
	SIGN_IDENTITY="$$SIGN_ID" bash native/RawMemoryApp/scripts/build_app.sh
	@if pgrep -x RawMemoryApp >/dev/null 2>&1; then \
	  osascript -e 'quit app "Raw Memory"' 2>/dev/null || true; \
	  i=0; while [ "$$i" -lt 25 ] && pgrep -x RawMemoryApp >/dev/null 2>&1; do sleep 0.2; i=$$((i + 1)); done; \
	  if pgrep -x RawMemoryApp >/dev/null 2>&1; then \
	    killall -TERM RawMemoryApp 2>/dev/null || true; \
	    i=0; while [ "$$i" -lt 15 ] && pgrep -x RawMemoryApp >/dev/null 2>&1; do sleep 0.2; i=$$((i + 1)); done; \
	  fi; \
	  if pgrep -x RawMemoryApp >/dev/null 2>&1; then \
	    killall -KILL RawMemoryApp 2>/dev/null || true; \
	    i=0; while [ "$$i" -lt 5 ] && pgrep -x RawMemoryApp >/dev/null 2>&1; do sleep 0.2; i=$$((i + 1)); done; \
	  fi; \
	fi; \
	UID_NUM="$$(id -u)"; \
	for label in app.rawmemory.workbench app.rawmemory.collectors; do \
	  if launchctl print "gui/$$UID_NUM/$$label" >/dev/null 2>&1; then \
	    echo "[app-install] Unloading LaunchAgent $$label before orphan check..."; \
	    launchctl bootout "gui/$$UID_NUM/$$label" 2>/dev/null || true; \
	    i=0; while [ "$$i" -lt 15 ] && launchctl print "gui/$$UID_NUM/$$label" >/dev/null 2>&1; do sleep 0.2; i=$$((i + 1)); done; \
	  fi; \
	done; \
	DATA_DIR="$${CONTEXT_HUB_DATA_DIR:-$$HOME/.local/share/context-hub-v2}"; \
	case "$$DATA_DIR" in "~/"*) DATA_DIR="$$HOME/$${DATA_DIR#~/}" ;; esac; \
	DATA_DIR="$${DATA_DIR%/}"; \
	RUNTIME_DIR="$$DATA_DIR/runtime/"; \
	find_orphans() { \
	  ps -ww -eo pid=,ppid=,command= | awk -v rt="$$RUNTIME_DIR" '$$2 == 1 && index($$0, rt) > 0 && ((index($$0, "/raw-memory-eval ") > 0 && index($$0, " workbench") > 0) || (index($$0, "/raw-collectors ") > 0 && index($$0, " watch") > 0)) { print $$1 }'; \
	}; \
	ORPHANS="$$(find_orphans)"; \
	if [ -n "$$ORPHANS" ]; then \
	  echo "[app-install] Stopping orphaned Raw Memory runtime process(es): $$(echo $$ORPHANS)"; \
	  kill -TERM $$ORPHANS 2>/dev/null || true; \
	  i=0; while [ "$$i" -lt 10 ] && [ -n "$$(find_orphans)" ]; do sleep 0.2; i=$$((i + 1)); done; \
	  STILL="$$(find_orphans)"; \
	  if [ -n "$$STILL" ]; then \
	    echo "[app-install] Force-stopping stubborn orphaned Raw Memory runtime process(es): $$(echo $$STILL)"; \
	    kill -KILL $$STILL 2>/dev/null || true; \
	    i=0; while [ "$$i" -lt 5 ] && [ -n "$$(find_orphans)" ]; do sleep 0.2; i=$$((i + 1)); done; \
	  fi; \
	fi; \
	LEFTOVER="$$(find_orphans)"; \
	if [ -n "$$LEFTOVER" ]; then \
	  echo "[app-install] ERROR: orphaned Raw Memory runtime process(es) still alive: $$(echo $$LEFTOVER)" >&2; \
	  exit 1; \
	fi
	@set -eu; \
	APPS_DIR="$${RAW_MEMORY_APPS_DIR:-/Applications}"; \
	SRC_APP="dist/deliverables/macos-app/Raw Memory.app"; \
	DST_APP="$$APPS_DIR/Raw Memory.app"; \
	STAGE_APP="$$APPS_DIR/.Raw Memory.app.staging.$$$$"; \
	PREV_APP="$$APPS_DIR/.Raw Memory.app.prev.$$$$"; \
	HAD_PREV=0; \
	cleanup_swap() { \
	  if [ "$$HAD_PREV" -eq 1 ] && [ -e "$$PREV_APP" ] && [ ! -e "$$DST_APP" ]; then \
	    mv "$$PREV_APP" "$$DST_APP" 2>/dev/null || echo "[app-install] CRITICAL: rollback from $$PREV_APP failed" >&2; \
	  fi; \
	  rm -rf "$$STAGE_APP"; \
	}; \
	if [ -L "$$STAGE_APP" ] || [ -L "$$PREV_APP" ]; then \
	  echo "[app-install] ERROR: refusing to operate on symlink staging path" >&2; \
	  exit 1; \
	fi; \
	rm -rf "$$STAGE_APP" "$$PREV_APP"; \
	trap cleanup_swap EXIT INT TERM; \
	if [ ! -d "$$SRC_APP" ] || [ -L "$$SRC_APP" ]; then \
	  echo "[app-install] ERROR: built bundle missing or symlink: $$SRC_APP" >&2; \
	  exit 1; \
	fi; \
	if [ -L "$$DST_APP" ]; then \
	  echo "[app-install] ERROR: refusing to replace symlink at $$DST_APP" >&2; \
	  exit 1; \
	fi; \
	cp -RP "$$SRC_APP" "$$STAGE_APP"; \
	if [ ! -f "$$STAGE_APP/Contents/Info.plist" ] || ! plutil -lint "$$STAGE_APP/Contents/Info.plist" >/dev/null 2>&1; then \
	  echo "[app-install] ERROR: staged Info.plist missing or invalid; leaving existing app untouched" >&2; \
	  exit 1; \
	fi; \
	if ! codesign --verify --deep --strict "$$STAGE_APP"; then \
	  echo "[app-install] ERROR: staged bundle failed codesign verification; leaving existing app untouched" >&2; \
	  exit 1; \
	fi; \
	if [ -e "$$DST_APP" ]; then \
	  mv "$$DST_APP" "$$PREV_APP"; \
	  HAD_PREV=1; \
	fi; \
	if ! mv "$$STAGE_APP" "$$DST_APP"; then \
	  echo "[app-install] ERROR: atomic swap into $$DST_APP failed; rolling back previous app..." >&2; \
	  exit 1; \
	fi; \
	PREV_TO_CLEAN=""; \
	if [ "$$HAD_PREV" -eq 1 ]; then \
	  PREV_TO_CLEAN="$$PREV_APP"; \
	fi; \
	HAD_PREV=0; \
	trap - EXIT INT TERM; \
	if [ -n "$$PREV_TO_CLEAN" ]; then \
	  rm -rf "$$PREV_TO_CLEAN"; \
	fi; \
	touch "$$DST_APP"
	@i=0; while [ "$$i" -lt 3 ]; do \
	  if open -a "/Applications/Raw Memory.app"; then \
	    exit 0; \
	  fi; \
	  i=$$((i + 1)); \
	  if [ "$$i" -lt 3 ]; then \
	    echo "[app-install] LaunchServices busy (attempt $$i/3); retrying in 0.5s..." >&2; \
	    sleep 0.5; \
	  fi; \
	done; \
	echo "[app-install] ERROR: failed to launch /Applications/Raw Memory.app after 3 attempts" >&2; \
	exit 1

deploy-local: wheel
	uv run context-collectors service install --port 8765

clean-dist:
	rm -rf dist/deliverables/python dist/deliverables/macos-app
