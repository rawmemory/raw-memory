# Legacy Phase 2 Web SPA (`web/` — Deprecated)

> **Deprecated**: This React/Vite SPA was the early Phase 2 prototype targeting the legacy `context-hub serve --port 8741` API. It does not support the current `:8765` Workbench features (Markdown-First Memory Atlas, Encrypted Vault, Scheduled AutoDream, Knowledge Cards, Work Inventory / Todos, or Connector Plugins).

## Use the Active Local Workbench Instead

Launch the current modular Workbench (`packages/eval/src/context_eval/workbench_assets/`) on `http://127.0.0.1:8765`:

```bash
uv run raw-memory-eval workbench --port 8765
```

Or open the native macOS desktop shell (`Raw Memory.app`).
