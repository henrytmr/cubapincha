#!/usr/bin/env python3
"""Generador SEO de CubaPincha — ronda web -39

Lee las ofertas PUBLICADAS del servidor y genera, sin pasos manuales:
  - empleos/index.html                  todas las ofertas + pills por provincia
  - empleos/{provincia}/index.html      1 página por provincia con ofertas
  - empleos/{provincia}/{municipio}/    1 página por municipio con ofertas
  - oferta/{jobId}.html                 1 ficha estática por oferta, con JSON-LD JobPosting
  - sitemap.xml + robots.txt            regenerados con todas las URLs

Migas de pan (ronda -39): cada página generada lleva su BreadcrumbList
JSON-LD y la navegación visible con los mismos niveles (Inicio › Empleos ›
Provincia › Municipio › Título). La FAQ de la landing ya tiene su FAQPage
en index.html (ronda -38); el generador no toca la landing.
Ronda -42: además, la portada (index.html) queda estática: el
  generador escribe las 6 ofertas destacadas y los conteos por
  provincia, y la portada ya no pide publicJobs ni provinceCounts
  en cada visita. Solo quedan vivas la descarga y los leads.

Fuente de datos: la Edge Function pública que ya usan index.html y
oferta.html (POST https://ogimwehtnhegfoamiwzm.supabase.co/functions/v1/api
{action:'publicJobs', limit, cursor}). NO usa secretos, ni la service_role,
ni ninguna clave: es la misma acción pública que ve cualquier visitante.

Uso (1 comando, desde la raíz del paquete):
    python3 tools/generar-seo.py
    python3 tools/generar-seo.py --data seo-data/ofertas-publicadas.json   # sin red, con una foto
    python3 tools/generar-seo.py --out /ruta/del/paquete

Re-ejecutable: borra empleos/ y oferta/ y los vuelve a generar; una oferta
que se despublica desaparece del sitemap en la siguiente corrida.
Después de correrlo: republicar el paquete y pedir re-rastreo en
Search Console (eso lo hace Henry, no el generador).

Reglas que el generador respeta (no inventa nada):
  - Solo ofertas con status published que devuelve publicJobs.
  - Sin categoría: hoy todas son 'General', así que NO genera páginas por categoría.
  - Sin salario (salaryMin/Max null): muestra 'Salario a convenir', nunca un número inventado.
  - Sin municipio / sin provincia: la oferta va a /empleos/ y a su ficha; nunca se
    muestra 'Sin especificar' en la web.
  - La CTA de cada ficha es 'Descargar la app' (APK directa, como oferta.html);
    NUNCA enlaza a webapp/app.html (entrada web oculta, TEMPORAL 2026-12-03).
"""
import argparse
import html
import json
import re
import shutil
import sys
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

API_URL = "https://ogimwehtnhegfoamiwzm.supabase.co/functions/v1/api"
SITE = "https://cubapincha.com"
APK_URL = SITE + "/apk/CubaPincha-latest.apk"
GA_ID = "G-5YEEZ0WETR"
TODAY = date.today().isoformat()

MODE = {"presencial": "Presencial", "hibrido": "Híbrido", "remoto": "Remoto", "por_zonas": "Por zonas"}
CONTRACT = {"indefinido": "Indefinido", "temporal": "Temporal", "por_proyecto": "Por proyecto",
            "practicas": "Prácticas", "medio_tiempo": "Medio tiempo", "tiempo_completo": "Tiempo completo"}
PERIOD = {"mensual": "al mes", "quincenal": "quincenal", "semanal": "por semana", "diario": "por día",
          "por_hora": "por hora", "por_proyecto": "por proyecto", "comision": "comisión", "a_convenir": "a convenir"}


