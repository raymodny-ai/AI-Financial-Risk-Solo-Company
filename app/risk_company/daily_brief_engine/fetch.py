#!/usr/bin/env python3
"""Fetch raw inputs for the daily market brief: CBOE option chains, Yahoo bars,
FRED liquidity/rates & official US macro release series, and US TreasuryDirect auctions.

Every artifact lands in <workdir>/data/daily_brief/. Never read option chain files inline in LLM
context (they are megabytes); compute.py and calendar_tool.py parse them.
Exit code 1 if any option chain failed; non-chain partial failures warn and return 0.
"""
import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# CBOE delayed-quote symbol -> local name. "_NDX" returns the full index chain
# (NDX monthlies + NDXP weeklies) as one ~7 MB file; plain "NDX" 404s.
CHAINS = {"NDX": "_NDX", "QQQ": "QQQ", "GLD": "GLD"}

YAHOO = ["^NDX", "^GSPC", "^RUT", "^VIX", "GC=F", "SI=F", "CL=F", "DX-Y.NYB",
         "^TNX", "^FVX", "BTC-USD", "NVDA", "SPY", "QQQ", "GLD", "TSLA", "MSFT"]
YAHOO_RANGE = "2y"  # 2y guarantees full 252-day rolling 52w window + full calendar YTD even in Q4/Q1

# Core money-market, Fed balance sheet, curve, and credit series (long history from 2019)
FRED = ["SOFR", "IORB", "EFFR", "RRPONTSYD", "DFEDTARL", "DFEDTARU", "WALCL",
        "WRESBAL", "WTREGEN", "DFII10", "DGS10", "DGS2", "T10Y2Y", "BAMLH0A0HYM2",
        "VIXCLS", "NASDAQ100", "T10YIE"]

# Official US macro release series (BLS / BEA / Census / Treasury / U. Michigan via FRED)
FRED_MACRO = [
    # Inflation
    "CPIAUCSL", "CPILFESL", "PCEPI", "PCEPILFE", "PPIFIS",
    # Labor
    "PAYEMS", "UNRATE", "CES0500000003", "CIVPART", "ICSA", "CCSA", "JTSJOL",
    # Growth, consumption & sentiment
    "A191RL1Q225SBEA", "RSAFS", "INDPRO", "DGORDER", "UMCSENT",
    # Housing, trade & fiscal
    "HOUST", "PERMIT", "HSN1F", "BOPGSTB", "MTSDS133FMS",
]

FRED_COSD = "2019-01-01"        # long enough for 2019/2025 repo precedents + rolling 52w percentiles
FRED_MACRO_COSD = "2024-01-01"  # 2+ years guarantees YoY, MoM, and recent revision comparisons

# Official US TreasuryDirect auction schedules (upcoming + recently auctioned awaiting settlement)
TREASURY_ENDPOINTS = {
    "upcoming": "https://www.treasurydirect.gov/TA_WS/securities/upcoming?format=json",
    "auctioned": "https://www.treasurydirect.gov/TA_WS/securities/auctioned?format=json&days=21",
}


def resolve_workdir(workdir=None):
    """Resolve workspace root across both legacy (<root>/scripts/daily_brief) and self-contained skill bundles."""
    if workdir:
        return os.path.abspath(workdir)
    env_wd = os.environ.get("DAILY_BRIEF_WORKDIR")
    if env_wd:
        return os.path.abspath(env_wd)
    parent = os.path.basename(os.path.dirname(BASE))
    if os.path.basename(BASE) == "daily_brief" and parent == "scripts":
        return os.path.abspath(os.path.join(BASE, "..", ".."))
    return os.path.abspath(os.getcwd())


def _is_html_error(path):
    with open(path, "rb") as f:
        head = f.read(200).lower()
    return b"<!doctype html" in head or b"<html" in head


