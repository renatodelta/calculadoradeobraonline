#!/usr/bin/env python3
"""Gera e publica automaticamente 1 nova calculadora a cada 2 semanas.

Executa via GitHub Actions (cron semanal com trava de >= 13 dias desde a ultima
calculadora automatica, ou FORCE_RUN=true via workflow_dispatch).
Gera calculadoras/<slug>.html, valida a sintaxe JS, adiciona o card em index.html,
atualiza sitemap.xml e data/calculadoras_history.json.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_seo import (
    BASE_URL,
    BRT,
    ROOT_DIR,
    call_gemini_json,
    discover_calculators,
    pick_text_models,
    slugify,
    strip_html,
    update_sitemap,
)

CALC_DIR = ROOT_DIR / "calculadoras"
ARTIGOS_DIR = ROOT_DIR / "artigos"
INDEX_PATH = ROOT_DIR / "index.html"
HISTORY_PATH = ROOT_DIR / "data" / "calculadoras_history.json"

MIN_DAYS_BETWEEN_RUNS = 13

CALCULATOR_BACKLOG = [
    "Calculadora de Tinta por m²: quantidade de litros e galões por demão",
    "Calculadora de Contrapiso: cimento, areia e espessura em m²",
    "Calculadora de Telhado e Telhas: quantidade de telhas cerâmicas ou fibrocimento por m²",
    "Calculadora de Rejunte por m²: consumo em kg conforme tamanho do piso e junta",
    "Calculadora de Impermeabilizante: quantidade de manta líquida ou argamassa polimérica",
    "Calculadora de Forro de Drywall / Gesso: chapas, perfis e parafusos por m²",
    "Calculadora de Rodapé: metros lineares, barras e margem de perda",
    "Calculadora de Ferragem / Aço CA-50: peso estimado em kg para vigas, pilares e lajes",
    "Calculadora de Escada de Concreto: número de degraus (Fórmula de Blondel) e volume de concreto",
    "Calculadora de Muro de Alvenaria: blocos, cimento, areia e colunas",
    "Calculadora de Laje Pré-Moldada: vigotas, lajotas/EPS e volume de concreto de capa",
    "Calculadora de Caixa d'Água Residencial: capacidade ideal em litros por número de moradores",
    "Calculadora de Calçada de Concreto: volume, cimento, areia e brita por comprimento e largura",
    "Calculadora de Bloco Estrutural: quantidade de blocos por m² com desconto de aberturas",
]


def discover_articles() -> list[dict[str, str]]:
    articles: list[dict[str, str]] = []
    for path in sorted(ARTIGOS_DIR.glob("*.html")):
        if path.name in ("index.html", "template-artigo.html"):
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        h1_match = re.search(r"<h1[^>]*>(.*?)</h1>", content, re.DOTALL | re.IGNORECASE)
        title = html.unescape(strip_html(h1_match.group(1))).strip() if h1_match else path.stem
        articles.append({"slug": path.stem, "title": title})
    return articles


def load_history(existing_calcs: list[dict[str, str]]) -> list[dict[str, Any]]:
    if HISTORY_PATH.exists():
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                known = {item.get("slug") for item in data}
                for calc in existing_calcs:
                    if calc["slug"] not in known:
                        data.append({
                            "slug": calc["slug"],
                            "name": calc["name"],
                            "auto_generated": False,
                            "published_at": "2026-03-26",
                        })
                return data
        except Exception:
            pass

    return [
        {
            "slug": calc["slug"],
            "name": calc["name"],
            "auto_generated": False,
            "published_at": "2026-03-26",
        }
        for calc in existing_calcs
    ]


def save_history(history: list[dict[str, Any]]) -> None:
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(
        json.dumps(history, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def should_skip_cadence(history: list[dict[str, Any]], now_brt: datetime) -> bool:
    if os.getenv("FORCE_RUN", "").strip().lower() == "true":
        return False
    auto_dates: list[datetime] = []
    for item in history:
        if item.get("auto_generated") and item.get("published_at"):
            try:
                dt = datetime.strptime(item["published_at"], "%Y-%m-%d").replace(tzinfo=BRT)
                auto_dates.append(dt)
            except ValueError:
                pass
    if not auto_dates:
        return False
    last_dt = max(auto_dates)
    days_elapsed = (now_brt.date() - last_dt.date()).days
    if days_elapsed < MIN_DAYS_BETWEEN_RUNS:
        print(f"[skip] Última calculadora automática foi publicada há {days_elapsed} dias (mínimo: {MIN_DAYS_BETWEEN_RUNS} dias).")
        return True
    return False


def validate_js_syntax(js_code: str) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        print("[warn] Node.js não encontrado; pulando validação `node --check`.")
        return
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tmp:
        tmp.write(js_code)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run([node_bin, "--check", str(tmp_path)], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(f"Erro de sintaxe JS gerado pelo modelo:\n{proc.stderr}")
        print("[ok] Sintaxe JavaScript validada com `node --check`.")
    finally:
        tmp_path.unlink(missing_ok=True)


def build_prompt(
    existing_calcs: list[dict[str, str]],
    candidate_ideas: list[str],
    existing_articles: list[dict[str, str]],
) -> str:
    calcs_str = "\n".join(f"- {c['slug']}: {c['name']}" for c in existing_calcs)
    ideas_str = "\n".join(f"- {idea}" for idea in candidate_ideas[:10])
    articles_str = "\n".join(f"- {a['slug']}: {a['title']}" for a in existing_articles[:12])

    return f"""Você é engenheiro civil e desenvolvedor front-end do portal Calculadora de Obra Online (https://calculadoradeobraonline.com.br/).

TAREFA:
Crie uma NOVA calculadora de construção civil em Português do Brasil, 100% funcional, útil e com alto potencial de busca no Google.

CALCULADORAS JÁ EXISTENTES (PROIBIDO duplicar):
{calcs_str}

SUGESTÕES DE NOVAS CALCULADORAS (escolha uma ainda não existente, ou proponha outra de alta demanda na construção civil brasileira):
{ideas_str}

ARTIGOS DISPONÍVEIS PARA LINKAGEM INTERNA:
{articles_str}

REGRAS TÉCNICAS OBRIGATÓRIAS:
1. Os parâmetros de engenharia e fórmulas devem refletir práticas reais da construção civil brasileira (ABNT/SINAPI/médias de mercado).
2. Cada campo em `fields` deve ter um `id` simples em minúsculas (ex: `area`, `demaos`, `rendimento`, `perda`).
3. Em `compute_js_body`, escreva APENAS o corpo interno da função JavaScript `function calcular() {{ ... }}` (sem a linha `function calcular() {{` e sem a chave final `}}`).
   - Leia os inputs via `document.getElementById('...')`.
   - Valide entradas inválidas e exiba mensagem amigável em `document.getElementById('resultado').innerHTML` caso falte algum valor obrigatório.
   - Quando válido, preencha `document.getElementById('resultado').innerHTML` usando `<h3>Resultado:</h3>` seguido de parágrafos `<p>...</p>` com `<strong>` e uma dica prática com `💡`.
   - Use apenas JavaScript puro (ES6+), sem dependências externas.
4. Em `svg_inner_paths`, forneça apenas os elementos internos de um ícone SVG minimalista (`viewBox="0 0 24 24" fill="none"`), como `<rect ...></rect><path ...></path>`.
5. Retorne APENAS um JSON válido com esta estrutura exata:
{{
  "slug": "slug-curto-sem-acentos",
  "meta_title": "Calculadora de ... Online | Calculadora de Obra",
  "meta_description": "Descrição SEO entre 135 e 160 caracteres.",
  "h1": "Calculadora de ...",
  "hero_subtitle": "Frase curta explicando o que a calculadora estima.",
  "card_title": "Título curto do card (2-4 palavras)",
  "card_description": "Descrição curta de 1 frase para o card da home.",
  "svg_inner_paths": "<rect x=\"3\" y=\"3\" width=\"18\" height=\"18\" rx=\"2\"></rect><path d=\"M3 9h18\"></path>",
  "form_title": "Calcule os materiais",
  "button_text": "Calcular ...",
  "fields": [
    {{
      "id": "area",
      "label": "Área total (m²):",
      "type": "number",
      "placeholder": "Ex: 40",
      "default": "",
      "min": "0.1",
      "step": "0.1"
    }},
    {{
      "id": "tipo",
      "label": "Tipo / Padrão:",
      "type": "select",
      "options": [
        {{"value": "1", "label": "Opção 1"}},
        {{"value": "2", "label": "Opção 2"}}
      ]
    }}
  ],
  "compute_js_body": "const area = parseFloat(document.getElementById('area').value) || 0; ...",
  "how_it_works": "Parágrafo claro explicando a lógica do cálculo.",
  "formulas": [
    "<strong>Fórmula 1:</strong> explicação",
    "<strong>Fórmula 2:</strong> explicação"
  ],
  "practical_example": "Exemplo numérico completo passo a passo.",
  "tips": [
    "Dica prática 1 para economizar na obra.",
    "Dica prática 2.",
    "Dica prática 3."
  ],
  "faqs": [
    {{"question": "Pergunta 1?", "answer": "Resposta objetiva."}},
    {{"question": "Pergunta 2?", "answer": "Resposta objetiva."}},
    {{"question": "Pergunta 3?", "answer": "Resposta objetiva."}}
  ],
  "related_article_slugs": ["slug-de-artigo-existente-se-houver"]
}}"""


def render_field_html(field: dict[str, Any]) -> str:
    fid = html.escape(field["id"])
    label = html.escape(field["label"])
    ftype = field.get("type", "number")
    if ftype == "select":
        opts = "\n".join(
            f'                <option value="{html.escape(str(o["value"]))}">{html.escape(str(o["label"]))}</option>'
            for o in field.get("options", [])
        )
        return (
            '        <div class="form-group">\n'
            f'            <label for="{fid}">{label}</label>\n'
            f'            <select id="{fid}">\n{opts}\n            </select>\n'
            "        </div>"
        )
    placeholder = html.escape(str(field.get("placeholder", "")))
    default_val = html.escape(str(field.get("default", "")))
    min_val = html.escape(str(field.get("min", "0")))
    step_val = html.escape(str(field.get("step", "any")))
    val_attr = f' value="{default_val}"' if default_val else ""
    ph_attr = f' placeholder="{placeholder}"' if placeholder else ""
    return (
        '        <div class="form-group">\n'
        f'            <label for="{fid}">{label}</label>\n'
        f'            <input type="number" id="{fid}" min="{min_val}" step="{step_val}"{ph_attr}{val_attr}>\n'
        "        </div>"
    )


def render_calculator_html(
    calc: dict[str, Any],
    slug: str,
    date_iso: str,
    existing_calcs: list[dict[str, str]],
    existing_articles: list[dict[str, str]],
) -> str:
    canonical_url = f"{BASE_URL}/calculadoras/{slug}"
    published_iso = f"{date_iso}T09:00:00-03:00"

    fields_html = "\n".join(render_field_html(f) for f in calc.get("fields", []))
    formulas_html = "\n".join(f"            <li>{f}</li>" for f in calc.get("formulas", []))
    tips_html = "\n".join(f"            <li>{html.escape(str(t))}</li>" for t in calc.get("tips", []))

    faqs = calc.get("faqs", [])
    faq_html = "\n\n".join(
        f'        <p><strong>• {html.escape(f["question"])}</strong><br>\n        {html.escape(f["answer"])}</p>'
        for f in faqs
    )
    faq_schema_items = [
        {
            "@type": "Question",
            "name": f["question"],
            "acceptedAnswer": {"@type": "Answer", "text": f["answer"]},
        }
        for f in faqs
    ]

    articles_by_slug = {a["slug"]: a for a in existing_articles}
    rel_art_slugs = [s for s in calc.get("related_article_slugs", []) if s in articles_by_slug]
    if not rel_art_slugs:
        rel_art_slugs = [a["slug"] for a in existing_articles[:3]]
    rel_articles_html = "\n".join(
        f'            <li><a href="../artigos/{html.escape(s)}">{html.escape(articles_by_slug[s]["title"])}</a></li>'
        for s in rel_art_slugs[:3]
    )

    rel_calcs_html = "\n".join(
        f'            <li><a href="{html.escape(c["slug"])}">{html.escape(c["name"])}</a>'
        + (f' — {html.escape(c["description"])}' if c.get("description") else "")
        + "</li>"
        for c in existing_calcs[:4]
        if c["slug"] != slug
    )

    webpage_ld = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": calc["meta_title"],
        "url": canonical_url,
        "description": calc["meta_description"],
        "inLanguage": "pt-BR",
        "isPartOf": {
            "@type": "WebSite",
            "name": "Calculadora de Obra Online",
            "url": f"{BASE_URL}/",
        },
    }
    faq_ld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": faq_schema_items,
    }

    js_function = f"function calcular() {{\n{calc['compute_js_body']}\n}}"

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(calc["meta_title"])}</title>
<meta name="description" content="{html.escape(calc["meta_description"])}">
<meta name="author" content="Calculadora de Obra Online">
<meta name="robots" content="index,follow,max-image-preview:large">
<link rel="canonical" href="{canonical_url}">
<meta property="og:type" content="website">
<meta property="og:locale" content="pt_BR">
<meta property="og:site_name" content="Calculadora de Obra Online">
<meta property="og:title" content="{html.escape(calc["meta_title"])}">
<meta property="og:description" content="{html.escape(calc["meta_description"])}">
<meta property="og:url" content="{canonical_url}">
<meta property="article:published_time" content="{published_iso}">
<meta property="article:modified_time" content="{published_iso}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{html.escape(calc["meta_title"])}">
<meta name="twitter:description" content="{html.escape(calc["meta_description"])}">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="shortcut icon" href="/favicon.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&display=swap" rel="stylesheet">
<link rel="stylesheet" href="../css/style.css">

<script type="application/ld+json">
{json.dumps(webpage_ld, ensure_ascii=False, indent=2)}
</script>
<script type="application/ld+json">
{json.dumps(faq_ld, ensure_ascii=False, indent=2)}
</script>

<!-- Google Tag Manager -->
<script>(function(w,d,s,l,i){{w[l]=w[l]||[];w[l].push({{'gtm.start':
new Date().getTime(),event:'gtm.js'}});var f=d.getElementsByTagName(s)[0],
j=d.createElement(s),dl=l!='dataLayer'?'&l='+l:'';j.async=true;j.src=
'https://www.googletagmanager.com/gtm.js?id='+i+dl;f.parentNode.insertBefore(j,f);
}})(window,document,'script','dataLayer','GTM-WHNX7TFL');</script>
<!-- End Google Tag Manager -->
</head>

<body>

<!-- Google Tag Manager (noscript) -->
<noscript><iframe src="https://www.googletagmanager.com/ns.html?id=GTM-WHNX7TFL"
height="0" width="0" style="display:none;visibility:hidden"></iframe></noscript>
<!-- End Google Tag Manager (noscript) -->

<header class="header">
    <div class="container alignwide">
        <div class="logo"><a href="../">Calculadora de Obra Online</a></div>
        <button class="menu-toggle" type="button" aria-label="Abrir menu" aria-expanded="false">
            <span></span>
        </button>
        <nav>
            <a href="../">Início</a>
            <a href="../#calculadoras">Calculadoras</a>
            <a href="../artigos/">Artigos</a>
            <a href="../sobre">Sobre</a>
            <a href="../contato">Contato</a>
        </nav>
    </div>
</header>
<div class="menu-overlay"></div>

<section class="hero">
    <div class="container">
        <h1>{html.escape(calc["h1"])}</h1>
        <p>{html.escape(calc["hero_subtitle"])}</p>
    </div>
</section>

<section id="calculadora" class="calculator">
    <div class="container">
        <h2>{html.escape(calc.get("form_title", "Calcule os materiais"))}</h2>
{fields_html}
        <button class="btn-primary" type="button" onclick="calcular()">{html.escape(calc.get("button_text", "Calcular"))}</button>
        <div id="resultado" class="calculator-result"></div>
    </div>
</section>

<section class="about">
    <div class="container">
        <h2>Como funciona o cálculo</h2>
        <p>{html.escape(calc["how_it_works"])}</p>

        <h2>Fórmula utilizada</h2>
        <ul>
{formulas_html}
        </ul>

        <h2>Exemplo prático de cálculo</h2>
        <p>{html.escape(calc["practical_example"])}</p>

        <h2>Dicas para economizar</h2>
        <ul>
{tips_html}
        </ul>

        <h2>Perguntas frequentes (FAQ)</h2>
{faq_html}

        <h3>Artigos recomendados</h3>
        <ul>
{rel_articles_html}
        </ul>

        <h3>Veja também</h3>
        <ul>
{rel_calcs_html}
        </ul>
    </div>
</section>

<footer class="footer">
    <div class="container alignwide">
        <p>© 2026 Calculadora de Obra Online - Todos os direitos reservados.</p>
        <div class="footer-links">
            <a href="../sobre">Sobre</a> |
            <a href="../contato">Contato</a> |
            <a href="../politica-de-privacidade">Política de Privacidade</a>
        </div>
    </div>
</footer>

<script>
{js_function}
</script>
<script src="../js/script.js" defer></script>

</body>
</html>
"""


def add_card_to_home(calc: dict[str, Any], slug: str) -> None:
    raw = INDEX_PATH.read_bytes().decode("utf-8")
    raw = re.sub(r"\r+\n", "\n", raw).replace("\r", "\n")

    if f'href="calculadoras/{slug}"' in raw:
        return

    card_html = (
        f'                    <a class="card" href="calculadoras/{html.escape(slug)}" aria-label="Abrir {html.escape(calc["h1"])}">\n'
        '                        <div class="card-icon" aria-hidden="true">\n'
        '                            <svg viewBox="0 0 24 24" fill="none">\n'
        f'                                {calc["svg_inner_paths"]}\n'
        "                            </svg>\n"
        "                        </div>\n"
        f'                        <h3>{html.escape(calc["card_title"])}</h3>\n'
        f'                        <p>{html.escape(calc["card_description"])}</p>\n'
        "                    </a>\n"
    )

    pattern = r'(<div class="card-grid">[\s\S]*?)(                </div>\s*</div>\s*</section>)'
    if re.search(pattern, raw):
        raw = re.sub(pattern, r"\1" + card_html + r"\2", raw, count=1)
        INDEX_PATH.write_bytes(raw.encode("utf-8"))
        print(f"[ok] Card adicionado em {INDEX_PATH}")


def main() -> int:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[erro] Variável de ambiente GEMINI_API_KEY não configurada.", file=sys.stderr)
        return 1

    now_brt = datetime.now(BRT)
    date_iso = now_brt.strftime("%Y-%m-%d")

    existing_calcs = discover_calculators()
    history = load_history(existing_calcs)

    if should_skip_cadence(history, now_brt):
        return 0

    existing_slugs = {c["slug"] for c in existing_calcs}
    existing_names_lower = " ".join(c["name"].lower() for c in existing_calcs)
    candidate_ideas = [
        idea for idea in CALCULATOR_BACKLOG
        if not any(w in existing_names_lower for w in re.findall(r"[a-zà-ÿ]{5,}", idea.lower())[:2])
    ]
    if not candidate_ideas:
        candidate_ideas = CALCULATOR_BACKLOG

    existing_articles = discover_articles()
    models_to_try = pick_text_models(api_key)
    print(f"[info] Modelos Gemini candidatos: {models_to_try[:5]}")

    prompt = build_prompt(existing_calcs, candidate_ideas, existing_articles)
    calc = call_gemini_json(api_key, prompt, models_to_try, temperature=0.6)

    js_function = f"function calcular() {{\n{calc['compute_js_body']}\n}}"
    validate_js_syntax(js_function)

    raw_slug = calc.get("slug") or calc.get("h1") or f"calculadora-{date_iso}"
    slug = slugify(raw_slug, max_len=48)
    if not slug or slug in existing_slugs:
        slug = f"{slug}-{now_brt.strftime('%m%d')}"

    html_content = render_calculator_html(calc, slug, date_iso, existing_calcs, existing_articles)
    calc_path = CALC_DIR / f"{slug}.html"
    calc_path.write_bytes(html_content.encode("utf-8"))
    print(f"[ok] Calculadora salva em {calc_path}")

    add_card_to_home(calc, slug)

    update_sitemap(
        new_url=f"{BASE_URL}/calculadoras/{slug}",
        date_iso=date_iso,
        changefreq="monthly",
        priority="0.9",
        touch_urls=[f"{BASE_URL}/"],
    )
    print("[ok] sitemap.xml atualizado.")

    history.append({
        "slug": slug,
        "name": calc["h1"],
        "auto_generated": True,
        "published_at": date_iso,
    })
    save_history(history)
    print(f"[ok] Histórico salvo em {HISTORY_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
