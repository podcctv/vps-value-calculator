from datetime import date, timedelta
from calendar import monthrange
from jinja2 import Environment, FileSystemLoader
from pathlib import Path, PurePath
import base64
from functools import lru_cache
from typing import Optional, Tuple
import re
import requests
import time
from werkzeug.utils import secure_filename
import ipaddress

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "images"

env = Environment(loader=FileSystemLoader(TEMPLATE_DIR))
TWEMOJI_BASE = "https://cdnjs.cloudflare.com/ajax/libs/twemoji/14.0.2/svg"
RATE_API = "https://open.er-api.com/v6/latest/"
# Same response shape ({"rates": {...}}); only used when RATE_API fails.
FALLBACK_RATE_API = "https://allratestoday.com/api/compat/exchangerate-api/v6/latest/"


@lru_cache()
def twemoji_url(emoji: str) -> str:
    """Return a data URI embedding the Twemoji SVG for ``emoji``.

    Some forums block external image loads inside pasted SVGs. By
    inlining the emoji as a base64 ``data:`` URI, the generated SVG is
    self-contained and renders correctly when copied elsewhere.
    """
    code_points = "-".join(f"{ord(c):x}" for c in emoji)
    url = f"{TWEMOJI_BASE}/{code_points}.svg"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        encoded = base64.b64encode(resp.content).decode("ascii")
        return f"data:image/svg+xml;base64,{encoded}"
    except Exception:
        return ""


env.filters["twemoji_url"] = twemoji_url


def add_months(dt: date, months: int) -> date:
    """Return a date with ``months`` added, keeping day if possible."""
    month = dt.month - 1 + months
    year = dt.year + month // 12
    month = month % 12 + 1
    day = min(dt.day, monthrange(year, month)[1])
    return date(year, month, day)


def fetch_cny_rate(currency: str) -> Optional[float]:
    """Return the CNY value of 1 ``currency``, or None if no source answers."""
    for api in (RATE_API, FALLBACK_RATE_API):
        try:
            resp = requests.get(f"{api}{currency}", timeout=10)
            rate = resp.json().get("rates", {}).get("CNY")
            if rate:
                return float(rate)
        except Exception:
            pass
    return None


def calculate_remaining(vps):
    today = date.today()
    if not vps.purchase_date or not vps.renewal_days:
        return {
            "remaining_days": 0,
            "remaining_value": 0.0,
            "total_value": 0.0,
            "cycle_start": None,
            "cycle_end": None,
        }

    months_map = {30: 1, 90: 3, 365: 12, 1095: 36}
    start = vps.purchase_date
    if vps.renewal_days in months_map:
        months = months_map[vps.renewal_days]
        while add_months(start, months) <= today:
            start = add_months(start, months)
        end = add_months(start, months)
    else:
        delta = timedelta(days=vps.renewal_days)
        while start + delta <= today:
            start += delta
        end = start + delta

    remaining_days = max((end - today).days, 0)
    total_days = max((end - start).days, 1)
    rate = vps.exchange_rate or 1.0
    if getattr(vps, "exchange_rate_source", "") == "system":
        rate = fetch_cny_rate(vps.currency) or rate
    remaining_value = vps.renewal_price * rate * remaining_days / total_days
    total_value = vps.renewal_price * rate
    sale_percent = getattr(vps, "sale_percent", 0.0) or 0.0
    sale_fixed = getattr(vps, "sale_fixed", 0.0) or 0.0
    push_fee = getattr(vps, "push_fee", 0.0) or 0.0
    push_currency = getattr(vps, "push_fee_currency", "CNY") or "CNY"
    push_rate = 1.0
    if push_currency != "CNY":
        push_rate = fetch_cny_rate(push_currency) or push_rate
    push_fee_cny = push_fee * push_rate
    final_price = (remaining_value + push_fee_cny) * (1 + sale_percent / 100) + sale_fixed
    return {
        "remaining_days": remaining_days,
        "remaining_value": round(remaining_value, 2),
        "total_value": round(total_value, 2),
        "final_price": round(final_price, 2),
        "push_fee_cny": round(push_fee_cny, 2),
        "cycle_start": start,
        "cycle_end": end,
    }


def parse_instance_config(config: str):
    """Parse instance configuration like '2C2G120G' or '8C/0.5G/41G' into cpu/memory/storage."""
    cpu = memory = storage = "-"
    if not config:
        return {"cpu": cpu, "memory": memory, "storage": storage}

    # Normalize and find all numbers followed by letters
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*([A-Za-z]+)", config)
    for value, unit in matches:
        unit = unit.lower()
        if unit.startswith("c") and cpu == "-":
            cpu = f"{value}C"
            continue

        unit_map = {
            "g": "G",
            "gb": "GB",
            "m": "M",
            "mb": "MB",
            "t": "T",
            "tb": "TB",
        }

        if unit in unit_map:
            pretty = unit_map[unit]
            if memory == "-":
                memory = f"{value}{pretty}"
            elif storage == "-":
                storage = f"{value}{pretty}"

    return {"cpu": cpu, "memory": memory, "storage": storage}


