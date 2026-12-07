import os

import pytest
import yaml

from tgfs.scanner import ScannerState


class TestScannerState:
    def test_load_missing_file_returns_empty_state(self, tmp_path):
        state = ScannerState.load(str(tmp_path / "nonexistent.yaml"))
        assert state.last_message_ids == {}
        assert state.imported_message_ids == {}

    def test_load_empty_path_returns_empty_state(self):
        state = ScannerState.load("")
        assert state.last_message_ids == {}

    def test_save_load_roundtrip(self, tmp_path):
        path = str(tmp_path / "scanner-state.yaml")
        state = ScannerState(
            last_message_ids={"channel-a": 42},
            imported_message_ids={"channel-a": {1, 2, 3}},
        )

        state.save(path)
        loaded = ScannerState.load(path)

        assert loaded.last_message_ids == {"channel-a": 42}
        assert loaded.imported_message_ids == {"channel-a": {1, 2, 3}}

    def test_save_is_atomic_no_tmp_leftover(self, tmp_path):
        path = str(tmp_path / "scanner-state.yaml")
        ScannerState(last_message_ids={"c": 1}).save(path)

        # 保存后不残留临时文件
        assert os.path.exists(path)
        assert not os.path.exists(f"{path}.tmp")
        with open(path) as f:
            assert yaml.safe_load(f)["last_message_ids"] == {"c": 1}

    def test_save_overwrites_existing_content_atomically(self, tmp_path):
        path = str(tmp_path / "scanner-state.yaml")
        ScannerState(last_message_ids={"c": 1}).save(path)
        ScannerState(last_message_ids={"c": 2}).save(path)

        loaded = ScannerState.load(path)
        assert loaded.last_message_ids == {"c": 2}
        assert not os.path.exists(f"{path}.tmp")

    def test_save_creates_missing_directories(self, tmp_path):
        path = str(tmp_path / "a" / "b" / "scanner-state.yaml")
        ScannerState(last_message_ids={"c": 7}).save(path)

        assert ScannerState.load(path).last_message_ids == {"c": 7}

    def test_save_disabled_without_path(self):
        # 空路径时静默跳过, 不抛异常
        ScannerState().save("")
