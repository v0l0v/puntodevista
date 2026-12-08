#!/usr/bin/env python3
"""
daily_podcast.py — Generador del Podcast Diario de 'Punto de vista' (Formato Monovoz: Roberto)
Estructura editorial en 4 Actos:
 1. Titulares rápidos (180s): Roberto repasa las noticias del día agrupadas por medio.
 2. Tema central & Linaje Visual: Roberto profundiza en el proyecto estrella conectándolo con archive.db.
 3. Disparador Creativo: Roberto propone un reto práctico y tangible para hacer hoy con la cámara.
 4. Cierre coral y despedida.
"""

import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

import requests

DIR = os.path.dirname(os.path.abspath(__file__))
# Asegurar TMPDIR en directorio con permisos de ejecucion para phonemizer / libespeak-ng
user_tmp = os.path.join(DIR, 'tmp_audio')
os.makedirs(user_tmp, exist_ok=True)
os.environ['TMPDIR'] = user_tmp
import tempfile
tempfile.tempdir = user_tmp

from data_paths import get_data_path, get_db_path

OUT_DIR = os.path.join(DIR, 'resumenes')
PODCAST_DIR = os.path.join(DIR, 'podcast')
META_PATH = get_data_path('podcast_meta.json')
RETOS_PATH = get_data_path('retos_historicos.json')
DB_PATH = get_db_path()
from config import get_telegram_creds, get_llm_config, ensure_warp_proxy
from museum_archive import get_museum_treasure
from photo_enricher import analyze_daily_facets, build_editorial_facet_prompts
from phonetic_adapter import adapt_text_phonetics

ensure_warp_proxy()
TG_TOKEN, TG_CHAT_ID = get_telegram_creds()
LLM_BASE_URL, LLM_API_KEY, LLM_MODEL = get_llm_config()

TTS_ENGINE = os.environ.get('TTS_ENGINE', 'kokoro')
TTS_VOICE = os.environ.get('TTS_VOICE', 'es-ES-AlvaroNeural')
TTS_RATE = os.environ.get('TTS_RATE', '-1%')

# Conductor único de Punto de Vista
VOICE_CAST = {
    'ROBERTO': 'em_alex',
}

KOKORO_ONNX = os.path.join(DIR, 'kokoro_models', 'kokoro-v1.0.onnx')
KOKORO_VOICES = os.path.join(DIR, 'kokoro_models', 'voices-v1.0.bin')

MAX_RETRIES = 3
RETRY_DELAY = 10

TITLE_MARKER = '---TITLE---'
LOCUTABLE_MARKER = '---LOCUTABLE---'

DIAS_SEMANA_ES = ['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo']
MESES_ES = [
    'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
    'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre'
]


def fmt_fecha_es(d):
    return f'{d.day} de {MESES_ES[d.month - 1]} de {d.year}'


def fmt_fecha_completa_es(d):
    dia_sem = DIAS_SEMANA_ES[d.weekday()]
    return f'{dia_sem}, {d.day} de {MESES_ES[d.month - 1]} de {d.year}'


def get_episode_number(target_date, meta_path=META_PATH):
    try:
        if os.path.exists(meta_path):
            with open(meta_path, encoding='utf-8') as f:
                meta = json.load(f)
            dates = sorted(set(m.get('date') for m in meta if m.get('date')))
            target_iso = target_date.isoformat()
            if target_iso in dates:
                return dates.index(target_iso) + 1
            else:
                prior_dates = [d for d in dates if d < target_iso]
                return len(prior_dates) + 1
    except Exception:
        pass
    return 1


def find_latest_podcast(target_date=None):
    files = sorted(Path(OUT_DIR).glob('*.podcast.md'), reverse=True)
    if target_date:
        for f in files:
            if target_date.isoformat() in f.name:
                return f
        return None
    return files[0] if files else None


from config import get_gemini_key, get_gemini_model