def curl(url, out, referer=None, maxtime=120, browser_ua=True):
    """Fetch URL to disk via curl (preferred) or urllib fallback.
    FRED hangs when a browser User-Agent is sent; pass browser_ua=False there.
    """
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if os.path.exists(out):
        try:
            os.remove(out)
        except OSError:
            pass

    if curl_bin:
        cmd = [curl_bin, "-sL", "--max-time", str(maxtime), "-o", out]
        if browser_ua:
            cmd += ["-A", UA]
        if referer:
            cmd += ["-H", "Referer: " + referer]
        cmd.append(url)
        subprocess.run(cmd, capture_output=True, text=True)
    else:
        headers = {}
        if browser_ua:
            headers["User-Agent"] = UA
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=maxtime) as resp, open(out, "wb") as fh:
                shutil.copyfileobj(resp, fh)
        except Exception:
            return 0

    if not os.path.exists(out):
        return 0
    if _is_html_error(out):
        os.remove(out)  # FRED/Yahoo sometimes serve an HTML error page with HTTP 200
        return 0
    return os.path.getsize(out)


def fetch_with_retry(url, out, min_bytes, referer=None, maxtime=120, browser_ua=True, retries=1):
    for _ in range(retries + 1):
        n = curl(url, out, referer=referer, maxtime=maxtime, browser_ua=browser_ua)
        if n > min_bytes:
            return n
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Fetch raw CBOE, Yahoo, FRED (rates + official macro), and TreasuryDirect auction data."
    )
    ap.add_argument("--workdir", help="Workspace directory where data/daily_brief/ will be written")
    ap.add_argument("--workers", type=int, default=6, help="Max concurrent workers for Yahoo/FRED/Treasury fetches")
    args = ap.parse_args(argv)

    root = resolve_workdir(args.workdir)
    raw = os.path.join(root, "data", "daily_brief")
    os.makedirs(raw, exist_ok=True)

    manifest = {"workdir": root, "fetched": {}, "failed": []}

    # 1. Option chains (sequential to avoid CBOE CDN throttling on large ~7MB payloads)
    for name, sym in CHAINS.items():
        p = os.path.join(raw, f"opt_{name}.json")
        n = fetch_with_retry(
            f"https://cdn.cboe.com/api/global/delayed_quotes/options/{sym}.json",
            p, min_bytes=200_000,
            referer=f"https://www.cboe.com/delayed_quotes/{name}/quote_table",
            maxtime=180,
        )
        if n > 200_000:
            manifest["fetched"][f"chain:{name}"] = n
        else:
            manifest["failed"].append(f"chain:{name}")

    # 2. Build concurrent job list for Yahoo, FRED core, FRED macro, and TreasuryDirect
    jobs = []
    for t in YAHOO:
        fn = t.replace("^", "").replace("=", "").replace("-USD", "").replace(".", "")
        p = os.path.join(raw, f"yh_{fn}.json")
        jobs.append((
            f"yahoo:{t}",
            f"https://query1.finance.yahoo.com/v8/finance/chart/{t}?range={YAHOO_RANGE}&interval=1d",
            p, 1000, "https://finance.yahoo.com/", 60, True,
        ))

    for s in FRED:
        p = os.path.join(raw, f"fred_{s}.txt")
        jobs.append((
            f"fred:{s}",
            f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={s}&cosd={FRED_COSD}",
            p, 200, None, 60, False,
        ))

    for s in FRED_MACRO:
        p = os.path.join(raw, f"fred_{s}.txt")
        jobs.append((
            f"fred_macro:{s}",
            f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={s}&cosd={FRED_MACRO_COSD}",
            p, 100, None, 60, False,
        ))

    for tag, url in TREASURY_ENDPOINTS.items():
        p = os.path.join(raw, f"treasury_{tag}.json")
        jobs.append((
            f"treasury:{tag}",
            url,
            p, 10, None, 45, False,
        ))

    def _run_job(job):
        key, url, out_path, min_b, ref, mt, bua = job
        n = fetch_with_retry(url, out_path, min_bytes=min_b, referer=ref, maxtime=mt, browser_ua=bua)
        return key, n, min_b

    workers = max(1, min(args.workers, 10))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(_run_job, jobs))

    for key, n, min_b in results:
        if n > min_b:
            manifest["fetched"][key] = n
        else:
            manifest["failed"].append(key)

    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    chain_fail = [k for k in manifest["failed"] if k.startswith("chain:")]
    if chain_fail:
        print(f"HARD FAIL: option chain fetch failed: {chain_fail}", file=sys.stderr)
        return 1
    if manifest["failed"]:
        print(f"WARN partial: {manifest['failed']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
