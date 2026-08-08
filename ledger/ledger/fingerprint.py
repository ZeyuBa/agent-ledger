"""文件指纹：sha1(前 8KB + str(size) + str(mtime))。

增量扫描、摘要缓存、变更检测的统一依据（共享知识 §8-4）：
hash / size / mtime 三者全等才算文件未变。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Fingerprint:
    """文件内容指纹。"""

    hash_hex: str
    size: int
    mtime: float

    @staticmethod
    def compute(path: Path, sample_bytes: int = 8192) -> "Fingerprint":
        """计算文件指纹：sha1(前 sample_bytes 字节 + str(size) + str(mtime))。"""
        p = Path(path).resolve()
        st = p.stat()
        with p.open("rb") as f:
            sample = f.read(sample_bytes)
        digest = hashlib.sha1()
        digest.update(sample)
        digest.update(str(st.st_size).encode("utf-8"))
        digest.update(str(st.st_mtime).encode("utf-8"))
        return Fingerprint(hash_hex=digest.hexdigest(), size=st.st_size, mtime=st.st_mtime)

    def matches(self, other: "Fingerprint") -> bool:
        """三者全等判断：与另一指纹比较是否未变。"""
        return (
            self.hash_hex == other.hash_hex
            and self.size == other.size
            and self.mtime == other.mtime
        )