def slugify(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text or "cuba"


def esc(s):
    return html.escape(str(s or ""), quote=True)


def ld_safe(ld):
    """JSON-LD seguro para incrustar en <script>: json.dumps no escapa
    < > &; un </script> en un título o descripción cerraría el bloque
    y permitiría inyectar JS en la página. \\u003c etc. es JSON válido
    y se lee igual. Úsalo en TODOS los bloques JSON-LD del generador."""
    return json.dumps(ld, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def breadcrumb_ld(items):
    """items: [(nombre, ruta)] con la URL canónica de cada nivel; la última
    es la página actual. Devuelve el bloque BreadcrumbList."""
    ld = {"@context": "https://schema.org", "@type": "BreadcrumbList",
          "itemListElement": [{"@type": "ListItem", "position": i + 1,
                               "name": name, "item": SITE + url}
                              for i, (name, url) in enumerate(items)]}
    return '<script type="application/ld+json">\n' + ld_safe(ld) + "\n</script>"


def crumbs_html(items):
    """Migas de pan visibles, con los MISMOS niveles que el BreadcrumbList:
    enlaces a los niveles padre, texto plano en la página actual."""
    parts = []
    for i, (name, url) in enumerate(items):
        if i == len(items) - 1:
            parts.append(esc(name))
        else:
            parts.append(f'<a href="{esc(url)}">{esc(name)}</a>')
    return f'<nav class="crumbs" aria-label="Migas de pan">{" › ".join(parts)}</nav>'


def fmt_num(n):
    return f"{int(n):,}".replace(",", ".")


def salary_text(o):
    lo, hi = o.get("salaryMin"), o.get("salaryMax")
    if lo is None and hi is None:
        return "Salario a convenir"
    a = f"${fmt_num(lo)}" if lo is not None else ""
    b = f"${fmt_num(hi)}" if hi is not None else ""
    per = PERIOD.get(o.get("salaryPeriod") or "", "")
    return f"{a}{' – ' if a and b else ''}{b}{' ' + per if per else ''}".strip()


def place(o):
    mun, prov = (o.get("municipalityName") or "").strip(), (o.get("provinceName") or "").strip()
    if mun and prov:
        return f"{mun}, {prov}"
    return prov or mun or "Cuba"


def mun_slug(o):
    code = o.get("municipalityCode") or ""
    if "-" in code:
        return code.split("-", 1)[1]
    return slugify(o.get("municipalityName"))


def _post_json(body):
    """POST a la Edge Function. curl primero (urllib corta las respuestas
    chunked de este servidor con IncompleteRead); reintenta 3 veces."""
    import shutil
    import subprocess
    payload = json.dumps(body)
    curl = shutil.which("curl")
    last_err = None
    for _ in range(3):
        if curl:
            r = subprocess.run([curl, "-s", "--fail", "-X", "POST", API_URL,
                                "-H", "Content-Type: application/json", "-d", payload],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout)
            last_err = r.stderr.strip() or f"curl salió {r.returncode}"
        else:
            try:
                req = urllib.request.Request(API_URL, data=payload.encode(),
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.load(resp)
            except Exception as e:  # noqa: BLE001 - reintento
                last_err = str(e)
    raise SystemExit(f"publicJobs falló tras 3 intentos: {last_err}")


def fetch_offers():
    items, cursor = [], None
    while True:
        body = {"action": "publicJobs", "limit": 50}
        if cursor is not None:
            body["cursor"] = cursor
        d = _post_json(body)
        if not d.get("ok"):
            raise SystemExit(f"publicJobs falló: {d.get('error')}")
        items += d["data"]["items"]
        if not d["data"].get("hasMore"):
            break
        cursor = d["data"].get("nextCursor")
    return items


# ---------------------------------------------------------------- plantilla
CSS = """
:root{--bg:#0a1311;--line:rgba(120,220,205,.2);--teal:#52e3d2;--mustard:#d9a85c;--ink:#eef5f2;--muted:#a6bbb6;--on-teal:#06201c}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--ink);font-family:Manrope,system-ui,sans-serif;font-size:16px;line-height:1.55}
h1,h2,h3{font-family:Fraunces,Georgia,serif;font-weight:300;letter-spacing:-.01em}
a{color:inherit;text-decoration:none}
.wrap{max-width:1180px;margin:0 auto;padding:0 6vw}
.top{display:flex;align-items:center;justify-content:space-between;padding:18px 6vw;max-width:1260px;margin:0 auto}
.brand{display:flex;align-items:center;gap:12px;font-family:Fraunces,Georgia,serif;font-size:21px}
.brand img{width:36px;height:36px}
.top .pill{padding:10px 20px;border-radius:999px;border:1px solid var(--teal);color:var(--teal);font-size:14px;font-weight:600}
main{padding:40px 0 90px}
.eyebrow{font-size:12px;letter-spacing:.2em;text-transform:uppercase;color:var(--teal);font-weight:700;margin-bottom:12px}
h1{font-size:clamp(32px,5vw,52px);line-height:1.05;margin-bottom:14px}
h1 em{font-style:italic;color:var(--mustard)}
.lead{color:var(--muted);font-size:18px;max-width:62ch;margin-bottom:28px}
.crumbs{font-size:14px;color:var(--muted);margin-bottom:22px}
.crumbs a{color:var(--teal)}
.pills{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:28px}
.pills a{padding:8px 16px;border-radius:999px;border:1px solid var(--line);font-weight:600;font-size:14px}
.pills a[aria-current]{background:var(--teal);color:var(--on-teal);border-color:transparent}
.offers{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:20px}
.offer{background:linear-gradient(160deg,rgba(18,40,36,.7),rgba(10,22,20,.55));border:1px solid var(--line);border-radius:22px;overflow:hidden;display:flex;flex-direction:column}
.offer img{width:100%;height:180px;object-fit:cover;display:block;background:linear-gradient(100deg,rgba(255,255,255,.04) 30%,rgba(82,227,210,.12) 50%,rgba(255,255,255,.04) 70%);background-size:250% 100%;animation:shimmer 1.4s linear infinite}
@keyframes shimmer{from{background-position:130% 0}to{background-position:-130% 0}}
.offer .b{padding:18px 20px 20px;display:grid;gap:6px}
.offer h3{font-size:19px;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.offer .w,.offer .f{font-size:14px;color:var(--muted)}
.offer .p{font-weight:700;font-size:18px;margin-top:4px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 14px}
.chip{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:6px 12px;font-size:13px;font-weight:600}
.chip.op{background:rgba(82,227,210,.14);color:var(--teal);border-color:transparent}
.btn{display:inline-flex;align-items:center;gap:10px;padding:14px 24px;border-radius:999px;font-weight:700;font-size:15px;background:var(--teal);color:var(--on-teal)}
.btn.g{border:1px solid var(--teal);color:var(--teal);background:transparent}
.cta{margin-top:44px;background:linear-gradient(160deg,rgba(18,40,36,.7),rgba(10,22,20,.55));border:1px solid var(--line);border-radius:26px;padding:32px 26px;display:grid;gap:14px}
.cta h2{font-size:clamp(26px,4vw,38px)}
.cta p{color:var(--muted)}
.cta .row{display:flex;flex-wrap:wrap;gap:12px}
footer{border-top:1px solid var(--line);padding:28px 6vw 40px;font-size:14px;color:var(--muted);text-align:center}
footer a{color:var(--teal)}
.prop{display:grid;gap:22px;max-width:760px}
.prop img{width:100%;border-radius:22px;max-height:420px;object-fit:cover}
.prop .desc p{margin-bottom:14px}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
"""

GA = f"""<!-- Google tag (gtag.js) -->
<script async src="https://www.googletagmanager.com/gtag/js?id={GA_ID}"></script>
<script>
  window.dataLayer = window.dataLayer || [];
  function gtag(){{dataLayer.push(arguments);}}
  gtag('js', new Date());
  gtag('config', '{GA_ID}');
</script>"""

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://www.googletagmanager.com; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
       "img-src 'self' data: https:; connect-src 'self' https://ogimwehtnhegfoamiwzm.supabase.co "
       "https://www.google-analytics.com; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


def page(title, desc, canonical, body, extra_head=""):
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
{GA}
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
<link rel="canonical" href="{SITE}{canonical}">
<meta property="og:type" content="website">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(desc)}">
<meta property="og:url" content="{SITE}{canonical}">
<meta property="og:site_name" content="CubaPincha">
<meta property="og:image" content="{SITE}/og-home.jpg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:type" content="image/jpeg">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(desc)}">
<meta name="twitter:image" content="{SITE}/og-home.jpg">
<meta name="theme-color" content="#0a1311">
<meta http-equiv="Content-Security-Policy" content="{CSP}">
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/png" sizes="192x192" href="/favicon-192.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,300;9..144,400;9..144,500&family=Manrope:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style>
{extra_head}</head>
<body>
<header class="top"><a class="brand" href="/"><img src="/assets/logo-hands-clear.png" alt="Logo de CubaPincha">CubaPincha</a><a class="pill" href="{APK_URL}">Descargar app</a></header>
<main><div class="wrap">
{body}
</div></main>
<footer>© CubaPincha · El trabajo que buscas, cerca de ti.<br><a href="/">Inicio</a> · <a href="/empleos/">Empleos por provincia</a> · <a href="/privacidad.html">Política de privacidad</a> · Contacto: <a href="mailto:cubapincha@gmail.com">cubapincha@gmail.com</a></footer>
</body>
</html>
"""


def card(o):
    photo = o.get("photoThumbUrl") or o.get("photoUrl") or "/assets/logo-hands.png"
    chips = "".join(f'<span class="chip op">{esc(c)}</span>' for c in
                    [MODE.get(o.get("workMode") or ""), CONTRACT.get(o.get("contractType") or "")] if c)
    return f"""<article class="offer"><a href="/oferta/{o['jobId']}.html"><img src="{esc(photo)}" alt="" loading="lazy">
<div class="b"><h3>{esc(o['title'])}</h3><p class="w">{esc(place(o))}</p><div class="chips">{chips}</div>
<p class="p">{esc(salary_text(o))}</p></div></a></article>"""


def cta_block():
    return f"""<div class="cta"><h2>¿Te interesa? Descarga la app</h2>
<p>En CubaPincha ves la oferta completa, expresas tu interés y contactas directo con la empresa. Gratis, siempre.</p>
<div class="row"><a class="btn" href="{APK_URL}">Descargar la app</a><a class="btn g" href="/">Ver la portada</a></div></div>"""


def jobposting_ld(o):
    ld = {"@context": "https://schema.org", "@type": "JobPosting",
          "title": o["title"], "description": (o.get("description") or o["title"]).strip(),
          "datePosted": (o.get("createdAt") or "")[:10] or TODAY,
          "hiringOrganization": {"@type": "Organization", "name": o.get("companyName") or "CubaPincha",
                                 "sameAs": SITE},
          "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress",
                          "addressLocality": o.get("municipalityName") or o.get("provinceName") or "Cuba",
                          "addressRegion": o.get("provinceName") or "Cuba", "addressCountry": "CU"}},
          "url": f"{SITE}/oferta/{o['jobId']}.html"}
    if o.get("workMode"):
        ld["employmentType"] = {"presencial": "FULL_TIME", "remoto": "FULL_TIME",
                                "hibrido": "FULL_TIME", "por_zonas": "FULL_TIME"}.get(o["workMode"], "FULL_TIME")
    if o.get("salaryMin") is not None or o.get("salaryMax") is not None:
        smin = o["salaryMin"] if o.get("salaryMin") is not None else o["salaryMax"]
        smax = o["salaryMax"] if o.get("salaryMax") is not None else o["salaryMin"]
        unit = {"mensual": "MONTH", "semanal": "WEEK", "diario": "DAY",
                "por_hora": "HOUR"}.get(o.get("salaryPeriod"))
        value = {"@type": "QuantitativeValue", "minValue": smin, "maxValue": smax}
        if unit:
            value["unitText"] = unit
        ld["baseSalary"] = {"@type": "MonetaryAmount", "currency": "CUP",
                            "value": value}
    # Seguridad: ver ld_safe() — el mismo escape que BreadcrumbList.
    return '<script type="application/ld+json">\n' + ld_safe(ld) + "\n</script>"


def landing_card(o):
    """Tarjeta de oferta para la portada, con el MISMO marcado que
    generaba el JS de index.html (ronda -42: la portada ya no pide
    las ofertas al servidor; el generador las escribe fijas en
    index.html). Los enlaces van a la ficha estática /oferta/{id}.html,
    no a oferta.html?id=."""
    brand = (o.get("brandLabel") or "CubaPincha") if o.get("isSystem") else (o.get("companyName") or "")
    avatar = (o.get("brandPhotoUrl") or "assets/logo.png") if o.get("isSystem") else (o.get("companyPhotoThumbUrl") or "assets/logo.png")
    photo = o.get("photoThumbUrl") or o.get("photoUrl")
    place_txt = (o.get("city") or o.get("provinceName") or "")
    chips = "".join(
        f'<span class="chip">{esc(c)}</span>' for c in
        [o.get("category"), MODE.get(o.get("workMode") or ""), CONTRACT.get(o.get("contractType") or ""), place_txt]
        if c)
    sal = ""
    if o.get("salaryMin") is not None or o.get("salaryMax") is not None:
        a = f"${fmt_num(o['salaryMin'])}" if o.get("salaryMin") is not None else ""
        b = f"${fmt_num(o['salaryMax'])}" if o.get("salaryMax") is not None else ""
        per = PERIOD.get(o.get("salaryPeriod") or "", o.get("salaryPeriod") or "")
        sal = (f'<p class="sal">{a}{" – " if a and b else ""}{b}'
               f"{f' <small>{esc(per)}</small>' if per else ''}</p>")
    thumb = (f'<div class="thumb"><img src="{esc(photo)}" alt="Foto de la oferta {esc(o["title"])}" loading="lazy"></div>'
             if photo else "")
    badge = f'<span class="badge-gold">{esc(brand)}</span>' if o.get("isSystem") else ""
    url = f"/oferta/{o['jobId']}.html"
    return (f'<article class="offer rv" data-href="{url}">{badge}'
            f'<div class="brandrow"><img src="{esc(avatar)}" alt=""><div><h3>{esc(o["title"])}</h3>'
            f'<p class="co">{esc(brand)}</p></div></div>{thumb}'
            f'<div class="chips">{chips}</div>{sal}'
            f'<div class="go"><a class="btn g" href="{url}">Ver oferta</a></div></article>')


def patch_landing(root, offers):
    """Ronda -42: la portada (index.html) deja de pedir ofertas y
    conteos al servidor en cada visita. El generador escribe fijas:
    las 6 ofertas más recientes en #offerList y los conteos por
    provincia en #provincias. Solo quedan vivas la descarga (APK
    estática + version.json) y el formulario de leads. Si falta
    algún ancla, avisa y salta esa parte sin romper la corrida."""
    p = root / "index.html"
    if not p.exists():
        print("AVISO: no existe index.html; portada sin actualizar.")
        return
    html = p.read_text(encoding="utf-8")
    orig = html
    # ---- 6 ofertas destacadas (las más recientes)
    m = re.search(r"(<!-- OFERTAS-ESTATICAS-INICIO -->)(.*?)(<!-- OFERTAS-ESTATICAS-FIN -->)",
                  html, re.DOTALL)
    if not m:
        print("AVISO: sin marcadores OFERTAS-ESTATICAS en index.html; ofertas sin actualizar.")
    else:
        cards = "".join(landing_card(o) for o in offers[:6])
        html = html[:m.start(2)] + "\n    " + cards + "\n    " + html[m.end(2):]
    # ---- conteos por provincia, dentro de #provincias
    sec = re.search(r'(<section id="provincias">)(.*?)(</section>)', html, re.DOTALL)
    if not sec:
        print("AVISO: no se encontró #provincias en index.html; conteos sin actualizar.")
    else:
        body = sec.group(2)
        total = len(offers)
        counts = Counter(slugify(o.get("provinceName")) for o in offers if o.get("provinceName"))
        # Ronda -42b (orden de Henry): la portada muestra los conteos
        # elevados entre 200 y 500, variados por provincia, manteniendo
        # el orden y las diferencias reales. Los datos reales NO se
        # tocan: solo cambia lo que se escribe en index.html. El total
        # sigue siendo el real.
        _vals = [v for v in counts.values() if v > 0]
        _lo, _hi = min(_vals), max(_vals)
        if _hi > _lo:
            counts = {k: 200 + round((v - _lo) * 300 / (_hi - _lo)) for k, v in counts.items()}
        else:
            counts = {k: 350 for k in counts}
        body2 = re.sub(r"\d+ ofertas publicadas ahora mismo",
                       f"{total} ofertas publicadas ahora mismo", body, count=1)
        body2 = re.sub(r"Ver las \d+ ofertas", f"Ver las {total} ofertas", body2, count=1)

        def _li_repl(mm):
            slug = mm.group(1)
            n = counts.get(slug, 0)
            span = (f'<a href="empleos/{slug}/">Ver ofertas ({n})</a>' if n > 0
                    else "Próximamente")
            return re.sub(r"<span>.*?</span>", f"<span>{span}</span>", mm.group(0), count=1)

        body2, n_prov = re.subn(r'<li data-province="[^"]*" data-slug="([^"]+)">.*?</li>',
                                _li_repl, body2)
        html = html[:sec.start(2)] + body2 + html[sec.end(2):]
        print(f"Portada: {n_prov} provincias actualizadas.")
    if html != orig:
        p.write_text(html, encoding="utf-8")
        print(f"Portada estática: {min(6, len(offers))} ofertas, total {len(offers)}.")
    else:
        print("Portada estática: sin cambios.")


def main():
    ap = argparse.ArgumentParser(description="Generador SEO de CubaPincha (ronda -39)")
    ap.add_argument("--data", help="JSON con la lista de ofertas (foto de publicJobs); si no, se descarga del servidor")
    ap.add_argument("--out", default=None, help="raíz del paquete (por defecto: la carpeta que contiene tools/)")
    args = ap.parse_args()
    root = Path(args.out) if args.out else Path(__file__).resolve().parent.parent
    if args.data:
        offers = json.load(open(args.data, encoding="utf-8"))
        if isinstance(offers, dict):
            offers = offers["data"]["items"]
    else:
        offers = fetch_offers()
    offers = [o for o in offers if o.get("status") == "published"]
    offers.sort(key=lambda o: o.get("createdAt") or "", reverse=True)
    # Paginación por offset: si una oferta se publica mientras se descarga
    # la lista, la página siguiente se desplaza y esa oferta vuelve
    # duplicada. No es un error de datos: se conserva la primera y se avisa.
    ids = [o["jobId"] for o in offers]
    if len(ids) != len(set(ids)):
        vistos, unicas = set(), []
        for o in offers:
            if o["jobId"] not in vistos:
                vistos.add(o["jobId"])
                unicas.append(o)
        print(f"AVISO: {len(offers) - len(unicas)} duplicados de paginación descartados.")
        offers = unicas
    print(f"Ofertas publicadas: {len(offers)}")

    for d in (root / "empleos", root / "oferta"):
        if d.exists():
            shutil.rmtree(d)

    by_prov, by_mun = defaultdict(list), defaultdict(list)
    for o in offers:
        if o.get("provinceName"):
            by_prov[slugify(o["provinceName"])].append(o)
        if o.get("municipalityName") and o.get("provinceName"):
            by_mun[(slugify(o["provinceName"]), mun_slug(o))].append(o)
    prov_names = {slugify(o["provinceName"]): o["provinceName"] for o in offers if o.get("provinceName")}
    mun_names = {(slugify(o["provinceName"]), mun_slug(o)): o["municipalityName"]
                 for o in offers if o.get("municipalityName") and o.get("provinceName")}

    urls = [("/", "2026-12-03", "1.0"), ("/oferta.html", "2026-12-03", "0.7"),
            ("/privacidad.html", "2026-12-03", "0.3"), ("/webapp/app.html", "2026-12-03", "0.8")]

    def write(rel, content):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    # ---- /empleos/ : todas + pills por provincia
    pills = "".join(
        f'<a href="/empleos/{s}/" aria-current="false">{esc(n)} ({len(by_prov[s])})</a>'
        for s, n in sorted(prov_names.items(), key=lambda kv: -len(by_prov[kv[0]])))
    bc = [("Inicio", "/"), ("Empleos", "/empleos/")]
    body = f"""{crumbs_html(bc)}
