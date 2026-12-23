#!/usr/bin/env python3
"""Agente auditor de codigo e seguranca para artigos e calculadoras gerados.

Executa verificacoes deterministicas (HTML, JSON-LD, XML, sintaxe JS, links/assets
locais e padroes de seguranca/XSS) e, quando GEMINI_API_KEY esta disponivel, uma
revisao por IA nos arquivos recem-gerados antes do git commit/push.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_seo import ROOT_DIR, call_gemini_json, pick_text_models

ALLOWED_EXTERNAL_HOSTS = {
    "www.googletagmanager.com",
    "googletagmanager.com",
    "www.google-analytics.com",
    "google-analytics.com",
    "pagead2.googlesyndication.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "cdn.jsdelivr.net",
    "static.cloudflareinsights.com",
}

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


class BasicHTMLStructureParser(HTMLParser):
    """Valida balanceamento basico de tags e extrai scripts/links/assets."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.structure_errors: list[str] = []
        self.scripts: list[dict[str, Any]] = []
        self.iframes: list[dict[str, str]] = []
        self.local_refs: list[str] = []
        self.inline_handlers: list[tuple[str, str]] = []
        self.js_urls: list[str] = []
        self.has_h1 = False
        self.has_title = False
        self.has_meta_desc = False
        self._in_script = False
        self._current_script_attrs: dict[str, str] = {}
        self._current_script_chunks: list[str] = []
        self._in_title = False
        self._title_chunks: list[str] = []
        self._inside_article_or_main = False
        self._container_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l in ("article", "main"):
            self._inside_article_or_main = True
            self._container_depth += 1

        if tag_l == "h1":
            self.has_h1 = True
        elif tag_l == "title":
            self._in_title = True
            self._title_chunks = []
        elif tag_l == "meta" and attr_map.get("name", "").lower() == "description":
            if attr_map.get("content", "").strip():
                self.has_meta_desc = True

        for k, v in attr_map.items():
            if k.startswith("on"):
                self.inline_handlers.append((tag_l, f"{k}={v[:60]}"))
            if k in ("href", "src", "action"):
                val = v.strip()
                if val.lower().startswith("javascript:"):
                    self.js_urls.append(f"{tag_l} {k}={val[:60]}")
                elif val and not val.startswith(("#", "mailto:", "tel:", "data:")):
                    parsed = urlparse(val)
                    if not parsed.scheme and not val.startswith("//"):
                        self.local_refs.append(val.split("#", 1)[0].split("?", 1)[0])

        if tag_l == "iframe":
            self.iframes.append({"src": attr_map.get("src", "")})

        if tag_l == "script":
            self._in_script = True
            self._current_script_attrs = {
                "type": attr_map.get("type", ""),
                "src": attr_map.get("src", ""),
                "in_body_content": "true" if self._inside_article_or_main else "false",
            }
            self._current_script_chunks = []

        if tag_l not in VOID_TAGS:
            self.stack.append(tag_l)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "title":
            self._in_title = False
            if "".join(self._title_chunks).strip():
                self.has_title = True

        if tag_l == "script" and self._in_script:
            self._in_script = False
            self.scripts.append({
                **self._current_script_attrs,
                "content": "".join(self._current_script_chunks),
            })

        if tag_l in ("article", "main") and self._container_depth > 0:
            self._container_depth -= 1
            if self._container_depth == 0:
                self._inside_article_or_main = False

        if tag_l in VOID_TAGS:
            return
        if tag_l in self.stack:
            while self.stack:
                top = self.stack.pop()
                if top == tag_l:
                    break
        else:
            self.structure_errors.append(f"Tag de fechamento </{tag_l}> sem abertura correspondente")

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._current_script_chunks.append(data)
        if self._in_title:
            self._title_chunks.append(data)


def get_changed_files_from_git() -> list[Path]:
    """Retorna arquivos novos ou modificados no working tree via git status."""
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    paths: list[Path] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        status = line[:2]
        if "D" in status:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        raw_path = raw_path.strip('"')
        candidate = ROOT_DIR / raw_path
        if candidate.is_file():
            paths.append(candidate)
    return paths


