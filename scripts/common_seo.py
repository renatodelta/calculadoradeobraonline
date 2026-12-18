#!/usr/bin/env python3
"""Utilitários compartilhados para geração de conteúdo, imagens e SEO."""

from __future__ import annotations

import base64
import html
import io
import json
import os
import re
import textwrap
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont

ROOT_DIR = Path(__file__).resolve().parent.parent
SITEMAP_PATH = ROOT_DIR / "sitemap.xml"
BASE_URL = "https://calculadoradeobraonline.com.br"
BRT = timezone(timedelta(hours=-3))


def slugify(text: str, max_len: int = 68) -> str:
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^a-zA-Z0-9]+", "-", norm.lower()).strip("-")
    norm = re.sub(r"-{2,}", "-", norm)
    return norm[:max_len].rstrip("-")


def strip_html(raw: str) -> str:
    return re.sub(r"<[^>]+>", " ", raw or "")


def count_words(text: str) -> int:
    return len(re.findall(r"\b[\wÀ-ÖØ-öø-ÿ-]+\b", strip_html(text)))


def list_available_gemini_models(api_key: str) -> list[str]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    models: list[str] = []
    for item in resp.json().get("models", []):
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" in methods:
            name = (item.get("name") or "").replace("models/", "")
            if name and "embedding" not in name and "aqa" not in name:
                models.append(name)
    return models


def pick_text_models(api_key: str) -> list[str]:
    preferred = [
        os.getenv("GEMINI_TEXT_MODEL", "").strip(),
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-2.0-flash",
        "gemini-flash-latest",
    ]
    ordered: list[str] = [m for m in preferred if m]
    try:
        available = list_available_gemini_models(api_key)
        flash_models = [m for m in available if "flash" in m and "image" not in m and "tts" not in m and "audio" not in m]
        other_models = [m for m in available if "pro" in m and "image" not in m]
        for m in flash_models + other_models + available:
            if m not in ordered and "image" not in m and "tts" not in m:
                ordered.append(m)
    except Exception as exc:
        print(f"[warn] Não foi possível listar modelos Gemini: {exc}")
    return ordered


def call_gemini_json(api_key: str, prompt: str, models_to_try: list[str], temperature: float = 0.7) -> dict[str, Any]:
    last_err: Exception | None = None
    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }
        try:
            resp = requests.post(url, json=payload, timeout=120)
        except Exception as exc:
            print(f"[warn] Falha de conexão no modelo {model}: {exc}")
            last_err = exc
            continue
        if resp.status_code == 404:
            print(f"[warn] Modelo {model} retornou 404, tentando próximo...")
            continue
        if not resp.ok:
            print(f"[warn] Erro HTTP {resp.status_code} no modelo {model}: {resp.text[:400]}")
            last_err = requests.HTTPError(f"{resp.status_code} for {model}", response=resp)
            continue
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            last_err = RuntimeError(f"Resposta vazia do Gemini ({model}): {data}")
            continue
        parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(p.get("text", "") for p in parts).strip()
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError as exc:
            print(f"[warn] JSON inválido retornado por {model}: {exc}")
            last_err = exc
            continue
    raise RuntimeError(f"Nenhum modelo Gemini funcionou. Último erro: {last_err}")


def _extract_calculator_name(content: str, slug: str) -> str:
    content_no_header = re.sub(r"<header\b[^>]*>.*?</header>", "", content, flags=re.DOTALL | re.IGNORECASE)
    h1_match = re.search(r"<h1[^>]*>(.*?)</h1>", content_no_header, re.DOTALL | re.IGNORECASE)
    h1_text = html.unescape(strip_html(h1_match.group(1))).strip() if h1_match else ""
    h1_text = re.sub(r"\s+", " ", h1_text)

    title_match = re.search(r"<title>(.*?)</title>", content, re.DOTALL | re.IGNORECASE)
    title_text = html.unescape(strip_html(title_match.group(1))).strip() if title_match else ""
    title_short = re.split(r"\s*[|:]\s*", title_text)[0].strip() if title_text else ""
    title_short = re.sub(r"\s+", " ", title_short)

    if h1_text and ":" not in h1_text and h1_text.lower() != "calculadora de obra online":
        return h1_text
    if title_short and title_short.lower() != "calculadora de obra online":
        return title_short
    if h1_text and h1_text.lower() != "calculadora de obra online":
        return h1_text.split(":", 1)[0].strip()
    return slug.replace("-", " ").title()


