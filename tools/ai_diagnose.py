#!/usr/bin/env python3
"""PeakCut AI & Fehler-Diagnose (Windows / Linux / macOS).

Wird normalerweise ueber PeakCut-Fehler-Diagnose.bat gestartet, funktioniert aber auch direkt:
    python tools/ai_diagnose.py [--root C:\\peakcut] [--quick] [--no-menu] [--selftest]

Aendert keine Einstellungen (ai.json, .env und Jobs bleiben unberuehrt) und maskiert API-Keys
in allen Bildschirmausgaben und im gespeicherten Bericht.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import difflib
import getpass
import json
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------- Grundgeruest & Ausgabe

SECRETS: set[str] = set()
ISSUES: list[dict] = []          # {"level": "FEHLER"|"WARNUNG", "title": str, "fix": str}
_LOG_LINES: list[str] = []
_LOG_LOCK = threading.Lock()
QUIET = False
INTERACTIVE = True

_MASK_PATTERNS = [
    (re.compile(r"sk-or-v1-[A-Za-z0-9_\-]{8,}"), "<openrouter-key>"),
    (re.compile(r"gsk_[A-Za-z0-9_\-]{8,}"), "<groq-key>"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{12,}"), "<api-key>"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "<google-key>"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9\-]{8,}"), "<token>"),
    (re.compile(r"(?i)(bearer\s+)(?!lm-studio\b)(?!ollama\b)[A-Za-z0-9._\-]{8,}"), r"\1<key>"),
    (re.compile(r"(?i)(\"?(?:api[_-]?key|authorization|x-api-key|x-goog-api-key)\"?\s*[:=]\s*\"?)[^\"'\s,}]{8,}"), r"\1<key>"),
]


def register_secret(value: str | None):
    v = (value or "").strip()
    if len(v) >= 4:
        SECRETS.add(v)


def mask(text) -> str:
    """Kein API-Key landet auf dem Bildschirm oder im Bericht."""
    s = str(text if text is not None else "")
    for sec in sorted(SECRETS, key=len, reverse=True):
        if sec:
            hint = sec[-4:] if len(sec) >= 12 else ""
            s = s.replace(sec, f"<key...{hint}>" if hint else "<key>")
    for rx, repl in _MASK_PATTERNS:
        s = rx.sub(repl, s)
    # Windows-Benutzerpfade im Bericht abkuerzen (lesbar, aber ohne Klarnamen)
    s = re.sub(r"(?i)C:\\Users\\([^\\/\s]+)", r"C:\\Users\\<benutzer>", s)
    s = re.sub(r"/home/([^/\s]+)", r"/home/<benutzer>", s)
    return s


def emit(line: str = "", *, also_log: bool = True):
    safe = mask(line)
    if not QUIET:
        try:
            print(safe, flush=True)
        except UnicodeEncodeError:
            print(safe.encode("ascii", "replace").decode("ascii"), flush=True)
    if also_log:
        with _LOG_LOCK:
            _LOG_LINES.append(safe)


def rule(title: str = ""):
    bar = "=" * 72
    emit()
    emit(bar)
    if title:
        emit(f"  {title}")
        emit(bar)


def sub(title: str):
    emit()
    emit(f"--- {title} " + "-" * max(0, 66 - len(title)))


def ok(msg: str):
    emit(f"  [OK]      {msg}")


def info(msg: str):
    emit(f"  [INFO]    {msg}")


def _wrap(text: str, width: int = 70) -> list[str]:
    return textwrap.wrap(text, width=width, break_long_words=False, break_on_hyphens=False)


def warn(msg: str, fix: str = ""):
    emit(f"  [WARNUNG] {msg}")
    ISSUES.append({"level": "WARNUNG", "title": msg, "fix": fix})
    if fix:
        for ln in _wrap("Tipp: " + fix, width=68):
            emit(f"            {ln}")


def fail(msg: str, fix: str = ""):
    emit(f"  [FEHLER]  {msg}")
    ISSUES.append({"level": "FEHLER", "title": msg, "fix": fix})
    if fix:
        for ln in _wrap("Loesung: " + fix, width=68):
            emit(f"            {ln}")


def detail(msg: str):
    for ln in str(msg).splitlines() or [""]:
        emit(f"            {ln}")


def indent_block(text: str, limit: int = 1600) -> str:
    t = (text or "").strip()
    if len(t) > limit:
        t = t[:limit] + f"\n... (gekuerzt, gesamt {len(text)} Zeichen)"
    return "\n".join("            | " + ln for ln in t.splitlines())


# ---------------------------------------------------------------- kleine Helfer

def exc_chain_text(e: BaseException) -> str:
    parts, seen, seen_txt, cur = [], set(), set(), e
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        msg = str(cur)
        if msg not in seen_txt:
            seen_txt.add(msg)
            parts.append(f"{type(cur).__name__}: {msg}")
        cur = cur.__cause__ or cur.__context__
    return " <- ".join(parts)


def has_ssl_verify_error(e: BaseException) -> bool:
    cur, seen = e, set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(cur) or "certificate verify failed" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def has_dns_error(e: BaseException) -> bool:
    low = exc_chain_text(e).lower()
    return any(k in low for k in ("getaddrinfo failed", "name or service not known", "nodename nor servname",
                                  "temporary failure in name resolution", "11001", "socket.gaierror"))


def classify_http_error(code: int, body: str, provider_id: str = "") -> tuple[str, str]:
    """Gibt (kurze deutsche Erklaerung, konkreter Loesungstipp) fuer einen HTTP-Fehlercode zurueck."""
    low = (body or "").lower()
    if code in (400, 422):
        if any(k in low for k in ("context length", "context_length", "maximum context", "too many tokens",
                                  "reduce the length", "exceeds the context", "context window", "n_ctx")):
            return ("Der Prompt passt nicht ins Kontextfenster des Modells (zu wenig Kontextlaenge).",
                    "Bei LM Studio: Modell entladen und mit Context Length 16384 oder 32768 neu laden. "
                    "PeakCut schickt allein fuer Regeln + JSON-Schema schon ca. 1.300 Tokens, dazu kommt das Transkript.")
        if "response_format" in low or "json_object" in low:
            return ("Der Anbieter/das Modell lehnt einen Anfrage-Parameter ab (response_format / temperature).",
                    "Pruefe, ob das gewaehlte Modell Chat/JSON unterstuetzt (kein Embedding-, Bild- oder Audio-Modell).")
        if "credit" in low or "billing" in low or "spend" in low:
            return ("Das Konto hat kein Guthaben mehr oder ein Ausgabenlimit erreicht.",
                    "Guthaben bzw. Spending Limit beim Anbieter pruefen.")
        return ("Der Anbieter lehnt die Anfrage als ungueltig ab (HTTP " + str(code) + "). Siehe Rohtext oben.",
                "Modell-ID und Modelltyp pruefen; bei OpenRouter oft Datenschutz-/Moderations- oder Parameter-Problem.")
    if code == 401:
        return ("API-Key ungueltig, abgelaufen oder falsch kopiert.",
                "Neuen Key beim Anbieter erstellen und ohne Leerzeichen einfuegen. Beim Wechsel des Anbieters "
                "loescht PeakCut den alten Key - er muss pro Anbieter neu eingegeben werden.")
    if code == 403:
        if "country" in low or "region" in low or "unsupported" in low:
            return ("Der Anbieter sperrt Anfragen aus dieser Region / dieser Server-IP.",
                    "Anderen Anbieter nutzen (z. B. OpenRouter oder Groq statt Direktanbieter mit Regionssperre).")
        return ("Zugriff verweigert (HTTP 403) - Key ohne Berechtigung, Cloudflare-/IP-Sperre oder Privacy-Regel.",
                "Key-Berechtigungen pruefen. Bei OpenRouter: Settings -> Privacy -> 'Allow providers which may "
                "train on inputs' bzw. Training/Logging erlauben, sonst sperren viele Modelle mit 403/404.")
    if code == 402:
        return ("Kein Guthaben (HTTP 402 Payment Required / Insufficient credits).",
                "Beim Anbieter Guthaben aufladen (bei OpenRouter: Credits) oder ein anderes Modell waehlen. "
                "Hinweis: PeakCut zeigt HTTP 402 im Dashboard nur als 'The AI did not answer' an.")
    if code == 404:
        if provider_id == "openrouter" and ("no allowed providers" in low or "privacy" in low):
            return ("Kein Provider fuer dieses Modell erlaubt (meist OpenRouter-Datenschutz-Einstellung).",
                    "OpenRouter -> Settings -> Privacy: Logging/Training fuer Provider erlauben oder anderes Modell waehlen.")
        return ("Modell nicht gefunden / abgeschaltet (HTTP 404) oder Endpunkt-Adresse falsch.",
                "Modellliste neu laden und ein aktuelles Modell exakt mit dieser ID waehlen. Bei LM Studio muss "
                "die Adresse auf /v1 enden, z. B. http://127.0.0.1:1234/v1.")
    if code == 429:
        if re.search(r"per ?day|daily|rpd|tpd", low):
            return ("Tageslimit des kostenlosen Kontingents erreicht (HTTP 429, per day).",
                    "Warten hilft erst nach Mitternacht (oft US-Zeitzone). Anderes Modell, Guthaben oder anderen Anbieter nutzen.")
        return ("Rate-Limit / Tokens-pro-Minute ueberschritten (HTTP 429).",
                "PeakCuts Video-Prompts haben oft 3.000-6.000 Tokens auf einmal. Bei Groq Free reicht das TPM-Limit "
                "kleiner Modelle dafuer oft nicht aus. Ein Modell mit hoeherem TPM-Limit waehlen oder kurz warten.")
    if 500 <= code <= 599:
        return (f"Der Anbieter ist gerade ueberlastet oder hat einen internen Fehler (HTTP {code}).",
                "Bei Gratis-Modellen (z. B. OpenRouter ':free') sehr haeufig. Anderes Modell waehlen oder in 1-2 Minuten erneut versuchen.")
    return (f"Unerwarteter HTTP-Status {code}.", "Rohtext oben pruefen.")


def explain_transport_error(e: BaseException, url: str = "") -> tuple[str, str]:
    host = (urllib.parse.urlparse(url).hostname or "").lower() if url else ""
    low = exc_chain_text(e).lower()
    name = type(e).__name__
    if has_ssl_verify_error(e):
        return (f"SSL/TLS-Zertifikat wurde von Python abgelehnt ({name}).",
                "1) Systemdatum & Uhrzeit auf dem Server pruefen. 2) Antivirus mit 'HTTPS-Scan / TLS-Inspection' "
                "(Kaspersky, Avast, ESET, Bitdefender, Sophos, Firmen-Proxy) verschluesselt um - Ausnahme fuer "
                "python.exe setzen oder HTTPS-Scan testweise deaktivieren.")
    if "proxyerror" in low or "502 bad gateway" in low and "proxy" in low:
        return (f"Ein Proxy-Server blockiert oder verweigert die Verbindung ({name}).",
                "HTTP_PROXY / HTTPS_PROXY pruefen. Fuer lokale Dienste muss NO_PROXY=127.0.0.1,localhost gesetzt sein.")
    if isinstance(e, TimeoutError) or "timeout" in low or "timed out" in low:
        local = host in ("127.0.0.1", "localhost") or host.startswith(("192.168.", "10."))
        if local:
            return (f"Zeitueberschreitung beim lokalen Aufruf ({name}).",
                    "LM Studio antwortet nicht rechtzeitig: Modell zu gross/langsam, CPU statt GPU, noch am Laden "
                    "oder ein Proxy faengt 127.0.0.1 ab (NO_PROXY pruefen).")
        return (f"Zeitueberschreitung beim Verbindungsaufbau/Antwort ({name}).",
                "Firewall/Ausgehende Verbindung auf TCP 443 blockiert oder Anbieter sehr langsam.")
    if has_dns_error(e):
        return (f"DNS-Name konnte nicht aufgeloest werden ({name}).",
                "DNS-Server / Internetverbindung des Servers pruefen.")
    if ("connection has been closed" in low or "eof" in low or "remoteprotocolerror" in low
            or "server disconnected" in low or "10054" in low or "10053" in low
            or "connection reset" in low or "forcibly closed" in low):
        return (f"Die Verbindung wurde mitten im Aufbau/TLS-Handshake getrennt ({name}).",
                "Wenn YouTube/Google im Browser geht, aber ALLE KI-Anbieter hier abbrechen: Eine Firewall, "
                "ein Antivirus-Webfilter, VPN/AdBlocker oder der Hoster/Provider blockiert ausgehende API-Verbindungen "
                "aus Python. Ausnahme fuer python.exe bzw. die API-Domains setzen oder VPN/Antivirus-Webfilter testen.")
    if "10061" in low or "111" in low or "connection refused" in low or "actively refused" in low:
        if host in ("127.0.0.1", "localhost"):
            return (f"Verbindung zu {host} abgelehnt - auf diesem Port lauscht kein Server ({name}).",
                    "LM Studio muss auf DIESEM Rechner laufen und unter Developer -> 'Start Server' aktiviert sein "
                    "(Standard-Port 1234). Laeuft LM Studio auf deinem Heim-PC statt auf dem Server, muss in PeakCut "
                    "die LAN-IP deines PCs stehen, nicht 127.0.0.1.")
        return (f"Verbindung abgelehnt ({name}).",
                "Port/Firewall/Adresse pruefen. Im Heimnetz muss in LM Studio 'Serve on Local Network' aktiv und "
                "der Port 1234 in der Windows-Firewall des Ziel-PCs freigegeben sein.")
    return (f"Netzwerkfehler: {name}: {e}", exc_chain_text(e)[:300])


def est_tokens(chars: int) -> int:
    return max(1, int(chars / 3.8))


def key_hint(k: str) -> str:
    if not k:
        return "nicht gesetzt"
    return f"gesetzt (Laenge {len(k)}, endet auf ...{k[-4:] if len(k) >= 8 else '****'})"


# ---------------------------------------------------------------- Abschnitt 1: System & Pfade

def memory_info() -> tuple[int, int]:
    """(total_bytes, available_bytes) oder (0, 0)."""
    if os.name == "nt":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
                return int(st.ullTotalPhys), int(st.ullAvailPhys)
        except Exception:
            pass
    else:
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            avail = os.sysconf("SC_AVPHYS_PAGES")
            size = os.sysconf("SC_PAGE_SIZE")
            return int(pages * size), int(avail * size)
        except (ValueError, OSError, AttributeError):
            pass
    return 0, 0


def windows_process_running(names: tuple[str, ...]) -> list[str]:
    if os.name != "nt":
        return []
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                             errors="replace", timeout=8).stdout
    except Exception:
        return []
    found = []
    for line in out.splitlines():
        exe = line.split(",")[0].strip('"').lower()
        if any(n in exe for n in names):
            found.append(line.split(",")[0].strip('"'))
    return sorted(set(found))


def check_system(studio_mods: dict, httpx):
    rule("1/6  System, Pfade & Python")
    config = studio_mods.get("config")
    import struct

    bits = struct.calcsize("P") * 8
    info(f"Betriebssystem: {platform.system()} {platform.release()} ({platform.machine()})")
    info(f"Systemzeit lokal: {_dt.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}")
    py_ok = sys.version_info[:2] in ((3, 11), (3, 12), (3, 13)) and bits == 64
    msg = f"Python {platform.python_version()} ({bits}-Bit) - {sys.executable}"
    if py_ok:
        ok(msg)
    else:
        warn(msg, "PeakCut erwartet Python 3.11-3.13 als 64-Bit (am besten aus C:\\peakcut\\.venv).")
    info(f"httpx {getattr(httpx, '__version__', '?')} | {ssl.OPENSSL_VERSION}")

    if config:
        root = Path(config.ROOT)
        data = Path(config.DATA_DIR)
        info(f"Installationsordner: {root}")
        info(f"Datenordner:        {data}  (Quelle: {config.DATA_FROM})")
        if len(str(root)) > 90:
            warn(f"Langer Installationspfad ({len(str(root))} Zeichen): {root}",
                 "Kurzen Pfad wie C:\\peakcut nutzen. Pfade >260 Zeichen brechen sherpa-onnx (DLL load failed) "
                 "und FFmpeg-Untertitel unter Windows.")
        else:
            ok(f"Kurzer Installationspfad ({len(str(root))} Zeichen).")
        if (data / "ai.json").is_file():
            ok(f"Gespeicherte KI-Einstellungen gefunden: {data / 'ai.json'}")
        else:
            info("Keine ai.json im Datenordner - PeakCut nutzt .env oder es wurde noch kein Anbieter gespeichert.")
        if (root / ".env").is_file():
            info("Eine .env liegt im Installationsordner (ai.json hat Vorrang, wenn ein Anbieter gespeichert ist).")
    else:
        fail("studio.config konnte nicht geladen werden.",
             "Starte die .bat aus C:\\peakcut oder lege INSTALL_DIR richtig fest.")

    total, avail = memory_info()
    if total:
        info(f"CPU-Threads: {os.cpu_count() or '?'} | RAM frei: {avail / 2**30:.1f} GB von {total / 2**30:.1f} GB")
        if avail < 3 * 2**30:
            warn(f"Nur noch {avail / 2**30:.1f} GB RAM frei.",
                 "Wenn PeakCut (Transkription + FFmpeg) und LM Studio gleichzeitig laufen, lagert Windows aus "
                 "und die KI wird extrem langsam (Timeout).")
    nvidia = shutil.which("nvidia-smi")
    if nvidia:
        try:
            out = subprocess.run([nvidia, "--query-gpu=name,memory.total,memory.used,utilization.gpu",
                                  "--format=csv,noheader"], capture_output=True, text=True, timeout=6).stdout.strip()
            for ln in out.splitlines():
                if ln:
                    info(f"NVIDIA GPU: {ln}")
        except Exception:
            pass
    else:
        info("Kein nvidia-smi gefunden (LM Studio nutzt ggf. CPU, Vulkan/AMD oder Intel - dann deutlich langsamer).")

    for name, mod in (("sherpa-onnx (Spracherkennung)", "sherpa_onnx"), ("numpy", "numpy")):
        try:
            __import__(mod)
            ok(f"Import {name} funktioniert.")
        except Exception as e:
            warn(f"Import {name} schlaegt fehl: {type(e).__name__}: {e}",
                 "Bei 'DLL load failed' fehlt meist Visual C++ Redistributable x64 oder der Installationspfad ist >260 Zeichen. "
                 "Ohne Transkript bekommt die KI bei Nicht-Gemini keinen Text.")


# ---------------------------------------------------------------- Abschnitt 2: Uhrzeit, Proxy & SSL

def check_network(httpx):
    rule("2/6  Systemuhr, Proxy & HTTPS/SSL (betrifft ALLE externen Anbieter)")

    # 2a) Systemuhr gegen HTTP Date-Header pruefen
    skew_checked = False
    for clock_url in ("https://openrouter.ai/api/v1/models", "https://api.groq.com/openai/v1/models",
                      "https://www.google.com"):
        try:
            r = httpx.get(clock_url, timeout=10)
            date_hdr = r.headers.get("date")
            if date_hdr:
                from email.utils import parsedate_to_datetime
                remote = parsedate_to_datetime(date_hdr).timestamp()
                drift = time.time() - remote
                if abs(drift) > 120:
                    fail(f"Systemuhr geht um {abs(drift):.0f} Sekunden ({abs(drift)/60:.1f} min) falsch!",
                         "Windows: Datum/Uhrzeit -> 'Uhrzeit automatisch festlegen' + 'Jetzt synchronisieren'. "
                         "Falsche Uhrzeit laesst jedes HTTPS-Zertifikat als ungueltig scheitern.")
                else:
                    ok(f"Systemuhr stimmt (Abweichung {drift:+.1f} s).")
                skew_checked = True
                break
        except Exception as e:
            if has_ssl_verify_error(e):
                fail("HTTPS fehlgeschlagen: SSL-Zertifikat ungueltig/abgelehnt.",
                     "Sehr oft falsche Systemuhrzeit oder Antivirus-HTTPS-Scan. Details weiter unten.")
                skew_checked = True
                break
    if not skew_checked:
        warn("Systemuhr konnte nicht gegen einen Zeitserver geprueft werden (kein HTTPS erreichbar?).",
             "Pruefe Datum, Uhrzeit und Zeitzone manuell in den Windows-Einstellungen.")

    # 2b) Proxy & Zertifikats-Umgebungsvariablen
    sub("Proxy- und Zertifikats-Einstellungen")
    proxy_vars = {}
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
              "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        v = os.environ.get(k)
        if v:
            if "cert" in k.lower() or "ca_bundle" in k.lower():
                info(f"{k} = {v}")
                if not Path(v).exists():
                    fail(f"{k} zeigt auf eine nicht vorhandene Datei: {v}",
                         f"Umgebungsvariable {k} entfernen oder auf eine gueltige CA-Datei zeigen lassen.")
            elif "no_proxy" in k.lower():
                info(f"{k} = {v}")
            else:
                # Passwoerter in Proxy-URLs maskieren
                safe_v = re.sub(r"://([^:@/\s]+):([^@/\s]+)@", r"://\1:***@", v)
                proxy_vars[k.upper()] = v
                info(f"{k} = {safe_v}")
    sys_proxies = urllib.request.getproxies()
    if sys_proxies:
        info(f"Python/Windows erkennt aktive Proxys: {', '.join(sorted(sys_proxies))}")
    else:
        ok("Kein Proxy gesetzt.")

    has_any_proxy = any(k in proxy_vars for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")) or any(
        k in sys_proxies for k in ("http", "https", "all"))
    if has_any_proxy:
        bypass_local = urllib.request.proxy_bypass("127.0.0.1") or urllib.request.proxy_bypass("localhost")
        no_proxy_val = os.environ.get("NO_PROXY", "") + "," + os.environ.get("no_proxy", "")
        has_np = "127.0.0.1" in no_proxy_val and "localhost" in no_proxy_val
        if not has_np:
            warn("Ein Proxy ist aktiv, aber NO_PROXY enthaelt nicht '127.0.0.1,localhost'.",
                 "Sonst schickt Python/httpx sogar Aufrufe an lokales LM Studio ueber den Proxy! "
                 "Als Administrator in cmd ausfuehren:  setx /M NO_PROXY \"127.0.0.1,localhost\"  "
                 "und danach PeakCut UND LM Studio neu starten.")
        elif not bypass_local:
            info("NO_PROXY ist gesetzt; Windows-Proxyumgehung fuer localhost wird zusaetzlich geprueft.")
        else:
            ok("Lokale Adressen (127.0.0.1/localhost) umgehen den Proxy.")
        if proxy_bypass_lan_missing(no_proxy_val):
            info("Falls LM Studio auf einem anderen PC im Heimnetz laeuft: dessen IP ebenfalls in NO_PROXY aufnehmen "
                 "(z. B. setx /M NO_PROXY \"127.0.0.1,localhost,192.168.*\").")

    # 2c) HTTPS-Handshake & Routing zu den wichtigsten KI-Diensten
    sub("Erreichbarkeit & SSL-Handshake der Anbieter")
    endpoints = [
        ("Groq", "https://api.groq.com/openai/v1/models", (200, 401)),
        ("OpenRouter", "https://openrouter.ai/api/v1/models", (200, 401)),
        ("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/models", (200, 400, 401, 403)),
        ("OpenAI", "https://api.openai.com/v1/models", (200, 401)),
    ]
    for label, url, good_codes in endpoints:
        t0 = time.perf_counter()
        try:
            r = httpx.get(url, timeout=12)
            dt = (time.perf_counter() - t0) * 1000
            if r.status_code in good_codes:
                ok(f"{label:14s} erreichbar, SSL ok (HTTP {r.status_code}, {dt:.0f} ms)")
            else:
                warn(f"{label:14s} antwortet unerwartet mit HTTP {r.status_code} ({dt:.0f} ms)",
                     indent_block(r.text, 300).strip())
        except Exception as e:
            why, fix = explain_transport_error(e, url)
            fail(f"{label:14s} NICHT erreichbar: {why}", fix)
            detail("Technisch: " + exc_chain_text(e)[:350])
            if has_ssl_verify_error(e):
                issuer = peer_cert_issuer(urllib.parse.urlparse(url).hostname or "")
                if issuer:
                    detail(f"Aussteller des empfangenen Zertifikats: {issuer}")
                    if not any(g in issuer.lower() for g in ("google", "cloudflare", "let's encrypt", "digicert",
                                                             "amazon", "globalsign", "sectigo", "gts", "we1", "wr2", "r3", "r4", "e1")):
                        warn("Das SSL-Zertifikat stammt nicht vom echten Anbieter (HTTPS-Inspection aktiv!).",
                             "Antivirus / Firmen-Firewall / Adblocker mit HTTPS-Filter baut die Verbindung um. "
                             "HTTPS-Scan fuer Python deaktivieren oder dessen Root-Zertifikat einbinden.")


def proxy_bypass_lan_missing(no_proxy_val: str) -> bool:
    return "192.168." not in no_proxy_val


def peer_cert_issuer(host: str, port: int = 443) -> str:
    try:
        ctx = ssl._create_unverified_context()
        with socket.create_connection((host, port), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                der = ssock.getpeercert(binary_form=True)
        pem = ssl.DER_cert_to_PEM_cert(der)
        # Issuer lesbar aus dem PEM-Text extrahieren geht ohne externe Libs nur begrenzt; x509-Name via _ssl:
        info_dict = ssl._ssl._test_decode_cert(_write_temp_pem(pem))  # type: ignore[attr-defined]
        for rdn in info_dict.get("issuer", ()):
            for k, v in rdn:
                if k in ("organizationName", "commonName"):
                    return f"{k}={v}" + ("" if k == "commonName" else " / ")
        return str(info_dict.get("issuer", ""))[:160]
    except Exception:
        return ""


def _write_temp_pem(pem: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".pem")
    with os.fdopen(fd, "w") as f:
        f.write(pem)
    _TEMP_FILES.append(path)
    return path


_TEMP_FILES: list[str] = []


# ---------------------------------------------------------------- Abschnitt 3: PeakCut-Server & bisherige Fehler

def check_running_server_and_logs(studio_mods: dict, httpx):
    rule("3/6  Laufender PeakCut-Server & bisherige Fehler aus Logs/Jobs")
    config = studio_mods.get("config")
    ai = studio_mods.get("ai")
    if not config:
        return

    port = getattr(config, "PORT", 8765)
    base = f"http://127.0.0.1:{port}"
    try:
        r = httpx.get(f"{base}/healthz", timeout=4)
        if r.status_code == 200:
            ok(f"PeakCut-Server laeuft auf {base} (HTTP 200).")
            try:
                srv_ai = httpx.get(f"{base}/api/ai", timeout=5)
                if srv_ai.status_code == 200:
                    d = srv_ai.json()
                    if d.get("configured") is False and not d.get("ready"):
                        warn("Der laufende Server meldet: KI ist noch nicht eingerichtet.",
                             f"Im Browser {base}/app -> AI oeffnen, Anbieter + Modell + Key speichern.")
                    else:
                        info(f"Server nutzt laut /api/ai: Anbieter={d.get('provider')}, "
                             f"Modelle={d.get('models')}, Key={key_hint('x'*16 + str(d.get('key_hint') or '')) if d.get('has_key') else 'kein Key'}")
                        if ai:
                            loc = ai.public()
                            if d.get("provider") != loc.get("provider") or d.get("models") != loc.get("models"):
                                warn("Der laufende Server nutzt ANDERE KI-Einstellungen als diese Diagnose liest!",
                                     "Ursache: Server laeuft mit anderem PEAKCUT_DATA / anderem Windows-Benutzer "
                                     "oder wurde vor dem Speichern unter anderem Pfad gestartet.")
                else:
                    info(f"/api/ai antwortete mit HTTP {srv_ai.status_code} (ggf. Login erforderlich).")
            except Exception as e:
                info(f"/api/ai nicht lesbar: {type(e).__name__}")
        else:
            info(f"{base}/healthz -> HTTP {r.status_code}")
    except Exception:
        warn(f"PeakCut-Server antwortet nicht auf {base}.",
             "Starte PeakCut zuerst mit PeakCut-Localhost-Start.bat, wenn du das Zusammenspiel pruefen willst.")

    data = Path(config.DATA_DIR)
    sub("Letzte KI-Fehlerzeilen in den Server-Logs")
    log_dir = data / "logs"
    found_lines = 0
    err_rx = re.compile(r"(AIError|Traceback|HTTP [45]\d\d|ReadTimeout|ConnectTimeout|ConnectError|SSL|CERTIFICATE|"
                        r"AI window .* failed|The AI did not answer|NoAI|reasoning|context length)", re.I)
    if log_dir.is_dir():
        candidates = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        info(f"Log-Ordner: {log_dir}")
        for lf in candidates[:4]:
            try:
                size = lf.stat().st_size
                with lf.open("rb") as f:
                    if size > 500_000:
                        f.seek(-500_000, os.SEEK_END)
                    txt = f.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            hits = [ln for ln in txt.splitlines() if err_rx.search(ln)]
            # Auch die AIError-Zeile nach einem Traceback mitnehmen
            if hits:
                emit(f"  Aus {lf.name} ({len(hits)} Treffer, letzte 8):")
                for ln in hits[-8:]:
                    detail(ln[:260])
                    found_lines += 1
    else:
        info(f"Noch kein Log-Ordner vorhanden: {log_dir}")
    if not found_lines:
        info("Keine passenden KI-Fehlerzeilen in den bisherigen Server-Logs gefunden.")

    sub("Letzte Jobs & gespeicherte Fehlermeldungen")
    jobs = find_jobs(data)
    if not jobs:
        info("Noch keine Jobs im Datenordner gefunden.")
        return
    shown = 0
    for jf, mtime in jobs[:8]:
        try:
            j = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        st = j.get("status", "?")
        err = j.get("error") or ""
        note = (j.get("ai") or {}).get("note") or ""
        clip_errs = [c.get("error") for c in (j.get("clips") or []) if c.get("error")]
        ts = _dt.datetime.fromtimestamp(mtime).strftime("%d.%m. %H:%M")
        title = str(j.get("title") or j.get("id") or jf.parent.name)[:48]
        has_words = (jf.parent / "words.json").is_file()
        line = f"{ts} | {st:8s} | {title} | words.json={'ja' if has_words else 'nein'}"
        if err:
            line += f"\n              Fehler: {err[:220]}"
        if note:
            line += f"\n              KI-Notiz: {note[:160]}"
        if clip_errs:
            line += f"\n              Clip-Fehler: {clip_errs[0][:200]}"
        detail(line)
        shown += 1
        if shown >= 6:
            break


def find_jobs(data: Path) -> list[tuple[Path, float]]:
    users = data / "users"
    if not users.is_dir():
        return []
    out = []
    for pat in ("*/jobs/*/job.json", "*/creators/*/*/*/job.json"):
        for p in users.glob(pat):
            try:
                out.append((p, p.stat().st_mtime))
            except OSError:
                pass
    out.sort(key=lambda x: x[1], reverse=True)
    return out


# ---------------------------------------------------------------- Abschnitt 4: LM Studio Tiefencheck

def tcp_open(host: str, port: int, timeout: float = 2.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_lmstudio(studio_mods: dict, httpx):
    rule("4/6  LM Studio (lokal / Netzwerk) - Server, Modelle & Kontextlaenge")
    ai = studio_mods.get("ai")
    urls: list[str] = []
    if ai:
        c = ai.current()
        if c["provider"] in ("lmstudio", "custom", "ollama"):
            b = ai.base_url()
            if b:
                urls.append(b)
    for default_url in ("http://127.0.0.1:1234/v1",):
        if default_url not in urls:
            urls.append(default_url)

    procs = windows_process_running(("lm studio", "lm-studio", "lms.exe"))
    if procs:
        info(f"LM-Studio-Prozess auf diesem Rechner laeuft: {', '.join(procs)}")
    elif os.name == "nt":
        info("Kein LM-Studio-Prozess auf DIESEM Rechner gefunden (wichtig, falls es auf deinem Heim-PC laeuft!).")

    any_up = False
    for base in urls:
        parsed = urllib.parse.urlparse(base)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        sub(f"Pruefe {base}")
        if not tcp_open(host, port):
            if any_up:
                info(f"Standardadresse {base} antwortet nicht (du nutzt oben bereits eine eigene, erreichbare Adresse).")
                continue
            if procs and host in ("127.0.0.1", "localhost"):
                fail(f"LM Studio laeuft, aber auf {host}:{port} lauscht KEIN API-Server.",
                     "In LM Studio links auf 'Developer' (Terminal-Symbol) -> oben 'Start Server' klicken und "
                     "pruefen, dass Port 1234 eingestellt ist. Nur im Chat-Tab zu chatten startet den API-Server NICHT.")
            else:
                fail(f"Auf {host}:{port} lauscht kein LM-Studio-Server.",
                     "Wenn PeakCut auf einem Windows-Server laeuft, sucht 127.0.0.1 auf dem SERVER, nicht auf deinem PC! "
                     "Entweder LM Studio auf dem Server starten ODER auf deinem PC in LM Studio 'Serve on Local Network' "
                     "aktivieren + Port 1234 in der Firewall freigeben + in PeakCut als Adresse http://<PC-IP>:1234/v1 eintragen.")
            continue
        ok(f"TCP-Port {host}:{port} ist offen.")

        try:
            r = httpx.get(f"{base}/models", timeout=10)
        except Exception as e:
            why, fix = explain_transport_error(e, base)
            fail(f"GET {base}/models fehlgeschlagen: {why}", fix)
            if "proxy" in exc_chain_text(e).lower():
                fail("Lokaler Aufruf ging offenbar ueber einen Proxy!",
                     "setx /M NO_PROXY \"127.0.0.1,localhost\" als Administrator setzen und PeakCut neu starten.")
            continue
        if r.status_code != 200:
            why, fix = classify_http_error(r.status_code, r.text, "lmstudio")
            fail(f"GET {base}/models -> HTTP {r.status_code}: {why}",
                 fix if r.status_code != 404 else "Endet die Adresse korrekt auf /v1? Rohtext unten pruefen.")
            emit(indent_block(r.text, 600))
            continue
        any_up = True
        try:
            data = r.json()
        except ValueError:
            fail("Antwort von /v1/models ist kein JSON.", "Lauscht dort wirklich LM Studio (OpenAI-kompatibel)?")
            continue
        rows = data.get("data") if isinstance(data, dict) else data
        ids = [m.get("id", "") for m in (rows or []) if isinstance(m, dict) and m.get("id")]
        if not ids:
            fail("LM-Studio-Server antwortet, meldet aber KEINE Modelle.",
                 "In LM Studio ein Instruct-Chat-Modell herunterladen und laden (z. B. Qwen2.5-7B-Instruct Q4_K_M).")
        else:
            ok(f"/v1/models liefert {len(ids)} Modell(e): {', '.join(ids[:12])}")
            if ai:
                filtered = [m for m in ids if not ai._writes_text(m)]
                if filtered:
                    warn(f"PeakCut blendet diese IDs aus (kein Text-Chat-Modell): {', '.join(filtered[:6])}",
                         "In der PeakCut-Liste erscheinen nur Text-Chat-Modelle (keine Embedding-/Whisper-/Bild-Modelle).")
                if c["provider"] in ("lmstudio", "custom"):
                    for m in c["models"]:
                        if m in ids:
                            ok(f"Gespeichertes Modell '{m}' existiert exakt so in LM Studio.")
                        else:
                            close = difflib.get_close_matches(m, ids, n=3, cutoff=0.4)
                            fail(f"Gespeichertes Modell '{m}' stimmt NICHT exakt mit einer LM-Studio-ID ueberein!",
                                 f"Exakte ID verwenden, z. B.: {', '.join(close or ids[:4])}")

        # LM-Studio-eigene API liefert Ladezustand & echte Kontextlaenge
        root_url = base[:-3] if base.endswith("/v1") else base
        try:
            rv = httpx.get(f"{root_url}/api/v0/models", timeout=8)
            if rv.status_code == 200:
                vdata = rv.json().get("data") or []
                base_need = peakcut_base_prompt_chars(studio_mods)
                min_tokens = est_tokens(base_need)
                info(f"PeakCut braucht allein fuer Regeln+Schema ca. {min_tokens} Tokens, mit 15-Min-Transkript "
                     f"typisch {min_tokens + 2500}-{min_tokens + 5500} Tokens Eingabe + JSON-Antwort.")
                for m in vdata:
                    mid = m.get("id", "?")
                    state = m.get("state", "?")
                    loaded_ctx = m.get("loaded_context_length")
                    max_ctx = m.get("max_context_length")
                    quant = m.get("quantization") or {}
                    qname = quant.get("name", "") if isinstance(quant, dict) else str(quant or "")
                    detail(f"LM Studio Modell: {mid} | Typ={m.get('type','?')} | Status={state} | "
                           f"Kontext geladen={loaded_ctx} | Max={max_ctx} | Quant={qname}")
                    if state != "loaded" and m.get("type") == "llm":
                        info(f"'{mid}' ist aktuell nicht geladen (JIT-Laden zaehlt beim 1. Aufruf voll ins Timeout).")
                    if loaded_ctx:
                        if loaded_ctx <= 4096:
                            fail(f"Kontextlaenge von '{mid}' ist nur {loaded_ctx} Tokens!",
                                 "Das reicht fuer PeakCuts Regeln + Transkript + JSON-Antwort NICHT aus -> HTTP 400 "
                                 "'context length exceeded'. In LM Studio im Model-Load-Panel 'Context Length' auf "
                                 "mindestens 16384 (besser 32768) stellen und Modell neu laden.")
                        elif loaded_ctx < 16384:
                            warn(f"Kontextlaenge von '{mid}' ist {loaded_ctx} Tokens (knapp).",
                                 "16384 oder 32768 empfohlen, damit 15-Minuten-Fenster + JSON sicher hineinpassen.")
                        else:
                            ok(f"Kontextlaenge von '{mid}' ({loaded_ctx} Tokens) ist ausreichend.")
                    if any(t in mid.lower() for t in ("r1", "qwq", "thinking", "reason", "gpt-oss", "qwen3")):
                        warn(f"'{mid}' ist ein Reasoning-/Thinking-Modell.",
                             "Solche Modelle schreiben oft alles nach 'reasoning_content' und lassen 'content' leer "
                             "oder verbrauchen ihr Budget mit Denken -> PeakCut meldet 'did not answer with JSON'. "
                             "Besser ein reines Instruct-Modell (z. B. Qwen2.5-7B-Instruct, Llama-3.1-8B-Instruct).")
            else:
                info(f"LM-Studio-Zusatz-API /api/v0/models -> HTTP {rv.status_code} (aeltere LM-Studio-Version? "
                     f"Kontextlaenge dann bitte manuell in LM Studio pruefen).")
        except Exception as e:
            info(f"/api/v0/models nicht lesbar ({type(e).__name__}) - Kontextlaenge manuell in LM Studio pruefen.")
    return any_up


def peakcut_base_prompt_chars(studio_mods: dict) -> int:
    brain = studio_mods.get("brain")
    ai = studio_mods.get("ai")
    if brain and ai:
        prompt = brain.HEAD.format(title="Testvideo", uploader="Testkanal", n=3) + brain._rules(15, 60, "")
        return len(ai._wrapped(prompt, brain.SCHEMA))
    return 5200


# ---------------------------------------------------------------- Abschnitt 5: Aktiven / beliebigen Anbieter testen

class _QuietProgress:
    """Zeigt bei langsamen Modellen alle 5 s die verstrichene Zeit, damit das Fenster nicht 'eingefroren' wirkt."""

    def __init__(self, label: str, budget: float = 180.0):
        self.label, self.budget = label, budget
        self._stop = threading.Event()
        self._t0 = time.perf_counter()
        self._th: threading.Thread | None = None

    def __enter__(self):
        if not QUIET:
            print(f"            Warte auf Antwort ({self.label}) ...", flush=True)

        def tick():
            last = 0
            while not self._stop.wait(5.0):
                el = int(time.perf_counter() - self._t0)
                if el - last >= 5:
                    last = el
                    note = "  [Ueber 45s: fuer Live-Streams zu langsam]" if el > 45 and el <= 180 else ""
                    if el > 180:
                        note = "  [Ueber 180s: PeakCut haette Video-Aufruf hier schon abgebrochen!]"
                    print(f"            ... {el:3d} s vergangen{note}", flush=True)
                    with _LOG_LOCK:
                        _LOG_LINES.append(f"            ... {el:3d} s vergangen{note}")

        self._th = threading.Thread(target=tick, daemon=True)
        self._th.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._th:
            self._th.join(timeout=0.2)


def post_with_progress(httpx, url: str, *, json_body: dict, headers: dict, diag_timeout: float,
                       label: str, budget: float = 180.0):
    """Fuehrt httpx.post im Hintergrund aus, damit wir Live-Fortschritt anzeigen und ueber 180 s hinaus messen koennen."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with _QuietProgress(label, budget):
            fut = pool.submit(httpx.post, url, json=json_body, headers=headers, timeout=diag_timeout)
            return fut.result()