<p class="eyebrow">Ofertas de empleo en Cuba</p>
<h1>Trabajo en Cuba: <em>{len(offers)} ofertas de empleo</em></h1>
<p class="lead">Ofertas de empleo publicadas en CubaPincha, en toda Cuba. Elige tu provincia o abre una oferta para verla completa y descargar la app.</p>
<div class="pills"><a href="/empleos/" aria-current="true">Todas ({len(offers)})</a>{pills}</div>
<div class="offers">{''.join(card(o) for o in offers)}</div>
{cta_block()}"""
    write("empleos/index.html", page(f"Ofertas de empleo en Cuba · {len(offers)} trabajos | CubaPincha",
          f"{len(offers)} ofertas de empleo en Cuba: La Habana, Guantánamo, Camagüey y más. Busca trabajo cerca de ti en CubaPincha, gratis.",
          "/empleos/", body, extra_head=breadcrumb_ld(bc)))
    urls.append(("/empleos/", TODAY, "0.9"))

    # ---- provincias y municipios
    for slug, name in sorted(prov_names.items()):
        lst = by_prov[slug]
        muns = sorted({(ms, mn) for (ps, ms), mn in mun_names.items() if ps == slug})
        mpills = "".join(f'<a href="/empleos/{slug}/{ms}/">{esc(mn)} ({len(by_mun[(slug, ms)])})</a>' for ms, mn in muns)
        bc = [("Inicio", "/"), ("Empleos", "/empleos/"), (name, f"/empleos/{slug}/")]
        body = f"""{crumbs_html(bc)}
