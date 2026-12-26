"""Wave 3F-2 regression tests: registry catalog resilience (5xx status mapping, 1-retry, atomic disk SWR cache)."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import stat
import time
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import context_eval.plugin_manager as pm_mod
from context_eval.plugin_manager import (
    REGISTRY_CACHE_MAX_ENTRIES,
    REGISTRY_FETCH_RETRY_BACKOFF_SEC,
    REGISTRY_STALE_MAX_AGE_SEC,
    PluginManager,
    RegistryUpstreamError,
)
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore


class _FakeResp(io.BytesIO):
    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def _http_error(url: str, code: int, reason: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, reason, Message(), None)


def _catalog_bytes(name: str, plugin_id: str, version: str = "0.1.0") -> bytes:
    payload = {
        "schema_version": 1,
        "name": name,
        "description": f"{name} description",
        "plugins": [{"id": plugin_id, "name": plugin_id, "version": version}],
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@pytest.fixture(autouse=True)
def _isolate_registry_cache_and_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()
    monkeypatch.setattr(pm_mod, "_registry_sleep", lambda s: sleeps.append(float(s)))
    yield sleeps
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()


def _make_client(tmp_path: Path) -> tuple[Path, TestClient]:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    store.close()
    return hub_dir, TestClient(create_workbench_app(hub_dir))


def test_invalid_url_and_malformed_schema_return_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_registry_cache_and_sleep: list[float],
) -> None:
    _hub_dir, client = _make_client(tmp_path)

    for bad_url in (
        "",
        "ftp://example.com/registry.json",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://",
        "https:///registry.json",
        "https://example.com/bad url.json",
        "/definitely/does/not/exist/registry.json",
    ):
        res = client.get("/api/plugins/registries/catalog", params={"url": bad_url})
        assert res.status_code == 400, f"Expected 400 for {bad_url!r}, got {res.status_code}"

    # Malformed JSON body from upstream -> strictly 400 with 0 retries
    calls = 0

    def _bad_json(*_args: Any, **_kwargs: Any) -> _FakeResp:
        nonlocal calls
        calls += 1
        return _FakeResp(b"{not valid json")

    monkeypatch.setattr(urllib.request, "urlopen", _bad_json)
    r_json = client.get(
        "/api/plugins/registries/catalog",
        params={"url": "https://registry.example.test/malformed.json"},
    )
    assert r_json.status_code == 400
    assert calls == 1
    assert _isolate_registry_cache_and_sleep == []

    # Valid JSON missing 'plugins' list -> strictly 400 with 0 retries
    calls = 0

    def _bad_schema(*_args: Any, **_kwargs: Any) -> _FakeResp:
        nonlocal calls
        calls += 1
        return _FakeResp(json.dumps({"name": "No Plugins Field"}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", _bad_schema)
    r_schema = client.get(
        "/api/plugins/registries/catalog",
        params={"url": "https://registry.example.test/bad-schema.json"},
    )
    assert r_schema.status_code == 400
    assert calls == 1
    assert _isolate_registry_cache_and_sleep == []


@pytest.mark.parametrize(
    ("exc_factory", "expected_status", "expected_calls", "expected_detail_token"),
    [
        (
            lambda u: _http_error(u, 503, "Backend.max_conn reached"),
            503,
            2,
            "Backend.max_conn reached",
        ),
        (
            lambda u: _http_error(u, 429, "Too Many Requests"),
            503,
            2,
            "429",
        ),
        (
            lambda _u: TimeoutError("timed out"),
            504,
            2,
            "超时",
        ),
        (
            lambda _u: OSError(errno.ETIMEDOUT, "Connection timed out"),
            504,
            2,
            "超时",
        ),
        (
            lambda _u: urllib.error.URLError(TimeoutError("connect timed out")),
            504,
            2,
            "超时",
        ),
        (
            lambda _u: urllib.error.URLError("nodename nor servname provided"),
            502,
            2,
            "nodename",
        ),
        (
            lambda u: _http_error(u, 502, "Bad Gateway"),
            502,
            2,
            "502",
        ),
        (
            lambda _u: OSError("Connection reset by peer"),
            502,
            2,
            "Connection reset",
        ),
        (
            lambda u: _http_error(u, 404, "Not Found"),
            502,
            1,
            "404",
        ),
    ],
)
def test_uncached_upstream_errors_return_5xx_never_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_registry_cache_and_sleep: list[float],
    exc_factory: Any,
    expected_status: int,
    expected_calls: int,
    expected_detail_token: str,
) -> None:
    assert issubclass(RegistryUpstreamError, ValueError)
    hub_dir, client = _make_client(tmp_path)
    reg_url = f"https://registry.example.test/uncached-{expected_status}-{expected_calls}.json"
    calls = 0

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise exc_factory(reg_url)

    monkeypatch.setattr(urllib.request, "urlopen", _boom)

    res = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert res.status_code == expected_status
    assert res.status_code != 400
    assert expected_detail_token in str(res.json().get("detail") or "")
    assert calls == expected_calls
    expected_sleeps = [REGISTRY_FETCH_RETRY_BACKOFF_SEC] if expected_calls == 2 else []
    assert _isolate_registry_cache_and_sleep == expected_sleeps

    # Direct PluginManager call remains backward-compatible with pytest.raises(ValueError)
    pm = PluginManager(hub_dir)
    with pytest.raises(ValueError) as exc_info:
        pm.fetch_registry_catalog(reg_url)
    assert isinstance(exc_info.value, RegistryUpstreamError)
    assert exc_info.value.status_code == expected_status

    # POST /api/plugins/registries also surfaces 5xx (never 400) on upstream failure
    res_add = client.post("/api/plugins/registries", json={"url": reg_url, "name": "Downstream"})
    assert res_add.status_code == expected_status


@pytest.mark.parametrize(
    "transient_exc",
    [
        lambda u: _http_error(u, 503, "Backend.max_conn reached"),
        lambda u: _http_error(u, 429, "Rate limited"),
        lambda u: _http_error(u, 502, "Bad Gateway"),
        lambda u: _http_error(u, 504, "Gateway Timeout"),
        lambda _u: TimeoutError("timed out"),
        lambda _u: urllib.error.URLError("temporary reset"),
    ],
)
def test_single_bounded_retry_recovers_on_transient_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_registry_cache_and_sleep: list[float],
    transient_exc: Any,
) -> None:
    hub_dir, client = _make_client(tmp_path)
    reg_url = "https://registry.example.test/retry-recover/registry.json"
    attempts = 0

    def _flaky_urlopen(*_args: Any, **_kwargs: Any) -> _FakeResp:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise transient_exc(reg_url)
        return _FakeResp(_catalog_bytes("Recovered Registry", "wechat", "0.4.7"))

    monkeypatch.setattr(urllib.request, "urlopen", _flaky_urlopen)

    res = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert res.status_code == 200
    body = res.json()
    assert body["name"] == "Recovered Registry"
    assert body["plugins"][0]["id"] == "wechat"
    assert attempts == 2
    assert _isolate_registry_cache_and_sleep == [REGISTRY_FETCH_RETRY_BACKOFF_SEC]

    # Recovery also persisted the valid catalog atomically to disk
    cache_path = hub_dir / "runtime" / "registry_catalog_cache.json"
    assert cache_path.is_file()
    disk_data = json.loads(cache_path.read_text(encoding="utf-8"))
    key = hashlib.sha256(reg_url.encode("utf-8")).hexdigest()
    assert key in disk_data["entries"]
    assert disk_data["entries"][key]["catalog"]["plugins"][0]["id"] == "wechat"


def test_cold_start_disk_cache_swr_serves_200_and_enforces_24h_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_registry_cache_and_sleep: list[float],
) -> None:
    hub_dir, client1 = _make_client(tmp_path)
    reg_url = "https://registry.example.test/cold-swr/registry.json"
    url_key = hashlib.sha256(reg_url.encode("utf-8")).hexdigest()
    cache_path = hub_dir / "runtime" / "registry_catalog_cache.json"

    # 1. Warm populate via initial successful fetch
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp(_catalog_bytes("Community", "wechat", "0.4.7")),
    )
    r_warm = client1.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_warm.status_code == 200
    assert cache_path.is_file()

    # 2. Simulate cold start (empty in-memory cache, fresh Workbench app) with stale disk entry (10 min old)
    disk = json.loads(cache_path.read_text(encoding="utf-8"))
    disk["entries"][url_key]["fetched_at"] = time.time() - 600.0
    cache_path.write_text(json.dumps(disk), encoding="utf-8")

    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()

    client2 = TestClient(create_workbench_app(hub_dir))
    upstream_calls = 0

    def _cdn_503(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal upstream_calls
        upstream_calls += 1
        raise _http_error(reg_url, 503, "Backend.max_conn reached")

    monkeypatch.setattr(urllib.request, "urlopen", _cdn_503)

    # Stale-while-revalidate: attempts upstream (+1 retry), then serves 200 from stale disk cache!
    r_swr = client2.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_swr.status_code == 200
    swr_body = r_swr.json()
    assert swr_body["name"] == "Community"
    assert swr_body["description"] == "Community description"
    assert swr_body["plugins"] == [{"id": "wechat", "name": "wechat", "version": "0.4.7"}]
    assert upstream_calls == 2
    assert _isolate_registry_cache_and_sleep == [REGISTRY_FETCH_RETRY_BACKOFF_SEC]

    # 3. Expire disk entry past 24h stale cap -> upstream failure now returns 503 (never 400, never 200)
    disk["entries"][url_key]["fetched_at"] = time.time() - (REGISTRY_STALE_MAX_AGE_SEC + 120.0)
    cache_path.write_text(json.dumps(disk), encoding="utf-8")
    _isolate_registry_cache_and_sleep.clear()
    upstream_calls = 0

    r_expired = client2.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_expired.status_code == 503
    assert upstream_calls == 2

    # 4. Once upstream recovers, stale entry is replaced cleanly on disk
    disk["entries"][url_key]["fetched_at"] = time.time() - 600.0
    cache_path.write_text(json.dumps(disk), encoding="utf-8")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp(_catalog_bytes("Community", "wechat", "0.4.8")),
    )
    r_fresh = client2.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_fresh.status_code == 200
    assert r_fresh.json()["plugins"][0]["version"] == "0.4.8"
    updated_disk = json.loads(cache_path.read_text(encoding="utf-8"))
    assert updated_disk["entries"][url_key]["catalog"]["plugins"][0]["version"] == "0.4.8"


def test_force_refresh_bypasses_stale_and_cold_disk_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir, client = _make_client(tmp_path)
    reg_url = "https://registry.example.test/force-refresh/registry.json"
    url_key = hashlib.sha256(reg_url.encode("utf-8")).hexdigest()
    cache_path = hub_dir / "runtime" / "registry_catalog_cache.json"

    # Initial live fetch populates memory + disk
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp(_catalog_bytes("Demo", "p-1", "1.0.0")),
    )
    assert client.get("/api/plugins/registries/catalog", params={"url": reg_url}).status_code == 200

    # A. Cold start with stale disk cache -> refresh=false serves 200, refresh=true returns 503
    disk = json.loads(cache_path.read_text(encoding="utf-8"))
    disk["entries"][url_key]["fetched_at"] = time.time() - 600.0
    cache_path.write_text(json.dumps(disk), encoding="utf-8")
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(reg_url, 503, "Backend.max_conn reached")),
    )
    assert client.get("/api/plugins/registries/catalog", params={"url": reg_url}).status_code == 200
    r_force_cold_stale = client.get(
        "/api/plugins/registries/catalog",
        params={"url": reg_url, "refresh": "true"},
    )
    assert r_force_cold_stale.status_code == 503

    # B. Cold start with fresh disk cache (<300s) -> refresh=false serves 200 from disk, refresh=true still raises 504
    disk["entries"][url_key]["fetched_at"] = time.time() - 10.0
    cache_path.write_text(json.dumps(disk), encoding="utf-8")
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    assert client.get("/api/plugins/registries/catalog", params={"url": reg_url}).status_code == 200
    r_force_cold_fresh = client.get(
        "/api/plugins/registries/catalog",
        params={"url": reg_url, "refresh": "true"},
    )
    assert r_force_cold_fresh.status_code == 504

    # C. Same-process expired in-memory cache (>300s) -> refresh=false serves 200, refresh=true raises 502
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE[reg_url] = (
            time.monotonic() - 600.0,
            {"name": "Demo", "plugins": [{"id": "p-1"}]},
        )
        PluginManager._REGISTRY_CACHE_LIVE.add(reg_url)

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.URLError("upstream reset")),
    )
    assert client.get("/api/plugins/registries/catalog", params={"url": reg_url}).status_code == 200
    r_force_mem_stale = client.get(
        "/api/plugins/registries/catalog",
        params={"url": reg_url, "refresh": "true"},
    )
    assert r_force_mem_stale.status_code == 502


def test_corrupt_disk_cache_failsafe_and_self_heals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir, client = _make_client(tmp_path)
    reg_url = "https://registry.example.test/corrupt-cache/registry.json"
    cache_path = hub_dir / "runtime" / "registry_catalog_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Corrupt truncated JSON on disk -> does not crash, backs up aside, returns 503 when upstream fails
    cache_path.write_text("{truncated json", encoding="utf-8")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(reg_url, 503, "Service Unavailable")),
    )
    r_down = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_down.status_code == 503
    corrupt_backups = list(cache_path.parent.glob("registry_catalog_cache.json.corrupt-*"))
    assert len(corrupt_backups) >= 1

    # 2. Upstream recovers -> self-heals disk cache cleanly
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp(_catalog_bytes("Healed", "ok-plugin", "0.2.0")),
    )
    r_ok = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_ok.status_code == 200
    assert r_ok.json()["plugins"][0]["id"] == "ok-plugin"
    healed = json.loads(cache_path.read_text(encoding="utf-8"))
    key = hashlib.sha256(reg_url.encode("utf-8")).hexdigest()
    assert healed["entries"][key]["catalog"]["plugins"][0]["id"] == "ok-plugin"

    # 3. Structurally malformed entry inside valid JSON wrapper -> ignored safely
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
        PluginManager._REGISTRY_CACHE_LRU.clear()
        PluginManager._REGISTRY_CACHE_LIVE.clear()
    cache_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": {
                    key: {
                        "url": reg_url,
                        "fetched_at": "not-a-timestamp",
                        "catalog": {"plugins": "not-a-list"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    r_bad_entry = client.get("/api/plugins/registries/catalog", params={"url": reg_url})
    assert r_bad_entry.status_code == 200
    assert r_bad_entry.json()["plugins"][0]["id"] == "ok-plugin"


def test_disk_cache_0600_permissions_and_max_32_lru_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm = PluginManager(tmp_path / "hub_lru")
    cache_path = pm.root / "runtime" / "registry_catalog_cache.json"

    fake_wall = 1_700_000_000.0
    fake_mono = 1000.0

    def _next_wall() -> float:
        nonlocal fake_wall
        fake_wall += 1.0
        return fake_wall

    def _next_mono() -> float:
        nonlocal fake_mono
        fake_mono += 1.0
        return fake_mono

    monkeypatch.setattr(pm_mod.time, "time", _next_wall)
    monkeypatch.setattr(pm_mod.time, "monotonic", _next_mono)

    def _ok_urlopen(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResp:
        url = req.full_url
        slug = url.rsplit("/", 1)[-1].replace(".json", "")
        return _FakeResp(_catalog_bytes(slug, slug, "1.0.0"))

    monkeypatch.setattr(urllib.request, "urlopen", _ok_urlopen)

    urls = [f"https://registry.example.test/lru/reg-{i:02d}.json" for i in range(REGISTRY_CACHE_MAX_ENTRIES + 3)]

    # Fill exactly 32 entries (reg-00 .. reg-31)
    for u in urls[:REGISTRY_CACHE_MAX_ENTRIES]:
        pm.fetch_registry_catalog(u)

    assert cache_path.is_file()
    mode = stat.S_IMODE(cache_path.stat().st_mode)
    assert mode == 0o600, f"Expected 0o600 permissions, got {oct(mode)}"

    disk_32 = json.loads(cache_path.read_text(encoding="utf-8"))
    assert len(disk_32["entries"]) == REGISTRY_CACHE_MAX_ENTRIES

    # Touch reg-00 via cache hit so it becomes the most recently used entry
    hit = pm.fetch_registry_catalog(urls[0])
    assert hit["plugins"][0]["id"] == "reg-00"

    # Insert 3 more entries (reg-32, reg-33, reg-34) -> must evict reg-01, reg-02, reg-03 (NOT reg-00!)
    for u in urls[REGISTRY_CACHE_MAX_ENTRIES:]:
        pm.fetch_registry_catalog(u)

    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600
    disk_after = json.loads(cache_path.read_text(encoding="utf-8"))
    entries = disk_after["entries"]
    assert len(entries) == REGISTRY_CACHE_MAX_ENTRIES

    def _key_for(u: str) -> str:
        return hashlib.sha256(u.encode("utf-8")).hexdigest()

    assert _key_for(urls[0]) in entries, "Recently accessed reg-00 should survive LRU eviction"
    for evicted_idx in (1, 2, 3):
        assert _key_for(urls[evicted_idx]) not in entries, f"Oldest untouched reg-{evicted_idx:02d} should be evicted"
    for new_idx in range(REGISTRY_CACHE_MAX_ENTRIES, len(urls)):
        assert _key_for(urls[new_idx]) in entries

    with PluginManager._REGISTRY_CACHE_LOCK:
        assert len(PluginManager._REGISTRY_CACHE) == REGISTRY_CACHE_MAX_ENTRIES
        assert urls[0] in PluginManager._REGISTRY_CACHE
        assert urls[1] not in PluginManager._REGISTRY_CACHE
