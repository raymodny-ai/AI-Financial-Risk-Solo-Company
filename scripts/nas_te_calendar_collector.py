#!/usr/bin/env python3
"""Zero-dependency TradingEconomics US Economic Calendar Collector (Route A · NAS qoder-desktop).

Runs inside the existing NAS `qoder-desktop` container (which already provides real headed
Chromium 156 on `DISPLAY=:1` with `XAUTHORITY=/config/.XDG/Xauthority`) using `TZ=UTC` and
pure Python 3 standard library CDP (WebSocket RFC 6455) — zero Playwright/Node/LLM needed.

Schedule: Mon-Fri twice daily via NAS systemd timer:
  - 08:00 America/New_York (`--slot pre_market`): today + next 10-14d US schedule & Consensus
  - 17:05 America/New_York (`--slot post_close`): all released Actuals, Surprises & prevRev

Never attempts to bypass CAPTCHA/Cloudflare/Turnstile challenges; if a challenge or error page
is encountered, cleanly closes Chromium and reports `status="blocked_or_captcha"` so Solo AI
Risk Desk falls back to news wires & FRED official data.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

TE_CALENDAR_URL = "https://zh.tradingeconomics.com/calendar"
DEFAULT_INGEST_URL = "http://127.0.0.1:8080/api/v1/risk/calendar/ingest-te"
DEFAULT_CDP_PORT = 19235

_EXTRACT_JS = r"""(() => {
  const title = document.title || "";
  const bodyText = (document.body ? document.body.innerText : "").slice(0, 600);
  const lowBody = (title + " " + bodyText).toLowerCase();
  const blocked = (
    lowBody.includes("error: the request could not be satisfied") ||
    lowBody.includes("just a moment") ||
    lowBody.includes("verify you are human") ||
    lowBody.includes("turnstile") ||
    lowBody.includes("access denied")
  );
  const tables = document.querySelectorAll("table");
  const t1 = tables[1] || document.querySelector("table#calendar");
  const rows = [];
  if (t1 && !blocked) {
    let curDateHdr = "";
    for (const tr of t1.querySelectorAll("tr")) {
      const dataId = (tr.getAttribute("data-id") || "").trim();
      const country = (tr.getAttribute("data-country") || "").trim().toLowerCase();
      if (!dataId) {
        const ths = tr.querySelectorAll("th");
        if (ths.length) {
          const hdr = Array.from(ths).map(x => x.innerText.trim()).filter(Boolean).join(" | ");
          if (/\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d{2}-\d{2}/.test(hdr)) curDateHdr = hdr;
        }
        continue;
      }
      if (country !== "united states") continue;
      const firstTd = tr.querySelector("td");
      const impSpan = tr.querySelector("span[class*='calendar-date-']");
      const linkEl = tr.querySelector("a.calendar-event");
      const thirdTd = tr.querySelectorAll(":scope > td")[2];
      let titleZh = linkEl ? linkEl.innerText.trim() : "";
      if (!titleZh && thirdTd) {
        const sp = thirdTd.querySelector("span:not(.calendar-reference)");
        if (sp) titleZh = sp.innerText.trim();
      }
      const refEl = tr.querySelector("span.calendar-reference");
      const actEl = tr.querySelector("#actual");
      const prevEl = tr.querySelector("#previous");
      const revEl = tr.querySelector("#revised");
      const conEl = tr.querySelector("#consensus");
      const fcEl = tr.querySelector("#forecast");
      rows.append ? null : rows.push({
        data_id: dataId,
        country: country,
        event: (tr.getAttribute("data-event") || "").trim(),
        category: (tr.getAttribute("data-category") || "").trim(),
        symbol: (tr.getAttribute("data-symbol") || "").trim(),
        url: (tr.getAttribute("data-url") || (linkEl ? linkEl.getAttribute("href") : "") || "").trim(),
        date_hdr: curDateHdr,
        date_cell_class: firstTd ? firstTd.className : "",
        imp_class: impSpan ? impSpan.className : "",
        time_text: impSpan ? impSpan.innerText.replace(/\s+/g, " ").trim() : "",
        title_zh: titleZh,
        period: refEl ? refEl.innerText.trim() : "",
        actual: actEl ? actEl.innerText.replace(/\s+/g, " ").trim() : "",
        prev: prevEl ? prevEl.innerText.replace(/\s+/g, " ").trim() : "",
        prev_rev_title: revEl ? (revEl.getAttribute("title") || "").trim() : "",
        consensus: conEl ? conEl.innerText.replace(/\s+/g, " ").trim() : "",
        forecast: fcEl ? fcEl.innerText.replace(/\s+/g, " ").trim() : "",
      });
    }
  }
  return {
    title,
    url: location.href,
    blocked,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    tz_offset_min: -new Date().getTimezoneOffset(),
    table_count: tables.length,
    us_row_count: rows.length,
    rows,
    body_preview: bodyText.slice(0, 220),
  };
})()"""


def _ws_eval(ws_url: str, expression: str, timeout_s: int = 20) -> Dict[str, Any]:
    """Minimal RFC 6455 WebSocket client for Chrome DevTools Protocol Runtime.evaluate (stdlib only)."""
    stripped = ws_url.replace("ws://", "", 1)
    host_port, path = stripped.split("/", 1)
    host, port_s = host_port.split(":")
    sock = socket.create_connection((host, int(port_s)), timeout=timeout_s)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed unexpectedly")
            resp += chunk

        payload = json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True},
            }
        ).encode("utf-8")
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack("!Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(hdr) + mask + masked)

        def _exact(k: int) -> bytes:
            buf = b""
            while len(buf) < k:
                c = sock.recv(k - len(buf))
                if not c:
                    raise EOFError("CDP socket closed")
                buf += c
            return buf

        while True:
            h = _exact(2)
            op = h[0] & 0x0F
            length = h[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", _exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", _exact(8))[0]
            data = _exact(length)
            if op == 1:
                msg = json.loads(data.decode("utf-8", errors="replace"))
                if msg.get("id") == 1:
                    return msg.get("result", {}).get("result", {}).get("value") or {}
    finally:
        sock.close()


def capture_te_calendar(
    url: str = TE_CALENDAR_URL,
    cdp_port: int = DEFAULT_CDP_PORT,
    wait_render_s: int = 8,
) -> Tuple[str, Dict[str, Any]]:
    """Launch a disposable headed Chromium on DISPLAY=:1 with TZ=UTC, extract US rows, and cleanly exit."""
    chromium_bin = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
    if not chromium_bin:
        return "error", {"error": "chromium binary not found in PATH"}

    prof_dir = tempfile.mkdtemp(prefix="te-cal-prof-")
    env = os.environ.copy()
    env.setdefault("DISPLAY", ":1")
    env.setdefault("XAUTHORITY", "/config/.XDG/Xauthority")
    env["TZ"] = "UTC"

    cmd = [
        chromium_bin,
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        f"--user-data-dir={prof_dir}",
        f"--remote-debugging-port={cdp_port}",
        "--window-size=1280,800",
        "--start-minimized",
        url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        tab: Optional[Dict[str, Any]] = None
        for _ in range(30):
            time.sleep(1)
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=3).read()
                tabs = json.loads(raw.decode("utf-8", errors="replace"))
                tab = next((t for t in tabs if "tradingeconomics" in str(t.get("url") or "")), None)
                if tab and tab.get("webSocketDebuggerUrl"):
                    break
            except Exception:
                continue

        if not tab or not tab.get("webSocketDebuggerUrl"):
            return "timeout", {"error": "Chromium CDP tab did not reach tradingeconomics within 30s"}

        time.sleep(max(3, wait_render_s))
        data = _ws_eval(tab["webSocketDebuggerUrl"], _EXTRACT_JS, timeout_s=25)
        if not isinstance(data, dict):
            return "error", {"error": "CDP evaluate returned empty payload"}
        if data.get("blocked") or (data.get("us_row_count", 0) == 0 and data.get("table_count", 0) < 2):
            return "blocked_or_captcha", {
                "error": f"TE page unavailable or gated (title={data.get('title')!r}, tables={data.get('table_count')})",
                "rows": [],
                "tz_offset_min": data.get("tz_offset_min", 0),
            }
        return "ok", data
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=4)
        shutil.rmtree(prof_dir, ignore_errors=True)


def push_to_risk_desk(
    ingest_url: str,
    ingest_token: str,
    slot: str,
    status: str,
    capture_data: Dict[str, Any],
    source_url: str = TE_CALENDAR_URL,
) -> Dict[str, Any]:
    payload = {
        "slot": slot,
        "status": status,
        "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_url": source_url,
        "source_tz_offset_min": int(capture_data.get("tz_offset_min") or 0),
        "error": capture_data.get("error"),
        "rows": capture_data.get("rows") or [],
    }
    req = urllib.request.Request(
        ingest_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Ingest-Token": ingest_token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Capture zh.tradingeconomics.com US calendar via headed Chromium CDP")
    ap.add_argument("--slot", default="manual", choices=["pre_market", "post_close", "manual"])
    ap.add_argument("--url", default=TE_CALENDAR_URL)
    ap.add_argument("--ingest-url", default=os.environ.get("RISK_DESK_INGEST_URL", DEFAULT_INGEST_URL))
    ap.add_argument("--ingest-token", default=os.environ.get("INGEST_TOKEN", ""))
    ap.add_argument("--cdp-port", type=int, default=DEFAULT_CDP_PORT)
    ap.add_argument("--wait-render", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    status, data = capture_te_calendar(url=args.url, cdp_port=args.cdp_port, wait_render_s=args.wait_render)
    summary = {
        "slot": args.slot,
        "capture_status": status,
        "tz": data.get("tz"),
        "tz_offset_min": data.get("tz_offset_min"),
        "us_row_count": len(data.get("rows") or []),
        "error": data.get("error"),
    }
    if args.dry_run:
        print(json.dumps({**summary, "sample_rows": (data.get("rows") or [])[:5]}, ensure_ascii=False, indent=2))
        return 0 if status == "ok" else 1

    if not args.ingest_token:
        print("ERROR: missing --ingest-token or INGEST_TOKEN env", file=sys.stderr)
        return 2

    res = push_to_risk_desk(
        ingest_url=args.ingest_url,
        ingest_token=args.ingest_token,
        slot=args.slot,
        status=status,
        capture_data=data,
        source_url=args.url,
    )
    print(
        json.dumps(
            {
                **summary,
                "ingest_ok": res.get("ok"),
                "ingest_status": res.get("status"),
                "us_rows_ingested": res.get("us_rows_ingested"),
                "released_count": res.get("released_count"),
                "newly_released_count": res.get("newly_released_count"),
                "calendar_tool_ok": res.get("calendar_tool_ok"),
                "fred_conflicts_count": res.get("fred_conflicts_count"),
            },
            ensure_ascii=False,
        )
    )
    return 0 if res.get("ok") or res.get("status") == "TE_MANUAL_CHECK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
