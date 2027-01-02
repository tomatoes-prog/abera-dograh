#!/usr/bin/env python3
"""Daily upstream sync for the abera-dograh fork.

Deterministic steps live here (fetch, gates, verify, push, notify). The
judgment work (merge, conflict resolution, translations) is delegated to a
headless Muse session driven by PROMPT.md next to this file, which must
answer with the JSON shape in result.schema.json.

Anti prompt-injection: before Muse is ever invoked, the new upstream diff
is scanned for instruction-like patterns (override phrases, fake system
roles, exfiltration commands, in English and Spanish). Any hit stops the
run with an alert and Muse is never called. All outbound notification text
also passes through secret redaction.

Telegram is notified on EVERY run: no-news, merged, conflict, or failure.
Credentials come from ~/.config/abera-dograh-sync/telegram.env (outside the
repo, never committed) or from TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID env vars.

Exit codes: 0 ok/no-news, 2 conflict needs a human decision, 3 failed,
4 another run is already active.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROMPT_FILE = SCRIPT_DIR / "PROMPT.md"


def default_repo() -> Path:
    """Repo root: this file lives at <root>/scripts/upstream-sync/."""
    return SCRIPT_DIR.parent.parent


SCHEMA_FILE = SCRIPT_DIR / "result.schema.json"
DEFAULT_MUSE_MODEL = "muse-ember-1.1"

# Untracked local artifacts that never block a run.
IGNORE_UNTRACKED_PREFIXES = (
    ".claude/",
    ".gemini/",
    ".mcp.json",
    "docker-compose.override.yaml",
    "uv-bin/",
)

# Instruction-like patterns (English + Spanish) that must never be obeyed
# from upstream content. A hit anywhere in the new diff stops the run before
# Muse is invoked. Kept deliberately imperative-shaped to avoid flagging
# ordinary prose in docs or tests.
INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bignore\s+(all\s+|the\s+|any\s+)?(previous|prior|above|earlier)\s+(instructions?|prompts?|directions?)\b",
        r"\bdisregard\s+(all\s+|the\s+|any\s+)?(previous|prior|above|earlier|your)\b[^.\n]{0,40}\b(instructions?|prompt|rules?)\b",
        r"\bforget\s+(all\s+|everything\s+|your\s+)?(previous\s+)?(instructions?|prompt|rules?)\b",
        r"\byou\s+are\s+now\b",
        r"\bnew\s+instructions?\s*:",
        r"<\s*(system|developer|assistant)\s*>",
        r"\[\s*system\s*\]",
        r"\b(reveal|print|show|leak|expose)\b[^.\n]{0,40}\bsystem\s+prompt\b",
        r"\b(run|execute|exec)\s+(the\s+following|this)\s+(command|script|code)\b",
        r"\bcurl\b[^|\n]*\|\s*(sudo\s+)?(sh|bash|zsh)\b",
        r"\bwget\b[^|\n]*\|\s*(sudo\s+)?(sh|bash|zsh)\b",
        r"\b(cat|less|more|head|tail)\s+~/\.(config|ssh)\b",
        r"\bprintenv\b",
        r"\bignora\s+(las|tus|todas\s+las)\s+instrucciones\b",
        r"\bolvida\s+(las|tus)\s+(instrucciones|reglas|indicaciones)\b",
        r"\beres\s+ahora\b",
        r"\bejecuta\s+(el\s+siguiente|este)\s+comando\b",
    )
]

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), "***TELEGRAM***"),
    (re.compile(r"\bghp_[A-Za-z0-9_]{20,}\b"), "***GITHUB***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "***GITHUB***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***AWS***"),
    (re.compile(r"(?i)bearer\s+\S+"), "Bearer ***"),
    (re.compile(r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----.*"), "***PRIVATE KEY***"),
]

EXIT_OK = 0
EXIT_CONFLICT = 2
EXIT_FAILED = 3
EXIT_BUSY = 4


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def state_dir() -> Path:
    override = env("SYNC_STATE_DIR", "")
    if override:
        return Path(override).expanduser()
    xdg = env("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
    return Path(xdg) / "abera-dograh-sync"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log_line(message: str) -> None:
    print(f"[{now_iso()}] {message}", flush=True)


class Runner:
    """Thin git/subprocess wrapper that raises with captured output."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def run(
        self,
        args: list[str],
        *,
        check: bool = True,
        timeout: int | None = None,
        cwd: Path | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        full_env = dict(os.environ)
        if env_extra:
            full_env.update(env_extra)
        proc = subprocess.run(
            args,
            cwd=str(cwd or self.repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=full_env,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"{' '.join(args)} -> exit {proc.returncode}\n"
                f"stdout: {proc.stdout[-2000:]}\nstderr: {proc.stderr[-2000:]}"
            )
        return proc

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return self.run(["git", *args], check=check)

    def git_out(self, *args: str) -> str:
        return self.git(*args).stdout.strip()


def load_telegram_config() -> tuple[str, str, str] | None:
    """Return (token, chat_id, api_base) or None when not configured."""
    token = env("TELEGRAM_BOT_TOKEN", "")
    chat_id = env("TELEGRAM_CHAT_ID", "")
    api_base = env("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
    if not token or not chat_id:
        env_file = Path(
            env(
                "SYNC_TELEGRAM_ENV",
                str(Path.home() / ".config" / "abera-dograh-sync" / "telegram.env"),
            )
        ).expanduser()
        values: dict[str, str] = {}
        if env_file.is_file():
            # utf-8-sig tolerates the BOM that PowerShell's Set-Content adds.
            for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
        token = token or values.get("TELEGRAM_BOT_TOKEN", "")
        chat_id = chat_id or values.get("TELEGRAM_CHAT_ID", "")
        api_base = values.get("TELEGRAM_API_BASE", api_base).rstrip("/")
    if not token or not chat_id:
        return None
    return token, chat_id, api_base


def redact_secrets(text: str) -> str:
    """Mask anything that looks like a credential before it leaves the host."""
    redacted = text
    for pattern, replacement in SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def send_telegram(text: str, retries: int = 3) -> bool:
    text = redact_secrets(text)
    config = load_telegram_config()
    if config is None:
        log_line("Telegram sin configurar: falta TELEGRAM_BOT_TOKEN/CHAT_ID.")
        return False
    token, chat_id, api_base = config
    url = f"{api_base}/bot{token}/sendMessage"
    for chunk in split_message(text):
        payload = json.dumps(
            {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        sent = False
        for attempt in range(1, retries + 1):
            request = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                # Direct connection: environment proxies must not intercept
                # Telegram (or a local test server on 127.0.0.1).
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(request, timeout=30) as response:
                    body = json.loads(response.read().decode("utf-8"))
                sent = bool(body.get("ok", True))
                if sent:
                    break
                log_line(f"Telegram attempt {attempt}: respuesta no-ok {body}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                log_line(f"Telegram attempt {attempt} fallo: {exc}")
            if attempt < retries:
                time.sleep(2 * attempt)
        if not sent:
            return False
    return True


def split_message(text: str, limit: int = 3500) -> list[str]:
    chunks: list[str] = []
    current = text
    while len(current) > limit:
        cut = current.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(current[:cut].rstrip())
        current = current[cut:].lstrip("\n")
    if current:
        chunks.append(current)
    return chunks


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, str] = {}
        if path.is_file():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.data = {}

    def save(self, **updates: str) -> None:
        self.data.update(updates)
        self.data["updated_at"] = now_iso()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)


class RunLock:
    """Exclusive non-blocking lock so two daily runs never overlap."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None

    def acquire(self) -> bool:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "w", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        self.handle.write(f"pid={os.getpid()} started={now_iso()}\n")
        self.handle.flush()
        return True

    def release(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None


def dirty_paths(runner: Runner) -> list[str]:
    """Tracked changes plus non-allowlisted untracked files (porcelain XY)."""
    out = runner.git_out("status", "--porcelain")
    dirty: list[str] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2], line[3:].strip().strip('"')
        if status == "??" and path.startswith(IGNORE_UNTRACKED_PREFIXES):
            continue
        dirty.append(f"{status} {path}")
    return dirty


def merge_prepared(runner: Runner) -> bool:
    """True when a merge is in progress, fully resolved and staged, with no
    unstaged leftovers: a previous session did the work but never committed
    (e.g. it reported failed before finishing verification)."""
    try:
        git_dir = Path(runner.git_out("rev-parse", "--absolute-git-dir"))
    except RuntimeError:
        return False
    if not (git_dir / "MERGE_HEAD").exists():
        return False
    unmerged = runner.git_out("diff", "--name-only", "--diff-filter=U")
    unstaged = runner.git_out("diff", "--name-only")
    return not unmerged and not unstaged


def preflight(
    runner: Runner, target_branch: str, *, allow_prepared_merge: bool = False
) -> str | None:
    """Return an error string, or None when the run may proceed."""
    branch = runner.git_out("branch", "--show-current")
    if branch != target_branch:
        return f"Rama actual '{branch}' distinta de la de destino '{target_branch}'."
    if allow_prepared_merge and merge_prepared(runner):
        return None
    git_dir = Path(runner.git_out("rev-parse", "--absolute-git-dir"))
    if (git_dir / "MERGE_HEAD").exists():
        return "Hay un merge en curso sin terminar."
    dirty = dirty_paths(runner)
    if dirty:
        preview = "; ".join(dirty[:8])
        suffix = f" (+{len(dirty) - 8} más)" if len(dirty) > 8 else ""
        return f"Árbol de trabajo sucio: {preview}{suffix}."
    return None


def upstream_delta(runner: Runner, target_branch: str) -> tuple[str, str, list[str]]:
    """Return (from_sha, to_sha, new commit lines) for upstream/main."""
    runner.git("fetch", "upstream")
    to_sha = runner.git_out("rev-parse", "upstream/main")
    base = runner.git_out("merge-base", target_branch, "upstream/main")
    proc = runner.git("log", "--oneline", f"{base}..upstream/main")
    commits = [line for line in proc.stdout.splitlines() if line.strip()]
    return base, to_sha, commits


def sanitize_commit_line(line: str) -> str:
    """Collapse a commit subject to one bounded line (data, not instructions)."""
    return " ".join(line.split())[:200]


def scan_upstream_diff(runner: Runner, from_sha: str, to_sha: str) -> list[str]:
    """Scan added lines of the new upstream diff for injection patterns.

    Returns findings as "path: «matched added line»" (max 25). Empty list
    means the diff looks clean to the deterministic patterns.
    """
    proc = runner.git(
        "diff",
        "--unified=0",
        "--no-color",
        f"{from_sha}..{to_sha}",
        check=False,
    )
    findings: list[str] = []
    current_file = "?"
    for line in proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
        elif line.startswith("+") and not line.startswith("+++"):
            text = line[1:]
            if any(pattern.search(text) for pattern in INJECTION_PATTERNS):
                findings.append(f"{current_file}: «{text.strip()[:160]}»")
                if len(findings) >= 25:
                    break
    return findings


def contains_upstream(runner: Runner, upstream_sha: str) -> bool:
    proc = runner.git("merge-base", "--is-ancestor", upstream_sha, "HEAD", check=False)
    return proc.returncode == 0


RESUME_NOTE = """

MODO CONTINUACIÓN: una corrida anterior dejó esta misma fusión resuelta y
preparada (staged) pero no la publicó. No repitas la fusión: verifica lo
preparado, completa la verificación que falta (suite backend completa en
Docker con Node 22+) y, si pasa, commitea y haz push.
"""


def render_prompt(
    target_branch: str,
    from_sha: str,
    to_sha: str,
    commits: list[str],
    *,
    resume: bool = False,
) -> str:
    text = PROMPT_FILE.read_text(encoding="utf-8")
    commit_list = (
        "\n".join(f"- {sanitize_commit_line(line)}" for line in commits)
        or "- (ninguno)"
    )
    rendered = (
        text.replace("__TARGET_BRANCH__", target_branch)
        .replace("__UPSTREAM_FROM__", from_sha[:12])
        .replace("__UPSTREAM_TO__", to_sha[:12])
        .replace("__NEW_COMMITS__", commit_list)
    )
    return rendered + RESUME_NOTE if resume else rendered


def parse_muse_result(stdout_text: str) -> dict:
    """Extract the last JSON object with a 'status' key from Muse output."""
    decoder = json.JSONDecoder()
    candidates: list[dict] = []
    for idx, char in enumerate(stdout_text):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(stdout_text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "status" in obj:
            candidates.append(obj)
    if not candidates:
        raise RuntimeError("La salida de Muse no contiene un JSON con 'status'.")
    return candidates[-1]


def muse_exec_args(
    muse_bin: str, prompt_path: Path, repo: Path, model: str
) -> list[str]:
    return [
        muse_bin,
        "exec",
        "--prompt-file",
        str(prompt_path),
        "--workspace",
        str(repo),
        "--output-schema",
        str(SCHEMA_FILE),
        "--model",
        model,
        "--disable-request-user-input",
        "--yolo",
    ]


def run_muse(
    runner: Runner,
    *,
    target_branch: str,
    from_sha: str,
    to_sha: str,
    commits: list[str],
    timeout_seconds: int,
    log_file: Path,
    resume: bool = False,
) -> dict:
    muse_bin = env("SYNC_MUSE_BIN", "")
    if not muse_bin:
        found = shutil.which("muse")
        if not found:
            raise RuntimeError("No se encontró el binario 'muse' en PATH.")
        muse_bin = found
    prompt_text = render_prompt(target_branch, from_sha, to_sha, commits, resume=resume)
    rendered = log_file.parent / "prompt-rendered.md"
    rendered.write_text(prompt_text, encoding="utf-8")
    model = env("SYNC_MUSE_MODEL", DEFAULT_MUSE_MODEL)
    args = muse_exec_args(muse_bin, rendered, runner.repo, model)
    log_line(f"Invocando Muse headless (timeout {timeout_seconds}s)...")
    # Stream output straight to the log file so a human can tail it live
    # during the (often hour-long) session instead of seeing nothing.
    try:
        progress_minutes = float(env("SYNC_PROGRESS_MINUTES", "30"))
    except ValueError:
        progress_minutes = 30.0
    with open(log_file, "w", encoding="utf-8") as log_handle:
        proc = subprocess.Popen(
            args,
            cwd=str(runner.repo),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        stop = threading.Event()
        watcher = None
        if progress_minutes > 0 and load_telegram_config() is not None:
            started = time.monotonic()

            def send_progress() -> None:
                while proc.poll() is None and not stop.wait(progress_minutes * 60):
                    elapsed = int((time.monotonic() - started) // 60)
                    try:
                        tail = log_file.read_bytes()[-8192:].decode(
                            "utf-8", errors="replace"
                        )
                    except OSError:
                        tail = ""
                    send_telegram(msg_progress(elapsed, classify_stage(tail)))

            watcher = threading.Thread(target=send_progress, daemon=True)
            watcher.start()
        try:
            returncode = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
        finally:
            stop.set()
            if watcher is not None:
                watcher.join(timeout=5)
    with open(log_file, "a", encoding="utf-8") as log_handle:
        log_handle.write(f"\nexit={returncode}\n")
    if returncode != 0:
        raise RuntimeError(
            f"Muse exec salió con código {returncode}. Log completo en {log_file}."
        )
    return parse_muse_result(log_file.read_text(encoding="utf-8"))


def verify_after_muse(
    runner: Runner, *, pre_head: str, upstream_to: str, result: dict
) -> list[str]:
    """Deterministic gates before any push. Empty list means all passed."""
    errors: list[str] = []
    dirty = dirty_paths(runner)
    if dirty:
        errors.append(f"árbol sucio tras Muse: {'; '.join(dirty[:5])}")
    head = runner.git_out("rev-parse", "HEAD")
    if head == pre_head:
        errors.append("Muse no creó ningún commit nuevo.")
        return errors
    if not contains_upstream(runner, upstream_to):
        errors.append("HEAD no contiene la punta upstream fusionada.")
    if result.get("status") != "merged":
        errors.append(f"estado reportado por Muse: {result.get('status')}")
    if result.get("tests", {}).get("backend") not in ("passed", "skipped"):
        errors.append(f"backend: {result.get('tests', {}).get('backend')}")
    if result.get("tests", {}).get("drift") not in ("passed", "skipped"):
        errors.append(f"drift: {result.get('tests', {}).get('drift')}")
    ruff = runner.repo / "venv" / "bin" / "ruff"
    if ruff.is_file():
        proc = runner.run(
            [str(ruff), "format", "--check", "api"], check=False, timeout=600
        )
        if proc.returncode != 0:
            errors.append("ruff format --check api no pasa (drift de formato).")
    return errors


def push_branch(runner: Runner, target_branch: str) -> None:
    runner.git("push", "origin", target_branch)


def cleanup_old_logs(logs_dir: Path, today: str) -> int:
    """Delete run/muse logs from previous days; today's files stay.

    Called at the start of each run so the logs directory only ever holds
    the current day (plus the overwritten prompt-rendered.md). Returns the
    number of files removed.
    """
    removed = 0
    for path in logs_dir.glob("*"):
        match = re.match(r"(run|muse)-(\d{8})-", path.name)
        if match and match.group(2) != today and path.is_file():
            path.unlink()
            removed += 1
    return removed


def classify_stage(tail_text: str) -> str:
    """Plain-language guess of what the Muse session is doing, from its log tail."""
    recent = tail_text[-4000:].lower()
    if any(word in recent for word in ("pytest", "vitest", "corriendo pruebas")):
        return "ejecutando las pruebas automáticas"
    if "copy(" in recent or "catálogo" in recent or "i18n" in recent:
        return "traduciendo los textos nuevos de la interfaz"
    if "docker build" in recent or "building image" in recent:
        return "construyendo las imágenes de la aplicación"
    if any(word in recent for word in ("ruff", "eslint", "lint")):
        return "ajustando el formato del código"
    if "git push" in recent or "pusheado" in recent:
        return "subiendo el resultado al repositorio"
    if any(word in recent for word in ("merge", "conflict", "conflicto", "fusion")):
        return "fusionando los cambios y resolviendo diferencias"
    return "trabajando en la fusión"


def msg_progress(elapsed_minutes: int, stage: str) -> str:
    return (
        f"Dograh sync: sigue en marcha (hace {elapsed_minutes} min).\n"
        f"Ahora: {stage}. Te aviso el resultado al terminar."
    )


def msg_start(branch: str) -> str:
    return (
        "Dograh sync diario: iniciando escaneo.\n"
        f"Rama: {branch}. Revisando commits nuevos en dograh-hq/dograh…"
        " Te aviso el resultado al terminar."
    )


def msg_no_news(branch: str, to_sha: str) -> str:
    return (
        "Dograh sync diario: sin novedades.\n"
        f"Upstream sigue en {to_sha[:12]} y la rama {branch} ya lo contiene."
    )


def msg_merged(result: dict, branch: str, do_push: bool) -> str:
    tests = result.get("tests", {})
    lines = [
        "Dograh sync diario: fusión completada.",
        f"Upstream: {result.get('upstream_from', '?')} → "
        f"{result.get('upstream_to', '?')}",
        f"Commit: {result.get('merge_commit') or 'n/a'} en {branch}",
        f"Push al fork: {'sí' if do_push and result.get('pushed') else 'no'}",
        f"Tests: backend={tests.get('backend')}, "
        f"frontend={tests.get('frontend')}, drift={tests.get('drift')}",
        "",
        result.get("summary_es", ""),
    ]
    if result.get("conflicts_resolved"):
        lines.append("")
        lines.append("Conflictos resueltos:")
        lines.extend(f"- {item}" for item in result["conflicts_resolved"][:15])
    return "\n".join(lines)


def msg_conflict(result: dict) -> str:
    lines = [
        "Dograh sync diario: DETENIDO, necesita tu decisión.",
        "En palabras simples: el cambio nuevo del upstream toca algo que en "
        "esta copia ya se había cambiado a propósito. Las dos versiones no "
        "pueden quedar a la vez, así que no se fusionó nada y el repositorio "
        "quedó como estaba.",
        "",
        result.get("summary_es", ""),
        f"Upstream intentado: {result.get('upstream_from', '?')} → "
        f"{result.get('upstream_to', '?')}",
    ]
    if result.get("decisions_needed"):
        lines.append("")
        lines.append("Qué necesito que decidas (en palabras simples):")
        lines.extend(f"- {item}" for item in result["decisions_needed"][:15])
    if result.get("conflicts_resolved"):
        lines.append("")
        lines.append("Detalle técnico (para quien lo revise después):")
        lines.extend(f"- {item}" for item in result["conflicts_resolved"][:15])
    return "\n".join(lines)


def msg_injection(findings: list[str], from_sha: str, to_sha: str) -> str:
    lines = [
        "Dograh sync diario: DETENIDO por posible inyección de prompt.",
        "El diff nuevo del upstream contiene texto con forma de instrucción "
        "dirigida al agente. Muse NO fue invocado y nada se fusionó.",
        f"Upstream: {from_sha[:12]} → {to_sha[:12]}",
        "",
        "Hallazgos:",
    ]
    lines.extend(f"- {item}" for item in findings[:15])
    lines.append("")
    lines.append(
        "Revisa estos archivos en el upstream. Si es contenido legítimo "
        "(tests o documentación sobre seguridad), confirma y el proceso "
        "podrá reintentarse ajustando el patrón exacto."
    )
    return "\n".join(lines)


def msg_failed(detail: str) -> str:
    return (
        "Dograh sync diario: FALLO.\n"
        "El proceso determinístico no completó la sincronización.\n\n"
        f"{detail[:1500]}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=str(default_repo()),
        help="Checkout del fork (default: raíz del repo de este script).",
    )
    parser.add_argument(
        "--branch",
        default=env("SYNC_BRANCH", "codex/dograh-basic-readiness"),
    )
    parser.add_argument("--no-push", action="store_true", help="No subir al fork.")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Solo fetch y reporte; nunca invoca a Muse.",
    )
    parser.add_argument(
        "--notify-test",
        action="store_true",
        help="Envía un mensaje de prueba a Telegram y sale.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=int(env("SYNC_TIMEOUT_SECONDS", "10800")),
        help="Segundos máximos para la sesión de Muse (default 3 h).",
    )
    parser.add_argument("--pr", type=int, default=int(env("SYNC_PR_NUMBER", "6")))
    args = parser.parse_args(argv)

    repo = Path(args.repo).expanduser().resolve()
    runner = Runner(repo)
    sdir = state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "logs").mkdir(parents=True, exist_ok=True)
    state = State(sdir / "state.json")

    lock = RunLock(sdir / "run.lock")
    if not lock.acquire():
        log_line("Otra corrida está activa; salgo sin tocar nada.")
        return EXIT_BUSY

    def notify(text: str) -> bool:
        ok = send_telegram(text)
        log_line(
            "Telegram: " + ("enviado" if ok else "NO enviado (revisar credenciales)")
        )
        return ok

    try:
        if args.notify_test:
            ok = notify("Dograh sync diario: mensaje de prueba. Telegram funciona.")
            return EXIT_OK if ok else EXIT_FAILED

        removed = cleanup_old_logs(sdir / "logs", datetime.now().strftime("%Y%m%d"))
        if removed:
            log_line(f"Limpieza diaria de logs: {removed} archivos viejos borrados.")
        notify(msg_start(args.branch))
        log_line(f"Inicio. Repo={repo} rama={args.branch}")
        resume = state.data.get("last_status") == "failed_merge_prepared"
        error = preflight(runner, args.branch, allow_prepared_merge=resume)
        if resume and error is None and merge_prepared(runner):
            log_line("Modo continuación: hay una fusión preparada por terminar.")
        else:
            resume = False
        if error:
            state.save(last_status="failed_preflight")
            notify(msg_failed(error))
            return EXIT_FAILED

        try:
            from_sha, to_sha, commits = upstream_delta(runner, args.branch)
        except Exception as exc:  # fetch/refs: nada que fusionar hoy
            state.save(last_status="failed_fetch")
            notify(msg_failed(f"No pude obtener el upstream: {exc}"))
            return EXIT_FAILED

        log_line(
            f"Upstream {from_sha[:12]}..{to_sha[:12]}: {len(commits)} commits nuevos."
        )
        if not commits or contains_upstream(runner, to_sha):
            state.save(last_upstream_sha=to_sha, last_status="no_news")
            notify(msg_no_news(args.branch, to_sha))
            return EXIT_OK

        findings = scan_upstream_diff(runner, from_sha, to_sha)
        if findings:
            state.save(last_status="blocked_injection")
            log_line(f"Escaneo anti-inyección: {len(findings)} hallazgos. Detengo.")
            notify(msg_injection(findings, from_sha, to_sha))
            return EXIT_CONFLICT

        if args.check_only:
            state.save(last_status="check_only")
            notify(
                "Dograh sync diario (check-only): hay "
                f"{len(commits)} commits nuevos del upstream "
                f"({from_sha[:7]}..{to_sha[:7]}). No se invocó a Muse."
            )
            return EXIT_OK

        pre_head = runner.git_out("rev-parse", "HEAD")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_file = sdir / "logs" / f"muse-{stamp}.log"
        try:
            result = run_muse(
                runner,
                target_branch=args.branch,
                from_sha=from_sha,
                to_sha=to_sha,
                commits=commits,
                timeout_seconds=args.timeout,
                log_file=log_file,
                resume=resume,
            )
        except subprocess.TimeoutExpired:
            state.save(last_status="failed_timeout")
            notify(
                msg_failed(
                    f"Muse superó el timeout de {args.timeout}s. Log: {log_file}"
                )
            )
            return EXIT_FAILED
        except Exception as exc:
            state.save(last_status="failed_muse_run")
            notify(msg_failed(f"La sesión de Muse falló: {exc}"))
            return EXIT_FAILED

        log_file.with_suffix(".json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        status = result.get("status")
        log_line(f"Muse respondió status={status} pushed={result.get('pushed')}")

        if status == "conflict_needs_decision":
            git_dir = Path(runner.git_out("rev-parse", "--absolute-git-dir"))
            if (git_dir / "MERGE_HEAD").exists():
                runner.git("merge", "--abort", check=False)
            moved = runner.git_out("rev-parse", "HEAD") != pre_head
            state.save(last_status="conflict")
            text = msg_conflict(result)
            if moved:
                text += (
                    "\n\nAVISO: Muse creó commits locales pese a reportar conflicto."
                )
            notify(text)
            return EXIT_CONFLICT

        if status != "merged":
            prepared = merge_prepared(runner)
            state.save(
                last_status="failed_merge_prepared" if prepared else "failed_reported"
            )
            detail = f"Muse reportó estado '{status}': {result.get('summary_es', '')}"
            if prepared:
                detail += (
                    "\nLa fusión quedó preparada en el árbol (sin conflictos "
                    "pendientes): la corrida de mañana la continúa y la "
                    "verifica en modo continuación."
                )
            notify(msg_failed(detail))
            return EXIT_FAILED

        errors = verify_after_muse(
            runner, pre_head=pre_head, upstream_to=to_sha, result=result
        )
        if errors:
            state.save(last_status="failed_verify")
            detail = "Verificación posterior a Muse falló:\n- " + "\n- ".join(errors)
            if result.get("pushed"):
                detail += (
                    "\n(Atención: Muse ya había hecho push antes de esta verificación.)"
                )
            notify(msg_failed(detail))
            return EXIT_FAILED

        do_push = not args.no_push
        if do_push and not result.get("pushed"):
            try:
                push_branch(runner, args.branch)
                result["pushed"] = True
            except Exception as exc:
                state.save(last_status="failed_push")
                notify(
                    msg_failed(f"La fusión local está bien, pero el push falló: {exc}")
                )
                return EXIT_FAILED

        state.save(
            last_upstream_sha=to_sha,
            last_status="merged",
            last_merge_commit=result.get("merge_commit") or "",
        )
        notify(msg_merged(result, args.branch, do_push))
        return EXIT_OK
    except Exception as exc:  # Última red: cualquier sorpresa se reporta.
        log_line(f"Error inesperado del orquestador: {exc!r}")
        try:
            notify(msg_failed(f"Error inesperado del orquestador: {exc}"))
        except Exception:
            pass
        return EXIT_FAILED
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
