"""预置 pandas 的分块 CSV 读取。逐条校验与实际解析共用同一条输入流。"""
import csv
import io
from contextlib import ExitStack, contextmanager


class _CheckedText(io.TextIOBase):
    """C 引擎在分块边界或 usecols 下可能丢弃多余字段，送入前先核对原始记录。"""

    def __init__(self, source, delimiter, header, limit):
        self.lines = []
        self.records = csv.reader(self._capture(source), delimiter=delimiter, strict=True)
        self.width = None
        self.header = header
        self.limit = limit
        self.rows = 0
        self.eof = False

    def _capture(self, source):
        append = self.lines.append
        for line in source:
            if "\0" in line:
                raise ValueError("CSV 含空字符，请核对编码或文件内容")
            append(line)
            self.remaining -= len(line)
            yield line

    def read(self, size=-1):
        if size < 0:
            raise ValueError("CSV 分块不支持无限制读取")
        if size == 0 or (not self.header and self.rows == self.limit):
            return ""
        lines = self.lines
        self.remaining = size
        width, rows, limit = self.width, self.rows, self.limit
        try:
            for row in self.records:
                count = len(row)
                # 空白物理行只在独立成记录时剔除，引号内换行原样保留。
                if not count or (count == 1 and not lines[-1].strip(" \t\r\n")):
                    self.remaining += len(lines.pop())
                    continue
                if width is None:
                    width = count
                if count != width:
                    raise ValueError(
                        f"CSV 第 {self.records.line_num} 行结束的记录应有 {width} 列，"
                        f"实际 {count} 列，请核对分隔符和原始记录"
                    )
                if self.header:
                    self.header = False
                else:
                    rows += 1
                # 仅在完整记录末尾交给 pandas，不能切断跨行字段。
                if self.remaining <= 0 or rows == limit:
                    break
            else:
                self.eof = True
        except csv.Error as exc:
            raise ValueError(f"CSV 第 {self.records.line_num} 行附近解析失败：{exc}") from exc
        self.width, self.rows = width, rows
        block = "".join(lines)
        lines.clear()
        return block


@contextmanager
def _checked_source(path, raw_options):
    options = raw_options.copy()
    options.pop("filepath_or_buffer", None)
    sep = options.pop("delimiter", options.get("sep", ","))
    enc = options.pop("encoding", None) or "utf-8-sig"
    limit = options.get("nrows")
    supported = {"chunksize", "iterator", "sep", "nrows", "header", "dtype", "usecols",
                 "na_values", "keep_default_na", "na_filter", "true_values", "false_values",
                 "parse_dates", "date_format", "thousands", "decimal", "low_memory",
                 "on_bad_lines", "encoding_errors", "engine", "index_col", "float_precision"}
    extra = options.keys() - supported
    if extra:
        raise ValueError(f"预置 CSV 全量或分块不支持参数：{', '.join(sorted(extra))}")
    if (not isinstance(sep, str) or len(sep) != 1 or not sep.isascii()
            or sep in '\r\n"\0' or options.get("sep", sep) != sep
            or options.get("header", "infer") not in ("infer", 0, None)
            or options.get("engine") not in (None, "c")
            or options.get("on_bad_lines", "error") != "error"
            or options.get("encoding_errors", "strict") != "strict"):
        raise ValueError("预置 CSV 全量或分块仅支持单字符 ASCII 分隔符、首行或无表头、C 引擎严格解析")
    if "delimiter" in raw_options or "sep" in raw_options:
        options["sep"] = sep
    with open(path, encoding=enc, newline="") as source:
        yield _CheckedText(source, sep, options.get("header", "infer") is not None, limit), options


def read_complete(read_csv, path, options):
    """整表读取也核对投影前的原始列数，保留 pandas 全表类型推断。"""
    with _checked_source(path, options) as (checked, params):
        params.pop("nrows")
        frame = read_csv(checked, **params)
        if not checked.eof or len(frame) != checked.rows:
            raise ValueError("CSV 解析行数与原文记录数不符，请核对参数")
        return frame


class CsvChunks:
    """保留 pandas 的分块索引与类型推断，只向调用方提供有界读取。"""

    def __init__(self, read_csv, path, options, warnings):
        self.size = options["chunksize"]
        self.delivered = 0
        self.warnings = warnings
        with ExitStack() as stack:
            self.checked, options = stack.enter_context(_checked_source(path, options))
            self.reader = stack.enter_context(read_csv(self.checked, **options))
            self.stack = stack.pop_all()
        if warnings is not None:
            warnings.pending.add(self)

    def __iter__(self):
        return self

    def __next__(self):
        return self.get_chunk()

    def get_chunk(self, size=None):
        if size is None:
            size = self.size
        if type(size) is not int or not 0 < size <= self.size:
            raise ValueError("分块读取的行数须在 1 到 chunksize 之间")
        if self.reader is None:
            raise StopIteration
        try:
            frame = self.reader.get_chunk(size)
        except StopIteration:
            self.close()
            if self.delivered != self.checked.rows:
                raise ValueError("CSV 解析行数与原文记录数不符，请核对参数")
            if self.checked.eof and self.warnings is not None:
                self.warnings.pending.discard(self)
            raise
        except BaseException:
            self.close()
            raise
        self.delivered += len(frame)
        return frame

    def read(self, nrows=None):
        if nrows is None:
            raise ValueError("分块读取请指定不超过 chunksize 的 nrows")
        return self.get_chunk(nrows)

    def close(self):
        self.reader = None
        self.stack.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
