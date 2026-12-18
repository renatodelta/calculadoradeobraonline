"""Check Amazon affiliate links across all HTML files in the repository."""

from __future__ import annotations

import argparse
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

AFFILIATE_DOMAINS = ("link.amazon", "amzn.to", "amazon.com.br")
IGNORED_FILES = {Path("artigos/template-artigo.html")}
HREF_PATTERN = re.compile(r'href=["\'](https?://[^"\']+)["\']', re.IGNORECASE)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def is_affiliate_url(url: str) -> bool:
    lowered = url.lower()
    return any(domain in lowered for domain in AFFILIATE_DOMAINS)


def collect_links(root: Path) -> dict[str, list[str]]:
    url_sources: dict[str, list[str]] = defaultdict(list)
    for html_file in sorted(root.rglob("*.html")):
        rel = html_file.relative_to(root)
        if rel in IGNORED_FILES:
            continue
        content = html_file.read_text(encoding="utf-8", errors="ignore")
        for match in HREF_PATTERN.finditer(content):
            url = match.group(1).strip()
            if is_affiliate_url(url) and "[" not in url:
                rel_str = rel.as_posix()
                if rel_str not in url_sources[url]:
                    url_sources[url].append(rel_str)
    return dict(url_sources)


def check_url(url: str, expected_tag: str = "", timeout: int = 15) -> tuple[str, int | None, str, str]:
    """Return (status_label, http_code, final_url, detail)."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    }

    for method in ("GET",):
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = resp.getcode()
                final_url = resp.geturl()
                if 200 <= code < 400:
                    if expected_tag and "amazon." in final_url.lower():
                        params = urllib.parse.parse_qs(urllib.parse.urlparse(final_url).query)
                        actual_tags = params.get("tag", [])
                        if expected_tag not in actual_tags:
                            found = ", ".join(actual_tags) if actual_tags else "ausente"
                            return ("BROKEN", code, final_url, f"Tag incorreta ({found}, esperado {expected_tag})")
                    return ("OK", code, final_url, "")
                return ("BROKEN", code, final_url, f"HTTP {code}")
        except urllib.error.HTTPError as exc:
            code = exc.code
            final_url = exc.geturl()
            # Amazon datacenter IPs often receive 503/403 anti-bot challenges after redirect
            if code in (403, 503) and "amazon." in final_url.lower():
                return ("WARN", code, final_url, f"Anti-bot Amazon (HTTP {code})")
            return ("BROKEN", code, final_url, f"HTTP {code}")
        except Exception as exc:  # noqa: BLE001
            return ("BROKEN", None, url, str(exc))

    return ("BROKEN", None, url, "Request failed")


def main() -> int:
    parser = argparse.ArgumentParser(description="Check affiliate links in HTML files.")
    parser.add_argument("--root", default=".", help="Repository root directory")
    parser.add_argument("--report", default="", help="Optional Markdown report output path")
    parser.add_argument("--expected-tag", default="", help="Expected Amazon Associates tag in final URL")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    url_sources = collect_links(root)

    if not url_sources:
        print("Nenhum link de afiliado encontrado.")
        return 0

    ok_items = []
    warn_items = []
    broken_items = []

    for url, files in url_sources.items():
        status, code, final_url, detail = check_url(url, expected_tag=args.expected_tag)
        entry = (url, code, final_url, detail, files)
        if status == "OK":
            ok_items.append(entry)
        elif status == "WARN":
            warn_items.append(entry)
        else:
            broken_items.append(entry)
        print(f"[{status}] {url} (HTTP {code}) -> {final_url} | Arquivos: {', '.join(files)}")

    lines = [
        "## Relatório semanal de links de afiliado",
        "",
        f"- **Total verificado:** {len(url_sources)}",
        f"- **OK:** {len(ok_items)}",
        f"- **Avisos (anti-bot Amazon):** {len(warn_items)}",
        f"- **Quebrados:** {len(broken_items)}",
        "",
    ]

    if broken_items:
        lines.append("### Links com erro")
        for url, code, final_url, detail, files in broken_items:
            lines.append(f"- `{url}` — {detail} (em: {', '.join(f'`{f}`' for f in files)})")
        lines.append("")

    if warn_items:
        lines.append("### Avisos (possível bloqueio anti-bot na nuvem)")
        for url, code, final_url, detail, files in warn_items:
            lines.append(f"- `{url}` — {detail} -> `{final_url}` (em: {', '.join(f'`{f}`' for f in files)})")
        lines.append("")

    report_text = "\n".join(lines)

    if args.report:
        Path(args.report).write_text(report_text, encoding="utf-8")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(report_text + "\n")

    return 1 if broken_items else 0


if __name__ == "__main__":
    sys.exit(main())