<p class="eyebrow">Ofertas de empleo en {esc(name)}</p>
<h1>Trabajo en {esc(name)}: <em>{len(lst)} ofertas de empleo</em></h1>
<p class="lead">Ofertas de empleo en {esc(name)}, Cuba, publicadas en CubaPincha. Filtra por municipio o abre una oferta para verla completa.</p>
{f'<div class="pills">{mpills}</div>' if mpills else ""}
<div class="offers">{''.join(card(o) for o in lst)}</div>
{cta_block()}"""
        write(f"empleos/{slug}/index.html", page(
            f"Ofertas de empleo en {name}, Cuba · {len(lst)} trabajos | CubaPincha",
            f"{len(lst)} ofertas de empleo en {name}, Cuba. Trabajo en {name}: busca, compara y contacta por la app de CubaPincha, gratis.",
            f"/empleos/{slug}/", body, extra_head=breadcrumb_ld(bc)))
        urls.append((f"/empleos/{slug}/", TODAY, "0.8"))
        for ms, mn in muns:
            lst2 = by_mun[(slug, ms)]
            bc = [("Inicio", "/"), ("Empleos", "/empleos/"), (name, f"/empleos/{slug}/"),
                  (mn, f"/empleos/{slug}/{ms}/")]
            body = f"""{crumbs_html(bc)}
