from __future__ import annotations
"""Local loopback authentication, NTFS owner-only token lifecycle, and role propagation (F40/F41)."""

import contextvars
import getpass
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path
from starlette.responses import JSONResponse


# Context variables propagated from ASGI auth layer to tool dispatch layer
AUTH_ROLE_CTX: contextvars.ContextVar[str] = contextvars.ContextVar("flying_rag_auth_role", default="read")
SERVICE_MUTATIONS_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar("flying_rag_mutations_allowed", default=False)
PERSISTENT_MODE_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar("flying_rag_persistent_mode", default=False)


def current_user_principal() -> str:
    dom = os.environ.get("USERDOMAIN", "").strip()
    usr = os.environ.get("USERNAME", "").strip()
    if dom and usr:
        return f"{dom}\\{usr}"
    if usr:
        return usr
    try:
        who = subprocess.check_output(["whoami"], text=True, stderr=subprocess.DEVNULL).strip()
        if who:
            return who
    except Exception:
        pass
    return getpass.getuser()


def enforce_owner_only_acl(path: Path) -> None:
    """Apply restrictive Windows NTFS ACL granting only current owner (R,W)."""
    principal = current_user_principal()
    if not principal:
        raise RuntimeError("Cannot determine current Windows user principal for NTFS ACL.")
    proc = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(R,W)"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"icacls failed for {path}: {(proc.stderr or proc.stdout).strip()}")


def verify_owner_only_acl(path: Path) -> dict:
    """Inspect NTFS ACL via icacls and confirm no broad principals have access."""
    principal = current_user_principal()
    proc = subprocess.run(
        ["icacls", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or proc.stderr or "").strip()
    forbidden = ("everyone", "builtin\\users", "authenticated users", "nt authority\\interactive")
    has_forbidden = any(f in out.casefold() for f in forbidden)
    has_owner = bool(principal and principal.casefold() in out.casefold())
    return {
        "rc": proc.returncode,
        "owner_present": has_owner,
        "no_broad_principals": not has_forbidden,
        "ok": proc.returncode == 0 and has_owner and not has_forbidden,
        "lines": [ln.strip() for ln in out.splitlines() if ln.strip()][:6],
    }


def write_token_file_atomic(token_file: Path, *, port: int, read_token: str, admin_token: str | None = None) -> None:
    """Write token file atomically in UTF-8 without BOM and enforce owner-only NTFS ACL."""
    token_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = token_file.with_name(f".{token_file.name}.{os.getpid()}.tmp")
    payload = {"port": int(port), "token": read_token}
    if admin_token:
        payload["admin_token"] = admin_token
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        enforce_owner_only_acl(tmp_path)
        os.replace(str(tmp_path), str(token_file))
        enforce_owner_only_acl(token_file)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def read_token_file(token_file: Path) -> dict:
    """Read token JSON cleanly, handling UTF-8 with or without BOM."""
    raw = token_file.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    if not isinstance(data, dict) or not str(data.get("token", "")).strip():
        raise ValueError(f"Invalid or empty token file: {token_file}")
    return {
        "port": data.get("port"),
        "token": str(data["token"]).strip(),
        "admin_token": str(data["admin_token"]).strip() if data.get("admin_token") else None,
    }


def load_or_create_canonical_tokens(token_file: Path | None, *, port: int, explicit_token: str | None = None, explicit_admin: str | None = None) -> tuple[str, str | None, str]:
    """Single canonical credential source: read existing token_file if present; otherwise create atomically."""
    if explicit_token:
        tok = explicit_token.strip()
        if token_file and not token_file.exists():
            write_token_file_atomic(token_file, port=port, read_token=tok, admin_token=explicit_admin)
        return tok, explicit_admin, "explicit_env"

    if token_file and token_file.exists():
        data = read_token_file(token_file)
        return data["token"], data.get("admin_token") or explicit_admin, "canonical_file"

    tok = secrets.token_urlsafe(32)
    if token_file:
        write_token_file_atomic(token_file, port=port, read_token=tok, admin_token=explicit_admin)
        return tok, explicit_admin, "created_atomic"
    return tok, explicit_admin, "ephemeral_memory"


class BearerAndPolicyASGI:
    """Enforces local bearer token, browser-header blocks, role context propagation, and HTTP 401/403."""

    def __init__(self, app_asgi, *, read_token: str, admin_token: str | None, state_fn, allow_mutations: bool = False) -> None:
        self.app_asgi = app_asgi
        self.read_token = read_token
        self.admin_token = admin_token
        self.state_fn = state_fn
        self.allow_mutations = bool(allow_mutations)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app_asgi(scope, receive, send)
            return

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        if any(k in headers for k in ("sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest")):
            resp = JSONResponse({"error": "forbidden_browser_context"}, status_code=403)
            await resp(scope, receive, send)
            return

        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            resp = JSONResponse(
                {"error": "missing_bearer_token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        # Compare bytes: compare_digest refuses str with non-ASCII characters,
        # and a header decoded as latin-1 can carry them. That was a 500
        # instead of a 401.
        tok = auth[7:].strip().encode("latin-1", "replace")
        is_admin = bool(self.admin_token
                        and hmac.compare_digest(tok, self.admin_token.encode("utf-8")))
        is_read = hmac.compare_digest(tok, self.read_token.encode("utf-8"))
        if not (is_read or is_admin):
            resp = JSONResponse(
                {"error": "invalid_bearer_token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        role = "admin" if is_admin else "read"
        scope["m5_role"] = role

        path = scope.get("path", "")
        if path == "/health":
            st = self.state_fn()
            code = 503 if st.get("status") == "stopping" else 200
            resp = JSONResponse(st, status_code=code)
            await resp(scope, receive, send)
            return

        t_role = AUTH_ROLE_CTX.set(role)
        t_mut = SERVICE_MUTATIONS_CTX.set(self.allow_mutations)
        t_pers = PERSISTENT_MODE_CTX.set(True)
        try:
            await self.app_asgi(scope, receive, send)
        finally:
            AUTH_ROLE_CTX.reset(t_role)
            SERVICE_MUTATIONS_CTX.reset(t_mut)
            PERSISTENT_MODE_CTX.reset(t_pers)