def check_js_syntax(js_code: str, label: str) -> list[str]:
    """Valida sintaxe JS usando node --check quando Node.js esta disponivel."""
    node_bin = shutil.which("node")
    if not node_bin or not js_code.strip():
        return []
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tmp:
        tmp.write(js_code)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [node_bin, "--check", str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()[:5]
            return [f"Erro de sintaxe JS em {label}: {' | '.join(err)}"]
        return []
    finally:
        tmp_path.unlink(missing_ok=True)


def audit_html_file(path: Path) -> tuple[list[str], list[str]]:
    """Executa checagens deterministicas de codigo e seguranca em um HTML."""
    errors: list[str] = []
    warnings: list[str] = []
    rel = path.relative_to(ROOT_DIR).as_posix()
    content = path.read_text(encoding="utf-8", errors="replace")

    lowered = content.lower()
    if "<!doctype html>" not in lowered:
        errors.append("Ausencia de <!DOCTYPE html>")
    if "<html" not in lowered or "</html>" not in lowered:
        errors.append("Tag <html> ou </html> ausente")
    if "<head" not in lowered or "</head>" not in lowered:
        errors.append("Tag <head> ou </head> ausente")
    if "<body" not in lowered or "</body>" not in lowered:
        errors.append("Tag <body> ou </body> ausente")

    parser = BasicHTMLStructureParser()
    try:
        parser.feed(content)
        parser.close()
    except Exception as exc:
        errors.append(f"Falha ao parsear HTML: {exc}")
        return errors, warnings

    errors.extend(parser.structure_errors)

    if not parser.has_title:
        errors.append("Tag <title> ausente ou vazia")
    if not parser.has_meta_desc:
        warnings.append("Meta description ausente ou vazia")
    if not parser.has_h1 and path.name != "index.html":
        errors.append("Tag <h1> ausente")

    if parser.js_urls:
        errors.append(f"URL javascript: detectada (risco XSS): {parser.js_urls[0]}")

    is_article = rel.startswith("artigos/") and path.name not in ("index.html", "template-artigo.html")
    is_calculator = rel.startswith("calculadoras/")

    if is_article and parser.inline_handlers:
        errors.append(
            f"Atributo de evento inline proibido em artigo ({parser.inline_handlers[0][0]}: {parser.inline_handlers[0][1]})"
        )

    if is_article:
        if re.search(r"<a\b[^>]*href=[\"'][^\"']*calculadoras/[^\"']*[\"'][^>]*>\s*Calculadora de Obra Online\s*</a>", content, re.IGNORECASE):
            errors.append("Link de calculadora com texto generico 'Calculadora de Obra Online'")
        if "&lt;a " in content or "&lt;/a&gt;" in content:
            errors.append("Tag <a> escapada como texto literal (&lt;a ...&gt;) detectada no artigo")

    for iframe in parser.iframes:
        src = iframe.get("src", "").strip()
        if src:
            host = urlparse(src).netloc.lower()
            if host and host not in ALLOWED_EXTERNAL_HOSTS:
                errors.append(f"Iframe externo nao autorizado: {src}")

    for idx, script in enumerate(parser.scripts, start=1):
        stype = script["type"].strip().lower()
        src = script["src"].strip()
        body = script["content"]

        if src:
            host = urlparse(src).netloc.lower()
            if host and host not in ALLOWED_EXTERNAL_HOSTS:
                errors.append(f"Script externo nao autorizado: {src}")
            continue

        if stype == "application/ld+json":
            try:
                json.loads(body)
            except json.JSONDecodeError as exc:
                errors.append(f"JSON-LD #{idx} invalido: {exc}")
            continue

        if is_article and script["in_body_content"] == "true":
            errors.append(f"Script inline #{idx} inesperado dentro de <article>/<main>")

        if re.search(r"\b(eval|Function)\s*\(", body) or "document.write(" in body:
            errors.append(f"Uso inseguro de eval/Function/document.write no script #{idx}")

        errors.extend(check_js_syntax(body, f"{rel} (script #{idx})"))

    if is_calculator and not any(
        s["content"].strip() and s["type"].strip().lower() != "application/ld+json"
        for s in parser.scripts
    ):
        warnings.append("Calculadora sem <script> inline de calculo detectado")

    for ref in parser.local_refs:
        if not ref:
            continue
        if ref.startswith("/"):
            target = (ROOT_DIR / ref.lstrip("/")).resolve()
        else:
            target = (path.parent / ref).resolve()

        exists = target.exists()
        if not exists and not target.suffix:
            exists = target.with_suffix(".html").exists() or (target / "index.html").exists()
        if not exists:
            errors.append(f"Referencia local quebrada: {ref}")

    return errors, warnings


def audit_xml_file(path: Path) -> list[str]:
    try:
        ET.parse(path)
        return []
    except ET.ParseError as exc:
        return [f"XML malformado em {path.name}: {exc}"]


def audit_json_file(path: Path) -> list[str]:
    try:
        json.loads(path.read_text(encoding="utf-8"))
        return []
    except json.JSONDecodeError as exc:
        return [f"JSON invalido em {path.name}: {exc}"]


def run_ai_review(path: Path, api_key: str, models: list[str]) -> tuple[list[str], list[str], str]:
    """Envia o arquivo recem-gerado para revisao de codigo e seguranca via Gemini."""
    rel = path.relative_to(ROOT_DIR).as_posix()
    content = path.read_text(encoding="utf-8", errors="replace")
    if len(content) > 45000:
        content = content[:45000] + "\n<!-- [TRUNCADO PARA AUDITORIA] -->"

    prompt = f"""Você é um engenheiro sênior de AppSec (segurança de aplicações) e Frontend revisando um arquivo HTML recém-gerado automaticamente para o site Calculadora de Obra Online.

Arquivo: {rel}

Analise o código abaixo procurando EXCLUSIVAMENTE problemas reais e objetivos:
1. Erros de programação/sintaxe: HTML quebrado, tags críticas não fechadas, JSON-LD inválido, erros de lógica/cálculo JavaScript (ex.: divisão por zero sem guarda, NaN não tratado, IDs do DOM referenciados no JS que não existem no HTML).
2. Vulnerabilidades de segurança: XSS (ex.: inserção de input do usuário via innerHTML sem sanitização), eval(), new Function(), document.write(), URLs javascript:, scripts ou iframes externos maliciosos.
   NOTA: Google Tag Manager (GTM-WHNX7TFL), JSON-LD (application/ld+json), `../js/script.js` e `onclick="calcular()"` em calculadoras são padrões legítimos do site — NÃO marque isso como erro.

Responda em JSON estrito no formato:
{{
  "approved": true,
  "critical_issues": [],
  "warnings": [],
  "summary": "Resumo curto da revisao em PT-BR"
}}

Regras:
- Só defina "approved": false e preencha "critical_issues" se houver erro real de programação, cálculo quebrado ou falha concreta de segurança.
- Coloque melhorias menores em "warnings".

Código do arquivo:
```html
{content}
```"""

    result = call_gemini_json(api_key, prompt, models, temperature=0.1)
    approved = bool(result.get("approved", True))
    critical = [str(x) for x in (result.get("critical_issues") or []) if str(x).strip()]
    warnings = [str(x) for x in (result.get("warnings") or []) if str(x).strip()]
    summary = str(result.get("summary") or "").strip()

    if not approved and not critical:
        critical.append("Reprovado pela revisao de IA sem detalhe especifico.")
    return critical, warnings, summary


def collect_targets(args: argparse.Namespace) -> list[Path]:
    if args.files:
        return [Path(f).resolve() for f in args.files if Path(f).is_file()]
    if args.all:
        targets: list[Path] = []
        for folder in ("artigos", "calculadoras"):
            d = ROOT_DIR / folder
            if d.is_dir():
                targets.extend(sorted(d.glob("*.html")))
        return [p for p in targets if p.name not in ("index.html", "template-artigo.html")]
    return get_changed_files_from_git()


def main() -> int:
    parser = argparse.ArgumentParser(description="Auditoria de codigo e seguranca para arquivos gerados.")
    parser.add_argument("--files", nargs="*", help="Lista explicita de arquivos para auditar.")
    parser.add_argument("--all", action="store_true", help="Audita todos os artigos e calculadoras existentes.")
    parser.add_argument("--no-ai", action="store_true", help="Executa apenas validacoes deterministicas.")
    parser.add_argument("--require-ai", action="store_true", help="Falha se GEMINI_API_KEY nao estiver configurada.")
    args = parser.parse_args()

    targets = collect_targets(args)
    if not targets:
        print("[audit] Nenhum arquivo novo ou modificado detectado para auditar.")
        return 0

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if args.require_ai and not api_key and not args.no_ai:
        print("[audit] ERRO: GEMINI_API_KEY nao configurada com --require-ai ativo.")
        return 1

    models: list[str] = []
    if api_key and not args.no_ai:
        models = pick_text_models(api_key)

    total_errors = 0
    for path in targets:
        rel = path.relative_to(ROOT_DIR).as_posix() if path.is_relative_to(ROOT_DIR) else str(path)
        suffix = path.suffix.lower()

        if suffix == ".html":
            errs, warns = audit_html_file(path)
            is_generated_page = (
                (rel.startswith("artigos/") or rel.startswith("calculadoras/"))
                and path.name not in ("index.html", "template-artigo.html")
            )
            if is_generated_page and api_key and not args.no_ai and not errs:
                try:
                    ai_errs, ai_warns, summary = run_ai_review(path, api_key, models)
                    errs.extend(f"[IA] {e}" for e in ai_errs)
                    warns.extend(f"[IA] {w}" for w in ai_warns)
                    if summary:
                        print(f"[audit] {rel} -> IA: {summary}")
                except Exception as exc:
                    warns.append(f"Revisao por IA indisponivel ({exc}); validacao deterministica mantida.")
        elif suffix == ".xml":
            errs, warns = audit_xml_file(path), []
        elif suffix == ".json":
            errs, warns = audit_json_file(path), []
        elif suffix == ".js":
            errs, warns = check_js_syntax(path.read_text(encoding="utf-8", errors="replace"), rel), []
        else:
            continue

        for w in warns:
            print(f"[audit][WARN] {rel}: {w}")
        for e in errs:
            print(f"[audit][ERRO] {rel}: {e}")
        total_errors += len(errs)

    if total_errors > 0:
        print(f"[audit] REPROVADO: {total_errors} erro(s) critico(s) encontrado(s). Publicacao bloqueada.")
        return 1

    print(f"[audit] APROVADO: {len(targets)} arquivo(s) verificado(s) sem erros criticos.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