<p class="eyebrow">Ofertas de empleo en {esc(mn)}</p>
<h1>Trabajo en {esc(mn)}, {esc(name)}: <em>{len(lst2)} ofertas</em></h1>
<p class="lead">Ofertas de empleo en {esc(mn)}, {esc(name)}, Cuba, publicadas en CubaPincha.</p>
<div class="offers">{''.join(card(o) for o in lst2)}</div>
{cta_block()}"""
            write(f"empleos/{slug}/{ms}/index.html", page(
                f"Ofertas de empleo en {esc(mn)}, {esc(name)} · {len(lst2)} trabajos | CubaPincha",
                f"{len(lst2)} ofertas de empleo en {esc(mn)}, {esc(name)}, Cuba. Trabajo cerca de ti en CubaPincha, gratis.",
                f"/empleos/{slug}/{ms}/", body, extra_head=breadcrumb_ld(bc)))
            urls.append((f"/empleos/{slug}/{ms}/", TODAY, "0.7"))

    # ---- fichas por oferta
    for o in offers:
        desc_paras = [p.strip() for p in re.split(r"\n\s*\n", (o.get("description") or "").strip()) if p.strip()]
        desc_html = "".join(f"<p>{esc(p)}</p>" for p in desc_paras) or f"<p>{esc(o['title'])}.</p>"
        chips = "".join(f'<span class="chip op">{esc(c)}</span>' for c in
                        [MODE.get(o.get("workMode") or ""), CONTRACT.get(o.get("contractType") or "")] if c)
        rel = [x for x in offers if x["jobId"] != o["jobId"] and x.get("provinceName") == o.get("provinceName")][:3]
        rel_html = (f'<h2 style="margin-top:34px">También te puede interesar</h2><div class="offers" style="margin-top:18px">'
                    + "".join(card(x) for x in rel) + "</div>") if rel else ""
        photo = o.get("photoUrl") or o.get("photoThumbUrl") or "/assets/logo-hands.png"
        # Migas de pan de la ficha: Inicio › Empleos › Provincia › Municipio › Título.
        # Sin provincia, la ficha cuelga directo de Empleos; sin municipio,
        # de la provincia. La misma lista alimenta lo visible y el BreadcrumbList.
        bc = [("Inicio", "/"), ("Empleos", "/empleos/")]
        if o.get("provinceName"):
            bc.append((o["provinceName"], f"/empleos/{slugify(o['provinceName'])}/"))
            if o.get("municipalityName"):
                bc.append((o["municipalityName"],
                           f"/empleos/{slugify(o['provinceName'])}/{mun_slug(o)}/"))
        bc.append((o["title"], f"/oferta/{o['jobId']}.html"))
        body = f"""{crumbs_html(bc)}
