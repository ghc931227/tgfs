import json
import os

import pytest

from tgfs.utils.byte_cache import ByteCache


class TestByteCache:
    @pytest.fixture
    def cache(self, tmp_path):
        return ByteCache(directory=str(tmp_path), max_bytes=100, chunk_size=8)

    async def test_put_get_roundtrip(self, cache):
        await cache.put_chunk(1, 100, 0, b"12345678")
        assert await cache.get_chunk(1, 100, 0) == b"12345678"

    async def test_miss_returns_none(self, cache):
        assert await cache.get_chunk(1, 999, 0) is None

    async def test_eviction_oldest_first(self, cache):
        await cache.put_chunk(1, 1, 0, b"12345678")  # 8B
        await cache.put_chunk(1, 1, 1, b"12345678")  # 8B, total 16B
        await cache.put_chunk(1, 1, 2, b"12345678")  # 8B, total 24B <= 100
        await cache.put_chunk(1, 1, 3, b"x" * 80)  # 80B -> total 104B, evict oldest

        assert await cache.get_chunk(1, 1, 0) is None  # evicted
        assert await cache.get_chunk(1, 1, 1) == b"12345678"
        assert await cache.get_chunk(1, 1, 3) == b"x" * 80

    async def test_lru_refresh_on_hit(self, cache):
        await cache.put_chunk(1, 1, 0, b"a" * 8)
        await cache.put_chunk(1, 1, 1, b"b" * 8)
        # hit chunk 0 so it becomes most-recently-used
        assert await cache.get_chunk(1, 1, 0) == b"a" * 8
        # push a big chunk that forces eviction of chunk 1, not chunk 0
        await cache.put_chunk(1, 1, 2, b"c" * 90)

        assert await cache.get_chunk(1, 1, 1) is None
        assert await cache.get_chunk(1, 1, 0) == b"a" * 8

    async def test_index_persistence(self, tmp_path):
        cache = ByteCache(directory=str(tmp_path), max_bytes=100, chunk_size=8)
        await cache.put_chunk(2, 200, 5, b"abcdefgh")

        # fresh instance reading the same directory
        cache2 = ByteCache(directory=str(tmp_path), max_bytes=100, chunk_size=8)
        assert await cache2.get_chunk(2, 200, 5) == b"abcdefgh"

    async def test_corrupted_index_starts_empty(self, tmp_path):
        os.makedirs(tmp_path, exist_ok=True)
        with open(os.path.join(str(tmp_path), "index.json"), "w") as f:
            f.write("{not json")

        cache = ByteCache(directory=str(tmp_path), max_bytes=100, chunk_size=8)
        assert await cache.get_chunk(1, 1, 0) is None

    async def test_empty_put_ignored(self, cache):
        await cache.put_chunk(1, 1, 0, b"")
        assert await cache.get_chunk(1, 1, 0) is None

    async def test_clear(self, cache, tmp_path):
        await cache.put_chunk(1, 1, 0, b"12345678")
        await cache.clear()
        assert await cache.get_chunk(1, 1, 0) is None
        # directory is recreated empty
        assert os.path.isdir(str(tmp_path))


class TestMessageMetaStore:
    @pytest.fixture
    def store(self, tmp_path):
        from tgfs.utils.message_meta_store import MessageMetaStore

        return MessageMetaStore(directory=str(tmp_path))

    def test_put_get_roundtrip(self, store):
        from tgfs.reqres import Document, MessageResp
        import datetime

        msg = MessageResp(
            message_id=42,
            text="hello",
            document=Document(
                size=1024,
                id=7,
                access_hash=8,
                file_reference=b"\x01\x02\x03",
                mime_type="video/mp4",
                file_name="a.mp4",
            ),
            date=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc),
        )
        store.put(100, msg)
        loaded = store.get(100, 42)

        assert loaded is not None
        assert loaded.message_id == 42
        assert loaded.text == "hello"
        assert loaded.document.id == 7
        assert loaded.document.access_hash == 8
        assert loaded.document.file_reference == b"\x01\x02\x03"
        assert loaded.document.mime_type == "video/mp4"
        assert loaded.date == msg.date

    def test_get_missing_returns_none(self, store):
        assert store.get(100, 999) is None

    def test_corrupted_file_returns_none(self, store, tmp_path):
        path = os.path.join(str(tmp_path), "100", "50.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("{bad json")
        assert store.get(100, 50) is None

    def test_invalidate(self, store, tmp_path):
        from tgfs.reqres import Document, MessageResp

        msg = MessageResp(message_id=1, text="", document=None, date=None)
        store.put(1, msg)
        store.invalidate(1, 1)
        assert store.get(1, 1) is None