REASONING_HINT_RX = re.compile(r"(deepseek[-_/]?r1|deepseek-reasoner|\bqwq\b|gpt-oss|[-_/]thinking\b|\bo[134](?:-|$)|"
                               r"qwen3|\br1[-_/]|\breasoner\b)", re.I)
RETIRED_GROQ = {"llama3-70b-8192", "llama3-8b-8192", "llama-3.1-70b-versatile", "mixtral-8x7b-32768",
                "gemma-7b-it", "llama-3.1-8b-instant-old"}


def diagnose_target(studio_mods: dict, httpx, *, provider_id: str, base_url: str, key: str, models: list[str],
                    run_load_test: bool = True, title: str = ""):
    """Testet einen Anbieter komplett (Roh-HTTP + PeakCut ai.call + realistischer Clip-Prompt). Aendert nichts auf der Platte."""
    ai = studio_mods.get("ai")
    brain = studio_mods.get("brain")
    if not ai:
        fail("studio.ai steht nicht zur Verfuegung.")
        return False
    if not models:
        fail("Kein Modell eingetragen.", "Modell-ID angeben, z. B. llama-3.3-70b-versatile.")
        return False
    model = models[0]
    how = ai.PROVIDERS.get(provider_id, ("", "", "openai"))[2]
    if not base_url:
        fail("Keine Basis-Adresse (base_url) vorhanden.", "Adresse eintragen, z. B. http://127.0.0.1:1234/v1.")
        return False
    if provider_id not in ai.NO_KEY and not key:
        fail(f"Fuer {provider_id} ist kein API-Key gespeichert/eingegeben.",
             "Beim Wechsel des Anbieters in PeakCut wird der vorherige Key verworfen - Key neu einfuegen und Save klicken.")
        return False

    register_secret(key)
    sub(title or f"Aktiver Anbieter: {ai.PROVIDERS.get(provider_id, (provider_id,))[0]} -> Modell '{model}'")
    info(f"Provider:   {provider_id}  (Protokoll: {how})")
    info(f"Adresse:    {base_url}")
    info(f"Modelle:    {', '.join(models)}")
    info(f"API-Key:    {key_hint(key)}")
    if key and (key != key.strip() or "\n" in key or "\r" in key or " " in key):
        fail("Der API-Key enthaelt Leerzeichen oder Zeilenumbrueche!",
             "Key erneut kopieren (ohne Leerzeichen/Zeilenumbruch am Anfang oder Ende).")
    if not re.fullmatch(r"[\w.\-:/@]+", model):
        fail(f"Modell-ID '{model}' enthaelt Zeichen, die PeakCut nicht akzeptiert.",
             "Nur Buchstaben, Ziffern und . - _ : / @ sind erlaubt (keine Leerzeichen, keine Klammern).")
    if provider_id == "groq" and model in RETIRED_GROQ:
        fail(f"Groq-Modell '{model}' wurde abgeschaltet (retired).",
             "Auf der AI-Seite 'Find models' neu laden lassen und z. B. 'llama-3.3-70b-versatile' waehlen.")
    if REASONING_HINT_RX.search(model):
        warn(f"'{model}' sieht nach einem Reasoning-/Thinking-Modell aus.",
             "PeakCut liest bei OpenAI-kompatiblen Diensten nur 'message.content'. Denkt das Modell lange oder "
             "schreibt es nur 'reasoning_content', endet das in 'did not answer with JSON' oder Timeout. "
             "Ein normales Instruct-Modell schlaegt deutlich zuverlaessiger JSON aus.")
    if provider_id == "openrouter" and model.endswith(":free"):
        info("OpenRouter ':free'-Modell: stark limitiert (oft 50 Requests/Tag ohne Guthaben, 429/404/503 unter Last).")
    if provider_id != "gemini":
        info("Hinweis: Nur Gemini kann Audio direkt hoeren. Alle anderen Anbieter bekommen das lokale Whisper-Transkript "
             "(das ist normal und kein Fehler).")

    # 5a) Modellliste abrufen & pruefen, ob die ID existiert
    available_ids: list[str] = []
    try:
        if how == "openai":
            hdrs = {"Authorization": f"Bearer {key}"} if key else {}
            r = httpx.get(f"{base_url}/models", headers=hdrs, timeout=15)
            if r.status_code == 200:
                raw = r.json()
                rows = raw.get("data") if isinstance(raw, dict) else raw
                available_ids = [m.get("id", "") for m in (rows or []) if isinstance(m, dict) and m.get("id")]
                ok(f"Modellliste abrufbar: {len(available_ids)} Modelle gemeldet.")
            else:
                why, fix = classify_http_error(r.status_code, r.text, provider_id)
                fail(f"Modellliste GET /models -> HTTP {r.status_code}: {why}", fix)
                emit(indent_block(r.text, 800))
        else:
            found = ai.list_models(provider_id, base_url, key)
            available_ids = list(found)
            ok(f"Modellliste abrufbar: {len(available_ids)} nutzbare Modelle.")
        if available_ids:
            if model in available_ids:
                ok(f"Modell '{model}' ist in der Liste des Anbieters vorhanden.")
            else:
                close = difflib.get_close_matches(model, available_ids, n=5, cutoff=0.35)
                if not close:
                    close = ai.recommended(available_ids) and [ai.recommended(available_ids)] or available_ids[:3]
                fail(f"Modell '{model}' steht NICHT in der aktuellen Modellliste des Anbieters!",
                     "Passende/aktuelle IDs: " + ", ".join(close))
                if how == "openai":
                    info("Mache trotzdem einen echten Chat-Test, um die exakte Antwort des Anbieters zu sehen ...")
    except Exception as e:
        why, fix = explain_transport_error(e, base_url)
        fail(f"Modellliste nicht abrufbar: {why}", fix)
        detail("Technisch: " + exc_chain_text(e)[:300])

    # 5b) Mini-Test als Roh-HTTP (zeigt jeden der 3 PeakCut-Versuche + echte Antwortfelder)
    mini_prompt = 'Answer with a JSON array that holds the single string "ok".'
    mini_schema = {"type": "ARRAY", "items": {"type": "STRING"}}
    raw_ok = False
    t0 = time.perf_counter()
    if how == "openai":
        raw_ok = _raw_openai_call(httpx, ai, base_url, key, model, mini_prompt, mini_schema, provider_id,
                                  label="Mini-Test", diag_timeout=210.0)
    else:
        try:
            with _QuietProgress("Mini-Test", 180):
                out, sent, wrote = ai_call_with(studio_mods, provider_id, base_url, key, model, mini_prompt, mini_schema,
                                                timeout=180.0)
            ok(f"Mini-Test ueber PeakCuts ai.call erfolgreich in {time.perf_counter() - t0:.1f} s: "
               f"{str(out)[:80]} (Tokens in={sent}, out={wrote})")
            raw_ok = True
        except Exception as e:
            _report_call_exception(ai, e, base_url, provider_id)

    # PeakCut-eigener ai.call-Pfad bei OpenAI komplett verifizieren (inkl. Vergleich mit ai.explain)
    if how == "openai":
        try:
            t1 = time.perf_counter()
            out, sent, wrote = ai_call_with(studio_mods, provider_id, base_url, key, model, mini_prompt, mini_schema,
                                            timeout=180.0)
            ok(f"PeakCuts eigene Funktion ai.call() -> OK ({time.perf_counter() - t1:.1f} s), Ergebnis: {str(out)[:80]} "
               f"(Tokens in={sent}, out={wrote})")
        except Exception as e:
            _report_call_exception(ai, e, base_url, provider_id)
            raw_ok = False

    # 5c) Realistischer Clip-Finder-Prompt (echte Groesse wie im Betrieb)
    if run_load_test and raw_ok:
        sub("Realistischer Last-Test: echter PeakCut-Clip-Prompt (wie bei einem Video)")
        prompt, approx_chars = realistic_prompt(studio_mods)
        wrapped_chars = len(ai._wrapped(prompt, brain.SCHEMA)) if brain else approx_chars + 1500
        info(f"Prompt-Groesse inkl. JSON-Schema: ca. {wrapped_chars} Zeichen (~{est_tokens(wrapped_chars)} Tokens Eingabe) "
             f"+ JSON-Antwort (oft 300-900 Tokens).")
        if est_tokens(wrapped_chars) + 900 > 4096:
            warn("Dieser reale PeakCut-Aufruf uebersteigt ein 4096-Token-Kontextfenster!",
                 "LM Studio unbedingt mit mindestens 16384 (besser 32768) Kontextlaenge laden.")
        t2 = time.perf_counter()
        try:
            if how == "openai":
                _raw_openai_call(httpx, ai, base_url, key, model, prompt, brain.SCHEMA if brain else mini_schema,
                                 provider_id, label="Realistischer Clip-Test", diag_timeout=330.0, raw_only=True)
            else:
                with _QuietProgress("Realistischer Clip-Test", 180):
                    out, sent, wrote = ai_call_with(studio_mods, provider_id, base_url, key, model, prompt,
                                                    brain.SCHEMA if brain else mini_schema, timeout=300.0)
                dt = time.perf_counter() - t2
                n = len(out) if isinstance(out, list) else 1
                ok(f"Realistischer Clip-Test OK in {dt:.1f} s: {n} Clip-Vorschlag/Vorschlaege, "
                   f"Tokens in={sent}, out={wrote}")
                _judge_timing(dt)
        except Exception as e:
            _report_call_exception(ai, e, base_url, provider_id)
    elif run_load_test and not raw_ok:
        info("Last-Test uebersprungen, weil schon der Mini-Test fehlgeschlagen ist (Fehler oben zuerst beheben).")
    return raw_ok