def _extract_calculator_description(content: str) -> str:
    desc_match = re.search(
        r'<meta\s+name=["\']description["\']\s+content=["\'](.*?)["\']',
        content,
        re.DOTALL | re.IGNORECASE,
    )
    if not desc_match:
        return ""
    desc = html.unescape(desc_match.group(1))
    desc = re.sub(r"\s+", " ", desc).strip()
    first_sentence = re.match(r"^(.+?[.!])(?:\s|$)", desc)
    if first_sentence:
        return first_sentence.group(1).strip()
    return desc


def discover_calculators() -> list[dict[str, str]]:
    """Lista todas as calculadoras existentes em calculadoras/*.html."""
    calc_dir = ROOT_DIR / "calculadoras"
    calculators: list[dict[str, str]] = []
    for path in sorted(calc_dir.glob("*.html")):
        content = path.read_text(encoding="utf-8", errors="ignore")
        name = _extract_calculator_name(content, path.stem)
        description = _extract_calculator_description(content)
        calculators.append({
            "slug": path.stem,
            "name": name,
            "description": description,
            "url": f"/calculadoras/{path.stem}",
        })
    return calculators


def update_sitemap(new_url: str, date_iso: str, changefreq: str = "monthly", priority: str = "0.8", touch_urls: list[str] | None = None) -> None:
    """Adiciona uma nova URL limpa (sem .html) ao sitemap.xml e atualiza lastmod de URLs indicadas."""
    raw = SITEMAP_PATH.read_bytes().decode("utf-8")
    raw = re.sub(r"\r+\n", "\n", raw).replace("\r", "\n")

    for touch_url in (touch_urls or []):
        pattern = rf"(<url>\s*<loc>{re.escape(touch_url)}</loc>\s*<lastmod>)(.*?)(</lastmod>)"
        raw = re.sub(pattern, rf"\g<1>{date_iso}\g<3>", raw, flags=re.DOTALL)

    if f"<loc>{new_url}</loc>" not in raw:
        entry = (
            "  <url>\n"
            f"    <loc>{new_url}</loc>\n"
            f"    <lastmod>{date_iso}</lastmod>\n"
            f"    <changefreq>{changefreq}</changefreq>\n"
            f"    <priority>{priority}</priority>\n"
            "  </url>\n"
        )
        raw = raw.replace("</urlset>", entry + "</urlset>")

    SITEMAP_PATH.write_bytes(raw.encode("utf-8"))


def save_resized_jpg(raw_bytes: bytes, out_path: Path, target_w: int = 1280, target_h: int = 720) -> None:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        src_ratio = rgb.width / rgb.height
        tgt_ratio = target_w / target_h
        if src_ratio > tgt_ratio:
            new_w = int(rgb.height * tgt_ratio)
            left = (rgb.width - new_w) // 2
            rgb = rgb.crop((left, 0, left + new_w, rgb.height))
        elif src_ratio < tgt_ratio:
            new_h = int(rgb.width / tgt_ratio)
            top = (rgb.height - new_h) // 2
            rgb = rgb.crop((0, top, rgb.width, top + new_h))
        rgb = rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
        rgb.save(out_path, format="JPEG", quality=86, optimize=True)


def discover_image_models(api_key: str) -> tuple[list[str], list[str]]:
    imagen_models: list[str] = []
    gemini_img_models: list[str] = []
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
        resp = requests.get(url, timeout=30)
        if resp.ok:
            for item in resp.json().get("models", []):
                name = (item.get("name") or "").replace("models/", "")
                methods = item.get("supportedGenerationMethods") or []
                if "imagen" in name and "predict" in methods:
                    imagen_models.append(name)
                elif "image" in name and "generateContent" in methods:
                    gemini_img_models.append(name)
    except Exception as exc:
        print(f"[warn] Erro ao listar modelos de imagem Gemini: {exc}")

    for default_im in ("imagen-4.0-generate-001", "imagen-3.0-generate-002"):
        if default_im not in imagen_models:
            imagen_models.append(default_im)
    for default_gm in ("gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation"):
        if default_gm not in gemini_img_models:
            gemini_img_models.append(default_gm)
    return imagen_models, gemini_img_models


