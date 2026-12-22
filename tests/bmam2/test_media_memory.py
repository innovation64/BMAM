"""Multimodal memory: pictures are stored per scope, travel to the storage step, and can be the query."""

import asyncio
import base64
import io
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from src.coordination.brain_loop import integration
from src.memory import media
from tests.bmam2.test_brain_loop_integration import vec
from src.memory.key_value_stores import KeyValueMemoryStore


def png(color="red", size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def test_pictures_are_stored_once_per_scope_and_only_found_there(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    rec = media.save_image("alice", png(), caption="  一面  红色的墙 ", source="https://a.example/x.png")
    again = media.save_image("alice", png(), caption="同一张")
    assert rec["sha256"] == again["sha256"] and len(list((tmp_path / "alice" / "media").iterdir())) == 1
    assert rec["caption"] == "一面 红色的墙" and (rec["width"], rec["height"], rec["mime"]) == (64, 48, "image/png")
    assert "data" not in rec and "data_b64" not in rec
    assert media.find("alice", rec["sha256"]).read_bytes() == png()
    assert media.find("people", rec["sha256"]) is None                    # another scope cannot read it
    assert media.find("alice", "../../etc/passwd") is None and media.find("alice", "") is None


@pytest.mark.parametrize("bad", [b"<html>not a picture</html>", b"\x89PNG\r\n\x1a\n broken"])
def test_what_is_not_a_picture_is_refused(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    with pytest.raises(media.MediaError):
        media.save_image("alice", bad)
    with pytest.raises(media.MediaError):
        media.decode("not base64 !!")
    assert media.decode("data:image/png;base64," + base64.b64encode(png()).decode()) == png()


def test_the_write_in_progress_hands_its_pictures_out_once(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    rec = media.save_image("alice", png(), caption="红色的墙")
    assert media.take_media() == ("", []) and media.client_meta() is None      # no write in progress
    with media.writing("alice", [rec], {"channel": "web", "when": object()}):
        assert media.take_media() == ("alice", [rec])
        assert media.take_media() == ("", [])                                  # a second chunk gets none
        assert media.client_meta()["channel"] == "web"                         # every chunk gets the caller's metadata
    assert media.take_media() == ("", []) and media.client_meta() is None
    with media.writing("alice", [], {"blob": "x" * 5000}):
        assert media.client_meta() is None                                     # oversized metadata is not kept
    assert media.with_captions("他发来一张照片", [rec]) == "他发来一张照片\n[图像：红色的墙]"
    assert media.with_captions("他发来一张红色的墙的照片", [rec]) == "他发来一张红色的墙的照片"


class MediaEmbedder:
    """Text goes to a bag-of-tokens vector; a picture is its own direction, mixed with the words."""
    seen = []

    async def encode_text(self, text):
        return vec(text)

    async def encode_media(self, text, image):
        MediaEmbedder.seen.append((text, image[:22]))
        v = np.zeros(256, dtype=np.float32)
        v[7] = 1.0
        return v


def test_a_picture_can_be_the_query(tmp_path):
    store = KeyValueMemoryStore(value_store_path=str(tmp_path / "v.db"))
    pic = np.zeros(256, dtype=np.float32)
    pic[7] = 1.0
    store.store_memory_sync(memory_id="img", content="他发来一张照片", embedding=pic.tolist(),
                            metadata={"media": [{"kind": "image", "sha256": "ab" * 32, "caption": "海边的日落"}]})
    store.store_memory_sync(memory_id="txt", content="今天在实验室调试 Reachy", embedding=vec("今天在实验室调试 Reachy").tolist())
    coord = SimpleNamespace(hippocampus=SimpleNamespace(memory_store=store, embedding_service=MediaEmbedder()))
    url = media.data_url(png())
    mems, _ = asyncio.run(integration.circuit_retrieve(coord, "这是哪里", 2, {"allow_escalation": False, "query_image": url}))
    assert mems[0]["id"] == "img" and mems[0]["metadata"]["media"][0]["caption"] == "海边的日落"
    assert MediaEmbedder.seen[-1] == ("这是哪里", "data:image/jpeg;base64")
    MediaEmbedder.seen.clear()
    asyncio.run(integration.circuit_retrieve(coord, "调试 Reachy", 2, {"allow_escalation": False}))
    assert MediaEmbedder.seen == []                                            # a text query never touches the image path


def test_sweep_removes_only_pictures_no_memory_refers_to(tmp_path, monkeypatch):
    import os
    import time
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    from src.utils.paths import BMAMPaths
    monkeypatch.setattr(BMAMPaths, "DATA_DIR", tmp_path / "unused")
    kept = media.save_image("alice", png("red"), caption="留着的")
    gone = media.save_image("alice", png("green"), caption="没人引用的")
    fresh = media.save_image("alice", png("blue"), caption="刚写入、记忆还没落库的")
    other = media.save_image("people", png("green"), caption="别的分区的同一张图")
    (tmp_path / "alice" / "kv").mkdir()
    store = KeyValueMemoryStore(value_store_path=str(tmp_path / "alice" / "kv" / "kv_value_store.db"))
    store.store_memory_sync(memory_id="m1", content="带图的记忆", embedding=vec("带图的记忆").tolist(), metadata={"media": [kept]})
    old = time.time() - 7200
    for rec in (kept, gone):
        os.utime(media.find("alice", rec["sha256"]), (old, old))
    out = media.sweep("alice")
    assert out == {"kept": 2, "removed": [gone["file"]]}
    assert media.find("alice", kept["sha256"]) and media.find("alice", fresh["sha256"]) and not media.find("alice", gone["sha256"])
    assert media.find("people", other["sha256"])                              # another scope is never touched
    assert media.sweep("nobody") == {"kept": 0, "removed": []}


def test_sweep_removes_nothing_when_it_cannot_find_the_memory_store(tmp_path, monkeypatch):
    # A deployment can keep pictures under BMAM_DATA_ROOT, and stores under BMAM_DATA_DIR. A sweep that looked
    # for the store only beside the pictures would have found none and removed every picture.
    import os
    import time
    from src.utils.paths import BMAMPaths
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(BMAMPaths, "DATA_DIR", tmp_path / "elsewhere")
    rec = media.save_image("alice", png("red"), caption="唯一的一张")
    old = time.time() - 7200
    os.utime(media.find("alice", rec["sha256"]), (old, old))
    out = media.sweep("alice", min_age_s=0)
    assert out["removed"] == [] and out["kept"] == 1 and "nothing removed" in out["error"]
    (tmp_path / "elsewhere" / "alice" / "kv").mkdir(parents=True)                 # the store is under the other root
    store = KeyValueMemoryStore(value_store_path=str(tmp_path / "elsewhere" / "alice" / "kv" / "kv_value_store.db"))
    store.store_memory_sync(memory_id="m1", content="带图", embedding=vec("带图").tolist(), metadata={"media": [rec]})
    assert media.sweep("alice", min_age_s=0) == {"kept": 1, "removed": []}        # found there, and it refers to the picture
