from pathlib import Path

from tests.personal_network import _astrbot_stub

_astrbot_stub.install()


from decision.data_paths import move_legacy


def test_move_legacy_moves_once_and_keeps_newer(tmp_path: Path):
    old = tmp_path / "config" / "multimodal_cache.json"
    new = tmp_path / "plugin_data" / "astrbot_plugin_decision" / "multimodal_cache.json"
    old.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    move_legacy(old, new)
    assert new.read_text(encoding="utf-8") == "old" and not old.exists()

    old.write_text("stale", encoding="utf-8")
    move_legacy(old, new)
    assert new.read_text(encoding="utf-8") == "old"


def test_move_legacy_moves_directories(tmp_path: Path):
    old = tmp_path / "config" / "astrbot_plugin_decision" / "image_cache"
    (old / "a.png").parent.mkdir(parents=True)
    (old / "a.png").write_bytes(b"x")
    new = tmp_path / "plugin_data" / "astrbot_plugin_decision" / "image_cache"
    move_legacy(old, new)
    assert (new / "a.png").read_bytes() == b"x"
