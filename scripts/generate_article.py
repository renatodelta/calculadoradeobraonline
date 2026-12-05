#!/usr/bin/env python3
"""Gera e publica automaticamente um artigo inedito no site Calculadora de Obra Online.

Usa a API do Google Gemini para gerar o conteudo tecnico em PT-BR (800-1200 palavras)
e a imagem de capa (1280x720), sempre direcionando o leitor para uma ou mais
calculadoras do site. Atualiza artigos/index.html, sitemap.xml e
data/artigos_topics_history.json.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common_seo import (
    BASE_URL,
    BRT,
    ROOT_DIR,
    call_gemini_json,
    count_words,
    discover_calculators,
    generate_cover_image,
    pick_text_models,
    slugify,
    strip_html,
    update_sitemap,
)

ARTIGOS_DIR = ROOT_DIR / "artigos"
IMGS_DIR = ROOT_DIR / "imgs"
ARTIGOS_INDEX_PATH = ARTIGOS_DIR / "index.html"
HISTORY_PATH = ROOT_DIR / "data" / "artigos_topics_history.json"

MIN_WORDS = 780
MAX_WORDS = 1300
TARGET_MIN_WORDS = 840
TARGET_MAX_WORDS = 1150

RECURRING_TOPICS = [
    "Como calcular a quantidade de cimento, areia e brita para fazer uma laje residencial",
    "Diferença entre chapisco, emboço e reboco: espessuras ideais e rendimento por m²",
    "Como calcular argamassa colante AC1, AC2 e AC3 por metro quadrado de piso",
    "Porcelanato ou cerâmica: como calcular a margem de perda correta na paginação",
    "Como calcular tijolo baiano vs bloco de concreto para muro e parede",
    "Traço de concreto para contrapiso: proporção ideal, espessura e rendimento",
    "Como calcular a quantidade de água necessária na betoneira para concreto e argamassa",
    "Quantos sacos de cimento vão em 1 metro cúbico de concreto? Tabela por FCK",
    "Como evitar trincas e fissuras no reboco: cuidados na mistura e cura",
    "Assentamento de piso em diagonal vs reto: impacto na quantidade de caixas e perdas",
    "Como calcular concreto para sapatas e vigas baldrame de casa térrea",
    "Argamassa pronta industrializada vs feita na obra: comparativo de custo e rendimento",
    "Como calcular a área real de paredes descontando portas e janelas corretamente",
    "Cura do concreto em lajes e pisos: quantos dias molhar e por que não pular etapas",
    "Como calcular materiais para fazer calçada de concreto resistente",
    "Qual a espessura ideal de reboco interno e externo para evitar desperdício de massa",
    "Como calcular rejunte por m² de acordo com o tamanho do piso e largura da junta",
    "Planejamento de compras na obra: como pedir cimento, areia e brita sem sobrar nem faltar",
    "Bloco cerâmico estrutural vs vedação: diferenças no cálculo e na execução da alvenaria",
    "Como dimensionar a espessura do contrapiso antes de instalar piso vinílico ou porcelanato",
    "Erros mais comuns ao calcular piso e revestimento que encarecem a reforma",
    "Como calcular massa para assentamento de blocos de concreto em muros de divisa",
    "Fator água-cimento no concreto: como o excesso de água reduz a resistência da obra",
    "Quanto rende um saco de cimento de 50 kg no reboco, contrapiso e concreto",
]


def load_existing_articles() -> list[dict[str, str]]:
    articles: list[dict[str, str]] = []
    for path in sorted(ARTIGOS_DIR.glob("*.html")):
        if path.name in ("index.html", "template-artigo.html"):
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        h1_match = re.search(r"<h1[^>]*>(.*?)</h1>", content, re.DOTALL | re.IGNORECASE)
        title = html.unescape(strip_html(h1_match.group(1))).strip() if h1_match else path.stem
        articles.append({"slug": path.stem, "filename": path.name, "title": title})
    return articles


def load_history(existing_articles: list[dict[str, str]]) -> list[dict[str, Any]]:
    if HISTORY_PATH.exists():
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                known_slugs = {item.get("slug") for item in data}
                for art in existing_articles:
                    if art["slug"] not in known_slugs:
                        data.append({
                            "slug": art["slug"],
                            "title": art["title"],
                            "topic": art["title"],
                            "published_at": "2026-03-23",
                        })
                return data
        except Exception:
            pass

    return [
        {
            "slug": art["slug"],
            "title": art["title"],
            "topic": art["title"],
            "published_at": "2026-03-23",
        }
        for art in existing_articles
    ]


def save_history(history: list[dict[str, Any]]) -> None:
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(
        json.dumps(history, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def article_word_count(article: dict[str, Any]) -> int:
    chunks: list[str] = [
        article.get("h1", ""),
        *article.get("intro_paragraphs", []),
    ]
    for sec in article.get("sections_before_cta", []) + article.get("sections_after_cta", []):
        chunks.append(sec.get("h2", ""))
        chunks.extend(sec.get("paragraphs", []))
        chunks.extend(sec.get("bullets", []))
        chunks.extend(sec.get("numbered", []))

    table = article.get("comparison_table") or {}
    chunks.extend(table.get("headers", []))
    for row in table.get("rows", []):
        chunks.extend(row)

    for faq in article.get("faqs", []):
        chunks.append(faq.get("question", ""))
        chunks.append(faq.get("answer", ""))

    chunks.extend(article.get("conclusion", []))
    return count_words(" ".join(chunks))


def build_generation_prompt(
    existing_titles: list[str],
    candidate_topics: list[str],
    calculators: list[dict[str, str]],
) -> str:
    titles_str = "\n".join(f"- {t}" for t in existing_titles)
    topics_str = "\n".join(f"- {t}" for t in candidate_topics[:12])
    calcs_str = "\n".join(
        f"- slug: `{c['slug']}` | nome: {c['name']} | descrição: {c.get('description', '')}"
        for c in calculators
    )

    return f"""Você é o editor-chefe técnico do portal Calculadora de Obra Online (https://calculadoradeobraonline.com.br/), um site brasileiro de engenharia prática, construção civil e reformas que ajuda pedreiros, engenheiros, mestres de obras e proprietários a calcular materiais com precisão e evitar desperdícios.

DIRETRIZ GERAL OBRIGATÓRIA:
Todo artigo publicado no site TEM COMO OBJETIVO levar o leitor a usar uma ou mais das calculadoras do site. Você deve escolher uma `primary_calculator` (exatamente um dos slugs listados abaixo) e de 1 a 3 `related_calculators` (outros slugs da lista) que façam sentido prático com o tema do artigo.

CALCULADORAS DISPONÍVEIS NO SITE:
{calcs_str}

ARTIGOS JÁ PUBLICADOS (PROIBIDO repetir tema, título ou ângulo):
{titles_str}

SUGESTÕES DE TEMAS INÉDITOS DE ALTA BUSCA NO GOOGLE (escolha um deles, ou crie outro tema inédito igualmente buscado na construção civil brasileira caso todos pareçam próximos dos publicados):
{topics_str}

REGRAS OBRIGATÓRIAS:
1. O artigo deve ter entre {TARGET_MIN_WORDS} e {TARGET_MAX_WORDS} palavras (limite absoluto: {MIN_WORDS} a {MAX_WORDS} palavras).
2. Linguagem: Português do Brasil, clara, didática, com números práticos de obra (traços, rendimentos, espessuras, perdas em %), evitando enrolação.
3. Inclua links HTML contextuais para as calculadoras escolhidas dentro de `intro_paragraphs` ou seções usando o formato relativo exato: `<a href="../calculadoras/SLUG">nome específico da calculadora</a>` (sem `.html`). Nunca use o nome genérico "Calculadora de Obra Online" como texto do link.
4. Retorne APENAS um JSON válido com exatamente esta estrutura (sem markdown em volta):
{{
  "topic_summary": "Resumo curto do tema escolhido",
  "slug": "slug-seo-em-minusculas-sem-acentos",
  "meta_title": "Título SEO (50-62 chars) | Calculadora de Obra",
  "meta_description": "Meta description persuasiva entre 135 e 160 caracteres.",
  "category": "Ex: Concreto e Fundações",
  "h1": "Título principal do artigo (H1)",
  "subtitle": "Subtítulo curto (1 frase) destacando o benefício prático do guia.",
  "excerpt": "Resumo de 1 a 2 frases para o card da página de artigos.",
  "reading_time_min": 6,
  "primary_calculator": "slug-da-calculadora-principal",
  "related_calculators": ["slug-relacionada-1", "slug-relacionada-2"],
  "cta_title": "Chamada de ação direta para a calculadora principal",
  "cta_text": "Texto curto (1-2 frases) convidando o leitor a fazer o cálculo exato agora.",
  "cta_button_text": "Abrir Calculadora de ...",
  "image_prompt": "Detailed editorial photography prompt in English for a 16:9 realistic Brazilian residential construction site or civil engineering scene representing this topic, natural daylight, sharp focus, no text, no watermarks, no letters.",
  "image_alt": "Descrição objetiva da imagem em português para atributo alt",
  "image_caption": "Legenda curta da imagem ligada à prática na obra.",
  "intro_paragraphs": [
    "Parágrafo 1 direto respondendo à dúvida principal do leitor.",
    "Parágrafo 2 conectando com o planejamento de materiais e com link para a calculadora principal."
  ],
  "sections_before_cta": [
    {{
      "id": "secao-1",
      "h2": "Primeiro subtítulo H2",
      "paragraphs": ["Parágrafo explicativo com dados práticos."],
      "bullets": ["<strong>Item 1:</strong> explicação objetiva.", "<strong>Item 2:</strong> explicação objetiva.", "<strong>Item 3:</strong> explicação objetiva."],
      "numbered": []
    }},
    {{
      "id": "secao-2",
      "h2": "Segundo subtítulo H2 (passo a passo ou fórmula)",
      "paragraphs": ["Parágrafo explicativo."],
      "bullets": [],
      "numbered": ["<strong>Passo 1:</strong> detalhe.", "<strong>Passo 2:</strong> detalhe.", "<strong>Passo 3:</strong> detalhe."]
    }}
  ],
  "comparison_table": {{
    "headers": ["Critério / Aplicação", "Proporção ou Valor Médio", "Observação Prática"],
    "rows": [
      ["...", "...", "..."],
      ["...", "...", "..."],
      ["...", "...", "..."]
    ]
  }},
  "sections_after_cta": [
    {{
      "id": "secao-3",
      "h2": "Terceiro subtítulo H2 (erros comuns e dicas para economizar)",
      "paragraphs": ["Parágrafo prático."],
      "bullets": ["<strong>Dica 1:</strong> explicação.", "<strong>Dica 2:</strong> explicação.", "<strong>Dica 3:</strong> explicação."],
      "numbered": []
    }}
  ],
  "faqs": [
    {{"question": "Pergunta frequente 1?", "answer": "Resposta objetiva em 2-3 frases."}},
    {{"question": "Pergunta frequente 2?", "answer": "Resposta objetiva em 2-3 frases."}},
    {{"question": "Pergunta frequente 3?", "answer": "Resposta objetiva em 2-3 frases."}}
  ],
  "conclusion": [
    "Parágrafo final resumindo os pontos-chave e reforçando o uso da calculadora antes de comprar os materiais."
  ]
}}"""


def build_length_adjustment_prompt(article: dict[str, Any], current_words: int) -> str:
    direction = "CURTO" if current_words < MIN_WORDS else "LONGO"
    action = (
        f"EXPANDA o conteúdo adicionando exemplos numéricos práticos de obra para chegar entre {TARGET_MIN_WORDS} e {TARGET_MAX_WORDS} palavras"
        if current_words < MIN_WORDS
        else f"ENXUGUE o conteúdo removendo redundâncias para chegar entre {TARGET_MIN_WORDS} e {TARGET_MAX_WORDS} palavras"
    )
    return f"""O artigo JSON abaixo ficou muito {direction}: ele tem {current_words} palavras, mas precisa ficar ESTRITAMENTE entre {MIN_WORDS} e {MAX_WORDS} palavras (ideal: {TARGET_MIN_WORDS}-{TARGET_MAX_WORDS}).

{action}, mantendo EXATAMENTE a mesma estrutura JSON, os links para `../calculadoras/...`, o mesmo slug e a mesma qualidade técnica. Retorne apenas o JSON atualizado:

{json.dumps(article, ensure_ascii=False)}"""


def render_section(sec: dict[str, Any], idx: int) -> str:
    sec_id = slugify(sec.get("id") or sec.get("h2") or f"secao-{idx}", 40)
    parts: list[str] = [f'            <h2 id="{html.escape(sec_id)}">{html.escape(sec.get("h2", ""))}</h2>']
    for p in sec.get("paragraphs", []):
        parts.append(f"            <p>{p}</p>")
    if sec.get("bullets"):
        parts.append("            <ul>")
        for b in sec["bullets"]:
            parts.append(f"                <li>{b}</li>")
        parts.append("            </ul>")
    if sec.get("numbered"):
        parts.append("            <ol>")
        for n in sec["numbered"]:
            parts.append(f"                <li>{n}</li>")
        parts.append("            </ol>")
    return "\n".join(parts)


def _fix_generic_calculator_links(raw_html: str, calculators_by_slug: dict[str, dict[str, str]]) -> str:
    def _replace(match: re.Match[str]) -> str:
        slug = match.group(1)
        calc = calculators_by_slug.get(slug)
        if not calc:
            return match.group(0)
        return f'<a href="../calculadoras/{html.escape(slug)}">{html.escape(calc["name"])}</a>'

    return re.sub(
        r'<a\s+href="\.\./calculadoras/([a-z0-9-]+)">\s*Calculadora de Obra Online\s*</a>',
        _replace,
        raw_html,
        flags=re.IGNORECASE,
    )


def render_article_html(
    article: dict[str, Any],
    slug: str,
    date_iso: str,
    date_br: str,
    calculators_by_slug: dict[str, dict[str, str]],
) -> str:
    canonical_url = f"{BASE_URL}/artigos/{slug}"
    image_rel = f"../imgs/{slug}.jpg"
    image_abs = f"{BASE_URL}/imgs/{slug}.jpg"
    published_iso = f"{date_iso}T08:00:00-03:00"

    primary_slug = article.get("primary_calculator", "")
    if primary_slug not in calculators_by_slug:
        primary_slug = next(iter(calculators_by_slug))
    primary_calc = calculators_by_slug[primary_slug]

    related_slugs = [s for s in article.get("related_calculators", []) if s in calculators_by_slug and s != primary_slug]
    if not related_slugs:
        related_slugs = [s for s in calculators_by_slug if s != primary_slug][:2]

    toc_items: list[tuple[str, str]] = []
    for idx, sec in enumerate(article.get("sections_before_cta", []) + article.get("sections_after_cta", []), start=1):
        sec_id = slugify(sec.get("id") or sec.get("h2") or f"secao-{idx}", 40)
        toc_items.append((sec_id, sec.get("h2", "")))
    toc_items.append(("faq", "Perguntas frequentes (FAQ)"))
    toc_items.append(("calculadoras-recomendadas", "Calculadoras recomendadas"))

    toc_html = "\n".join(
        f'                    <li><a href="#{html.escape(sid)}">{html.escape(stitle)}</a></li>'
        for sid, stitle in toc_items
    )

    sections_before_html = _fix_generic_calculator_links(
        "\n\n".join(render_section(sec, i) for i, sec in enumerate(article.get("sections_before_cta", []), start=1)),
        calculators_by_slug,
    )
    sections_after_html = _fix_generic_calculator_links(
        "\n\n".join(render_section(sec, i + 10) for i, sec in enumerate(article.get("sections_after_cta", []), start=1)),
        calculators_by_slug,
    )

    table = article.get("comparison_table") or {}
    table_html = ""
    if table.get("headers") and table.get("rows"):
        ths = "".join(f"<th>{html.escape(str(h))}</th>" for h in table["headers"])
        rows_html = []
        for row in table["rows"]:
            tds = "".join(f"<td>{html.escape(str(cell))}</td>" for cell in row)
            rows_html.append(f"                        <tr>{tds}</tr>")
        table_html = (
            '            <div class="article-table-wrap">\n'
            "                <table>\n"
            f"                    <thead><tr>{ths}</tr></thead>\n"
            "                    <tbody>\n"
            + "\n".join(rows_html)
            + "\n                    </tbody>\n"
            "                </table>\n"
            "            </div>"
        )

    faqs = article.get("faqs", [])
    faq_html_items = "\n".join(
        f'            <p><strong>• {html.escape(f.get("question", ""))}</strong><br>\n            {html.escape(f.get("answer", ""))}</p>'
        for f in faqs
    )
    faq_schema_items = [
        {
            "@type": "Question",
            "name": f.get("question", ""),
            "acceptedAnswer": {"@type": "Answer", "text": f.get("answer", "")},
        }
        for f in faqs
    ]

    intro_html = _fix_generic_calculator_links(
        "\n".join(f"                <p>{p}</p>" for p in article.get("intro_paragraphs", [])),
        calculators_by_slug,
    )
    conclusion_html = _fix_generic_calculator_links(
        "\n".join(f"            <p>{p}</p>" for p in article.get("conclusion", [])),
        calculators_by_slug,
    )

    primary_desc = primary_calc.get("description", "")
    primary_desc_suffix = f" — {html.escape(primary_desc)}" if primary_desc else ""
    related_calcs_items = [
        f'                <li><a href="../calculadoras/{html.escape(primary_slug)}">{html.escape(primary_calc["name"])}</a> (recomendada para este guia){primary_desc_suffix}</li>'
    ]
    for rs in related_slugs[:3]:
        rc = calculators_by_slug[rs]
        rc_desc = rc.get("description", "")
        rc_desc_suffix = f" — {html.escape(rc_desc)}" if rc_desc else ""
        related_calcs_items.append(
            f'                <li><a href="../calculadoras/{html.escape(rs)}">{html.escape(rc["name"])}</a>{rc_desc_suffix}</li>'
        )
    related_calcs_html = "\n".join(related_calcs_items)

    article_ld = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": article["h1"],
        "description": article["meta_description"],
        "image": image_abs,
        "datePublished": published_iso,
        "dateModified": published_iso,
        "author": {"@type": "Organization", "name": "Calculadora de Obra Online"},
        "publisher": {
            "@type": "Organization",
            "name": "Calculadora de Obra Online",
            "url": f"{BASE_URL}/",
            "logo": {"@type": "ImageObject", "url": f"{BASE_URL}/favicon.svg"},
        },
        "mainEntityOfPage": {"@type": "WebPage", "@id": canonical_url},
        "inLanguage": "pt-BR",
    }

    breadcrumb_ld = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Início", "item": f"{BASE_URL}/"},
            {"@type": "ListItem", "position": 2, "name": "Artigos", "item": f"{BASE_URL}/artigos/"},
            {"@type": "ListItem", "position": 3, "name": article["h1"], "item": canonical_url},
        ],
    }

    faq_ld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": faq_schema_items,
    }

    read_time = int(article.get("reading_time_min") or 6)
    cta_title = article.get("cta_title") or f"Calcule agora com a {primary_calc['name']}"
    cta_text = article.get("cta_text") or "Use nossa calculadora gratuita para estimar quantidades exatas e evitar desperdícios na sua obra."
    cta_btn = article.get("cta_button_text") or f"Abrir {primary_calc['name']}"

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(article["meta_title"])}</title>
<meta name="description" content="{html.escape(article["meta_description"])}">
<meta name="author" content="Calculadora de Obra Online">
<meta name="robots" content="index,follow,max-image-preview:large">
<link rel="canonical" href="{canonical_url}">
<meta property="og:type" content="article">
<meta property="og:locale" content="pt_BR">
<meta property="og:site_name" content="Calculadora de Obra Online">
<meta property="og:title" content="{html.escape(article["meta_title"])}">
<meta property="og:description" content="{html.escape(article["meta_description"])}">
<meta property="og:url" content="{canonical_url}">
<meta property="og:image" content="{image_abs}">
<meta property="og:image:width" content="1280">
<meta property="og:image:height" content="720">
<meta property="og:image:alt" content="{html.escape(article.get("image_alt", article["h1"]))}">
<meta property="article:published_time" content="{published_iso}">
<meta property="article:modified_time" content="{published_iso}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{html.escape(article["meta_title"])}">
<meta name="twitter:description" content="{html.escape(article["meta_description"])}">
<meta name="twitter:image" content="{image_abs}">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="shortcut icon" href="/favicon.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&display=swap" rel="stylesheet">
<link rel="stylesheet" href="../css/style.css">

<script type="application/ld+json">
{json.dumps(article_ld, ensure_ascii=False, indent=2)}
</script>
<script type="application/ld+json">
{json.dumps(breadcrumb_ld, ensure_ascii=False, indent=2)}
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
            <a href="./">Artigos</a>
            <a href="../sobre">Sobre</a>
            <a href="../contato">Contato</a>
        </nav>
    </div>
</header>
<div class="menu-overlay"></div>

<section class="hero">
    <div class="container">
        <p class="article-kicker">{html.escape(article["category"])}</p>
        <h1 id="titulo-artigo">{html.escape(article["h1"])}</h1>
        <p class="article-meta">Publicado em {date_br} • Atualizado em {date_br} • Leitura de {read_time} min</p>
        <p>{html.escape(article["subtitle"])}</p>
    </div>
</section>

<section class="section article-content" aria-labelledby="titulo-artigo">
    <div class="container">
        <article>
            <figure class="article-cover">
                <img src="{image_rel}" alt="{html.escape(article.get("image_alt", article["h1"]))}" width="1280" height="720" loading="eager" fetchpriority="high">
                <figcaption>{html.escape(article.get("image_caption", ""))}</figcaption>
            </figure>

            <div class="article-intro">
{intro_html}
            </div>

            <nav class="article-toc" aria-label="Sumário do artigo">
                <h3>Roteiro</h3>
                <ul>
{toc_html}
                </ul>
            </nav>

{sections_before_html}

{table_html}

            <div class="article-cta">
                <h3>{html.escape(cta_title)}</h3>
                <p>{html.escape(cta_text)}</p>
                <a class="btn-primary" href="../calculadoras/{html.escape(primary_slug)}">{html.escape(cta_btn)}</a>
            </div>

{sections_after_html}

            <h2 id="faq">Perguntas frequentes (FAQ)</h2>
{faq_html_items}

            <h2>Conclusão</h2>
{conclusion_html}

            <h2 id="calculadoras-recomendadas">Calculadoras recomendadas</h2>
            <ul>
{related_calcs_html}
            </ul>
        </article>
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

<script src="../js/script.js" defer></script>

</body>
</html>
"""


def update_articles_index(article: dict[str, Any], slug: str, date_br: str) -> None:
    raw = ARTIGOS_INDEX_PATH.read_bytes().decode("utf-8")
    raw = re.sub(r"\r+\n", "\n", raw).replace("\r", "\n")

    read_time = int(article.get("reading_time_min") or 6)
    card_html = (
        f'        <a class="blog-post-card" href="{html.escape(slug)}" aria-label="Ler artigo: {html.escape(article["h1"])}">\n'
        f'            <p class="blog-post-tag">{html.escape(article["category"])}</p>\n'
        f'            <h3>{html.escape(article["h1"])}</h3>\n'
        f'            <p>{html.escape(article["excerpt"])}</p>\n'
        f'            <p class="blog-post-meta">Publicado em {date_br} • Leitura de {read_time} min</p>\n'
        "        </a>"
    )

    # Atualiza "Artigo em destaque"
    featured_pattern = r"(<h2>Artigo em destaque</h2>\s*)(<a class=\"blog-post-card\"[\s\S]*?</a>)"
    if re.search(featured_pattern, raw):
        raw = re.sub(featured_pattern, r"\1" + card_html, raw, count=1)

    # Prepend em "Todos os artigos"
    if f'href="{slug}"' not in raw.split("<h2>Todos os artigos</h2>", 1)[-1]:
        all_pattern = r"(<h2>Todos os artigos</h2>\s*)"
        if re.search(all_pattern, raw):
            raw = re.sub(all_pattern, r"\1\n" + card_html + "\n", raw, count=1)

    ARTIGOS_INDEX_PATH.write_bytes(raw.encode("utf-8"))


def main() -> int:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[erro] Variável de ambiente GEMINI_API_KEY não configurada.", file=sys.stderr)
        return 1

    now_brt = datetime.now(BRT)
    date_iso = now_brt.strftime("%Y-%m-%d")
    date_br = now_brt.strftime("%d/%m/%Y")

    calculators = discover_calculators()
    if not calculators:
        print("[erro] Nenhuma calculadora encontrada em calculadoras/.", file=sys.stderr)
        return 1
    calculators_by_slug = {c["slug"]: c for c in calculators}

    existing_articles = load_existing_articles()
    history = load_history(existing_articles)
    existing_titles = [item.get("title", "") for item in history if item.get("title")]
    existing_slugs = {a["slug"] for a in existing_articles}

    published_lower = " ".join(existing_titles).lower()
    candidate_topics = [
        topic for topic in RECURRING_TOPICS
        if not any(word in published_lower for word in re.findall(r"[a-zà-ÿ]{6,}", topic.lower())[:2])
    ]
    if not candidate_topics:
        candidate_topics = RECURRING_TOPICS

    models_to_try = pick_text_models(api_key)
    print(f"[info] Modelos Gemini candidatos: {models_to_try[:5]}")

    prompt = build_generation_prompt(existing_titles, candidate_topics, calculators)
    article = call_gemini_json(api_key, prompt, models_to_try)

    wc = article_word_count(article)
    print(f"[info] Contagem inicial de palavras: {wc}")
    for attempt in range(2):
        if MIN_WORDS <= wc <= MAX_WORDS:
            break
        print(f"[info] Ajustando tamanho do artigo (tentativa {attempt + 1})...")
        adj_prompt = build_length_adjustment_prompt(article, wc)
        article = call_gemini_json(api_key, adj_prompt, models_to_try, temperature=0.5)
        wc = article_word_count(article)
        print(f"[info] Contagem após ajuste: {wc}")

    raw_slug = article.get("slug") or article.get("h1") or f"artigo-obra-{date_iso}"
    slug = slugify(raw_slug)
    if not slug or slug in existing_slugs:
        slug = f"{slug}-{now_brt.strftime('%m%d')}"

    cover_path = IMGS_DIR / f"{slug}.jpg"
    generate_cover_image(
        api_key=api_key,
        image_prompt=article.get("image_prompt", article["h1"]),
        out_path=cover_path,
        title_fallback=article["h1"],
        category_fallback=article.get("category", "Construção Civil"),
    )

    html_content = render_article_html(article, slug, date_iso, date_br, calculators_by_slug)
    article_path = ARTIGOS_DIR / f"{slug}.html"
    article_path.write_bytes(html_content.encode("utf-8"))
    print(f"[ok] Artigo salvo em {article_path}")

    update_articles_index(article, slug, date_br)
    print(f"[ok] Índice atualizado em {ARTIGOS_INDEX_PATH}")

    update_sitemap(
        new_url=f"{BASE_URL}/artigos/{slug}",
        date_iso=date_iso,
        changefreq="monthly",
        priority="0.8",
        touch_urls=[f"{BASE_URL}/artigos/"],
    )
    print("[ok] sitemap.xml atualizado.")

    history.append({
        "slug": slug,
        "title": article["h1"],
        "topic": article.get("topic_summary", article["h1"]),
        "primary_calculator": article.get("primary_calculator", ""),
        "word_count": wc,
        "published_at": date_iso,
    })
    save_history(history)
    print(f"[ok] Histórico salvo em {HISTORY_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
