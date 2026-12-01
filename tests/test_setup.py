import hashlib
import io
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from vesper import setup
from vesper.config import Config


def _make_llama_tarball(path: Path) -> bytes:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in (
            ("build/bin/llama-server", b"#!/bin/sh\necho ok\n"),
            ("build/bin/libllama.so.0", b"fake-so-binary"),
            ("build/bin/README.txt", b"ignored"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        sym = tarfile.TarInfo(name="build/bin/libllama.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "libllama.so.0"
        tf.addfile(sym)
    return path.read_bytes()


def test_verify_sha256_pass_and_mismatch(tmp_path):
    f = tmp_path / "sample.bin"
    f.write_bytes(b"vesper")
    expected = hashlib.sha256(b"vesper").hexdigest()
    setup.verify_sha256(f, expected)
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        setup.verify_sha256(f, "0" * 64)


def test_download_llama_verifies_hash_and_extracts_runtime_files(tmp_path, monkeypatch):
    archive_bytes = _make_llama_tarball(tmp_path / "release.tar.gz")
    digest = hashlib.sha256(archive_bytes).hexdigest()
    monkeypatch.setitem(setup.LLAMA_ASSETS, "vulkan", ("release.tar.gz", digest))

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=archive_bytes)
    )
    bin_dir = tmp_path / "share" / "bin"
    with httpx.Client(transport=transport) as client:
        server = setup.download_llama("vulkan", bin_dir, client=client)

    assert server == bin_dir / "llama-server"
    assert server.is_file()
    assert (server.stat().st_mode & 0o111) != 0
    assert (bin_dir / "libllama.so.0").read_bytes() == b"fake-so-binary"
    assert (bin_dir / "libllama.so").is_symlink()
    assert not (bin_dir / "README.txt").exists()


def test_download_llama_rejects_bad_hash(tmp_path, monkeypatch):
    archive_bytes = _make_llama_tarball(tmp_path / "release.tar.gz")
    monkeypatch.setitem(setup.LLAMA_ASSETS, "vulkan", ("release.tar.gz", "f" * 64))
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=archive_bytes)
    )
    bin_dir = tmp_path / "share" / "bin"
    with (
        httpx.Client(transport=transport) as client,
        pytest.raises(ValueError, match="SHA256 mismatch"),
    ):
        setup.download_llama("vulkan", bin_dir, client=client)
    assert not (bin_dir / "llama-server").exists()


def test_link_local_llama_accepts_dir_or_binary(tmp_path):
    local_bin_dir = tmp_path / "llama_build" / "bin"
    local_bin_dir.mkdir(parents=True)
    local_server = local_bin_dir / "llama-server"
    local_server.write_bytes(b"binary")

    dest_bin = tmp_path / "vesper" / "bin"
    linked = setup.link_local_llama(local_bin_dir, dest_bin)
    assert linked.is_symlink()
    assert linked.resolve() == local_server.resolve()

    # Overwrite with --force using direct binary path
    other = tmp_path / "other-llama-server"
    other.write_bytes(b"binary2")
    relinked = setup.link_local_llama(other, dest_bin, force=True)
    assert relinked.resolve() == other.resolve()


def test_link_local_llama_raises_when_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        setup.link_local_llama(tmp_path / "does_not_exist", tmp_path / "bin")


def test_install_assets_skips_copy_when_model_is_same_file(tmp_path):
    fake_repo = tmp_path / "repo"
    model = fake_repo / "models" / "wakeword" / "hey_vesper.onnx"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"onnx")
    cfg = Config(state_dir=tmp_path / "state")
    cfg.wakeword.model = model
    cfg.wakeword.cue_wav = tmp_path / "cue.wav"

    installed = setup.install_assets(cfg, fake_repo, force=True)
    assert installed["wakeword"] == model
    assert model.read_bytes() == b"onnx"
    assert cfg.wakeword.cue_wav.exists()


def test_run_setup_from_local_installs_assets_and_systemd_units(tmp_path, monkeypatch):
    fake_repo = tmp_path / "repo"
    (fake_repo / "models" / "wakeword").mkdir(parents=True)
    (fake_repo / "models" / "wakeword" / "hey_vesper.onnx").write_bytes(b"onnx")
    (fake_repo / "deploy" / "systemd").mkdir(parents=True)
    for unit in setup.SYSTEMD_UNITS:
        (fake_repo / "deploy" / "systemd" / unit).write_text(
            (Path("deploy/systemd") / unit).read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    local_bin = tmp_path / "local_llama" / "llama-server"
    local_bin.parent.mkdir()
    local_bin.write_bytes(b"cuda-binary")

    data_dir = tmp_path / "share" / "vesper"
    systemd_dir = tmp_path / "systemd" / "user"
    cfg = Config(state_dir=tmp_path / "state")
    cfg.wakeword.model = data_dir / "hey_vesper.onnx"
    cfg.wakeword.cue_wav = data_dir / "cue.wav"

    reloads: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, check=False: (reloads.append(cmd), SimpleNamespace(returncode=0))[
            1
        ],
    )

    rc = setup.run_setup(
        from_local=local_bin.parent,
        cfg=cfg,
        root=fake_repo,
        data_dir=data_dir,
        systemd_dir=systemd_dir,
    )
    assert rc == 0
    assert (data_dir / "bin" / "llama-server").resolve() == local_bin.resolve()
    assert (data_dir / "hey_vesper.onnx").read_bytes() == b"onnx"
    assert (data_dir / "cue.wav").exists()

    vesperd_text = (systemd_dir / "vesperd.service").read_text(encoding="utf-8")
    assert str(fake_repo.resolve()) in vesperd_text
    assert "%h/Projects/jarvis" not in vesperd_text
    assert (systemd_dir / "llama-server.service").exists()
    assert reloads == [["systemctl", "--user", "daemon-reload"]]
