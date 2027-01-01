"""Shared sandbox input encoding and XLSX safety checks."""

import codecs
import logging
import os
import zipfile

logger = logging.getLogger(__name__)

_MAX_EXCEL_FILE_SIZE_MB = 100
_XLSX_MAX_COMPRESSION_RATIO = 100.0
_XLSX_MAX_ZIP_ENTRIES = 1000
_XLSX_MAGIC = b"PK\x03\x04"


def detect_encoding(abs_path: str) -> str | None:
    """检测文件编码，非 UTF-8 返回实际编码。"""
    try:
        import chardet
        with open(abs_path, "rb") as f:
            raw = f.read(64 * 1024)
        if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            return "utf-32"
        if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return "utf-16"
        try:
            codecs.getincrementaldecoder("utf-8")().decode(raw, final=False)
            return "utf-8"
        except UnicodeDecodeError:
            pass
        result = chardet.detect(raw)
        encoding = result.get("encoding", "utf-8") or "utf-8"
        if result.get("confidence", 0) > 0.7 and encoding.lower() in ("gb2312", "gbk", "gb18030"):
            return "gb18030"
        # 单字节猜测能吞掉任意字节，不能作为确定的解码依据。
        return None
    except ImportError:
        pass
    except Exception:
        logger.debug("Encoding detection failed")
    return "utf-8"


def validate_xlsx_safety(abs_path: str) -> None:
    """Reject invalid containers and unsafe expansion before opening a workbook."""
    try:
        with open(abs_path, "rb") as source:
            if source.read(4) != _XLSX_MAGIC:
                raise ValueError("文件不是合法的 XLSX 格式")
            file_size = os.fstat(source.fileno()).st_size
            with zipfile.ZipFile(source) as archive:
                infos = archive.infolist()
    except OSError:
        raise ValueError("无法读取 XLSX 文件") from None
    except zipfile.BadZipFile:
        raise ValueError("XLSX 压缩容器损坏") from None

    if len(infos) > _XLSX_MAX_ZIP_ENTRIES:
        raise ValueError(f"XLSX 内部条目超过 {_XLSX_MAX_ZIP_ENTRIES} 个")
    if sum(info.file_size for info in infos) > file_size * _XLSX_MAX_COMPRESSION_RATIO:
        raise ValueError(f"XLSX 压缩比超过 {_XLSX_MAX_COMPRESSION_RATIO:g} 倍")