def gemini_api_request(prompt, system_instruction=None):
    """
    Realiza la petición directamente a la API de Google Gemini (probando gemini-2.5-flash, gemini-3.1-flash-lite, gemini-3.1-flash-lite-preview y gemini-flash-latest).
    """
    key = get_gemini_key()
    if not key:
        return None

    preferred = get_gemini_model('gemini-2.5-flash')
    models_to_try = []
    for m in (preferred, 'gemini-2.5-flash', 'gemini-3.1-flash-lite', 'gemini-3.1-flash-lite-preview', 'gemini-flash-latest'):
        if m and m not in models_to_try:
            models_to_try.append(m)

    backoff_delays = (5, 15)

    for model in models_to_try:
        gen_config = {
            "temperature": 0.65,
            "maxOutputTokens": 16384
        }
        if model == 'gemini-2.5-flash':
            gen_config["thinkingConfig"] = {"thinkingBudget": 0}

        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_config
        }
        if system_instruction:
            body["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        for attempt in range(len(backoff_delays) + 1):
            try:
                resp = requests.post(url, json=body, timeout=110, proxies={'http': None, 'https': None})
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get('candidates', [])
                    if candidates and 'content' in candidates[0]:
                        parts = candidates[0]['content'].get('parts', [])
                        text_parts = [
                            p['text'] for p in parts
                            if isinstance(p, dict) and 'text' in p and not p.get('thought')
                        ]
                        if not text_parts:
                            text_parts = [p['text'] for p in parts if isinstance(p, dict) and 'text' in p]
                        combined = ''.join(text_parts).strip()
                        if combined:
                            print(f"  ✅ Guion generado exitosamente con Google Gemini ({model})")
                            return combined
                elif resp.status_code in (429, 500, 503):
                    if attempt < len(backoff_delays):
                        wait_s = backoff_delays[attempt]
                        print(f"  ⏳ Google Gemini ({model}) devolvió HTTP {resp.status_code}; reintentando en {wait_s}s...")
                        time.sleep(wait_s)
                        continue
                    print(f"  ⚠️ Google Gemini ({model}) agotó reintentos con HTTP {resp.status_code}: {resp.text[:180]}")
                    break
                else:
                    print(f"  ⚠️ Google Gemini ({model}) respondió con código {resp.status_code}: {resp.text[:180]}")
                    break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt < len(backoff_delays):
                    wait_s = backoff_delays[attempt]
                    print(f"  ⏳ Error de conexión/timeout con Google Gemini ({model}): {e}; reintentando en {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                print(f"  ⚠️ Error conectando con Google Gemini ({model}): {e}")
                break
            except Exception as e:
                print(f"  ⚠️ Error conectando con Google Gemini ({model}): {e}")
                break

    return None


def openai_compatible_request(prompt, system_instruction=None):
    """
    Petición de respaldo al proveedor OpenAI compatible (Ollama local en :11434, llama-server en :8090, OpenRouter, Groq).
    """
    base_url, api_key, model_name = get_llm_config()
    endpoints = [(base_url, api_key, model_name)]
    if '11434' not in base_url:
        endpoints.append(('http://127.0.0.1:11434/v1', 'ollama', 'qwen2.5:3b'))

    messages = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    from openai import OpenAI
    try:
        import httpx2 as httpx_mod
    except ImportError:
        try:
            import httpx as httpx_mod
        except ImportError:
            httpx_mod = None

    for ep_url, ep_key, ep_model in endpoints:
        print(f"  🤖 Solicitando guion al LLM de respaldo ({ep_model}) en {ep_url}...")
        is_direct = any(x in ep_url for x in ['127.0.0.1', 'localhost', '100.', '192.168.', '10.'])
        for attempt in range(2):
            try:
                http_client = httpx_mod.Client(trust_env=False) if (is_direct and httpx_mod) else None
                client = OpenAI(
                    base_url=ep_url,
                    api_key=ep_key,
                    http_client=http_client,
                    timeout=600.0
                )
                extra_body = {"options": {"num_ctx": 8192}} if '11434' in ep_url else None
                resp = client.chat.completions.create(
                    model=ep_model,
                    messages=messages,
                    temperature=0.6,
                    max_tokens=3000,
                    extra_body=extra_body
                )
                content = resp.choices[0].message.content
                if content and content.strip():
                    print(f"  ✅ Respuesta recibida exitosamente de {ep_model}")
                    return content.strip()
            except Exception as e:
                err_str = str(e)
                print(f"  Error en petición a {ep_model} (intento {attempt + 1}/2): {err_str[:220]}")
                if 'exceed_context_size_error' in err_str:
                    break
                time.sleep(3)

    print("  ❌ Se agotaron todos los reintentos con el proveedor LLM de respaldo.")
    return None


def llm_request(prompt, system_instruction=None):
    """
    Estrategia de doble motor:
    1. Intenta primero Google Gemini (alta capacidad narrativa, vocabulario fotográfico en español).
    2. Si Google falla o no está disponible, cae al motor local (Ollama / llama-server).
    """
    sys_content = system_instruction or (
        "Eres ROBERTO, el único narrador, director y guionista del podcast diario 'Punto de Vista', el espacio de cultura fotográfica en español.\n"
        "Debes estructurar tu respuesta EXACTAMENTE en TRES SECCIONES separadas por los marcadores obligatorios:\n"
        "Un título periodístico en español en la primera línea (sin etiquetas ni comillas)\n"
        f"{TITLE_MARKER}\n"
        "Un resumen editorial en español de 2 párrafos para la web y el feed RSS\n"
        f"{LOCUTABLE_MARKER}\n"
        "El guion locutable íntegro narrado exclusivamente por [ROBERTO] y dividido en bloques ágiles mediante ---RAFAGA---\n\n"
        "REGLAS CRÍTICAS INQUEBRANTABLES:\n"
        "1. UN SOLO NARRADOR: Todo el episodio lo conduce únicamente [ROBERTO]. No existe ningún otro locutor.\n"
        "2. ESTRUCTURA COMPLETA POR BLOQUES: Desarrolla TODOS los bloques informativos incluidos en el dossier del usuario respetando su orden y división (máximo 3 noticias por bloque del mismo medio), separados únicamente entre grandes bloques por ---RAFAGA---. NUNCA omitas bloques del dossier ni pongas ---RAFAGA--- tras cada noticia suelta.\n"
        "3. 100% EN ESPAÑOL NATURAL: Traduce e integra en español todos los titulares y conceptos. Prohibido leer títulos largos en inglés o francés y prohibido usar muletillas mecánicas como 'En primer lugar', 'Luego', 'Continuamos con' o 'Ahora'.\n"
        "4. NUNCA escribas acotaciones, plantillas ni instrucciones literales del prompt (como '(Saludo cálido...)', '(Desarrollo fluido...)' o 'Escribe aquí...') dentro del título, resumen o texto de [ROBERTO]."
    )

    print("  🌐 [Motor Primario] Intentando generación con Google Gemini...")
    content = gemini_api_request(prompt, system_instruction=sys_content)
    if content:
        return content

    print("  🛡️ [Motor Respaldo] Google Gemini no disponible o con error. Pasando al LLM local...")
    return openai_compatible_request(prompt, system_instruction=sys_content)


# Alias para compatibilidad
gemini_request = llm_request


def parse_digest_markdown(filepath):
    """Parsea el archivo digest-{fecha}.podcast.md extrayendo todos los artículos con su texto completo."""
    if not os.path.exists(filepath):
        return []
    try:
        with open(filepath, encoding='utf-8') as f:
            content = f.read()
    except Exception:
        return []

    sections = re.split(r'\n###\s+', content)
    articles = []
    for sec in sections[1:]:
        lines = sec.split('\n')
        source = lines[0].strip()
        body = '\n'.join(lines[1:])
        parts = re.split(r'\n\*\*([^*]+)\*\*\n', body)
        if len(parts) > 1:
            for i in range(1, len(parts), 2):
                title = parts[i].strip()
                text = parts[i+1].strip() if i+1 < len(parts) else ''
                author_match = re.search(r'Fotógrafos?:\s*([^\n]+)', text)
                author = author_match.group(1).strip() if author_match else ''
                is_arch = bool(re.search(r'JOYA DEL ARCHIVO|FLASHBACK HISTÓRICO', text, re.I))
                articles.append({
                    'source': source,
                    'title': title,
                    'photographer': author,
                    'summary': text[:600],
                    'full_text': text,
                    'is_archive': is_arch,
                    'is_archive_flashback': is_arch
                })
        else:
            articles.append({
                'source': source,
                'title': lines[0],
                'photographer': '',
                'summary': body[:600],
                'full_text': body
            })
    return articles


def _is_promo_or_noise_article(a):
    title = (a.get('title') or a.get('title_es') or '').strip().lower()
    if not title or len(title) < 5:
        return True
    noise = (
        'special subscription offer',
        'subscription offer',
        'draft by ',
        'summer is here',
        "c'est l'été",
        "c’est l’été",
        'black friday',
        'cyber monday',
        'gift guide',
        'discount code',
        'coupon',
    )
    return any(p in title for p in noise)


def _strip_boilerplate(text):
    if not text:
        return ''
    t = re.sub(r'<[^>]+>', ' ', str(text))
    t = re.sub(r'Cet article\s+.*?\s+est apparu en premier.*$', '', t, flags=re.IGNORECASE)
    t = re.sub(r'The post\s+.*?\s+appeared first on.*$', '', t, flags=re.IGNORECASE)
    t = re.sub(r'\[…\]|\[\.\.\.\]', ' ', t)
    t = re.sub(r'&#8217;|&apos;', "'", t)
    t = re.sub(r'&#8211;|&#8212;|&mdash;|&ndash;', '–', t)
    t = re.sub(r'&#\d+;|&nbsp;', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


def _ensure_article_spanish(a):
    """Garantiza que cada artículo tenga título y resumen traducidos al español para el guion."""
    orig_title = _strip_boilerplate(a.get('title') or '')
    title_es = _strip_boilerplate(a.get('title_es') or '')
    raw_sum = _strip_boilerplate(a.get('summary_es') or a.get('summary') or a.get('full_text_es') or a.get('full_text') or '')

    try:
        from translator import translate_text
        if orig_title and not title_es:
            tr_t = translate_text(orig_title, is_html=False)
            if tr_t and tr_t.strip():
                title_es = tr_t.strip()
        if raw_sum and not a.get('summary_es'):
            snippet = raw_sum[:500]
            tr_s = translate_text(snippet, is_html=False)
            if tr_s and tr_s.strip():
                raw_sum = tr_s.strip()
    except Exception:
        pass

    a['title_original'] = orig_title
    a['title_es'] = title_es or orig_title
    a['title'] = a['title_es']
    a['summary_es'] = raw_sum[:500]
    a['summary'] = a['summary_es']
    if not a.get('full_text'):
        a['full_text'] = raw_sum
    return a


def get_articles_for_day(target_date_str=None):
    """Obtiene, filtra, deduplica y traduce al español los artículos del día recopilando todas las noticias publicadas en las últimas 24 horas de cada medio."""
    target_dt = date.fromisoformat(target_date_str) if target_date_str else date.today()
    target_iso = target_dt.isoformat()
    yesterday_iso = date.fromordinal(target_dt.toordinal() - 1).isoformat()

    raw_candidates = []

    # 1. Leer de archive.db (priorizando traducciones y metadatos enriquecidos)
    if os.path.exists(DB_PATH):
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("""
                SELECT id, url, source, title, title_es, photographer, published_date,
                       summary, summary_es, full_text, full_text_es, image_url
                FROM articles
                WHERE published_date IN (?, ?)
                ORDER BY published_date DESC, id DESC
            """, (target_iso, yesterday_iso))
            rows = [dict(r) for r in c.fetchall()]
            if len(rows) < 6:
                c.execute("""
                    SELECT id, url, source, title, title_es, photographer, published_date,
                           summary, summary_es, full_text, full_text_es, image_url
                    FROM articles
                    WHERE published_date != ''
                    ORDER BY published_date DESC, id DESC
                    LIMIT 25
                """)
                fallback_rows = [dict(r) for r in c.fetchall()]
                for fr in fallback_rows:
                    if fr.get('published_date') not in (target_iso, yesterday_iso):
                        fr['is_archive'] = True
                rows.extend(fallback_rows)
            conn.close()
            raw_candidates.extend(rows)
        except Exception as e:
            print(f'  ⚠️ Error leyendo archive.db: {e}')

    # 2. Complementar con el digest generado para esta fecha (incluye newsletters por email)
    digest_path = os.path.join(OUT_DIR, f'digest-{target_iso}.podcast.md')
    if os.path.exists(digest_path):
        parsed = parse_digest_markdown(digest_path)
        for a in parsed:
            if len(a.get('full_text', '')) > 20:
                raw_candidates.append(a)

    # 3. Filtrar ruido promocional, deduplicar y recopilar todas las noticias de las últimas 24h
    seen_keys = set()
    by_source = {}
    newsletters = []

    for a in raw_candidates:
        if _is_promo_or_noise_article(a):
            continue
        url_key = (a.get('url') or a.get('link') or '').strip().lower()
        t_orig = re.sub(r'\W+', '', (a.get('title') or '').lower())[:45]
        t_es = re.sub(r'\W+', '', (a.get('title_es') or '').lower())[:45]
        if (url_key and url_key in seen_keys) or (t_orig and t_orig in seen_keys) or (t_es and t_es in seen_keys):
            continue
        if url_key:
            seen_keys.add(url_key)
        if t_orig:
            seen_keys.add(t_orig)
        if t_es:
            seen_keys.add(t_es)

        art_pub = str(a.get('published_date') or a.get('date') or '')[:10]
        if art_pub and art_pub not in (target_iso, yesterday_iso) and not a.get('is_archive'):
            a['is_archive'] = True

        if is_newsletter_item(a):
            newsletters.append(_ensure_article_spanish(a))
            continue

        src_norm = normalize_source_name(a.get('source'))
        by_source.setdefault(src_norm, []).append(a)

    curated_articles = []
    for src_norm, src_items in by_source.items():
        # Ordenar dentro de cada medio priorizando artículos con autor y texto más completo
        src_items.sort(
            key=lambda x: (
                1 if x.get('photographer') else 0,
                len((x.get('full_text') or x.get('summary') or '').strip())
            ),
            reverse=True
        )
        # Recopilar todas las noticias publicadas en las últimas 24 horas del medio
        for chosen in src_items:
            curated_articles.append(_ensure_article_spanish(chosen))

    curated_articles.extend(newsletters[:2])
    return curated_articles


# --- Ponderación editorial por cadencia de publicación ---
SOURCE_CADENCE_WEIGHT = {
    # Publicación semanal / quincenal / baja frecuencia (Premio a la rareza/artesanal)
    'tpj': 1.6,
    'aperture': 1.6,
    'huck': 1.6,
    '1854': 1.6,
    'clavoardiendo': 1.6,
    'phroom': 1.6,
    'casualphotophile': 1.6,
    'shootitwithfilm': 1.4,

    # Publicación media (2-4 veces por semana)
    'blind': 1.2,
    'booooooom': 1.2,
    'asx': 1.2,
    'magnum': 1.2,
    'lensculture': 1.2,
    'featureshoot': 1.2,
    'aintbad': 1.2,

    # Publicación diaria / alto volumen
    'colossal': 1.0,
    'lomography': 1.0,
    '35mmc': 1.0,
    'c41': 1.0,
    'kosmofoto': 1.0,
    'odlp': 1.0,
    'emulsive': 1.0,
}


def get_recent_primary_sources(target_date, days=7, meta_path=META_PATH):
    """Devuelve un historial de fuentes que han sido tema principal en los últimos N días."""
    history = {}
    target_dt = date.fromisoformat(target_date) if isinstance(target_date, str) else target_date

    if os.path.exists(meta_path):
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            for m in meta:
                d_str = m.get('date')
                if not d_str:
                    continue
                try:
                    d = date.fromisoformat(d_str)
                    diff = (target_dt - d).days
                    if 0 < diff <= days:
                        src = (m.get('primary_source') or '').lower()
                        if src:
                            if src not in history or diff < history[src]:
                                history[src] = diff
                except Exception:
                    pass
        except Exception:
            pass

    # Complementar buscando en guiones anteriores si meta no tenía primary_source
    for i in range(1, days + 1):
        prev_d = date.fromordinal(target_dt.toordinal() - i)
        guion_p = os.path.join(OUT_DIR, f'podcast-{prev_d.isoformat()}.guion.txt')
        if os.path.exists(guion_p):
            try:
                txt = open(guion_p, encoding='utf-8').read()
                for src_id in SOURCE_CADENCE_WEIGHT.keys():
                    if src_id not in history and (f'[{src_id.upper()}]' in txt or f'MEDIO: {src_id.upper()}' in txt):
                        history[src_id] = i
            except Exception:
                pass

    return history


def get_rotation_factor(source_id, history):
    """Calcula el factor de rotación (penalización si ha salido recientemente, bonificación por frescura)."""
    s = (source_id or '').lower().strip()
    if s not in history:
        return 1.60  # No ha salido en los últimos días o nunca

    days_ago = history[s]
    if days_ago == 1:
        return 0.15  # Salió ayer -> penalización del 85%
    elif days_ago == 2:
        return 0.40  # Salió hace 2 días
    elif days_ago == 3:
        return 0.70  # Salió hace 3 días
    elif days_ago == 4:
        return 1.10
    elif days_ago == 5:
        return 1.35
    else:
        return 1.60


def extract_photographer_candidates(article):
    """Extrae posibles nombres propios de fotógrafos desde el campo photographer o desde el título."""
    names = []
    p = (article.get('photographer') or '').strip()
    if p and len(p.split()) >= 2 and len(p) < 45:
        names.append(p)

    title = article.get('title') or ''
    # Patrones comunes en títulos periodísticos de fotografía
    patterns = [
        r'(?:with|by|con|de|sobre|,)\s+([A-ZÁÉÍÓÚÑ][a-záéíóúñ]+\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)',
        r'^([A-ZÁÉÍÓÚÑ][a-záéíóúñ]+\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)(?:\s*[:—–\']|\s+Takes|\s+Shoots|\s+Hunts|\s+Herds|\s+repasa|\s+muestra)',
        r'([A-ZÁÉÍÓÚÑ][a-záéíóúñ]+\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)\’s\b'
    ]
    ignore = {'Blind Magazine', 'Feature Shoot', 'Casual Photophile', 'Photographic Journal', 'British Journal', 'Foto Colectania', 'Donostia Cuatro', 'New York', 'North Carolina', 'Sound Squad'}
    for pat in patterns:
        for match in re.findall(pat, title):
            cand = match.strip()
            if cand not in ignore and cand not in names and len(cand.split()) >= 2 and len(cand) < 40:
                names.append(cand)
    return names


def find_monographic_counterpart(article, db_path=DB_PATH):
    """
    Busca si en archive.db existe otra obra del mismo fotógrafo.
    Devuelve (counterpart_dict, mode, author_name) donde mode es 'monografico_cruzado' o 'monografico_mismo_medio'.
    """
    if not os.path.exists(db_path) or not article:
        return None, None, None

    art_id = article.get('id', 0)
    art_url = article.get('url') or article.get('link') or ''
    art_title = (article.get('title') or '').strip()
    src = (article.get('source') or '').lower().strip()

    names = extract_photographer_candidates(article)
    if not names:
        return None, None, None

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    # Nivel 1: Monográfico Cruzado (otro medio)
    for name in names:
        try:
            c.execute("""
                SELECT id, url, source, title, photographer, published_date, summary, full_text
                FROM articles
                WHERE id != ? AND url != ? AND title != ? AND LOWER(source) != ?
                  AND (photographer LIKE ? OR title LIKE ? OR summary LIKE ?)
                ORDER BY id DESC LIMIT 1
            """, (art_id, art_url, art_title, src, f'%{name}%', f'%{name}%', f'%{name}%'))
            row = c.fetchone()
            if row:
                conn.close()
                return dict(row), 'monografico_cruzado', name
        except Exception:
            pass

    # Nivel 2: Monográfico Mismo Medio (excepción: otra obra anterior diferente en la misma revista)
    for name in names:
        try:
            c.execute("""
                SELECT id, url, source, title, photographer, published_date, summary, full_text
                FROM articles
                WHERE id != ? AND url != ? AND title != ? AND LOWER(source) == ?
                  AND (photographer LIKE ? OR title LIKE ?)
                ORDER BY id DESC LIMIT 1
            """, (art_id, art_url, art_title, src, f'%{name}%', f'%{name}%'))
            row = c.fetchone()
            if row:
                conn.close()
                return dict(row), 'monografico_mismo_medio', name
        except Exception:
            pass

    conn.close()
    return None, None, None


def had_recent_monograph(target_date, days=3, meta_path=META_PATH):
    """Verifica si en los últimos N días ya se emitió un episodio monográfico."""
    target_dt = date.fromisoformat(target_date) if isinstance(target_date, str) else target_date
    if os.path.exists(meta_path):
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            for m in meta:
                d_str = m.get('date')
                if not d_str:
                    continue
                try:
                    d = date.fromisoformat(d_str)
                    diff = (target_dt - d).days
                    if 0 < diff <= days and m.get('monographic'):
                        return True
                except Exception:
                    pass
        except Exception:
            pass
    return False


def select_primary_article(articles, target_date=None, meta_path=META_PATH):
    """
    Selecciona el artículo protagonista del podcast aplicando los 4 baremos editoriales:
      1. Filtro del 50% de longitud relativa respecto al máximo del día.
      2. Factor de rotación reciente (penaliza repeticiones continuas).
      3. Bonus de cadencia (premia medios de publicación semanal/artesanal).
      4. Bonus Monográfico (premia proyectos con obra gemela del mismo autor, regulado cada 3 días).
    """
    if not articles:
        return None
    if len(articles) == 1:
        return articles[0]

    d = target_date or date.today()
    d_iso = d.isoformat() if isinstance(d, date) else str(d)
    history = get_recent_primary_sources(d_iso, days=7, meta_path=meta_path)
    recent_monograph = had_recent_monograph(d_iso, days=3, meta_path=meta_path)

    # 1. Medir longitudes
    lengths = []
    for a in articles:
        text = a.get('full_text') or a.get('summary') or ''
        lengths.append(len(text.strip()))

    max_len = max(lengths) if lengths else 0
    if max_len == 0:
        return articles[0]

    # Umbral del 50% (con un suelo mínimo absoluto de 600 caracteres)
    threshold = max(600, int(max_len * 0.50))
    candidates = []
    for a in articles:
        t_len = len((a.get('full_text') or a.get('summary') or '').strip())
        if t_len >= threshold:
            candidates.append((a, t_len))

    # Fallback si ningún artículo supera el suelo
    if not candidates:
        candidates = [(a, len((a.get('full_text') or a.get('summary') or '').strip())) for a in articles]

    print(f"\n  📊 Evaluación editorial de tema principal ({len(candidates)}/{len(articles)} superaron el corte del 50% [≥{threshold} chars]):")
    if recent_monograph:
        print("    ℹ️ Regulador Monográfico activo: Hubo monográfico en los últimos 3 días (bonus en pausa para alternancia temática).")

    scored = []
    for a, t_len in candidates:
        src = (a.get('source') or '').lower().strip()
        # Baremo 1: Base de longitud (1.0 a 1.4)
        len_ratio = min(1.0, t_len / max_len)
        base_score = 1.0 + (len_ratio - 0.5) * 0.8

        # Baremo 2: Factor de rotación
        rot_factor = get_rotation_factor(src, history)

        # Baremo 3: Bonus de cadencia
        cadence_bonus = SOURCE_CADENCE_WEIGHT.get(src, 1.2)

        # Baremo 4: Oportunidad Monográfica
        mono_match, mono_mode, mono_author = find_monographic_counterpart(a, DB_PATH)
        mono_bonus = 1.0
        mono_desc = "sin mono"
        if mono_match and not recent_monograph:
            if mono_mode == 'monografico_cruzado':
                mono_bonus = 1.40
                mono_desc = f"★ MONO-CRUZADO ({mono_author} en {mono_match.get('source', '').upper()})"
            elif mono_mode == 'monografico_mismo_medio':
                mono_bonus = 1.20
                mono_desc = f"★ MONO-MISMO-MEDIO ({mono_author})"
        elif mono_match and recent_monograph:
            mono_desc = f"mono-pausa ({mono_author})"

        total_score = base_score * rot_factor * cadence_bonus * mono_bonus
        scored.append((total_score, a, t_len, base_score, rot_factor, cadence_bonus, mono_bonus, mono_desc))

    scored.sort(key=lambda x: x[0], reverse=True)

    for sc, a, t_len, b_sc, r_fc, c_bn, m_bn, m_dsc in scored[:8]:
        src_name = a.get('source', '').upper()
        title = (a.get('title') or 'Sin título')[:38]
        days_ago = history.get(a.get('source', '').lower())
        rot_info = f"hace {days_ago}d" if days_ago else "fresco"
        print(f"    • [{src_name:10s}] {title:38s} | len:{t_len:5d} ({b_sc:.2f}) | rot:{r_fc:.2f} ({rot_info}) | cad:{c_bn:.2f} | {m_dsc} => SCORE: {sc:.3f}")

    winner = scored[0][1]
    return winner


def get_historical_counterpart(primary_article):
    """
    Busca en el archivo la contraparte histórica para el Linaje Visual:
      Nivel 1: Monográfico cruzado (mismo fotógrafo en otra revista).
      Nivel 2: Monográfico mismo medio (excepción: obra anterior diferente del autor).
      Nivel 3: Linaje conceptual y estético mediante sqlite-vec (o FTS5) en otra revista.
    """
    if not os.path.exists(DB_PATH) or not primary_article:
        return None, 'none'

    # Nivel 1 & 2: Intentar conexión monográfica de autor
    mono_match, mono_mode, mono_author = find_monographic_counterpart(primary_article, DB_PATH)
    if mono_match:
        mono_match['lineage_mode'] = mono_mode
        mono_match['author_name'] = mono_author
        return mono_match, mono_mode

    # Nivel 3: Búsqueda Semántica Vectorial en otra revista (sqlite-vec)
    try:
        import vector_search
        candidates = vector_search.find_visual_lineage(primary_article.get('id', 0), limit=2)
        if candidates:
            candidates[0]['lineage_mode'] = 'conceptual_vector'
            return candidates[0], 'conceptual_vector'
    except Exception:
        pass

    # Fallback por FTS5 en otra revista
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    title_words = re.findall(r'\b[a-zA-ZáéíóúÁÉÍÓÚñÑ]{4,}\b', (primary_article.get('title', '') + ' ' + (primary_article.get('summary') or '')).lower())
    stop_words = {'para', 'como', 'este', 'esta', 'sobre', 'desde', 'with', 'from', 'that', 'this', 'have', 'more', 'foto', 'photo'}
    filtered = [w for w in title_words if w not in stop_words][:5]

    counterparts = []
    if filtered:
        try:
            c.execute("""
                SELECT a.id, a.url, a.source, a.title, a.photographer, a.published_date, a.summary, a.full_text
                FROM articles_fts fts
                JOIN articles a ON a.id = fts.rowid
                WHERE articles_fts MATCH ? AND a.id != ? AND a.source != ?
                ORDER BY rank LIMIT 2;
            """, (' OR '.join(filtered), primary_article.get('id', 0), primary_article.get('source', '')))
            counterparts = [dict(r) for r in c.fetchall()]
        except Exception:
            pass

    if not counterparts:
        c.execute("""
            SELECT id, url, source, title, photographer, published_date, summary, full_text
            FROM articles
            WHERE id != ? AND source != ? AND summary != ''
            ORDER BY RANDOM() LIMIT 1;
        """, (primary_article.get('id', 0), primary_article.get('source', '')))
        counterparts = [dict(r) for r in c.fetchall()]

    conn.close()
    if counterparts:
        counterparts[0]['lineage_mode'] = 'conceptual_fts'
        return counterparts[0], 'conceptual_fts'
    return None, 'none'



SOURCE_NORMALIZATION = {
    'odlp': "L'Œil de la Photographie",
    "l'œil de la photographie": "L'Œil de la Photographie",
    "loeil": "L'Œil de la Photographie",
    '1854': 'British Journal of Photography (1854)',
    'british journal of photography (1854)': 'British Journal of Photography (1854)',
    'blind': 'Blind Magazine',
    'blind magazine': 'Blind Magazine',
    'lomography': 'Lomography Magazine',
    'lomography magazine': 'Lomography Magazine',
    'clavoardiendo': 'Clavoardiendo Magazine',
    'clavoardiendo magazine': 'Clavoardiendo Magazine',
    'booooooom': 'Booooooom',
    '35mmc': '35mmc',
    "ain't-bad": "Ain't-Bad",
    'aintbad': "Ain't-Bad",
    'shootitwithfilm': 'Shoot It With Film',
    'shoot it with film': 'Shoot It With Film',
    'emulsive': 'EMULSIVE',
    'aperture': 'Aperture',
    'magnum': 'Magnum Photos',
    'magnum photos': 'Magnum Photos',
    'asx': 'American Suburb X (ASX)',
    'casualphotophile': 'Casual Photophile',
    'phroom': 'Phroom Magazine',
    'c41': 'C41 Magazine',
    'featureshoot': 'Feature Shoot',
    'lensculture': 'LensCulture',
    'tpj': 'The Photographic Journal',
    'the photographic journal': 'The Photographic Journal',
    'colossal': 'Colossal',
    'fotonistas': 'Fotonistas / Fotoleter'
}


def is_newsletter_item(item):
    """Detecta si un artículo corresponde a un newsletter o correo recibido."""
    src = (item.get('source') or '').lower()
    tit = (item.get('title') or '').lower()
    txt = (item.get('full_text') or item.get('summary') or '').lower()
    return ('newsletter' in src or 'email' in src or 'fotonistas' in src or 'fotoleter' in src or
            'fotonistas' in tit or 'fotonistas' in txt[:350])

def normalize_source_name(raw_source):
    if not raw_source:
        return 'Otras publicaciones'
    clean = raw_source.strip().lower()
    return SOURCE_NORMALIZATION.get(clean, raw_source.strip())

def load_historical_challenges():
    """Carga la lista histórica de reflexiones y notas de cierre persistentes."""
    if os.path.exists(RETOS_PATH):
        try:
            with open(RETOS_PATH, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ Error cargando {RETOS_PATH}: {e}")
    return []

def save_historical_challenge(date_str, ep_num, reflection_text):
    """Guarda la reflexión de cierre del episodio en el registro histórico persistente."""
    if not reflection_text:
        return
    retos = load_historical_challenges()
    retos = [r for r in retos if r.get('date') != date_str]
    retos.append({
        'date': date_str,
        'episode': ep_num,
        'reflection': reflection_text.strip(),
        'theme': reflection_text[:120].replace('\n', ' ').strip()
    })
    try:
        tmp_retos = RETOS_PATH + '.tmp'
        with open(tmp_retos, 'w', encoding='utf-8') as f:
            json.dump(retos, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp_retos, 0o664)
        except Exception:
            pass
        os.replace(tmp_retos, RETOS_PATH)
        print(f"  ✅ Reflexión registrada en {RETOS_PATH} (total acumulado: {len(retos)})")
    except Exception as e:
        print(f"  ⚠️ Error guardando reflexión en {RETOS_PATH}: {e}")

def extract_closing_reflection(locutable):
    """Extrae la reflexión final formulada por Roberto en el bloque de cierre."""
    blocks = re.split(r'---RAFAGA---|\[RAFAGA\]|---PAUSA---|\[PAUSA\]', locutable)
    if not blocks:
        return ""
    last_block = blocks[-1]
    clean_last = re.sub(r'\[ROBERTO\]', '', last_block, flags=re.IGNORECASE).strip()
    return clean_last[-500:].strip()

extract_challenge_text = extract_closing_reflection

def build_editorial_podcast_prompt(articles, primary, historical, episode_date, ep_num, museum_piece=None, facet_prompts=None):
    """Construye el prompt editorial para un único narrador (ROBERTO) siguiendo las directrices del programa:
    1. Recopilar todas las noticias publicadas en las últimas 24 horas de cada medio.
    2. Dedicar una media de ~33 segundos por noticia (~75-85 palabras/noticia).
    3. Nunca narrar más de 3 noticias en un mismo bloque temático:
       - Si un medio tiene 9 noticias, se le dedican 3 bloques sucesivos (máx 3 noticias/bloque).
       - Si 3 medios tienen una sola noticia cada uno, se agrupan en un bloque de 3 noticias.
       - Medida general: agrupar ~3 noticias por bloque (o 1 a 5 si son noticias individuales breves).
    4. Noticias antiguas / joyas de archivo: se sitúan en un BLOQUE INDEPENDIENTE, advirtiendo explícitamente al oyente.
    5. Fotonewsletter: último bloque informativo tipo TRÁILER, planteando la disyuntiva pero sin destripar su contenido de valor.
    6. Cierre: SIN proyecto ni reto fotográfico, solo una reflexión general basada en las noticias del día y la despedida.
    """
    d = episode_date or date.today()
    fecha_completa = fmt_fecha_completa_es(d)

    # 1. Clasificar artículos en tres categorías:
    # A) Fotonewsletter / correos recibidos (Fotonistas)
    # B) Joyas antiguas de archivo (is_archive, is_archive_flashback o etiqueta en texto)
    # C) Noticias de actualidad de las últimas 24 horas
    newsletter_items = []
    archive_items = []
    fresh_by_source = {}

    for a in articles:
        txt_sample = str(a.get('summary') or '') + ' ' + str(a.get('full_text') or '')
        is_arch = (
            a.get('is_archive') or
            a.get('is_archive_flashback') or
            bool(re.search(r'JOYA DEL ARCHIVO|FLASHBACK HISTÓRICO', txt_sample, re.I))
        )
        if is_newsletter_item(a):
            newsletter_items.append(a)
        elif is_arch:
            archive_items.append(a)
        else:
            src_norm = normalize_source_name(a.get('source'))
            fresh_by_source.setdefault(src_norm, []).append(a)

    # 2. Configurar la partición en bloques de noticias de actualidad
    blocks = []  # Lista de tuplas: (tipo, titulo_bloque, [items])

    primary_src = normalize_source_name(primary.get('source')) if primary else ''
    sorted_fresh_sources = sorted(
        fresh_by_source.items(),
        key=lambda kv: (
            1 if kv[0] == primary_src else 0,
            len(kv[1]),
            sum(1 for it in kv[1] if it.get('photographer'))
        ),
        reverse=True
    )

    single_items = []
    for src_name, items in sorted_fresh_sources:
        if len(items) >= 3:
            # Medio con 3 o más noticias: dividir en bloques dedicados de máx 3 noticias
            # Ej: 9 noticias -> 3 bloques de 3 noticias.
            # Si hay sobrantes (ej: 4 o 5 noticias -> 1 bloque de 3, y las restantes van a noticias individuales)
            num_full_blocks = len(items) // 3
            remainder = len(items) % 3
            # Si remainder es 2 y solo hay 1 bloque completo, podemos hacer 1 bloque de 3 y 1 bloque de 2
            if num_full_blocks > 1 and remainder == 0:
                for b_i in range(num_full_blocks):
                    chunk = items[b_i * 3:(b_i + 1) * 3]
                    blocks.append(('medio_dedicado', f"Medio: {src_name} (Parte {b_i + 1} de {num_full_blocks})", chunk))
            elif num_full_blocks >= 1 and remainder > 0:
                for b_i in range(num_full_blocks):
                    chunk = items[b_i * 3:(b_i + 1) * 3]
                    blocks.append(('medio_dedicado', f"Medio: {src_name}" + (f" (Parte {b_i + 1})" if num_full_blocks > 1 else ""), chunk))
                for it in items[num_full_blocks * 3:]:
                    single_items.append((src_name, it))
            else:
                blocks.append(('medio_dedicado', f"Medio: {src_name}", items[:3]))
        else:
            for it in items:
                single_items.append((src_name, it))

    # Agrupar noticias individuales en bloques equilibrados de 2 a 5 noticias (media de 3)
    if single_items:
        if len(single_items) <= 5:
            medios_label = ", ".join(list(dict.fromkeys(s for s, _ in single_items)))
            blocks.append(('medios_individuales', f"Panorama de medios ({medios_label})", [it for _, it in single_items]))
        else:
            chunks = []
            curr = []
            for item_tuple in single_items:
                curr.append(item_tuple)
                if len(curr) == 3:
                    chunks.append(curr)
                    curr = []
            if curr:
                if len(curr) == 1 and chunks and len(chunks[-1]) > 2:
                    # Pasar un elemento del bloque anterior para evitar un bloque de 1 solo elemento
                    moved = chunks[-1].pop()
                    curr.insert(0, moved)
                chunks.append(curr)
            for ch in chunks:
                medios_label = ", ".join(list(dict.fromkeys(s for s, _ in ch)))
                blocks.append(('medios_individuales', f"Panorama de medios ({medios_label})", [it for _, it in ch]))

    # Bloque de Archivo Histórico si hay noticias antiguas / joyas recuperadas
    if archive_items:
        blocks.append(('archivo_historico', "Joyas del Archivo Histórico de la Fotografía", archive_items[:3]))

    # Bloque de Fotonewsletter si hay newsletters recibidos
    if newsletter_items:
        blocks.append(('fotonewsletter', "Buzón de Fotonistas (Fotonewsletter)", newsletter_items[:1]))

    total_news_count = sum(len(items) for _, _, items in blocks)

    # 3. Titulares para el avance de apertura (tomar hasta 3 noticias destacadas de portada)
    teaser_lines = []
    seen_teaser = 0
    for b_type, b_title, b_items in blocks:
        if b_type in ('medio_dedicado', 'medios_individuales') and b_items and seen_teaser < 3:
            it = b_items[0]
            src_lbl = it.get('source') or b_title
            tit_es = it.get('title_es') or it.get('title', 'Sin título')
            aut = it.get('photographer')
            aut_str = f" de {aut}" if aut else ""
            teaser_lines.append(f"  • En {src_lbl}: «{tit_es}»{aut_str}")
            seen_teaser += 1
    teaser_block = "\n".join(teaser_lines) if teaser_lines else "  • Repaso a los principales proyectos fotográficos y miradas del día."

    # 4. Formatear el dossier estructurado en bloques informativos
    blocks_text = []
    for b_num, (b_type, b_title, b_items) in enumerate(blocks, 1):
        if b_type == 'medio_dedicado':
            blocks_text.append(f"=== BLOQUE {b_num}: {b_title.upper()} ({len(b_items)} noticias — Máximo 3 por bloque) ===")
            blocks_text.append(f"  (Narra este bloque en una intervención continua de [ROBERTO]. Dedica una media de ~33 segundos por noticia en español)")
            for it in b_items:
                tit_es = it.get('title_es') or it.get('title', 'Sin título')
                aut = it.get('photographer')
                aut_str = f" | Fotógrafo/a: {aut}" if aut else ""
                sum_es = (it.get('summary_es') or it.get('summary') or it.get('full_text', ''))[:350].replace('\n', ' ')
                blocks_text.append(f"    - Noticia: «{tit_es}»{aut_str}")
                blocks_text.append(f"      Resumen editorial: {sum_es}")
        elif b_type == 'medios_individuales':
            blocks_text.append(f"=== BLOQUE {b_num}: {b_title.upper()} ({len(b_items)} noticias individuales agrupadas) ===")
            blocks_text.append(f"  (Narra este bloque en una intervención continua de [ROBERTO], conectando con transiciones naturales de radio los distintos medios)")
            for it in b_items:
                src_it = normalize_source_name(it.get('source'))
                tit_es = it.get('title_es') or it.get('title', 'Sin título')
                aut = it.get('photographer')
                aut_str = f" | Fotógrafo/a: {aut}" if aut else ""
                sum_es = (it.get('summary_es') or it.get('summary') or it.get('full_text', ''))[:350].replace('\n', ' ')
                blocks_text.append(f"    - [{src_it}] «{tit_es}»{aut_str}")
                blocks_text.append(f"      Resumen editorial: {sum_es}")
        elif b_type == 'archivo_historico':
            blocks_text.append(f"=== BLOQUE {b_num}: ARCHIVO HISTÓRICO Y JOYAS DEL PASADO ({len(b_items)} artículo{'s' if len(b_items) > 1 else ''}) ===")
            blocks_text.append(f"  ⚠️ REGLA ESTRICTA DE LOCUCIÓN: Haz saber de forma clara y explícita al oyente que estas noticias NO son de las últimas 24 horas, sino rescates o joyas del archivo histórico.")
            for it in b_items:
                src_it = normalize_source_name(it.get('source'))
                tit_es = it.get('title_es') or it.get('title', 'Sin título')
                aut = it.get('photographer')
                aut_str = f" | Fotógrafo/a: {aut}" if aut else ""
                sum_es = (it.get('summary_es') or it.get('summary') or it.get('full_text', ''))[:350].replace('\n', ' ')
                blocks_text.append(f"    - [{src_it} · Archivo] «{tit_es}»{aut_str}")
                blocks_text.append(f"      Resumen: {sum_es}")
        elif b_type == 'fotonewsletter':
            nl = b_items[0]
            nl_tit = nl.get('title_es') or nl.get('title', 'Carta de la comunidad')
            nl_sum = (nl.get('summary_es') or nl.get('summary') or '')[:350].replace('\n', ' ')
            blocks_text.append(f"=== BLOQUE {b_num}: FOTONEWSLETTER / BUZÓN DE FOTONISTAS ===")
            blocks_text.append(f"  ⚠️ REGLA ESTRICTA DE LOCUCIÓN: Presenta esta carta como un TRÁILER cinematográfico.")
            blocks_text.append(f"  Despierta expectativas y plantea como en un tráiler la disyuntiva o el dilema de la carta, pero SIN revelar ni destripar su contenido de valor ni dar la solución, para motivar la suscripción y lectura.")
            blocks_text.append(f"    - Asunto de la carta: «{nl_tit}»")
            blocks_text.append(f"      Pistas del tema: {nl_sum}")
        blocks_text.append("")

    grouped_blocks_str = "\n".join(blocks_text)

    # Cálculo dinámico de palabras esperadas:
    # ~80 palabras por noticia (~33 segundos) + 60 palabras bienvenida + 85 palabras reflexión cierre + 60 trailer newsletter si hay
    base_words = total_news_count * 80
    min_words = base_words + 140
    max_words = base_words + 300
    num_blocks = len(blocks)

    return f"""Eres ROBERTO, el único narrador y director del podcast diario 'Punto de vista', el programa de actualidad y cultura fotográfica en español.
Tu estilo de locución es el de la mejor radio cultural española: cercano, ágil, culto, apasionado y muy fluido, sin resultar nunca denso ni robótico.

Fecha de hoy: {fecha_completa} (Episodio #{ep_num}).

TITULARES DESTACADOS PARA EL AVANCE DE APERTURA:
{teaser_block}

DOSSIER DE NOTICIAS YA TRADUCIDO AL ESPAÑOL Y ORGANIZADO EN {num_blocks} BLOQUE(S) TEMÁTICOS:
{grouped_blocks_str}

REGLAS ESTRICTAS DE CONFECCIÓN DEL GUION (OBLIGATORIAS):
1. UN SOLO NARRADOR ([ROBERTO]):
   - Todo el episodio lo narra exclusivamente [ROBERTO].
2. ESTRUCTURA EN EXACTAMENTE {num_blocks} BLOQUES TEMÁTICOS SEPARADOS POR ---RAFAGA---:
   - El programa consta de:
     * 1 bloque de apertura (saludo cálido y avance de titulares del día, ~60 palabras).
     * ---RAFAGA---
     * EXACTAMENTE {num_blocks} bloque(s) informativos según el dossier anterior, cada uno separado por ---RAFAGA---.
     * 1 bloque de cierre (reflexión general y despedida, ~80-100 palabras).
   - NUNCA narres más de 3 noticias en un mismo bloque si pertenecen al mismo medio (respeta la división del dossier).
   - En bloques de noticias individuales de varios medios, agrupa de 1 a 5 noticias fluidamente con transiciones orgánicas.
   - Si se incluye el bloque de Archivo Histórico, haz saber de forma explícita al oyente que se trata de un rescate del archivo histórico y no de noticias de las últimas 24 horas.
   - En el bloque de Fotonewsletter, plantea la disyuntiva o el debate como en un tráiler, despertando expectación pero SIN destripar su contenido de valor.
   - PROHIBIDO poner `---RAFAGA---` tras cada noticia suelta: la etiqueta `---RAFAGA---` SOLO se coloca entre los grandes bloques indicados ({num_blocks + 1} ráfagas en total en todo el guion).
3. CIERRE SIN PROYECTO NI RETO FOTOGRÁFICO:
   - PROHIBIDO proponer proyectos prácticos, retos fotográficos, ejercicios técnicos ni desafíos ("Hoy te reto a...").
   - Cierra únicamente con una REFLEXIÓN GENERAL basada en una o varias de las noticias comentadas en el día, sintetizando miradas e inspiraciones fotográficas.
   - Despide con calidez: "Cargad baterías o carretes, y nos escuchamos mañana. ¡Buenas fotos!".
4. DURACIÓN Y RITMO (~33 SEGUNDOS POR NOTICIA):
   - Destina una media de al menos 33 segundos por noticia (~75-85 palabras por noticia).
   - Para este episodio con {total_news_count} noticias, la extensión total del guion locutable debe rondar entre {min_words} y {max_words} palabras, con ritmo radiofónico vivo y pausado.
5. FLUIDEZ Y TRADUCCIÓN 100% AL ESPAÑOL:
   - PROHIBIDO usar muletillas mecánicas de enumeración como "En primer lugar", "Luego", "Continuamos con", "Ahora" o "Por otro lado" al iniciar párrafos. Usa transiciones orgánicas de radio ("Abrimos hoy las páginas de...", "Esa misma mirada documental late en...", "Viajamos ahora hasta...", "Y antes de la pausa, nos asomamos a...").
   - Todos los títulos de obras, libros y exposiciones deben decirse traducidos al español con naturalidad.
   - Adapta la fonética de las cabeceras para que suenen naturales en español: escribe "El Ojo de la Fotografía" (para L'Œil de la Photographie), "la revista Buum" (para Booooooom), "Colosal" (para Colossal), "treinta y cinco milímetros ce" (para 35mmc), "Blaind Magacín" (para Blind Magazine), "Lens Cúlchur" (para LensCulture).

FORMATO EXACTO DE SALIDA (RESPONDE ÚNICAMENTE CON ESTAS 3 SECCIONES SIN TEXTO EXTRA):
Escribe aquí en la primera línea un título periodístico y atractivo en español para el episodio (sin comillas ni etiquetas)
{TITLE_MARKER}
Escribe aquí un resumen editorial de 2 párrafos en español para la web y el feed RSS, sintetizando los temas principales del día y la reflexión final.
{LOCUTABLE_MARKER}
[ROBERTO]
¡Hola, muy buenas! Bienvenidos a Punto de vista, vuestra cita diaria con la cultura visual y la fotografía de autor. Hoy es {fecha_completa}, arrancamos el episodio número {ep_num}... (Saludo cálido y avance ágil de titulares en ~60 palabras).

---RAFAGA---

[ROBERTO]
(Desarrollo fluido del BLOQUE 1 INFORMATIVO: ~180-240 palabras).

---RAFAGA---

... (BLOQUES SIGUIENTES SEPARADOS CADA UNO POR ---RAFAGA---) ...

---RAFAGA---

[ROBERTO]
(Cierre final: Reflexión general inspirada en las noticias del día en ~80-100 palabras, conectando miradas, y despedida cálida: "Cargad baterías o carretes, y nos escuchamos mañana. ¡Buenas fotos!").
"""

def normalize_speaker_tags(text):
    """Normaliza cualquier variación en el marcado del locutor al estándar canónico [ROBERTO]."""
    if not text:
        return text

    def _sub_speaker(m):
        rest = m.group('rest').strip() if 'rest' in m.groupdict() and m.group('rest') else ''
        if rest:
            return f'\n[ROBERTO]\n{rest}'
        return '\n[ROBERTO]\n'

    text = re.sub(r'(?mi)^[ \t]*---+\s*(?P<speaker>ROBERTO|BEATRIZ|NICOL[AÁ]S|CLARA)\s*---+[ \t]*(?P<rest>.*)$', _sub_speaker, text)
    text = re.sub(r'(?mi)^[ \t]*(?:\*{1,2}|_{1,2})?\[\s*(?P<speaker>ROBERTO|BEATRIZ|NICOL[AÁ]S|CLARA)\s*\](?:\*{1,2}|_{1,2}|:)?[ \t]*(?P<rest>.*)$', _sub_speaker, text)
    text = re.sub(r'(?mi)^[ \t]*(?:\*{1,2}|_{1,2})?(?P<speaker>ROBERTO|BEATRIZ|NICOL[AÁ]S|CLARA)(?:\*{1,2}|_{1,2})?:[ \t]*(?P<rest>.*)$', _sub_speaker, text)
    text = re.sub(r'(?mi)^[ \t]*(?:\*{1,2}|_{1,2})?(?P<speaker>ROBERTO|BEATRIZ|NICOL[AÁ]S|CLARA)(?:\*{1,2}|_{1,2})?[ \t]*$', _sub_speaker, text)

    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def sanitize_locutable_script(locutable):
    """Limpia marcadores residuales, elimina frases repetidas consecutivas y asegura formato limpio."""
    if not locutable:
        return ''

    # 1. Eliminar posibles restos de marcadores de sección
    locutable = re.sub(r'(?mi)^.*?(?:---TITLE---|TITLE---|---LOCUTABLE---|LOCUTABLE---).*$', '', locutable)
    locutable = normalize_speaker_tags(locutable)

    # 2. Dividir por ráfagas y limpiar cada bloque
    raw_blocks = re.split(r'---RAFAGA---|\[RAFAGA\]|---PAUSA---|\[PAUSA\]', locutable)
    cleaned_blocks = []
    seen_paragraphs = set()

    for b in raw_blocks:
        b_txt = re.sub(r'\[ROBERTO\]', '', b, flags=re.IGNORECASE).strip()
        if not b_txt:
            continue
        paras = [p.strip() for p in b_txt.split('\n') if p.strip()]
        dedup_paras = []
        for p in paras:
            norm_p = re.sub(r'\W+', '', p.lower())
            if len(norm_p) > 25 and norm_p in seen_paragraphs:
                continue
            if len(norm_p) > 25:
                seen_paragraphs.add(norm_p)
            dedup_paras.append(p)
        if dedup_paras:
            cleaned_blocks.append('\n\n'.join(dedup_paras))

    if not cleaned_blocks:
        return locutable

    formatted_blocks = [f"[ROBERTO]\n{b}" for b in cleaned_blocks]
    return "\n\n---RAFAGA---\n\n".join(formatted_blocks)

def parse_summary(summary, fallback_title=''):
    podcast_title = ''
    resumen = ''
    locutable = summary
    remaining = summary

    if TITLE_MARKER in remaining:
        pre, post = remaining.split(TITLE_MARKER, 1)
        podcast_title = pre.strip()
        remaining = post
    else:
        # Por si el modelo escribió TITLE--- sin los guiones iniciales
        m_broken = re.search(r'(?m)^[ \t]*-*TITLE---+[ \t]*$', remaining)
        if m_broken:
            podcast_title = remaining[:m_broken.start()].strip()
            remaining = remaining[m_broken.end():].strip()

    if LOCUTABLE_MARKER in remaining:
        loc_parts = remaining.rsplit(LOCUTABLE_MARKER, 1)
        locutable = loc_parts[1].strip()
        resumen_candidate = loc_parts[0].strip()
        if not resumen:
            resumen = resumen_candidate
    else:
        m_loc_broken = re.search(r'(?m)^[ \t]*-*LOCUTABLE---+[ \t]*$', remaining)
        if m_loc_broken:
            resumen = remaining[:m_loc_broken.start()].strip()
            locutable = remaining[m_loc_broken.end():].strip()
        else:
            resumen = remaining.strip()

    locutable = normalize_speaker_tags(locutable)

    speaker_match = re.search(r'\[ROBERTO\]', locutable, re.IGNORECASE)
    if speaker_match:
        preamble = locutable[:speaker_match.start()].strip()
        if preamble:
            if not resumen or resumen == podcast_title:
                resumen = preamble
            locutable = locutable[speaker_match.start():].strip()

    locutable = sanitize_locutable_script(locutable)

    # Limpiar título de cualquier artefacto o marcador
    def _clean_title_candidate(cand):
        if not cand:
            return ''
        c = cand.strip().splitlines()[0].strip()
        c = re.sub(r'^(?:#+\s*)?(?:Título|Titulo|Episodio\s*\d+\s*[·:-])?\s*', '', c, flags=re.IGNORECASE)
        c = re.sub(r'[-*#"_`«»]', '', c).strip()
        if re.search(r'escribe aqu[ií]|t[ií]tulo period[ií]stico y atractivo|period[ií]stico y atractivo para el episodio', c, re.IGNORECASE):
            return ''
        if re.fullmatch(r'(?:TITLE|LOCUTABLE|RAFAGA|ROBERTO|\W)*', c, flags=re.IGNORECASE) or len(c) < 6:
            return ''
        return c

    podcast_title = _clean_title_candidate(podcast_title)

    if not podcast_title and resumen:
        for ln in resumen.split('\n'):
            cand = _clean_title_candidate(ln)
            if cand and len(cand) <= 120:
                podcast_title = cand
                break

    if not podcast_title:
        podcast_title = _clean_title_candidate(fallback_title) or 'Miradas y actualidad fotográfica del día'

    resumen = re.sub(r'(?mi)^.*?(?:TITLE---|LOCUTABLE---).*$', '', resumen).strip()
    if not resumen or len(resumen) < 40:
        # Extraer los primeros párrafos locutables como resumen de respaldo
        plain_loc = re.sub(r'\[ROBERTO\]|---RAFAGA---', '', locutable).strip()
        resumen = ' '.join(plain_loc.split()[:85]) + '…'

    return podcast_title, resumen, locutable


def validate_podcast_script(locutable, expected_speakers=None, total_news_count=None):
    """Quality Gate: Valida que el guion contenga exclusivamente las intervenciones de Roberto,
    separadores ---RAFAGA--- entre bloques, la reflexión general de cierre y despedida (sin retos fotográficos)."""
    clean = normalize_speaker_tags(locutable)
    pattern = re.compile(r'\[ROBERTO\]', re.IGNORECASE)
    turns = [t.strip() for t in pattern.split(clean) if t.strip()]

    errors = []
    if not turns:
        errors.append("No se encontró ninguna intervención del locutor [ROBERTO].")

    rafagas = re.findall(r'---RAFAGA---|\[RAFAGA\]', clean)
    if len(rafagas) < 2:
        errors.append(f"Se requieren separadores ---RAFAGA--- entre bloques (detectados: {len(rafagas)}).")

    placeholder_re = re.compile(
        r'(?:saludo cálido y avance ágil|desarrollo fluido del bloque|cierre final:\s*reflexión general|'
        r'escribe aquí(?:\s+en la primera línea)?\s+un título|escribe aquí un resumen editorial|'
        r'bloques siguientes separados cada uno)',
        re.IGNORECASE
    )
    if placeholder_re.search(clean):
        errors.append("El guion contiene instrucciones o plantillas literales del prompt sin redactar.")

    # Verificar que el bloque final incluya la reflexión general y despedida
    last_turn = turns[-1] if turns else ""
    has_despedida = bool(re.search(r'\b(?:mañana|fotos|escuchamos|carretes|baterías|reflexi[óo]n|mirada|imagen|fotograf[íi]a)\b', last_turn, re.IGNORECASE))
    if not has_despedida:
        errors.append("El bloque final debe incluir la reflexión general del día y la despedida de Roberto.")

    # Verificar que NO imponga retos mecánicos forzados
    has_reto_inadecuado = bool(re.search(r'\b(?:hoy te reto a|el reto fotográfico de hoy consiste en|te propongo este reto|tu reto de hoy|el reto del día es)\b', last_turn, re.IGNORECASE))
    if has_reto_inadecuado:
        errors.append("El cierre no debe incluir un reto o proyecto fotográfico impuesto; debe ser una reflexión general sobre las noticias.")

    total_len = sum(len(t) for t in turns)
    total_words = len(re.findall(r'\b\w+\b', ' '.join(turns)))
    if total_news_count and total_news_count >= 5:
        min_words_required = max(550, int(total_news_count * 45))
        if total_words < min_words_required:
            errors.append(f"El guion es demasiado corto para {total_news_count} noticias ({total_words} palabras; mínimo requerido: {min_words_required}).")
    elif total_len < 1200:
        errors.append(f"El texto locutable es demasiado corto ({total_len} caracteres).")

    is_valid = len(errors) == 0
    return is_valid, errors, {'ROBERTO': turns}

def get_day_music(target_date=None):
    d = target_date or date.today()
    weekday = d.weekday()  # 0=Lunes, 6=Domingo
    day_patterns = [
        'day_0_lunes.mp3',
        'day_1_martes.mp3',
        'day_2_miercoles.mp3',
        'day_3_jueves.mp3',
        'day_4_viernes.mp3',
        'day_5_sabado.mp3',
        'day_6_domingo.mp3'
    ]
    track_name = day_patterns[weekday]
    track_path = os.path.join(DIR, 'assets', 'mp3', track_name)
    if os.path.exists(track_path):
        return track_path
    fallback = os.path.join(DIR, 'assets', 'mp3', 'bg_lofi.mp3')
    return fallback if os.path.exists(fallback) else None


def clean_text(t):
    t = normalize_speaker_tags(t)
    # 1. Eliminar emojis y símbolos decorativos
    t = re.sub(r'[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF'
               r'\U0001F1E0-\U0001F1FF\U0001F900-\U0001F9FF\U0001FA00-\U0001FA6F'
               r'\U0001FA70-\U0001FAFF\u2702-\u27B0\u24C2-\U0001F251'
               r'\U0001F004\u2600-\u26FF\uFE0F]', '', t)
    # 2. Eliminar marcas markdown e HTML
    t = re.sub(r'!\[[^\]]*\]\([^)]+\)', '', t)
    t = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', t)
    t = re.sub(r'<\/?[^>]+>', '', t)
    t = re.sub(r'\*\*(.+?)\*\*', r'\1', t)
    t = re.sub(r'\*(.+?)\*', r'\1', t)
    t = re.sub(r'[_*~`#]', '', t)

    # 3. Entidades HTML
    t = re.sub(r'&#8217;|&apos;', "'", t)
    t = re.sub(r'&#8211;|&#8212;|&mdash;|&ndash;', ' ', t)
    t = re.sub(r'&#\d+;', '', t)
    t = t.replace('\\', '')
    t = re.sub(r'\|', ' ', t)

    # 4. Suavizar signos que provocan pausas artificiales en Edge-TTS (AlvaroNeural):
    # IMPORTANTE: convertimos a ESPACIO, no a coma. La coma hace que el motor TTS
    # pause, cortando frases que en español son continuas. El espacio mantiene el flujo.
    # - Rayas y guiones largos aislados -> espacio
    t = re.sub(r'\s*[—–]\s*', ' ', t)
    t = re.sub(r'\s+-\s+', ' ', t)
    # - Puntos suspensivos -> punto simple (pausa larga innecesaria)
    t = re.sub(r'\.{2,}', '.', t)
    # - Dos puntos y punto y coma -> espacio (no coma: evitar pausa artificial)
    t = re.sub(r'[:;]', ' ', t)
    # - Paréntesis, corchetes, llaves y comillas tipográficas -> eliminados (protegiendo tags de locutor y pausa)
    valid_tags = ['[ROBERTO]', '[BEATRIZ]', '[NICOLAS]', '[PAUSA]', '---PAUSA---', '[RAFAGA]', '---RAFAGA---']
    for idx, tag in enumerate(valid_tags):
        t = re.sub(re.escape(tag), f'__TAG_{idx}__', t, flags=re.IGNORECASE)
    t = re.sub(r'[(){}\[\]"«»""]', '', t)
    for idx, tag in enumerate(valid_tags):
        t = t.replace(f'__TAG_{idx}__', tag)

    # 5. Normalizar puntuaciones repetidas y espacios
    t = re.sub(r',\s*,+', ',', t)
    t = re.sub(r'\.\s*\.+', '.', t)
    t = re.sub(r',\s*\.', '.', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def generate_audio(text, out_path, episode_date=None):
    bg_music = get_day_music(episode_date)
    base_tmp_dir = os.path.join(DIR, 'tmp_audio')
    os.makedirs(base_tmp_dir, exist_ok=True)
    tmp_dir = os.path.join(base_tmp_dir, f'mix_{os.getpid()}')
    os.makedirs(tmp_dir, exist_ok=True)

    venv_edge = os.path.join(DIR, 'venv', 'bin', 'edge-tts')
    edge_tts_bin = venv_edge if os.path.exists(venv_edge) else 'edge-tts'

    clean = sanitize_locutable_script(text)
    clean = re.sub(r'\bnewsletters\b', 'niusleters', clean, flags=re.IGNORECASE)
    clean = re.sub(r'\bnewsletter\b', 'niusleter', clean, flags=re.IGNORECASE)
    clean = re.sub(r'\bcolossal\b', 'colosal', clean, flags=re.IGNORECASE)
    clean = re.sub(r'\bbooooooom\b', 'buum', clean, flags=re.IGNORECASE)

    raw_blocks = re.split(r'---PAUSA---|\[PAUSA\]|---RAFAGA---|\[RAFAGA\]', clean)
    blocks = [b.strip() for b in raw_blocks if b.strip()]

    if not blocks:
        blocks = [clean.strip()]

    if TTS_ENGINE == 'kokoro' and os.path.exists(KOKORO_ONNX) and os.path.exists(KOKORO_VOICES):
        print(f'  Generando locución (Kokoro-82M, voz={VOICE_CAST["ROBERTO"]}) en {len(blocks)} bloque(s)...')
    else:
        print(f'  Generando locución ({TTS_VOICE}, rate={TTS_RATE}) en {len(blocks)} bloque(s)...')

    if not bg_music or not os.path.exists(bg_music):
        try:
            plain_all = adapt_text_phonetics(clean_text(re.sub(r'\[ROBERTO\]', '', clean, flags=re.IGNORECASE)))
            subprocess.run([
                edge_tts_bin,
                '--voice', TTS_VOICE,
                f'--rate={TTS_RATE}',
                '--text', plain_all,
                '--write-media', out_path
            ], check=True, capture_output=True, text=True, timeout=180)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return True
        except Exception as e:
            print(f'  Error edge-tts: {e}')
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return False

    try:
        voice_files = []
        kokoro_instance = None
        if TTS_ENGINE == 'kokoro' and os.path.exists(KOKORO_ONNX) and os.path.exists(KOKORO_VOICES):
            try:
                import soundfile as sf
                from kokoro_onnx import Kokoro
                kokoro_instance = Kokoro(KOKORO_ONNX, KOKORO_VOICES)
                print(f'  🎙️ Usando motor Kokoro-82M (Roberto: {VOICE_CAST["ROBERTO"]})...')
            except Exception as ek:
                print(f'  ⚠️ No se pudo inicializar Kokoro ({ek}), usando Edge-TTS...')

        for i, b in enumerate(blocks):
            wav_block = os.path.join(tmp_dir, f'v_{i}.wav')
            block_txt = re.sub(r'\[(ROBERTO|BEATRIZ|NICOL[AÁ]S|CLARA)\]', '', b, flags=re.IGNORECASE).strip()
            if not block_txt:
                continue

            turn_spoken = adapt_text_phonetics(clean_text(block_txt))
            if not turn_spoken:
                continue

            t_wav = os.path.join(tmp_dir, f'b_{i}_t_0.wav')
            synthesized = False

            if kokoro_instance:
                try:
                    samples, sr = kokoro_instance.create(turn_spoken, voice=VOICE_CAST['ROBERTO'], speed=1.0, lang="es")
                    sf.write(t_wav, samples, sr)
                    subprocess.run(['ffmpeg', '-y', '-i', t_wav, '-ar', '44100', '-ac', '2', wav_block], check=True, capture_output=True, timeout=60)
                    voice_files.append(wav_block)
                    synthesized = True
                except Exception as ex_k:
                    print(f'  ⚠️ Error Kokoro en bloque {i}: {ex_k}')

            if not synthesized:
                raw_mp3 = os.path.join(tmp_dir, f'b_{i}_raw.mp3')
                subprocess.run([
                    edge_tts_bin,
                    '--voice', TTS_VOICE,
                    f'--rate={TTS_RATE}',
                    '--text', turn_spoken,
                    '--write-media', raw_mp3
                ], check=True, capture_output=True, text=True, timeout=120)
                subprocess.run([
                    'ffmpeg', '-y', '-i', raw_mp3,
                    '-ar', '44100', '-ac', '2', wav_block
                ], check=True, capture_output=True, timeout=60)
                voice_files.append(wav_block)

        # 1. Intro musical ágil (7s, fade in 1.0s, fade out 2.0s)
        intro_wav = os.path.join(tmp_dir, 'intro.wav')
        subprocess.run([
            'ffmpeg', '-y', '-ss', '00:00:00', '-i', bg_music, '-t', '7',
            '-af', 'afade=t=in:ss=0:d=1.0,afade=t=out:st=5.0:d=2.0,volume=0.24',
            '-ar', '44100', '-ac', '2', intro_wav
        ], check=True, capture_output=True, timeout=60)

        # 2. Ráfaga entre bloques (3.5s, fade in 0.6s, fade out 1.2s)
        inter_wav = os.path.join(tmp_dir, 'inter.wav')
        subprocess.run([
            'ffmpeg', '-y', '-ss', '00:00:20', '-i', bg_music, '-t', '3.5',
            '-af', 'afade=t=in:ss=0:d=0.6,afade=t=out:st=2.3:d=1.2,volume=0.24',
            '-ar', '44100', '-ac', '2', inter_wav
        ], check=True, capture_output=True, timeout=60)

        # 3. Outro musical (8s, fade in 1.2s, fade out 2.8s)
        outro_wav = os.path.join(tmp_dir, 'outro.wav')
        subprocess.run([
            'ffmpeg', '-y', '-ss', '00:00:45', '-i', bg_music, '-t', '8',
            '-af', 'afade=t=in:ss=0:d=1.2,afade=t=out:st=5.2:d=2.8,volume=0.24',
            '-ar', '44100', '-ac', '2', outro_wav
        ], check=True, capture_output=True, timeout=60)

        # Ensamblar secuencia
        sequence = [intro_wav]
        for i, vf in enumerate(voice_files):
            sequence.append(vf)
            if i < len(voice_files) - 1:
                sequence.append(inter_wav)
        sequence.append(outro_wav)

        inputs = []
        filter_inputs = ''
        for idx, fpath in enumerate(sequence):
            inputs.extend(['-i', fpath])
            filter_inputs += f'[{idx}:a]'

        cmd = ['ffmpeg', '-y'] + inputs + [
            '-filter_complex', f'{filter_inputs}concat=n={len(sequence)}:v=0:a=1,loudnorm=I=-16:TP=-1.5:LRA=11[outa]',
            '-map', '[outa]',
            '-b:a', '192k',
            out_path
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=240)
        try:
            os.chmod(out_path, 0o664)
        except Exception:
            pass

        shutil.rmtree(tmp_dir, ignore_errors=True)
        return True

    except Exception as e:
        print(f'  ⚠️ Error al mezclar cortinillas: {e}. Fallback a audio directo...')
        shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            plain_all = adapt_text_phonetics(clean_text(re.sub(r'\[ROBERTO\]', '', clean, flags=re.IGNORECASE)))
            subprocess.run([
                edge_tts_bin,
                '--voice', TTS_VOICE,
                f'--rate={TTS_RATE}',
                '--text', plain_all,
                '--write-media', out_path
            ], check=True, capture_output=True, text=True, timeout=180)
            return True
        except Exception as err:
            print(f'  Error fallback: {err}')
            return False


def tag_audio(audio_path, title):
    tmp = audio_path + '.tagged.mp3'
    try:
        subprocess.run([
            'ffmpeg', '-y', '-i', audio_path,
            '-metadata', 'title=' + title,
            '-metadata', 'artist=Punto de vista Podcast',
            '-metadata', 'album=Punto de vista Podcast',
            '-metadata', 'album_artist=Punto de vista Podcast',
            '-codec', 'copy',
            tmp,
        ], check=True, capture_output=True, text=True, timeout=60)
        os.replace(tmp, audio_path)
        return True
    except Exception as e:
        print(f'  ⚠️ No se pudo etiquetar el audio: {e}')
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def send_telegram(text, parse_mode='HTML'):
    if not TG_TOKEN or not TG_CHAT_ID:
        return None
    url = f'https://api.telegram.org/bot{TG_TOKEN}/sendMessage'
    try:
        resp = requests.post(url, json={
            'chat_id': TG_CHAT_ID,
            'text': text,
            'parse_mode': parse_mode,
            'disable_web_page_preview': True
        }, timeout=30, proxies={'http': None, 'https': None})
        return resp.json()
    except requests.RequestException as e:
        print(f'  Error Telegram: {e}')
        return None


def send_telegram_audio(audio_path, caption='', filename='podcast.mp3', cover_path=None, title='', performer='Punto de vista', duration=0):
    if not TG_TOKEN or not TG_CHAT_ID:
        return None
    url = f'https://api.telegram.org/bot{TG_TOKEN}/sendAudio'
    sess = requests.Session()
    sess.trust_env = False

    # 1. Vía rápida y fiable: enviar mediante URL pública servida por Caddy en puntodevista.click
    base_mp3 = os.path.basename(audio_path)
    if base_mp3.startswith('podcast-') and base_mp3.endswith('.mp3') and '-test' not in base_mp3:
        mtime = int(os.path.getmtime(audio_path)) if os.path.exists(audio_path) else int(time.time())
        pub_audio_url = f'https://puntodevista.click/podcast/{base_mp3}?v={mtime}'
        payload = {
            'chat_id': TG_CHAT_ID,
            'audio': pub_audio_url,
            'performer': performer,
        }
        if caption:
            payload['caption'] = caption
        if title:
            payload['title'] = title
        if duration:
            payload['duration'] = int(duration)
        if cover_path:
            base_cov = os.path.basename(cover_path)
            payload['thumbnail'] = f'https://puntodevista.click/podcast/{base_cov}?v={mtime}'
        try:
            resp = sess.post(url, json=payload, timeout=35, proxies={'http': None, 'https': None})
            data_json = resp.json()
            if data_json.get('ok'):
                return data_json
        except Exception as e_url:
            print(f'  ⚠️ Aviso envío Telegram por URL ({e_url}), intentando subida directa...')

    # 2. Fallback por subida multipart directa
    try:
        with open(audio_path, 'rb') as af:
            files = {'audio': (filename, af, 'audio/mpeg')}
            cover_fh = open(cover_path, 'rb') if (cover_path and os.path.exists(cover_path)) else None
            if cover_fh:
                files['thumbnail'] = ('cover.jpg', cover_fh, 'image/jpeg')
            data = {'chat_id': TG_CHAT_ID}
            if caption:
                data['caption'] = caption
            if title:
                data['title'] = title
            if performer:
                data['performer'] = performer
            if duration:
                data['duration'] = int(duration)
            try:
                resp = sess.post(url, data=data, files=files, timeout=120)
                return resp.json()
            finally:
                if cover_fh:
                    cover_fh.close()
    except requests.RequestException as e:
        print(f'  Error Telegram audio: {e}')
        return None


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    is_test = '--test' in sys.argv or os.environ.get('TEST_RUN') == '1'
    is_dry = '--dry-run' in sys.argv
    clean_args = [a for a in sys.argv[1:] if a not in ('--test', '--dry-run')]
    today = date.fromisoformat(clean_args[0]) if clean_args else date.today()
    ep_num = get_episode_number(today)
    test_tag = " [MODO PRUEBA]" if is_test else ""
    print(f'[{ts}] daily_podcast (Roberto - 4 Actos){test_tag} · {today} (Ep #{ep_num})')

    # 1. Recuperar artículos de la fecha
    articles = get_articles_for_day(today.isoformat())
    if not articles:
        podcast_file = find_latest_podcast(today)
        if podcast_file:
            print(f'  Leyendo artículos desde digest file: {podcast_file.name}')
            raw_text = podcast_file.read_text(encoding='utf-8')
            articles = [{'title': 'Digest ' + today.isoformat(), 'source': 'FOTO', 'summary': raw_text[:4000], 'full_text': raw_text}]

    if not articles:
        print(f'  ❌ No hay artículos para {today}')
        sys.exit(1)

    # 2. Identificar protagonista y linaje histórico con los 4 baremos editoriales
    primary = select_primary_article(articles, today, META_PATH)
    historical, lineage_mode = get_historical_counterpart(primary)
    is_monographic = lineage_mode in ('monografico_cruzado', 'monografico_mismo_medio')

    print(f"\n  🎯 Proyecto protagonista elegido: [{primary.get('source', '').upper()}] {primary.get('title')}")
    if historical:
        print(f"  🧬 Linaje histórico ({lineage_mode}): [{historical.get('source', '').upper()}] {historical.get('title')}")

    # Búsqueda de Linaje de Museo / Archivo Internacional
    museum_piece = None
    try:
        keywords = []
        if primary.get('photographer'):
            keywords.append(primary.get('photographer'))
        title_words = re.findall(r'\b[a-zA-ZáéíóúÁÉÍÓÚñÑ]{4,}\b', primary.get('title', ''))
        keywords.extend(title_words[:3])
        museum_piece = get_museum_treasure(keywords=keywords)
        if museum_piece:
            print(f"  🏛️ Joya de Museo / Archivo: [{museum_piece.get('institution')}] {museum_piece.get('title')} ({museum_piece.get('photographer')})")
    except Exception as e:
        print(f"  ⚠️ No se pudo obtener pieza de museo: {e}")

    # Búsqueda de facetas especiales (Fotolibro, Laboratorio/Química, Convocatorias/Becas)
    facets = analyze_daily_facets(articles, primary=primary)
    facet_prompts = build_editorial_facet_prompts(facets)
    if facets.get('call'):
        print(f"  🎯 Convocatoria / Beca detectada: [{facets['call'].get('award_or_grant')}] {facets['call'].get('title')}")
    if facets.get('book'):
        print(f"  📖 Fotolibro detectado: [{facets['book'].get('publisher')}] {facets['book'].get('title')}")
    if facets.get('lab'):
        print(f"  🧪 Laboratorio / Química detectada: {facets['lab'].get('matched_terms')} - {facets['lab'].get('title')}")

    # 3. Construir prompt y llamar al LLM (llama-server local / OpenAI-compatible)
    prompt = build_editorial_podcast_prompt(
        articles, primary, historical, today, ep_num,
        museum_piece=museum_piece, facet_prompts=facet_prompts
    )
    if is_dry:
        print("\n--- PROMPT PREVIEW (--dry-run) ---")
        lines = prompt.splitlines()
        for idx, l in enumerate(lines):
            if any(k in l for k in ['🏛️', 'JOYA DEL ARCHIVO', 'LINAJE DE MUSEO', 'ACTO 2:', 'PROYECTO PROTAGONISTA', '🎯 RADAR', '📖 ENFOQUE FOTOLIBRO', '🧪 RINCÓN DE LABORATORIO']):
                print(f"  {l}")
                for sub in lines[idx+1:idx+9]:
                    if sub.strip().startswith(('1.', '2.', '3.', '4.', 'Debes estructurar')):
                        break
                    print(f"    {sub}")
        print("--- FIN PROMPT PREVIEW ---")
        return
    max_attempts = 2
    summary = None
    podcast_title, resumen, locutable = '', '', ''
    validation_errors = []

    for attempt in range(1, max_attempts + 1):
        if attempt == 1:
            print('  Enviando prompt editorial al LLM...')
            summary = llm_request(prompt)
        else:
            print(f'  🔄 Reintento {attempt}/{max_attempts}: Re-solicitando guion al LLM con corrección de reparto coral...')
            correction_note = (
                f"\n\n⚠️ CORRECCIÓN OBLIGATORIA DE FORMATO (EL INTENTO ANTERIOR FUE RECHAZADO):\n"
                f"La respuesta previa fue rechazada por los siguientes fallos:\n"
                + "\n".join(f"  * {err}" for err in validation_errors) +
                "\n\nINSTRUCCIONES ESTRICTAS:\n"
                "- Todo el texto locutable debe ser narrado exclusivamente por [ROBERTO].\n"
                "- Cada intervención debe comenzar estrictamente con la etiqueta [ROBERTO] en una línea nueva.\n"
                "- Separa cada bloque con una línea independiente que contenga: ---RAFAGA---\n"
                "- Al principio debes incluir el saludo y avance ágil de titulares.\n"
                "- Cierra el programa con una REFLEXIÓN GENERAL basada en las noticias y la despedida (SIN proyectos ni retos fotográficos)."
            )
            summary = llm_request(prompt + correction_note)

        if not summary:
            print('  ❌ No se obtuvo respuesta del proveedor LLM.')
            if attempt == max_attempts:
                sys.exit(1)
            continue

        fb_title = (primary.get('title_es') or primary.get('title') or '') if primary else ''
        podcast_title, resumen, locutable = parse_summary(summary, fallback_title=fb_title)
        is_valid, validation_errors, speaker_turns = validate_podcast_script(locutable, total_news_count=len(articles))

        if is_valid:
            spk_info = ", ".join(f"{k} ({len(v)} turnos, {sum(len(t) for t in v)} caracteres)" for k, v in sorted(speaker_turns.items()))
            print(f'  ✅ Quality Gate de locución superado: {spk_info}')
            break
        else:
            print(f'  ⚠️ Quality Gate falló en intento {attempt}/{max_attempts}:')
            for err in validation_errors:
                print(f'     - {err}')
            if attempt == max_attempts:
                print('  ❌ ERROR FATAL: El guion no cumple con los requisitos del reparto coral tras agotar los reintentos.')
                sys.exit(1)

    # 4. Guardar guiones para trazabilidad
    guion_filename = f'podcast-{today.isoformat()}-test.guion.txt' if is_test else f'podcast-{today.isoformat()}.guion.txt'
    guion_path = os.path.join(OUT_DIR, guion_filename)
    locutable_path = os.path.join(OUT_DIR, f'digest-{today.isoformat()}.locutable.txt')
    try:
        header = f"# Podcast Diario · {today.isoformat()} (Ep #{ep_num}){test_tag}\n# Título: {podcast_title}\n# Enfoque: {lineage_mode}\n\n"
        with open(guion_path, 'w', encoding='utf-8') as f:
            f.write(header + locutable)
        if not is_test:
            with open(locutable_path, 'w', encoding='utf-8') as f:
                f.write(header + locutable)
        print(f'  ✅ Guion guardado en: {guion_path}')
    except Exception as e:
        print(f'  ⚠️ Error guardando guion: {e}')

    challenge_snippet = extract_challenge_text(locutable)
    if not is_test:
        save_historical_challenge(today.isoformat(), ep_num, challenge_snippet)
        # Inyectar el resumen del podcast a los artículos del día en archive.db
        if resumen and os.path.exists(DB_PATH):
            try:
                conn_art = sqlite3.connect(DB_PATH)
                c_art = conn_art.cursor()
                for a in articles:
                    art_id = a.get('id')
                    art_url = a.get('url') or a.get('link')
                    if art_id:
                        c_art.execute("""
                            UPDATE articles
                            SET summary_es = COALESCE(summary_es, ?),
                                full_text_es = COALESCE(full_text_es, ?)
                            WHERE id = ? AND (summary_es IS NULL OR summary_es = '')
                        """, (resumen, resumen, art_id))
                    elif art_url:
                        c_art.execute("""
                            UPDATE articles
                            SET summary_es = COALESCE(summary_es, ?),
                                full_text_es = COALESCE(full_text_es, ?)
                            WHERE url = ? AND (summary_es IS NULL OR summary_es = '')
                        """, (resumen, resumen, art_url))
                conn_art.commit()
                conn_art.close()
                print('  ✅ Resumen del podcast vinculado a los artículos de la jornada en archive.db')
            except Exception as e_art:
                print(f'  ⚠️ Error asociando resumen de podcast a artículos: {e_art}')

    # 5. Generar audio
    clean_text_audio = clean_text(locutable)
    if not clean_text_audio:
        print('  ❌ No hay texto locutable para audio')
        sys.exit(1)

    os.makedirs(PODCAST_DIR, exist_ok=True)
    audio_filename = f'podcast-{today.isoformat()}-test.mp3' if is_test else f'podcast-{today.isoformat()}.mp3'
    audio_path = os.path.join(PODCAST_DIR, audio_filename)

    if generate_audio(clean_text_audio, audio_path, today):
        size = os.path.getsize(audio_path)
        print(f'  ✅ Audio generado ({size/1024:.0f} KB)')

        # Duración con ffprobe
        duration = 0
        try:
            probe = subprocess.run(
                ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', audio_path],
                capture_output=True, text=True, timeout=30
            )
            if probe.returncode == 0:
                duration = int(float(json.loads(probe.stdout)['format']['duration']))
        except Exception:
            duration = 0

        # Portada e imágenes
        day_image = ''
        img_path = os.path.join(OUT_DIR, f'digest-{today.isoformat()}.image')
        if os.path.exists(img_path):
            try:
                with open(img_path, encoding='utf-8') as f:
                    day_image = f.read().strip()
            except Exception:
                day_image = ''

        images = []
        images_path = os.path.join(OUT_DIR, f'digest-{today.isoformat()}.images.json')
        if os.path.exists(images_path):
            try:
                with open(images_path, encoding='utf-8') as f:
                    images = json.load(f)
            except Exception:
                images = []

        images = [img for img in images if img != day_image]
        if not day_image and images:
            day_image = random.choice(images)

        if not is_test:
            # Actualizar metadata
            meta = []
            if os.path.exists(META_PATH):
                try:
                    with open(META_PATH, encoding='utf-8') as f:
                        meta = json.load(f)
                except Exception:
                    meta = []
            meta = [m for m in meta if m.get('date') != today.isoformat()]
            entry = {
                'date': today.isoformat(),
                'description': resumen,
                'image': day_image,
                'images': images,
                'podcast_title': podcast_title,
                'primary_source': primary.get('source', ''),
                'primary_title': primary.get('title', ''),
                'monographic': is_monographic,
                'lineage_mode': lineage_mode,
                'historical_source': historical.get('source', '') if historical else '',
                'historical_title': historical.get('title', '') if historical else '',
                'museum_piece': {
                    'institution': museum_piece.get('institution', ''),
                    'title': museum_piece.get('title', ''),
                    'photographer': museum_piece.get('photographer', ''),
                    'date': museum_piece.get('date', ''),
                    'technique': museum_piece.get('technique', ''),
                    'curatorial_notes': museum_piece.get('curatorial_notes', ''),
                    'image_url': museum_piece.get('image_url', ''),
                    'museum_url': museum_piece.get('museum_url', ''),
                } if museum_piece else None,
                'facets': {
                    'book': facets.get('primary_book') or (facets.get('other_books')[0] if facets.get('other_books') else None),
                    'other_books': facets.get('other_books', []),
                    'lab': facets.get('lab'),
                    'call': facets.get('call'),
                },
                'size': size,
                'duration': duration,
            }
            meta.append(entry)
            tmp_meta = META_PATH + '.tmp'
            with open(tmp_meta, 'w', encoding='utf-8') as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp_meta, 0o664)
            except Exception:
                pass
            os.replace(tmp_meta, META_PATH)
            print(f'  ✅ Meta del podcast actualizado ({len(meta)} episodios, {duration}s, monográfico={is_monographic})')

            tag_title = clean_text(podcast_title) if podcast_title else f'Podcast {today.isoformat()}'
            tag_audio(audio_path, tag_title)

            if day_image:
                print('  Generando portada del episodio...')
                try:
                    subprocess.run([
                        sys.executable, os.path.join(DIR, 'make_podcast_cover.py'),
                        today.isoformat(), day_image
                    ], check=True, capture_output=True, text=True, timeout=60)
                    print('  ✅ Portada generada')
                except Exception as e:
                    print(f'  ⚠️ Error generando portada: {e}')

            # Telegram
            if os.environ.get('SKIP_TELEGRAM'):
                print('  SKIP_TELEGRAM=1, omitiendo Telegram')
            else:
                caption = f'🎙️ {fmt_fecha_es(today)}\n{clean_text(podcast_title)}'
                audio_filename_tg = f'Punto de vista - {today.isoformat()}.mp3'
                cover_file = os.path.join(DIR, f'podcast-cover-{today.isoformat()}.jpg')
                if not os.path.exists(cover_file):
                    cover_file = os.path.join(DIR, 'assets', 'covers', f'podcast-cover-{today.isoformat()}.jpg')
                send_telegram_audio(
                    audio_path,
                    caption=caption,
                    filename=audio_filename_tg,
                    cover_path=cover_file,
                    title=clean_text(podcast_title),
                    performer='Punto de vista',
                    duration=duration
                )
                print('  ✅ Audio enviado a Telegram')
        else:
            tag_title = f'[PRUEBA] {clean_text(podcast_title)}'
            tag_audio(audio_path, tag_title)
            print(f'\n🎉 [MODO PRUEBA] Episodio de prueba generado exitosamente:')
            print(f'  📁 Audio: {audio_path}')
            print(f'  ⏱️ Duración total: {duration}s ({duration // 60} min {duration % 60} seg)')
            print(f'  📝 Guion: {guion_path}')
            print(f'  ℹ️ No se ha modificado podcast_meta.json ni podcast.xml, ni se ha enviado a Telegram.')
    else:
        print('  ❌ Error al generar audio')
        sys.exit(1)


if __name__ == '__main__':
    main()
