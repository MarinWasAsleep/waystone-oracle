import io
import os
import time
import zipfile

from waystone_oracle import diagnostics, updater
from waystone_oracle.discord_bridge import _is_old_message


def _snowflake(age_s: float) -> str:
    return str(int((time.time() - age_s) * 1000 - 1_420_070_400_000) << 22)


def _archive() -> bytes:
    files = {
        "VERSION": "9.9.9\n",
        "waystone_oracle/__init__.py": '__version__ = "9.9.9"\n',
        "waystone_oracle/main.py": "",
        "launcher/waystone-oracle.sh": "#!/bin/sh\n",
    }
    files.update({name: "" for name in updater._REQUIRED_ARCHIVE_FILES if name not in files})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, text in files.items():
            zf.writestr(f"root/{name}", text)
    return buffer.getvalue()


def test_old_discord_messages_are_not_new_offers():
    assert _is_old_message(_snowflake(3600))
    assert not _is_old_message(_snowflake(30))
    assert not _is_old_message("2001")


def test_update_keeps_only_three_backups_and_leaves_other_folders(tmp_path):
    keep = tmp_path / "cache" / "update_backup" / "manual"
    keep.mkdir(parents=True)
    for _ in range(6):
        assert updater.apply_update_archive(_archive(), tmp_path).applied
    names = [p.name for p in keep.parent.iterdir()]
    assert "manual" in names
    assert len(names) == 4
    if os.name != "nt":
        assert os.access(tmp_path / "launcher" / "waystone-oracle.sh", os.X_OK)


def test_shell_launcher_mode_is_executable(tmp_path):
    assert updater._target_mode("launcher/x.sh", tmp_path / "none", 0) & 0o111


def test_proxy_passwords_are_masked_without_scheme_and_with_at_sign():
    for proxy in ("user:se@cret@10.0.0.1:8080", "http://user:se@cret@10.0.0.1:8080"):
        masked = diagnostics._mask_proxy(proxy)
        assert "cret" not in masked and "se@" not in masked, masked