def _judge_timing(dt: float):
    if dt > 180:
        fail(f"Die Antwort brauchte {dt:.1f} s - PeakCut bricht Video-Aufrufe aber fest nach 180 s ab!",
             "Kleineres Modell (7B/8B Q4_K_M) nutzen, GPU-Offload in LM Studio aktivieren, Modell vorab laden "
             "oder waehrend des Ladens keine FFmpeg-/Transkriptions-Jobs parallel laufen lassen.")
    elif dt > 45:
        warn(f"Antwortzeit {dt:.1f} s: fuer Video-Jobs (Limit 180 s) ok, aber fuer LIVE-Streams zu langsam (Limit 45 s).",
             "Fuer Live-Streams in .env PEAKCUT_LIVE_AI_TIMEOUT erhoehen (z. B. 120) oder ein schnelleres Modell nutzen.")
    else:
        ok(f"Antwortzeit {dt:.1f} s liegt innerhalb beider PeakCut-Limits (Live 45 s / Video 180 s).")


def _raw_openai_call(httpx, ai, base_url: str, key: str, model: str, prompt: str, schema: dict, provider_id: str,
                     *, label: str, diag_timeout: float, raw_only: bool = False) -> bool:
    """Spiegelt exakt ai._openai wider, zeigt aber jeden Versuch, Header, finish_reason & reasoning_content."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    content = ai._wrapped(prompt, schema)
    body = {"model": model, "messages": [{"role": "user", "content": content}], "stream": False}
    extras_list = [
        ("Versuch 1 (temperature + response_format=json_object)", {"temperature": 0.4, "response_format": {"type": "json_object"}}),
        ("Versuch 2 (nur response_format=json_object)", {"response_format": {"type": "json_object"}}),
        ("Versuch 3 (ohne Extras)", {}),
    ]
    r = None
    t0 = time.perf_counter()
    for idx, (name, extra) in enumerate(extras_list):
        try:
            r = post_with_progress(httpx, f"{base_url}/chat/completions", json_body={**body, **extra},
                                   headers=headers, diag_timeout=diag_timeout, label=f"{label} - {name}")
        except Exception as e:
            dt = time.perf_counter() - t0
            why, fix = explain_transport_error(e, base_url)
            if isinstance(e, TimeoutError) or "timeout" in exc_chain_text(e).lower():
                fail(f"{label}: Abbruch nach {dt:.1f} s ({type(e).__name__}).",
                     "LM Studio sendet wegen 'stream: False' erst am Ende Daten. Wenn Laden + Prompt lesen + JSON schreiben "
                     "laenger dauert als das Limit, meldet PeakCut nur 'The AI did not answer'. "
                     "Kleineres Instruct-Modell (7B/8B Q4_K_M), GPU-Offload pruefen, Modell vorladen.")
                if dt > 175:
                    detail("PeakCuts internes Video-Limit liegt bei 180 s (studio/ai.py: timeout or 180).")
            else:
                fail(f"{label}: {why}", fix)
            detail("Technisch: " + exc_chain_text(e)[:350])
            return False
        dt = time.perf_counter() - t0
        if r.status_code in (400, 422) and idx < 2:
            warn(f"{label} - {name} -> HTTP {r.status_code} nach {dt:.1f} s (PeakCut probiert den naechsten Fallback).",
                 "")
            emit(indent_block(r.text, 500))
            continue
        break

    assert r is not None
    if r.status_code != 200:
        why, fix = classify_http_error(r.status_code, r.text, provider_id)
        fail(f"{label} endgueltig fehlgeschlagen: HTTP {r.status_code} nach {dt:.1f} s - {why}", fix)
        emit("            Antwort des Anbieters (Rohtext):")
        emit(indent_block(r.text, 1400))
        _print_rate_headers(r.headers)
        expl = ai.explain(ai.AIError(f"HTTP {r.status_code} {r.text[:300]}"), provider_id)
        if not expl:
            detail(f">>> Genau dieser Fall ({r.status_code}) wird von ai.explain() NICHT uebersetzt - "
                   f"deshalb zeigt PeakCut nur 'The AI did not answer. Check the AI page, then try again.'!")
        else:
            detail(f"PeakCut wuerde im Dashboard anzeigen: {expl}")
        return False

    # HTTP 200: Antwortfelder pruefen, BEVOR PeakCut parst
    try:
        data = r.json()
    except ValueError:
        info("Antwort war kein einzelnes JSON (ggf. SSE-Event-Stream) - PeakCut liest Event-Streams ueber _from_events().")
        emit(indent_block(r.text, 700))
        return not raw_only

    choices = data.get("choices") or []
    if not choices:
        fail(f"{label}: HTTP 200, aber 'choices' ist leer!", "Modell/Anbieter liefert ein unerwartetes Antwortformat.")
        emit(indent_block(json.dumps(data, ensure_ascii=False), 900))
        return False
    ch = choices[0] or {}
    msg = ch.get("message") or {}
    finish = ch.get("finish_reason")
    txt = msg.get("content")
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    u = data.get("usage") or {}
    det = u.get("completion_tokens_details") or {}
    reason_toks = det.get("reasoning_tokens") or 0
    in_toks = u.get("prompt_tokens")
    out_toks = u.get("completion_tokens")

    detail(f"HTTP 200 nach {dt:.1f} s | finish_reason={finish} | prompt_tokens={in_toks} | "
           f"completion_tokens={out_toks}" + (f" (davon reasoning={reason_toks})" if reason_toks else ""))
    _print_rate_headers(r.headers)
    _judge_timing(dt)

    bad = False
    if finish == "length":
        fail(f"{label}: Antwort wurde wegen Token-Limit abgeschnitten (finish_reason='length').",
             "Kontext/max_tokens zu klein oder Reasoning-Modell hat das gesamte Budget mit Denken verbraucht -> "
             "kaputtes oder fehlendes JSON.")
        bad = True
    if not (txt or "").strip():
        if (reasoning or "").strip():
            fail(f"{label}: 'content' ist LEER, der Text steht nur in 'reasoning_content' "
                 f"({len(str(reasoning))} Zeichen)!",
                 "PeakCut liest in studio/ai.py nur message.content (und tool_calls), nicht reasoning_content. "
                 "Ein Nicht-Reasoning-Instruct-Modell waehlen (oder Reasoning im Modell/Preset abschalten).")
        else:
            fail(f"{label}: 'content' ist leer und es gibt keinen Reasoning-Text.",
                 "Modell hat keine verwertbare Textantwort geliefert (ggf. nur tool_calls oder Content-Filter).")
        bad = True
    else:
        if (reasoning or "").strip():
            warn(f"{label}: Modell schrieb zusaetzlich {len(str(reasoning))} Zeichen Reasoning - das kostet Zeit & Tokens.",
                 "Falls das Denken bei echten Videos >180 s dauert: Thinking deaktivieren oder Instruct-Modell nutzen.")
        try:
            parsed = ai._parse(txt)
            if raw_only:
                n = len(parsed) if isinstance(parsed, list) else 1
                ok(f"{label}: JSON erfolgreich gelesen ({n} Element(e)).")
            else:
                ok(f"{label}: JSON erfolgreich gelesen -> {str(parsed)[:100]}")
        except Exception as e:
            fail(f"{label}: Antwort kam an, ist aber kein lesbares JSON ({e}).",
                 "Modell ignoriert das JSON-Format (zu kleines Modell oder Reasoning-Text ohne Klammern). "
                 "Instruct-Modell ab 7B/8B verwenden.")
            emit("            Anfang der Modellantwort:")
            emit(indent_block(str(txt), 700))
            bad = True
    return not bad and not raw_only


def _print_rate_headers(headers):
    keys = [k for k in headers.keys() if k.lower() in (
        "retry-after", "x-ratelimit-remaining-requests", "x-ratelimit-remaining-tokens",
        "x-ratelimit-limit-requests", "x-ratelimit-limit-tokens", "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens", "x-ratelimit-remaining", "cf-ray")]
    if keys:
        detail("Limit-Header: " + ", ".join(f"{k}={headers[k]}" for k in sorted(keys)))


def ai_call_with(studio_mods: dict, provider_id: str, base_url: str, key: str, model: str,
                 prompt: str, schema: dict, timeout: float = 180.0):
    """Ruft PeakCuts echtes ai.call() mit diesen Werten NUR im Speicher auf (ai.json wird nicht angeruehrt)."""
    ai = studio_mods["ai"]
    orig = ai.current
    fake = {"provider": provider_id, "models": [model],
            "base_url": base_url.rstrip("/") if base_url != ai.PROVIDERS.get(provider_id, ("", ""))[1] else "",
            "key": key}
    # base_url() nimmt current()["base_url"] oder den Default aus PROVIDERS - beides funktioniert so exakt.
    ai.current = lambda: dict(fake, base_url=base_url.rstrip("/"))
    try:
        return ai.call(model, prompt, schema, timeout=timeout)
    finally:
        ai.current = orig


def _report_call_exception(ai, e: BaseException, base_url: str, provider_id: str):
    text = str(e)
    fail(f"PeakCuts ai.call() wirft: {type(e).__name__}: {text[:260]}")
    m = re.match(r"HTTP (\d{3})\s*(.*)", text, re.S)
    if m:
        why, fix = classify_http_error(int(m.group(1)), m.group(2), provider_id)
        detail(f"Bedeutung: {why}")
        detail(f"Loesung:   {fix}")
    elif "JSON" in text or "could not be read" in text.lower():
        detail("Bedeutung: Der Anbieter hat geantwortet, aber PeakCut fand kein gueltiges JSON in message.content "
               "(typisch bei Reasoning-Modellen oder abgeschnittener Antwort).")
        detail("Loesung:   Normales Instruct-Modell ohne Thinking waehlen; Kontextlaenge pruefen.")
    else:
        why, fix = explain_transport_error(e, base_url)
        detail(f"Bedeutung: {why}")
        detail(f"Loesung:   {fix}")
    expl = ai.explain(e, provider_id)
    detail(f"ai.explain() wuerde anzeigen: {expl!r}"
           + ("   <-- LEER! Deshalb zeigt PeakCut nur 'The AI did not answer. Check the AI page...'" if not expl else ""))


def realistic_prompt(studio_mods: dict) -> tuple[str, int]:
    """Baut einen echten PeakCut-15-Minuten-Fenster-Prompt aus brain.HEAD + brain._rules + Beispiel-Transkript."""
    brain = studio_mods.get("brain")
    sentences = [
        "okay chat watch this play I am going to push mid right now do not clip this unless it works",
        "wait what he is right behind the box how did he even get there nobody saw him on the minimap",
        "(LOUD) oh my god no way no way I just hit all three of them with one grenade",
        "hold on hold on we can actually win this round just stay alive and play the clock",
        "he is one shot literally one shot push together on my mark three two one go",
        "(LOUD) let's go that was the cleanest clutch of the entire tournament I cannot believe that worked",
        "okay calm down next round we buy full utility and hold the cross instead of peeking dry",
        "chat stop spamming clips for a second I need to hear footsteps on the left side",
        "did you guys see that flick my hand literally slipped off the mouse and it still hit",
        "alright one more round like that and we take the whole series back from two down",
    ]
    lines = []
    for i in range(95):  # ~9,5 Minuten gesprochener Stream-Text (~1.400 Woerter)
        t = i * 6.0
        lines.append(f"[{t:.1f}] {sentences[i % len(sentences)]}")
    transcript = "\n".join(lines)
    if brain:
        prompt = brain.HEAD.format(title="Ranked Finale - Comeback", uploader="Testkanal", n=3) + brain._rules(15, 60, transcript)
        return prompt, len(prompt)
    fallback = "Pick up to 3 short clips (15-60s) from this timestamped transcript. Return JSON only.\n" + transcript
    return fallback, len(fallback) + 4500


# ---------------------------------------------------------------- Abschnitt 6: Zusammenfassung & Interaktives Menue

def print_summary(report_path: Path | None):
    rule("6/6  Zusammenfassung der gefundenen Probleme")
    errs = [x for x in ISSUES if x["level"] == "FEHLER"]
    warns = [x for x in ISSUES if x["level"] == "WARNUNG"]
    if not errs and not warns:
        emit("  [ERFOLG]  Keine Fehler oder Warnungen gefunden - die getestete KI funktioniert")
        emit("            auch mit einem realistischen PeakCut-Clip-Prompt.")
    else:
        if errs:
            emit(f"  {len(errs)} FEHLER gefunden:")
            for i, x in enumerate(errs, 1):
                emit(f"   {i:2d}. [FEHLER]  {x['title']}")
                if x["fix"]:
                    for j, ln in enumerate(_wrap(x["fix"], width=64)):
                        emit(f"                 {'-> ' if j == 0 else '   '}{ln}")
        if warns:
            emit()
            emit(f"  {len(warns)} WARNUNG(EN):")
            for i, x in enumerate(warns, 1):
                emit(f"   {i:2d}. [HINWEIS] {x['title']}")
    emit()
    if report_path:
        emit(f"  Vollstaendiger Bericht (ohne API-Keys) gespeichert unter:")
        emit(f"  {report_path}")
        emit("  -> Diese Datei kannst du mir direkt schicken.")


def save_report(data_dir: Path | None, custom_path: str = "") -> Path | None:
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidates = []
    if custom_path:
        candidates.append(Path(custom_path))
    if data_dir:
        candidates.append(data_dir / "logs" / "diagnose" / f"ai-diagnose-{ts}.log")
    candidates.append(Path(tempfile.gettempdir()) / f"peakcut-ai-diagnose-{ts}.log")
    with _LOG_LOCK:
        content = "\n".join(_LOG_LINES) + "\n"
    for target in candidates:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return target
        except OSError:
            continue
    return None


def pick_from_list(items: list[str], prompt: str, max_show: int = 25) -> str:
    if not items:
        return input(prompt).strip()
    emit("  Verfuegbare Modelle (Auswahl per Nummer oder eigene ID tippen):")
    for i, m in enumerate(items[:max_show], 1):
        emit(f"    {i:2d}) {m}")
    if len(items) > max_show:
        emit(f"    ... und {len(items) - max_show} weitere")
    choice = input(f"{prompt} [1-{min(len(items), max_show)} oder ID, Enter = {items[0]}]: ").strip()
    if not choice:
        return items[0]
    if choice.isdigit() and 1 <= int(choice) <= min(len(items), max_show):
        return items[int(choice) - 1]
    return choice


def menu_other_provider(studio_mods: dict, httpx):
    ai = studio_mods["ai"]
    rule("Anderen Anbieter testen (nur im Speicher - ai.json bleibt unveraendert)")
    keys = list(ai.PROVIDERS.keys())
    emit("  Anbieter:")
    for i, k in enumerate(keys, 1):
        emit(f"    {i:2d}) {k:12s} {ai.PROVIDERS[k][0]}")
    ans = input("  Nummer oder Name [Enter = zurueck]: ").strip().lower()
    if not ans:
        return
    if ans.isdigit() and 1 <= int(ans) <= len(keys):
        pid = keys[int(ans) - 1]
    elif ans in ai.PROVIDERS:
        pid = ans
    elif ans in ai.ALIASES:
        pid = ai.ALIASES[ans]
    else:
        warn(f"Unbekannter Anbieter '{ans}'.")
        return
    default_base = ai.PROVIDERS[pid][1]
    addr = input(f"  Adresse [Enter = {default_base or 'z. B. http://127.0.0.1:1234/v1'}]: ").strip().rstrip("/")
    base = addr or default_base
    if not base:
        warn("Ohne Adresse geht es nicht.")
        return
    key = ""
    if pid not in ai.NO_KEY:
        key = getpass.getpass("  API-Key einfuegen (wird NICHT angezeigt und NICHT gespeichert): ").strip()
        register_secret(key)
        if not key:
            warn("Kein Key eingegeben.")
            return
    model = input("  Modell-ID [Enter = Liste abrufen]: ").strip()
    if not model:
        try:
            if ai.PROVIDERS[pid][2] == "openai":
                hdrs = {"Authorization": f"Bearer {key}"} if key else {}
                r = httpx.get(f"{base}/models", headers=hdrs, timeout=15)
                if r.status_code != 200:
                    fail(f"Modellliste HTTP {r.status_code}")
                    emit(indent_block(r.text, 800))
                    return
                raw = r.json()
                rows = raw.get("data") if isinstance(raw, dict) else raw
                ids = [m.get("id", "") for m in (rows or []) if isinstance(m, dict) and m.get("id")]
                usable = sorted({m for m in ids if ai._writes_text(m)}, key=ai._rank)
            else:
                usable = ai.list_models(pid, base, key)
            model = pick_from_list(usable, "  Welches Modell testen?")
        except Exception as e:
            fail(f"Modellliste fehlgeschlagen: {type(e).__name__}: {e}")
            return
    if not model:
        return
    full = input("  Auch realistischen Clip-Last-Test machen? [J/n]: ").strip().lower()
    diagnose_target(studio_mods, httpx, provider_id=pid, base_url=base, key=key, models=[model],
                    run_load_test=(full != "n"), title=f"Manueller Test: {pid} -> {model}")


def menu_real_job(studio_mods: dict, httpx):
    ai = studio_mods.get("ai")
    brain = studio_mods.get("brain")
    config = studio_mods.get("config")
    if not (ai and brain and config):
        return
    if not ai.ready():
        warn("Aktuell ist kein vollstaendiger Anbieter in PeakCut gespeichert.")
        return
    jobs = [jf for jf, _ in find_jobs(Path(config.DATA_DIR)) if (jf.parent / "words.json").is_file()]
    if not jobs:
        info("Kein Job mit vorhandenem words.json (Transkript) gefunden.")
        return
    rule("Echten Job-Transkript-Test (liest nur words.json, veraendert den Job NICHT)")
    emit("  Letzte Jobs mit Transkript:")
    for i, jf in enumerate(jobs[:10], 1):
        try:
            j = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
            title = j.get("title") or jf.parent.name
            err = j.get("error") or ""
        except Exception:
            title, err = jf.parent.name, ""
        emit(f"    {i:2d}) {str(title)[:50]}  {'[Fehler: ' + str(err)[:45] + ']' if err else ''}")
    ans = input("  Welchen Job testen? [1]: ").strip() or "1"
    if not ans.isdigit() or not (1 <= int(ans) <= min(len(jobs), 10)):
        return
    jf = jobs[int(ans) - 1]
    try:
        words = json.loads((jf.parent / "words.json").read_text(encoding="utf-8", errors="replace"))
        j = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
    except Exception as e:
        fail(f"Job-Dateien nicht lesbar: {e}")
        return
    if not isinstance(words, list) or len(words) < 3:
        warn("Zu wenig Sprache in words.json.")
        return
    duration = max(float(w.get("e", 0)) for w in words if isinstance(w, dict))
    end = min(duration, brain.WINDOW_SEC)
    all_lines = brain.make_lines(words)
    lines = [l for l in all_lines if 0 <= l["s"] < end]
    if len(lines) < 3:
        lines = all_lines[:40]
    transcript = brain._fmt(lines)
    prompt = (brain.HEAD.format(title=brain._safe(j.get("title")) or "unknown",
                                uploader=brain._safe(j.get("uploader")) or "unknown", n=3)
              + brain._rules(15, 60, transcript))
    info(f"Echtes erstes Zeitfenster (0 - {end:.0f}s von {duration:.0f}s Video): "
         f"{len(ai._wrapped(prompt, brain.SCHEMA))} Zeichen (~{est_tokens(len(ai._wrapped(prompt, brain.SCHEMA)))} Tokens).")
    t0 = time.perf_counter()
    try:
        out, used_model, spent = brain.ask_ai(prompt, purpose="Diagnose: echtes Video-Fenster")
        dt = time.perf_counter() - t0
        ok(f"Echtes Video-Fenster erfolgreich ueber brain.ask_ai() in {dt:.1f} s mit '{used_model}' "
           f"({len(out) if isinstance(out, list) else 1} Vorschlaege, {spent} Tokens).")
        _judge_timing(dt)
        if isinstance(out, list):
            for c in out[:3]:
                if isinstance(c, dict):
                    detail(f"Clip {c.get('start')}s-{c.get('end')}s | Score {c.get('score')} | {c.get('hook') or c.get('title')}")
    except Exception as e:
        fail(f"brain.ask_ai() scheiterte wie im echten Betrieb: {type(e).__name__}: {e}")
        detail("Letzter versteckter Provider-Fehler steht im Server-Log bzw. wurde oben im Roh-Test sichtbar.")
        emit(indent_block(traceback.format_exc(), 1200))


def open_path(path: Path, folder: bool = False):
    try:
        if os.name == "nt":
            if folder:
                os.startfile(str(path))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["notepad.exe", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ok(f"Geoeffnet: {path}")
    except Exception as e:
        warn(f"Konnte {path} nicht automatisch oeffnen: {e}")


# ---------------------------------------------------------------- Einstieg & Selbsttest

def load_studio(root: Path) -> dict:
    root_s = str(root.resolve())
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    mods: dict = {}
    for name in ("config", "ai", "brain"):
        try:
            mod = __import__(f"studio.{name}", fromlist=["*"])
            mods[name] = mod
        except Exception as e:
            if name == "config":
                fail(f"studio.{name} konnte nicht importiert werden: {type(e).__name__}: {e}",
                     f"Stimmt der Installationsordner? Erwartet wurde: {root / 'studio' / '__init__.py'}")
            else:
                warn(f"studio.{name} nicht ladbar ({type(e).__name__}: {e}) - eingeschraenkter Modus.")
    # Nebeneffekte der Diagnose abschalten: keine Admin-Warnmails, keine Usage-Aenderungen, kein DB-Zugriff.
    try:
        from studio import usage
        usage.record = lambda *a, **k: None
    except Exception:
        pass
    if "brain" in mods:
        mods["brain"]._provider_trouble = lambda *a, **k: None
        mods["ai"].note_problem = lambda *a, **k: None
    if "ai" in mods:
        register_secret(mods["ai"].key())
    return mods


def selftest() -> int:
    global QUIET
    QUIET = True
    register_secret("sk-or-v1-abcdef0123456789abcdef")
    masked = mask("HTTP 401 Bearer sk-or-v1-abcdef0123456789abcdef key=sk-or-v1-abcdef0123456789abcdef")
    assert "abcdef0123456789" not in masked, masked
    assert "402" in classify_http_error(402, "insufficient credits", "openrouter")[0] or "Guthaben" in classify_http_error(402, "", "openrouter")[0]
    assert "kontext" in classify_http_error(400, '{"error":{"message":"context length exceeded"}}', "lmstudio")[0].lower()
    assert "429" in classify_http_error(429, "rate limit", "groq")[0] or "Rate-Limit" in classify_http_error(429, "rate limit", "groq")[0]
    try:
        raise ssl.SSLCertVerificationError("certificate verify failed")
    except ssl.SSLCertVerificationError as inner:
        try:
            raise RuntimeError("wrap") from inner
        except RuntimeError as outer:
            assert has_ssl_verify_error(outer)
    # LLF / CRLF unempfindlicher Payload-Check (wie in der .bat)
    sample = b"@echo off\r\n:::PEAKCUT_DIAG_B64:::\r\naGVsbG8=\r\n"
    import base64
    raw = sample.replace(b"\r\n", b"\n")
    assert base64.b64decode(raw.split(b":::PEAKCUT_DIAG_B64:::\n", 1)[1]) == b"hello"
    QUIET = False
    print("SELFTEST OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    global INTERACTIVE
    ap = argparse.ArgumentParser(description="PeakCut AI- und Fehler-Diagnose (schreibgeschuetzt, Keys maskiert)")
    ap.add_argument("--root", default="", help="PeakCut-Installationsordner (z. B. C:\\peakcut)")
    ap.add_argument("--quick", action="store_true", help="Nur Mini-Test, keinen grossen Clip-Last-Test")
    ap.add_argument("--no-menu", action="store_true", help="Kein interaktives Menue am Ende")
    ap.add_argument("--open-report", action="store_true", help="Bericht am Ende automatisch im Editor oeffnen")
    ap.add_argument("--report", default="", help="Eigenen Zielpfad fuer den Bericht verwenden")
    ap.add_argument("--selftest", action="store_true", help="Interner Selbsttest ohne Netzwerk")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()

    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    try:
        import httpx
    except ImportError:
        print("[FEHLER] Das Paket 'httpx' fehlt in diesem Python.", flush=True)
        print("         Bitte ueber PeakCut-Fehler-Diagnose.bat starten (nutzt C:\\peakcut\\.venv).", flush=True)
        return 2

    # Root bestimmen: --root > Ordner dieser Datei/.. > C:\peakcut > aktueller Ordner
    here = Path(__file__).resolve()
    candidates = []
    if args.root:
        candidates.append(Path(args.root))
    if here.parent.name == "tools":
        candidates.append(here.parent.parent)
    candidates.extend([Path("C:/peakcut"), Path.cwd()])
    root = next((p for p in candidates if (p / "studio" / "ai.py").is_file()), Path(args.root or "."))

    ts_start = _dt.datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S")
    rule("PeakCut - KI- & Fehler-Diagnose")
    emit(f"  Gestartet: {ts_start}")
    emit("  Liest Einstellungen und testet Verbindungen. Es wird NICHTS an ai.json, .env")
    emit("  oder deinen Jobs veraendert. API-Keys werden im Bericht maskiert.")
    emit("  Tipp: Waehrend des Tests kannst du parallel in LM Studio -> Developer -> Server Logs")
    emit("        zuschauen, ob dort ueberhaupt ein Request ankommt.")

    studio_mods = load_studio(root)
    report_path: Path | None = None
    data_dir = Path(studio_mods["config"].DATA_DIR) if "config" in studio_mods else None
    try:
        check_system(studio_mods, httpx)
        check_network(httpx)
        check_running_server_and_logs(studio_mods, httpx)
        check_lmstudio(studio_mods, httpx)

        rule("5/6  Aktiver Anbieter exakt wie PeakCut testen (echter Fehlertext)")
        ai = studio_mods.get("ai")
        if ai:
            c = ai.current()
            if not c["provider"]:
                fail("In PeakCut ist aktuell KEIN Anbieter ausgewaehlt.",
                     "Im Dashboard -> AI einen Anbieter waehlen, Key + Modell speichern "
                     "oder unten im Menue [A] einen Anbieter direkt testen.")
            else:
                if ai._from_dashboard().get("provider"):
                    info("Quelle der Einstellungen: ai.json (Dashboard) - hat Vorrang vor .env.")
                else:
                    info("Quelle der Einstellungen: .env / Umgebungsvariablen (keine ai.json gespeichert).")
                diagnose_target(studio_mods, httpx, provider_id=c["provider"], base_url=ai.base_url(),
                                key=c["key"], models=c["models"], run_load_test=not args.quick)
        else:
            fail("Ohne studio.ai kann der aktive Anbieter nicht getestet werden.")
    except KeyboardInterrupt:
        emit()
        warn("Diagnose per Strg+C abgebrochen.")
    except Exception as e:
        fail(f"Unerwarteter Fehler in der Diagnose: {type(e).__name__}: {e}")
        emit(indent_block(traceback.format_exc(), 1500))
    finally:
        for p in _TEMP_FILES:
            try:
                os.unlink(p)
            except OSError:
                pass

    report_path = save_report(data_dir, args.report)
    print_summary(report_path)
    if args.open_report and report_path:
        open_path(report_path)

    if not args.no_menu:
        while True:
            rule("Was moechtest du als Naechstes tun?")
            emit("   [A]  Anderen Anbieter / anderen Key testen (LM Studio, Groq, OpenRouter, ...)")
            emit("   [J]  Echtes Video aus deinen Jobs erneut gegen die KI testen (nur lesend)")
            if report_path:
                emit("   [O]  Diagnose-Bericht im Editor oeffnen (zum Weiterschicken)")
            if data_dir and (data_dir / "logs").is_dir():
                emit("   [L]  Log-Ordner im Explorer oeffnen")
            emit("   [R]  Gesamten Bericht neu speichern (inkl. Zusatztests)")
            emit("   [Enter / Q]  Beenden (Fenster bleibt ueber die .bat danach trotzdem offen)")
            try:
                choice = input("\n  Auswahl: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                break
            if choice in ("", "q", "quit", "exit"):
                break
            try:
                if choice == "a":
                    menu_other_provider(studio_mods, httpx)
                elif choice == "j":
                    menu_real_job(studio_mods, httpx)
                elif choice == "o" and report_path:
                    open_path(report_path)
                elif choice == "l" and data_dir:
                    open_path(data_dir / "logs", folder=True)
                elif choice == "r":
                    report_path = save_report(data_dir, args.report)
                    print_summary(report_path)
                else:
                    info("Bitte A, J, O, L, R oder Enter druecken.")
            except KeyboardInterrupt:
                info("Zurueck zum Menue.")
            except Exception as e:
                fail(f"Fehler im Menuepunkt: {type(e).__name__}: {e}")
                emit(indent_block(traceback.format_exc(), 1000))
        report_path = save_report(data_dir, args.report)
        emit()
        ok(f"Diagnose beendet. Bericht liegt unter: {report_path}")
    return 1 if any(x["level"] == "FEHLER" for x in ISSUES) else 0


if __name__ == "__main__":
    raise SystemExit(main())
