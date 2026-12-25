# Raw Memory — Unified Engineering & Release Makefile (inspired by yetone/magpie)
# Run from repo root: `make check-all`, `make test-ui`, `make app`, `make deploy-local`

.PHONY: lint shell-check test test-ui guard check-all wheel app app-install deploy-local ext-test edge-test clean-dist

WORKBENCH_JS := $(wildcard packages/eval/src/context_eval/workbench_assets/*.js)
SIGN_IDENTITY ?= -
LOCAL_SIGN_IDENTITY ?= auto

lint:
	uv run ruff check .

shell-check:
	bash -n scripts/*.sh native/RawMemoryApp/scripts/build_app.sh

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

check-all: lint shell-check test-ui edge-test test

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
	osascript -e 'quit app "Raw Memory"' 2>/dev/null || true
	sleep 1.2
	killall RawMemoryApp 2>/dev/null || true
	sleep 0.4
	rm -rf "/Applications/Raw Memory.app"
	cp -R "dist/deliverables/macos-app/Raw Memory.app" "/Applications/Raw Memory.app"
	touch "/Applications/Raw Memory.app"
	open -a "/Applications/Raw Memory.app"

deploy-local: wheel
	uv run context-collectors service install --port 8765

clean-dist:
	rm -rf dist/deliverables/python dist/deliverables/macos-app