def mask_ip(ip: str) -> str:
    """Mask the last two octets of an IPv4 address.

    Any port information or extra text is stripped before masking so that an
    input like ``"1.2.3.4:5678"`` will be rendered as ``"1.2.**.**"``.
    """
    import re

    match = re.search(r"(?:\d{1,3}\.){3}\d{1,3}", ip)
    if not match:
        # Fallback to returning the part before a colon if no IPv4 is found
        return ip.split(":")[0]
    clean_ip = match.group(0)
    parts = clean_ip.split(".")
    return f"{parts[0]}.{parts[1]}.**.**"


_ping_cache = {}
_flag_cache = {}
_isp_cache = {}


def parse_host_port(value: str) -> Tuple[str, Optional[int]]:
    """Split ``value`` into host and optional port.

    The parser understands common forms such as ``host``, ``host:port`` and
    ``[ipv6]:port``.  Bare IPv6 literals are detected via :mod:`ipaddress` so
    that addresses like ``"2001:db8::1"`` are *not* misinterpreted as
    ``host:port`` despite containing colons.
    """

    value = (value or "").strip()
    if not value:
        return "", None

    if value.startswith("["):
        end = value.find("]")
        if end != -1:
            host = value[1:end]
            rest = value[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                return host, int(rest[1:])
            return host, None

    try:
        ipaddress.ip_address(value)
        return value, None
    except ValueError:
        pass

    if ":" in value:
        host, port = value.rsplit(":", 1)
        if port.isdigit():
            return host, int(port)

    return value, None


def ping_ip(ip: str) -> str:
    """Ping IP or ``ip:port`` and return emoji status with simple caching."""
    import subprocess
    import time
    import platform
    import socket
    import shutil

    now = time.time()
    cached = _ping_cache.get(ip)
    if cached and now - cached[0] < 600:
        return cached[1]

    status = "🔴 离线"
    host, port = parse_host_port(ip)
    target = host or ip
    if port is not None:
        try:
            socket.create_connection((target, port), timeout=1).close()
            status = "🟢 在线"
        except Exception:
            pass
    else:
        ping_exec = shutil.which("ping")
        if ping_exec:
            system = platform.system().lower()
            count_arg = "-n" if system.startswith("win") else "-c"
            timeout_arg = "-w" if system.startswith("win") else "-W"
            try:
                res = subprocess.run(
                    [ping_exec, count_arg, "1", timeout_arg, "1", target],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if res.returncode == 0:
                    status = "🟢 在线"
            except Exception:
                pass

        if status == "🔴 离线":
            try:
                socket.create_connection((target, 80), timeout=1).close()
                status = "🟢 在线"
            except Exception:
                pass

    _ping_cache[ip] = (now, status)
    return status


def traceroute_ip(ip: str, timeout: int = 60) -> str:
    """Run ``traceroute`` for ``ip`` and return the output as text.

    The command can take a long time depending on network conditions.  A
    configurable ``timeout`` (default 60s) is used to avoid hanging
    indefinitely.  If the ``traceroute`` binary is missing or a timeout
    occurs, a human readable message is returned instead of raising an
    exception.
    """
    import subprocess
    import shutil

    tr_exec = shutil.which("traceroute")
    if not tr_exec:
        return "traceroute unavailable"
    try:
        # ``-n`` avoids DNS lookups which can significantly slow down
        # the command or even cause timeouts on some systems.  ``-w`` and
        # ``-q`` reduce per-hop wait times and probe count so that a
        # result is produced quickly for the probe page.
        result = subprocess.run(
            [tr_exec, "-n", "-w", "1", "-q", "1", ip],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
        return result.stdout.strip()
    except subprocess.TimeoutExpired:
        return "Traceroute timed out"
    except Exception as exc:
        return f"Traceroute error: {exc}"


def run_speedtest(timeout: int = 120) -> dict:
    """Execute ``speedtest`` and return key metrics.

    The function expects the ``speedtest`` CLI from Ookla to be available on
    the system.  Results are simplified into Mbps for easier display.  Any
    errors are captured and returned as ``{"error": message}``.
    """
    import subprocess
    import json
    import shutil

    st_exec = shutil.which("speedtest")
    if not st_exec:
        return {"error": "speedtest not installed"}
    try:
        res = subprocess.run(
            [st_exec, "--format=json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if res.returncode != 0:
            return {"error": res.stderr.strip() or "speedtest failed"}
        data = json.loads(res.stdout)
        download = data.get("download", {}).get("bandwidth", 0) * 8 / 1_000_000
        upload = data.get("upload", {}).get("bandwidth", 0) * 8 / 1_000_000
        ping = data.get("ping", {}).get("latency", 0)
        jitter = data.get("ping", {}).get("jitter")
        result = {
            "download_mbps": round(download, 2),
            "upload_mbps": round(upload, 2),
            "ping_ms": round(ping, 2),
        }
        if jitter is not None:
            result["jitter_ms"] = round(jitter, 2)

        # Build simple character graphs for a text based display.  The
        # graphs are scaled to a width of 40 characters based on the
        # larger of download/upload speeds so both bars share a scale.
        top_speed = max(download, upload, 1)
        scale = top_speed / 40
        dl_bar = "█" * int(download / scale)
        ul_bar = "█" * int(upload / scale)
        result["download_graph"] = dl_bar
        result["upload_graph"] = ul_bar

        # Provide an aligned summary line for single thread results
        # (used when character graphs are rendered).  Padding keeps the
        # arrows and Mbps labels lined up even when values have different
        # widths.
        result["single_thread_line"] = (
            f"Single Thread - ⬇️ {result['download_mbps']:>7.2f} Mbps "
            f"⬆️ {result['upload_mbps']:>7.2f} Mbps"
        )

        return result
    except subprocess.TimeoutExpired:
        return {"error": "speedtest timed out"}
    except Exception as exc:
        return {"error": str(exc)}


def ip_to_flag(ip: str) -> str:
    """Return emoji flag for IP using ipapi.co.

    The input ``ip`` may contain stray emoji or comments. We extract the
    first IPv4 address before querying the API so that a stored value like
    "🏳️ 160.1.2.3" still resolves correctly.
    """
    import re
    now = time.time()
    match = re.search(r"(?:\d{1,3}\.){3}\d{1,3}", ip)
    if not match:
        return "🏳️"
    clean_ip = match.group(0)

    cached = _flag_cache.get(clean_ip)
    if cached and now - cached[0] < 600:
        return cached[1]

    flag = "🏳️"
    try:
        resp = requests.get(
            f"http://ip-api.com/json/{clean_ip}?fields=countryCode", timeout=5
        )
        code = None
        try:
            data = resp.json()
            code = (
                data.get("countryCode")
                or data.get("country_code")
                or data.get("country")
            )
        except Exception:
            text = resp.text.strip().upper()
            if len(text) == 2 and text.isalpha():
                code = text

        if code and len(code) == 2 and code.isalpha():
            flag = chr(ord(code[0]) + 127397) + chr(ord(code[1]) + 127397)
    except Exception:
        pass

    _flag_cache[clean_ip] = (now, flag)
    return flag


def ip_to_isp(ip: str) -> str:
    """Return ISP name for IP using ip-api.com.

    The input ``ip`` may include comments or emoji. Extract the first
    IPv4 address before querying to ensure the lookup succeeds.
    """
    import re
    now = time.time()
    match = re.search(r"(?:\d{1,3}\.){3}\d{1,3}", ip)
    if not match:
        return "-"
    clean_ip = match.group(0)

    cached = _isp_cache.get(clean_ip)
    if cached and now - cached[0] < 600:
        return cached[1]

    isp = "-"
    try:
        resp = requests.get(
            f"http://ip-api.com/json/{clean_ip}?fields=isp", timeout=5
        )
        try:
            data = resp.json()
            isp = data.get("isp") or data.get("org") or "-"
        except Exception:
            isp = resp.text.strip() or "-"
    except Exception:
        pass

    _isp_cache[clean_ip] = (now, isp)
    return isp


def generate_svg(vps, data, config=None, safe_name=None):
    template = env.get_template("vps.svg")
    specs = parse_instance_config(vps.instance_config)
    images_dir = STATIC_DIR.resolve()
    images_dir.mkdir(parents=True, exist_ok=True)
    if safe_name is None:
        safe_name = secure_filename(getattr(vps, "name", ""))
    if not safe_name:
        raise ValueError("VPS name is invalid for SVG generation")
    if PurePath(safe_name).name != safe_name:
        raise ValueError("Unsafe VPS name detected")
    out_file = images_dir / f"{safe_name}.svg"
    today = date.today()
    ip_raw = getattr(vps, "ip_address", "") or ""
    ip_info = {
        "ip_display": mask_ip(ip_raw) if ip_raw else "-",
        "ping_status": ping_ip(ip_raw) if ip_raw and vps.status not in ["sold", "inactive"] else "未知",
        "flag": ip_to_flag(ip_raw) if ip_raw else "🏳️",
        "isp": ip_to_isp(ip_raw) if ip_raw else "-",
    }
    content = template.render(
        vps=vps,
        data=data,
        specs=specs,
        today=today,
        config=config,
        ip_info=ip_info,
    )
    out_file.write_text(content, encoding="utf-8")
    return out_file
