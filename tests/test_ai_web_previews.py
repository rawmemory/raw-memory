"""Only the local owner may view associated, bounded, validated canvas previews."""

import base64
import json
import struct
import zlib

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

BASE = "/api/channels/ai_chat/"
CAPTURE = "/api/v2/ai-chat/capture"
ID = "b" * 32
HEAD = {"origin": "chrome-extension://" + ID}
TIME = 1740000000000


def raster(size=36, metadata=False):
    def chunk(k, data):
        return struct.pack(">I", len(data)) + k + data + struct.pack(">I", zlib.crc32(k + data))

    stream = b"\x89PNG\r\n\x1a\n"
    stream += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
    if metadata:
        stream += chunk(b"tEXt", b"hidden-label")
    stream += chunk(b"IDAT", zlib.compress((b"\0" + b"\x21\x20\x20\xff" * 36) * 36))
    return stream + chunk(b"IEND", b"")


def message():
    return dict(
        provider="chatgpt",
        host="chatgpt.com",
        session="sample",
        observed_at=TIME,
        incomplete=False,
        turns=[
            dict(
                id="w",
                index=0,
                role="user",
                text="Topic",
                attachments=1,
                images=[dict(position=1, png=base64.b64encode(raster(metadata=True)).decode())],
            )
        ],
    )


@pytest.fixture
def client(tmp_path):
    c = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    assert c.post(BASE + "extension", json={"extension_id": ID}).status_code == 200
    return c


def test_preview_is_local_replayable_and_withdrawn(client, tmp_path):
    data = message()
    body = data["turns"][0]
    images = body.pop("images")
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    data["observed_at"] += 1
    body["images"] = images
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    thread = BASE + "session/web~chatgpt~sample/turns"
    (turn,) = client.get(thread).json()["turns"]
    assert turn["preview_positions"] == [1]
    assert not turn["incomplete"]
    assert "sha256" not in json.dumps(turn)
    path = BASE + "preview/" + turn["id"] + "/1"
    assert client.get(path, headers=HEAD).status_code == 403
    assert client.get(path, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.get(path + "1").status_code == 404
    result = client.get(path)
    assert result.content == raster()
    assert result.headers["content-type"] == "image/png"
    assert result.headers["cache-control"] == "no-store"
    store = HubStore(tmp_path)
    assert images[0]["png"] not in json.dumps(store.get_raw(turn["id"]))
    agent_turn, = store.list_raw(sources=["ai_chat"], agent=True)
    assert agent_turn["id"] == turn["id"] and images[0]["png"] not in json.dumps(agent_turn)
    data["observed_at"] += 1
    body.pop("images")
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    assert client.get(path).content == raster()
    store.rebuild_from_l0()
    assert client.get(path).content == raster()
    (stored,) = (tmp_path / "ai_previews").iterdir()
    original = stored.read_bytes()
    stored.write_bytes(b"corrupt")
    assert client.get(path).status_code == 404
    stored.write_bytes(original)
    store.delete_raw(turn["id"])
    assert client.get(path).status_code == 404
    assert not client.get(thread).json().get("turns")


@pytest.mark.parametrize(
    "invalid",
    [
        "bad64",
        "zero",
        "huge",
        "short",
        "extra",
        "badcrc",
        "duplicate",
        "mismatch",
        "svg",
        "symlink",
    ],
)
def test_invalid_images_never_ingested(client, tmp_path, invalid):
    data = message()
    body = data["turns"][0]
    image = body["images"][0]
    if invalid == "bad64":
        image["png"] = "$$$"
    if invalid == "zero":
        image["position"] = 0
    if invalid in ("huge", "short"):
        image["png"] = base64.b64encode(raster(999999 if invalid == "huge" else 10)).decode()
    if invalid == "extra":
        image["png"] = base64.b64encode(raster() + b"unknown").decode()
    if invalid == "badcrc":
        image["png"] = base64.b64encode(raster()[:-1] + b"0").decode()
    if invalid == "duplicate":
        body["images"].append(image)
    if invalid == "mismatch":
        body["attachments"] = 0
    if invalid == "svg":
        image["png"] = base64.b64encode(b"<svg></svg>").decode()
    if invalid == "symlink":
        (tmp_path / "ai_previews").symlink_to(tmp_path)
    result = client.post(CAPTURE, json=data, headers=HEAD)
    assert result.status_code == 422
    assert not HubStore(tmp_path).list_raw(sources=["ai_chat"])
    assert not list((tmp_path / "raw").rglob("*.jsonl"))


def test_join_partial_images_and_do_not_carry_across_edits(client):
    data = message()
    t = data["turns"][0]
    t["attachments"] = 2
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    data["observed_at"] += 10
    t["images"][0]["position"] = 2
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    thread = BASE + "session/web~chatgpt~sample/turns"
    assert client.get(thread).json()["turns"][0]["preview_positions"] == [1, 2]
    data["observed_at"] += 10
    t["text"] = "Different message"
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    assert client.get(thread).json()["turns"][0]["preview_positions"] == [2]


def test_repeated_pairs_and_revamp_with_no_native_id(client):
    data = message()
    data.update(
        provider="gemini-web",
        host="gemini.google.com",
        turns=[
            dict(index=0, role="user", text="Again"),
            dict(index=1, role="assistant", text="Fine"),
        ],
    )
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    data["observed_at"] += 10
    for t in data["turns"]:
        t["pair"] = "0" * 16
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    data["observed_at"] += 10
    for t in data["turns"]:
        t["pair"] = "1" * 16
        t["index"] += 2
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 200
    thread = BASE + "session/web~gemini-web~sample/turns"
    turns = client.get(thread).json()["turns"]
    assert len(turns) == 4
    assert all(t["identity_source"] == "rendered_pair" for t in turns)
    data.update(provider="chatgpt", host="chatgpt.com")
    assert client.post(CAPTURE, json=data, headers=HEAD).status_code == 422
