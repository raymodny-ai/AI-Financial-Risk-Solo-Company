"""Backend log reading, structured parsing, download, and safe truncation service."""
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, Dict, List, Union

LOG_FILENAME = "risk_desk.log"
_MAX_TAIL_BYTES = 1024 * 1024  # Read at most 1 MB from file tail
_LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:[,.]\d+)?)\s+-\s+(.+?)\s+-\s+(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\s+-\s*(.*)$"
)


def resolve_log_file(logs_dir: Union[str, Path]) -> Path:
    """Return the main rotating log file path."""
    return Path(logs_dir) / LOG_FILENAME


def _read_tail_text(log_file: Path, max_bytes: int = _MAX_TAIL_BYTES) -> tuple[str, bool]:
    """Read up to max_bytes from the end of log_file cleanly aligned to line boundaries."""
    size = log_file.stat().st_size
    if size <= max_bytes:
        return log_file.read_text(encoding="utf-8", errors="replace"), False

    with log_file.open("rb") as fp:
        fp.seek(size - max_bytes)
        chunk = fp.read()
    text = chunk.decode("utf-8", errors="replace")
    newline_idx = text.find("\n")
    if newline_idx != -1:
        text = text[newline_idx + 1 :]
    return text, True


def _parse_entries(raw_text: str) -> List[Dict[str, str]]:
    """Parse log text and fold multiline tracebacks onto their parent log entry."""
    entries: List[Dict[str, str]] = []
    for line in raw_text.splitlines():
        if not line.strip() and not entries:
            continue
        match = _LOG_LINE_RE.match(line)
        if match:
            ts, logger_name, level, msg = match.groups()
            norm_level = "WARNING" if level == "WARN" else level
            entries.append(
                {
                    "timestamp": ts,
                    "logger": logger_name.strip(),
                    "level": norm_level,
                    "message": msg,
                }
            )
        elif entries:
            entries[-1]["message"] = f"{entries[-1]['message']}\n{line}" if entries[-1]["message"] else line
        else:
            entries.append(
                {
                    "timestamp": "",
                    "logger": "system",
                    "level": "INFO",
                    "message": line,
                }
            )
    return entries


def read_system_logs(
    logs_dir: Union[str, Path],
    limit: int = 200,
    level: str = "ALL",
    query: str = "",
) -> Dict[str, Any]:
    """Read, parse, count, and filter backend logs."""
    log_file = resolve_log_file(logs_dir)
    if not log_file.exists():
        return {
            "log_file": str(log_file.resolve()),
            "exists": False,
            "file_size_bytes": 0,
            "updated_at": None,
            "tail_truncated": False,
            "total_parsed": 0,
            "total_matched": 0,
            "level_counts": {"DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0},
            "entries": [],
        }

    stat = log_file.stat()
    raw_text, tail_truncated = _read_tail_text(log_file)
    parsed = _parse_entries(raw_text)

    level_counts = {"DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0}
    for item in parsed:
        lvl = item["level"]
        if lvl == "CRITICAL":
            level_counts["ERROR"] += 1
        elif lvl in level_counts:
            level_counts[lvl] += 1

    norm_filter = (level or "ALL").strip().upper()
    needle = (query or "").strip().lower()

    def _level_ok(entry_lvl: str) -> bool:
        if norm_filter in ("", "ALL"):
            return True
        if norm_filter == "WARN_ERROR":
            return entry_lvl in ("WARNING", "ERROR", "CRITICAL")
        if norm_filter == "ERROR":
            return entry_lvl in ("ERROR", "CRITICAL")
        return entry_lvl == norm_filter

    matched = [
        item
        for item in parsed
        if _level_ok(item["level"])
        and (
            not needle
            or needle in item["message"].lower()
            or needle in item["logger"].lower()
            or needle in item["timestamp"].lower()
        )
    ]

    capped_limit = max(1, min(limit, 1000))
    sliced = matched[-capped_limit:]

    return {
        "log_file": str(log_file.resolve()),
        "exists": True,
        "file_size_bytes": stat.st_size,
        "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        "tail_truncated": tail_truncated,
        "total_parsed": len(parsed),
        "total_matched": len(matched),
        "level_counts": level_counts,
        "entries": sliced,
    }


def read_raw_log_text(logs_dir: Union[str, Path]) -> str:
    """Return full text of risk_desk.log for export download."""
    log_file = resolve_log_file(logs_dir)
    if not log_file.exists():
        return ""
    return log_file.read_text(encoding="utf-8", errors="replace")


def clear_system_logs(logs_dir: Union[str, Path]) -> Dict[str, Any]:
    """Truncate risk_desk.log in place to preserve open RotatingFileHandler descriptors."""
    log_dir_path = Path(logs_dir)
    log_dir_path.mkdir(parents=True, exist_ok=True)
    log_file = log_dir_path / LOG_FILENAME

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
    audit_line = f"{now_str} - app.risk_company.log_service - INFO - [AUDIT] 用户手动清空后台日志\n"

    if log_file.exists():
        with log_file.open("r+", encoding="utf-8", errors="replace") as fp:
            fp.seek(0)
            fp.truncate(0)
            fp.write(audit_line)
            fp.flush()
    else:
        log_file.write_text(audit_line, encoding="utf-8")

    return {"cleared": True, "log_file": str(log_file.resolve())}
