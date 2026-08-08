"""Fingerprint 最小回归：指纹稳定性 / 变更检测 / GBK 采样。"""
from __future__ import annotations

from pathlib import Path

from ledger.fingerprint import Fingerprint


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_same_file_twice_equal(tmp_path: Path) -> None:
    f = _write(tmp_path / "a.txt", "hello ledger 产出台账".encode("utf-8"))
    fp1 = Fingerprint.compute(f)
    fp2 = Fingerprint.compute(f)
    assert fp1 == fp2
    assert fp1.matches(fp2)


def test_content_change_detected(tmp_path: Path) -> None:
    f = _write(tmp_path / "a.txt", "version one".encode("utf-8"))
    fp1 = Fingerprint.compute(f)
    f.write_bytes("version two changed".encode("utf-8"))
    fp2 = Fingerprint.compute(f)
    assert not fp1.matches(fp2)
    assert fp1.hash_hex != fp2.hash_hex


def test_size_change_detected(tmp_path: Path) -> None:
    f = _write(tmp_path / "a.txt", b"abc")
    fp1 = Fingerprint.compute(f)
    f.write_bytes(b"abcd")
    fp2 = Fingerprint.compute(f)
    assert not fp1.matches(fp2)


def test_gbk_sampling_stable(tmp_path: Path) -> None:
    # GBK 编码中文内容：指纹按字节采样，不参与解码，两次一致
    data = "用户画像,年龄,城市,兴趣\n1,25,北京,直播\n2,30,上海,带货".encode("gb18030")
    f = _write(tmp_path / "gbk_data.csv", data)
    fp1 = Fingerprint.compute(f)
    fp2 = Fingerprint.compute(f)
    assert fp1 == fp2
    assert fp1.hash_hex == fp2.hash_hex


def test_change_beyond_sample_window_detected_via_size(tmp_path: Path) -> None:
    # 前 8KB 采样窗口未变，但 size 参与哈希 → 仍能检测变更
    f = _write(tmp_path / "big.txt", b"x" * 10000)
    fp1 = Fingerprint.compute(f)
    f.write_bytes(b"x" * 10000 + b"y" * 100)
    fp2 = Fingerprint.compute(f)
    assert fp1.hash_hex != fp2.hash_hex