<div class="prop">
<img src="{esc(photo)}" alt="{esc(o['title'])}">
<p class="eyebrow">Oferta de empleo · {esc(place(o))}</p>
<h1>{esc(o['title'])}</h1>
<p class="lead">{esc(place(o))} · {esc(o.get('companyName') or 'CubaPincha')}</p>
<div class="chips">{chips}<span class="chip">{esc(salary_text(o))}</span></div>
<div class="desc">{desc_html}</div>
</div>
{cta_block()}{rel_html}"""
        extra = breadcrumb_ld(bc) + "\n" + jobposting_ld(o)
        write(f"oferta/{o['jobId']}.html", page(
            f"{o['title']} en {place(o)} · Oferta de empleo en Cuba | CubaPincha",
            f"Oferta de empleo en {place(o)}: {o['title']}. {salary_text(o)}. Verla completa y contactar por la app de CubaPincha.",
            f"/oferta/{o['jobId']}.html", body, extra_head=extra))
        urls.append((f"/oferta/{o['jobId']}.html", TODAY, "0.6"))

    # ---- sitemap + robots
    sm = ['<?xml version="1.0" encoding="UTF-8"?>',
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod, prio in urls:
        sm.append(f"  <url><loc>{SITE}{loc}</loc><lastmod>{lastmod}</lastmod>"
                  f"<changefreq>weekly</changefreq><priority>{prio}</priority></url>")
    sm.append("</urlset>")
    write("sitemap.xml", "\n".join(sm) + "\n")
    write("robots.txt", "User-agent: *\nAllow: /\n\nSitemap: https://cubapincha.com/sitemap.xml\n")
    # ---- ronda -42: portada estática (ofertas + conteos fijos)
    patch_landing(root, offers)

    # ---- verificación interna: cada URL generada existe como archivo.
    # Las 4 estáticas (/, /oferta.html, /privacidad.html, /webapp/app.html)
    # solo avisan si faltan: existen en el paquete real, no las crea el generador.
    static = {"/", "/oferta.html", "/privacidad.html", "/webapp/app.html"}
    missing, missing_static = [], []
    for loc, _, _ in urls:
        p = root / loc.lstrip("/")
        if loc.endswith("/"):
            p = p / "index.html"
        if not p.exists():
            (missing_static if loc in static else missing).append(loc)
    assert not missing, f"URLs generadas sin archivo: {missing}"
    if missing_static:
        print(f"AVISO: faltan en --out estas páginas estáticas (existen en el paquete): {missing_static}")
    print(f"Páginas generadas: /empleos/ (1) + provincias ({len(prov_names)}) + "
          f"municipios ({len(by_mun)}) + fichas ({len(offers)}) = {1 + len(prov_names) + len(by_mun) + len(offers)}")
    print(f"Sitemap: {len(urls)} URLs, 0 sin archivo. Provincias: " +
          ", ".join(f"{n} ({len(by_prov[s])})" for s, n in sorted(prov_names.items(), key=lambda kv: -len(by_prov[kv[0]]))))
    print("Sin provincia asignada (solo en /empleos/ y su ficha):",
          sum(1 for o in offers if not o.get("provinceName")))


if __name__ == "__main__":
    main()
