"""Shows that this installation is complete. Works offline, in a temporary folder: nothing of the user is read or changed."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

TEXT = "REQ-1: The role reviewer must exist."
REQUIRED, OPTIONAL = "required", "optional"


def run() -> list[tuple[str, str, bool, str]]:
    """(part, required or optional, works, what was seen)."""
    out: list[tuple[str, str, bool, str]] = []

    def part(name: str, need: str, work) -> None:
        try:
            out.append((name, need, True, work()))
        except Exception as exc:                            # a missing module can fail in any way; the text says how
            out.append((name, need, False, f"{type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"))
    from ..app import build_context
    from ..infra.vault import MemoryBackend
    with tempfile.TemporaryDirectory(prefix="pavs-check-", ignore_cleanup_errors=True) as tmp:
        d = Path(tmp)
        ctx = build_context(db_path=d / "check.sqlite3", vault_backend=MemoryBackend(), log_to_file=False)
        try:
            part("Release data", REQUIRED, lambda: f"{len(ctx.registry.defs)} capabilities known")
            part("Script rules", REQUIRED, lambda: _rules(ctx, d))
            for kind, write in (("Excel", _xlsx), ("Word", _docx), ("PDF", _pdf)):
                part(f"{kind} files", REQUIRED, lambda k=kind, w=write: _read_back(ctx, w(d / k)))
            part("Agent workflow", REQUIRED, lambda: _workflow(ctx))
        finally:
            ctx.close()
    part("Windows credential store", REQUIRED, _keyring)
    part("Claude SDK", OPTIONAL, _claude)
    part("Browser control (Playwright)", OPTIONAL, _playwright)
    return out


def _rules(ctx, d: Path) -> str:
    folder = d / "scripts"
    folder.mkdir()
    (folder / "a.js").write_text("var x = 1;\n", encoding="utf-8")
    return f"{len(ctx.testing.analyze_local_scripts(str(folder)).results)} result(s) for a sample script"


def _xlsx(p: Path) -> Path:
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.append(["ID", "Requirement"])
    wb.active.append(TEXT.split(": "))
    wb.save(p := p.with_suffix(".xlsx"))
    return p


def _docx(p: Path) -> Path:
    from docx import Document
    doc = Document()
    doc.add_paragraph(TEXT)
    doc.save(str(p := p.with_suffix(".docx")))
    return p


def _pdf(p: Path) -> Path:
    from reportlab.pdfgen.canvas import Canvas
    c = Canvas(str(p := p.with_suffix(".pdf")))
    c.drawString(72, 720, TEXT)
    c.save()
    return p


def _read_back(ctx, p: Path) -> str:
    run = ctx.agents.create(path=str(p))
    found = [r.text for r in ctx.agents.plan(run).requirements]
    if not any("role reviewer must exist" in t for t in found):
        raise ValueError(f"the sample requirement was not read back: {found}")
    return "written and read back"


def _workflow(ctx) -> str:
    run = ctx.agents.prepare(ctx.agents.create(text=TEXT).id)
    n = len(ctx.agents.plan(run).cases)
    if not n:
        raise ValueError("no check was proposed for the sample requirement")
    return f"{n} check(s) proposed for a sample requirement, nothing executed"


def _keyring() -> str:
    import keyring
    k = keyring.get_keyring()
    if k.priority <= 0:
        raise RuntimeError("no usable credential store")
    return type(k).__module__


def _claude() -> str:
    """One question and answer inside this process: no key, no network."""
    import anthropic
    import httpx2 as httpx                                 # the HTTP package this SDK brings along

    from ..domain.agents import LlmProviderConfig, ProviderType
    from ..llm.anthropic_client import AnthropicClient
    from ..llm.base import LlmRequest, Message
    reply = {"id": "m", "type": "message", "role": "assistant", "model": "sample", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
             "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
    cfg = LlmProviderConfig(name="check", type=ProviderType.ANTHROPIC, base_url="https://check.invalid", model="sample")
    c = AnthropicClient(cfg, "not-a-key", httpx.MockTransport(lambda _r: httpx.Response(200, json=reply)))
    try:
        if c.complete(LlmRequest(system="s", messages=(Message("user", "t"),))).text != "ok":
            raise ValueError("the sample answer was not read")
    finally:
        c.close()
    return f"version {anthropic.__version__}, sample answer read without a network"


def _playwright() -> str:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:                           # starts its helper program, no browser
        return f"ready ({pw.chromium.name}); uses the installed Edge or Chrome"


def text(rows: list[tuple[str, str, bool, str]]) -> str:
    packaged = "packaged program" if getattr(sys, "frozen", False) else "source installation"
    lines = [f"Self-check of this {packaged} (offline)"]
    lines += [f"  {'OK' if ok else 'MISSING' if need == REQUIRED else 'not available'}  {name}: {seen}" for name, need, ok, seen in rows]
    return "\n".join(lines)
