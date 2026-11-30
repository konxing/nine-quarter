"""打包相关测试：图标文件结构、无控制台时的自检输出。"""
import json
import struct
import sys
from pathlib import Path

import pytest

from launcher import make_icon


class TestBuildEnvironment:
    def test_uses_target_python_tcl_and_overrides_parent_app_paths(self, tmp_path):
        import build_exe

        (tmp_path / "tcl" / "tcl8.6").mkdir(parents=True)
        (tmp_path / "tcl" / "tcl8.6" / "init.tcl").write_text("", encoding="utf-8")
        (tmp_path / "tcl" / "tk8.6").mkdir(parents=True)
        env = build_exe._tcl_environment(tmp_path, source={
            "TCL_LIBRARY": r"C:\OtherApp\tcl", "TK_LIBRARY": r"C:\OtherApp\tk",
            "PATH": "keep-me",
        })
        assert env["TCL_LIBRARY"] == str(tmp_path / "tcl" / "tcl8.6")
        assert env["TK_LIBRARY"] == str(tmp_path / "tcl" / "tk8.6")
        assert env["PATH"] == "keep-me"

    def test_drops_injected_paths_when_target_has_no_tcl(self, tmp_path):
        import build_exe

        env = build_exe._tcl_environment(tmp_path, source={
            "TCL_LIBRARY": r"C:\OtherApp\tcl", "TK_LIBRARY": r"C:\OtherApp\tk",
        })
        assert "TCL_LIBRARY" not in env
        assert "TK_LIBRARY" not in env


class TestIcon:
    def test_ico_contains_png_images(self, tmp_path):
        out = make_icon.build_icon(tmp_path / "icon.ico")
        data = out.read_bytes()
        reserved, kind, count = struct.unpack("<HHH", data[:6])
        assert (reserved, kind) == (0, 1)
        assert count >= 4
        # 每个条目指向的数据必须是 PNG
        for i in range(count):
            entry = data[6 + i * 16: 6 + (i + 1) * 16]
            size, offset = struct.unpack("<II", entry[8:16])
            assert data[offset:offset + 8] == b"\x89PNG\r\n\x1a\n"
            assert size > 0


class TestSelfcheckWithoutConsole:
    def test_writes_json_file_when_stdout_missing(self, tmp_path, monkeypatch):
        from launcher import __main__ as entry
        (tmp_path / "backend").mkdir()
        (tmp_path / "frontend").mkdir()
        (tmp_path / "VERSION").write_text("3.1.0\n", encoding="utf-8")
        from backend.db import init_db

        db = tmp_path / "data" / "nine-quarter.db"
        init_db(db)
        monkeypatch.setenv("DB_PATH", str(db))
        monkeypatch.setattr(sys, "argv", ["nine-quarter", "--selfcheck",
                                          "--root", str(tmp_path)])
        monkeypatch.setattr(sys, "stdout", None)
        entry.main()
        out = tmp_path / "launcher-selfcheck.json"
        assert out.exists()
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["root"] == str(tmp_path)
        assert payload["version"] == "3.1.0"
        assert "python_ok" in payload
        assert "node_ok" in payload
        assert "winget_ok" in payload
        assert payload["schema_version"] == 6
        assert payload["data_ready"] is False
        assert payload["data_detail"] == "股票池或日线数据为空"
        assert payload["frontend_build"] is False
        assert payload["needs_setup"] is True
