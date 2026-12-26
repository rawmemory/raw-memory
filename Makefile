# Raw Memory — Unified Engineering & Release Makefile (inspired by yetone/magpie)
# Run from repo root: `make check-all`, `make test-ui`, `make app`, `make deploy-local`

.PHONY: lint shell-check import-gate test test-ui guard check-all wheel app app-install deploy-local ext-test edge-test clean-dist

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
	rm -rf "/Applications/Raw Memory.app"
	cp -R "dist/deliverables/macos-app/Raw Memory.app" "/Applications/Raw Memory.app"
	touch "/Applications/Raw Memory.app"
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