def fetch_openverse_photo(out_path: Path, slug: str) -> bool:
    queries = [
        "construction site concrete",
        "civil engineering architecture",
        "brick wall masonry construction",
        "blueprint architectural plan",
        "home renovation flooring",
        "construction worker measuring",
    ]
    idx = sum(ord(c) for c in slug) % len(queries)
    ordered_queries = queries[idx:] + queries[:idx]

    for q in ordered_queries[:3]:
        try:
            resp = requests.get(
                "https://api.openverse.org/v1/images/",
                params={
                    "q": q,
                    "aspect_ratio": "wide",
                    "license_type": "commercial",
                    "page_size": 10,
                },
                headers={"User-Agent": "CalculadoraDeObraBot/1.0"},
                timeout=25,
            )
            if not resp.ok:
                continue
            results = resp.json().get("results") or []
            for item in results:
                img_url = item.get("url")
                if not img_url:
                    continue
                try:
                    img_resp = requests.get(img_url, headers={"User-Agent": "CalculadoraDeObraBot/1.0"}, timeout=25)
                    if img_resp.ok and len(img_resp.content) > 15_000:
                        save_resized_jpg(img_resp.content, out_path)
                        print(f"[ok] Foto editorial obtida via Openverse (query='{q}').")
                        return True
                except Exception:
                    continue
        except Exception as exc:
            print(f"[warn] Openverse query '{q}' falhou: {exc}")
    return False


def create_fallback_cover(out_path: Path, title: str, category: str) -> None:
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), "#0f172a")
    draw = ImageDraw.Draw(img)

    # Elementos graficos sutis na paleta Calculadora de Obra Online
    draw.ellipse([920, -140, 1420, 360], fill="#1e293b")
    draw.ellipse([-120, 440, 380, 940], fill="#0c4a6e")
    draw.rectangle([80, 95, 118, 133], fill="#ff6b00")

    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    font_reg_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]

    def load_font(paths: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        for p in paths:
            if Path(p).exists():
                return ImageFont.truetype(p, size)
        return ImageFont.load_default()

    font_brand = load_font(font_paths, 26)
    font_cat = load_font(font_paths, 22)
    font_title = load_font(font_paths, 48)
    font_sub = load_font(font_reg_paths, 24)

    draw.text((136, 98), "CALCULADORA DE OBRA ONLINE", fill="#f8fafc", font=font_brand)
    draw.text((80, 195), category.upper(), fill="#ff6b00", font=font_cat)

    wrapped = textwrap.wrap(title, width=32)[:4]
    y = 250
    for line in wrapped:
        draw.text((80, y), line, fill="#ffffff", font=font_title)
        y += 64

    draw.text((80, 620), "calculadoradeobraonline.com.br • Engenharia e Planejamento", fill="#94a3b8", font=font_sub)
    img.save(out_path, format="JPEG", quality=88, optimize=True)


def generate_cover_image(api_key: str, image_prompt: str, out_path: Path, title_fallback: str, category_fallback: str) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    imagen_models, gemini_img_models = discover_image_models(api_key)

    for imagen_model in imagen_models:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{imagen_model}:predict?key={api_key}"
            payload = {
                "instances": [{"prompt": image_prompt}],
                "parameters": {"sampleCount": 1, "aspectRatio": "16:9"},
            }
            resp = requests.post(url, json=payload, timeout=90)
            if resp.ok:
                preds = resp.json().get("predictions") or []
                if preds and preds[0].get("bytesBase64Encoded"):
                    img_bytes = base64.b64decode(preds[0]["bytesBase64Encoded"])
                    save_resized_jpg(img_bytes, out_path)
                    print(f"[ok] Imagem gerada via {imagen_model}.")
                    return
            else:
                print(f"[warn] {imagen_model} retornou HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as exc:
            print(f"[warn] {imagen_model} falhou: {exc}")

    for gm_model in gemini_img_models:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{gm_model}:generateContent?key={api_key}"
            payload = {
                "contents": [{"parts": [{"text": f"Create a 16:9 photorealistic editorial construction engineering photograph: {image_prompt}"}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            }
            resp = requests.post(url, json=payload, timeout=90)
            if resp.ok:
                for cand in resp.json().get("candidates", []):
                    for part in cand.get("content", {}).get("parts", []):
                        inline = part.get("inlineData") or part.get("inline_data")
                        if inline and inline.get("data"):
                            img_bytes = base64.b64decode(inline["data"])
                            save_resized_jpg(img_bytes, out_path)
                            print(f"[ok] Imagem gerada via {gm_model}.")
                            return
            else:
                print(f"[warn] {gm_model} retornou HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as exc:
            print(f"[warn] {gm_model} falhou: {exc}")

    print("[warn] Usando fallback local Pillow para gerar imagem de capa 1280x720.")
    create_fallback_cover(out_path, title_fallback, category_fallback)
