import os
import re
import time
import html
import hashlib
import unicodedata
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, parse_qs, urlsplit, urlunsplit
from datetime import datetime, timezone, timedelta
from typing import Literal
import requests
import urllib3.util.connection
import trafilatura
from dotenv import load_dotenv
from googlenewsdecoder import gnewsdecoder
from google import genai
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Text
from sqlalchemy.orm import declarative_base, sessionmaker

# Fuerza IPv4 en GitHub Actions para evitar cortes SSL (Errno 104) con Telegram
try:
    urllib3.util.connection.HAS_IPV6 = False
except Exception:
    pass

load_dotenv()

def limpiar_env(clave: str, default: str = "") -> str:
    val = os.getenv(clave)
    if not val:
        return default
    return val.strip().strip('"').strip("'")

PERSONA = limpiar_env("PERSONA_OBJETIVO", "Roly Santacroce")
PERSONA_COMPLETA = limpiar_env("PERSONA_NOMBRE_COMPLETO", "Rolvíder Santacroce")
GEMINI_KEY = limpiar_env("GEMINI_API_KEY")
HECHOS_VERIFICADOS = (os.getenv("HECHOS_VERIFICADOS") or "").strip()
TG_TOKEN = limpiar_env("TELEGRAM_BOT_TOKEN")
TG_CHAT_ID = limpiar_env("TELEGRAM_CHAT_ID")

FEEDS_RSS_DIRECTOS = [
    "https://www.infobae.com/arc/outboundfeeds/rss/category/politica/",
    "https://www.clarin.com/rss/politica/",
    "https://www.clarin.com/rss/lo-ultimo/", 
    "https://www.lanacion.com.ar/arc/outboundfeeds/rss/?outputType=xml",
    "https://www.pagina12.com.ar/arc/outboundfeeds/rss/secciones/el-pais/notas",
    "https://www.pagina12.com.ar/arc/outboundfeeds/rss/suplementos/rosario12/notas",
    "https://www.perfil.com/feed",
    "https://tn.com.ar/rss.xml",
    "https://news.google.com/rss/search?q=site:lacapital.com.ar+when:2d&hl=es-419&gl=AR&ceid=AR:es-419",
    "https://news.google.com/rss/search?q=site:rosario3.com+when:2d&hl=es-419&gl=AR&ceid=AR:es-419",
    "https://news.google.com/rss/search?q=site:ellitoral.com+when:2d&hl=es-419&gl=AR&ceid=AR:es-419",
]


FEEDS_GOOGLE_ALERTS = [
    "https://www.google.com/alerts/feeds/09485789179549230327/14233826347332974601",
    "https://www.google.com/alerts/feeds/09485789179549230327/14413422885272173825",
    "https://www.google.com/alerts/feeds/09485789179549230327/2698461370424703263",
    "https://www.google.com/alerts/feeds/09485789179549230327/6149125383188130452",
    "https://www.google.com/alerts/feeds/09485789179549230327/10666290433728375399",
    "https://www.google.com/alerts/feeds/09485789179549230327/8572294720270337294",
    "https://www.google.com/alerts/feeds/09485789179549230327/15399095239352019095",
    "https://www.google.com/alerts/feeds/09485789179549230327/15686440354453073314",
    "https://www.google.com/alerts/feeds/09485789179549230327/3596750576296915219",
    "https://www.google.com/alerts/feeds/09485789179549230327/17501679363255305384",
    "https://www.google.com/alerts/feeds/09485789179549230327/8566557867162094672",
    "https://www.google.com/alerts/feeds/09485789179549230327/1799624519822729966",
]

# Ritmo calibrado por servicio
PAUSA_RSS = 1.2
PAUSA_IA = 2.5
PAUSA_TG = 1.2
MAX_NUEVOS_POR_CORRIDA = 10

DATABASE_URL = limpiar_env("DATABASE_URL", "sqlite:///reputacion.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

tg_session = requests.Session()

class Mencion(Base):
    __tablename__ = "menciones"
    id = Column(Integer, primary_key=True, index=True)
    hash_unico = Column(String(64), unique=True, index=True)
    plataforma = Column(String(100))
    autor = Column(String(150))
    url_origen = Column(Text)
    texto = Column(Text)
    fecha_deteccion = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    veredicto = Column(String(30))
    afirmacion_falsa = Column(Text)
    explicacion_ia = Column(Text)
    nivel_riesgo = Column(Integer, default=1)

Base.metadata.create_all(bind=engine)

class EvaluacionNoticia(BaseModel):
    es_sobre_la_persona: bool = Field(
        description="True si nombra, cita o hace referencia directa a Rolvíder 'Roly' Santacroce o al intendente de Funes en cualquier parte del artículo o publicación. False solo si no aparece o es un homónimo."
    )
    veredicto: Literal["MENTIRA_DETECTADA", "SOSPECHOSO_SIN_PRUEBAS", "OPINION_CRITICA", "VERDADERO_O_NEUTRO", "ERROR_IA_TEMPORAL"]
    afirmacion_falsa: str = Field(description="Cita de la falsedad o acusación sin sustento si existe; sino vacío.")
    explicacion: str = Field(description="Resumen breve de lo que dice la noticia o publicación sobre él y su tono.")
    nivel_riesgo: int = Field(description="Del 1 (nota neutral/positiva) al 10 (noticia falsa grave o escándalo).")

def quitar_acentos(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )

def limpiar_html_texto(texto: str) -> str:
    sin_tags = re.sub(r"<[^>]+>", " ", html.unescape(texto or ""))
    return " ".join(sin_tags.split()).strip()

def extraer_titular_limpio(titulo_raw: str) -> str:
    limpio = limpiar_html_texto(titulo_raw)
    partes = limpio.rsplit(" - ", 1)
    if len(partes) == 2 and len(partes[1].strip()) < 45:
        return partes[0].strip()
    return limpio

def limpiar_titulo_comparacion(titulo: str) -> str:
    base = extraer_titular_limpio(titulo).lower()
    base = quitar_acentos(base)
    base = re.sub(r"[^a-z0-9\s]", "", base)
    return " ".join(base.split())

def normalizar_medio_comparacion(medio: str) -> str:
    m = quitar_acentos((medio or "").lower().strip())
    m = re.sub(r"\.(com|net|org|gov|gob|edu|info|ar|tv|fm)(\.[a-z]{2})?$", "", m)
    m = re.sub(r"[^a-z0-9]", "", m)
    return m

def menciona_objetivo(texto: str) -> bool:
    t = quitar_acentos((texto or "").lower())
    if any(palabra in t for palabra in ["santacroce", "roly", "rolvider"]):
        return True
    if "intendente" in t and "funes" in t:
        return True
    palabras_gestion = [
        "municipalidad", "municipio", "concejo", "concejales", "obra", "obras",
        "pavimento", "tasa", "presupuesto", "pullaro", "provincia", "gobernador",
        "departamento rosario", "gestion", "inversion", "cultura", "economia",
        "seguridad", "policia", "transito", "salud", "escuela", "escuelas"
    ]
    if "funes" in t and any(p in t for p in palabras_gestion):
        return True
    return False


def es_publicacion_reciente(fecha_str: str, texto: str, dias_max: int = 7) -> bool:
    if re.search(r"\b(2020|2021|2022|2023|2024|2025)\b", texto):
        return False
    if fecha_str:
        try:
            fecha_dt = datetime.fromisoformat(fecha_str.replace("Z", "+00:00"))
            limite = datetime.now(timezone.utc) - timedelta(days=dias_max)
            if fecha_dt < limite:
                return False
        except Exception:
            pass
    return True

def extraer_cuerpo_articulo(url: str) -> str:
    """Descarga y extrae SOLO el cuerpo principal de la noticia, ignorando barras laterales y notas relacionadas."""
    if not url or not url.startswith("http"):
        return ""
    # No intenta raspar redes sociales cerradas (ya traen su texto en el snippet)
    if any(dom in url.lower() for dom in ["instagram.com", "facebook.com", "x.com", "twitter.com", "tiktok.com"]):
        return ""
    try:
        descargado = trafilatura.fetch_url(url)
        if descargado:
            texto_limpio = trafilatura.extract(
                descargado,
                include_comments=False,
                include_tables=False,
                no_fallback=False
            )
            if texto_limpio:
                return " ".join(texto_limpio.split())[:20000]
    except Exception:
        pass
    return ""

def extraer_fragmento_relevante(texto: str, ventana: int = 1200) -> str:
    """Si la nota es muy larga, recorta el texto alrededor de donde aparece el objetivo."""
    if len(texto) <= 3500:
        return texto
    t_norm = quitar_acentos(texto.lower())
    for clave in ["santacroce", "rolvider", "roly", "intendente de funes", "funes"]:
        pos = t_norm.find(clave)
        if pos != -1:
            inicio = max(0, pos - ventana)
            fin = min(len(texto), pos + ventana)
            return texto[inicio:fin]
    return texto[:3500]


def normalizar_url(url: str) -> str:
    partes = urlsplit(url.strip())
    netloc = partes.netloc.lower()
    if "facebook.com" in netloc and partes.query:
        return urlunsplit((partes.scheme, netloc, partes.path.rstrip("/"), partes.query, ""))
    return urlunsplit((partes.scheme, netloc, partes.path.rstrip("/"), "", ""))

def extraer_medio(url: str, fallback: str = "Web") -> str:
    dominio = urlsplit(url.strip()).netloc.lower()
    if dominio.startswith("www.") or dominio.startswith("m."):
        dominio = dominio.split(".", 1)[1]
    redes = {
        "x.com": "X (Twitter)",
        "twitter.com": "X (Twitter)",
        "instagram.com": "Instagram",
        "facebook.com": "Facebook",
        "tiktok.com": "TikTok",
        "youtube.com": "YouTube",
    }
    if dominio in redes:
        return redes[dominio]
    return dominio if dominio and "." in dominio and "google." not in dominio else fallback

def extraer_medio_titulo(titulo: str, fallback: str = "Web") -> str:
    partes = titulo.split(" - ")
    if len(partes) >= 2:
        candidato = partes[-1].split("·")[0].strip()
        if candidato and len(candidato) < 45 and "ago" not in candidato.lower():
            return candidato
    return fallback

def limpiar_url_google_alert(url: str) -> str:
    url = (url or "").strip()
    qs = parse_qs(urlsplit(url).query)
    if "url" in qs and qs["url"]:
        return unquote(qs["url"][0])
    return url

def limpiar_url_google_news(url: str) -> str:
    if "news.google.com" not in url:
        return url
    try:
        decodificado = gnewsdecoder(url, interval=1)
        time.sleep(0.5)
        if decodificado.get("status") and decodificado.get("decoded_url"):
            return decodificado["decoded_url"]
    except Exception:
        pass
    return url

def enviar_telegram(medio: str, titulo: str, url: str, eval_ia: EvaluacionNoticia) -> bool:
    global tg_session
    if not TG_TOKEN or not TG_CHAT_ID:
        return True

    icono = {
        "MENTIRA_DETECTADA": "🚨 MENTIRA / FAKE NEWS",
        "SOSPECHOSO_SIN_PRUEBAS": "⚠️ DIFAMACIÓN SIN PRUEBAS",
        "OPINION_CRITICA": "🟠 NOTA CRÍTICA",
        "VERDADERO_O_NEUTRO": "📰 NUEVA NOTICIA"
    }.get(eval_ia.veredicto, "📰 NOTICIA")

    medio_safe = html.escape(medio)
    titulo_safe = html.escape(titulo)
    exp_safe = html.escape(eval_ia.explicacion)
    url_limpia = (url or "").strip()
    url_safe = html.escape(url_limpia, quote=True)

    enlace = f'🔗 <a href="{url_safe}">Ver publicación / nota</a>' if url_limpia.startswith("http") else ""

    mensaje = (
        f"<b>{icono}</b> (Riesgo: {eval_ia.nivel_riesgo}/10)\n\n"
        f"📌 <b>Fuente:</b> {medio_safe}\n"
        f"📝 <b>Titular:</b> {titulo_safe}\n\n"
        f"🤖 <b>Análisis:</b> {exp_safe}\n"
        f"{enlace}"
    ).strip()

    for intento in range(3):
        try:
            resp = tg_session.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={
                    "chat_id": TG_CHAT_ID,
                    "text": mensaje,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": False
                },
                timeout=15
            )
            if resp.status_code == 200:
                time.sleep(PAUSA_TG)
                return True
            print(f"Error Telegram ({resp.status_code}): {resp.text}")
        except Exception as e:
            tg_session.close()
            tg_session = requests.Session()
            espera = 2 * (intento + 1)
            print(f"Reintento Telegram {intento + 1}/3 en {espera}s ({e})...")
            time.sleep(espera)

    return False

def buscar_noticias_y_web(incluir_ddg: bool = True) -> list:
    resultados = []
    urls_vistas = set()

    consultas_gnews = [
        f'("{PERSONA}" OR "{PERSONA_COMPLETA}" OR "Santacroce" OR ("intendente" AND "Funes")) when:4d',
        '"Funes" ("municipio" OR "municipalidad" OR "concejo" OR "intendente" OR "gobernador") when:1d'
    ]


    headers_gnews = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "es-AR,es;q=0.9"
    }

    for idx, q in enumerate(consultas_gnews):
        if idx > 0:
            time.sleep(4.0)
        try:
            rss_query = quote(q, safe="")
            rss_url = f"https://news.google.com/rss/search?q={rss_query}&hl=es-419&gl=AR&ceid=AR:es-419"
            resp = requests.get(rss_url, headers=headers_gnews, timeout=15)
            if b"<rss" not in resp.content and b"<feed" not in resp.content:
                print(f"Aviso Google News (consulta {idx + 1}): sin XML (status {resp.status_code})")
                continue

            root = ET.fromstring(resp.content)
            items = list(root.iter("item"))
            print(f"Google News (consulta {idx + 1}) -> {len(items)} notas")

            for item in items:
                titulo_raw = item.findtext("title") or ""
                link_bruto = item.findtext("link") or ""
                link_real = limpiar_url_google_news(link_bruto)
                if not link_real or not link_real.startswith("http"):
                    continue

                url_canon = normalizar_url(link_real)
                if url_canon in urls_vistas:
                    continue
                urls_vistas.add(url_canon)

                source_el = item.find("source")
                medio = source_el.text if source_el is not None and source_el.text else extraer_medio(link_real, fallback=extraer_medio_titulo(titulo_raw))
                titular_limpio = extraer_titular_limpio(titulo_raw)

                resultados.append({
                    "medio": medio,
                    "url": link_real,
                    "titulo": titular_limpio,
                    "texto": titular_limpio
                })
        except Exception as e:
            print(f"Aviso Google News RSS (consulta {idx + 1}): {e}")

    # 2. GOOGLE ALERTS RSS (Redes sociales: Instagram, Facebook, X y menciones web)
    for feed_url in FEEDS_GOOGLE_ALERTS:
        if not feed_url.strip():
            continue
        time.sleep(PAUSA_RSS)
        try:
            resp = requests.get(feed_url.strip(), headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            root = ET.fromstring(resp.content)
            entries = [el for el in root.iter() if el.tag.endswith("entry") or el.tag.endswith("item")]
            print(f"Google Alerts RSS -> {len(entries)} menciones")

            for entry in entries:
                titulo_raw = ""
                contenido_raw = ""
                link_bruto = ""
                fecha_raw = ""

                for child in entry:
                    tag = child.tag.split("}")[-1]
                    if tag == "title":
                        titulo_raw = child.text or ""
                    elif tag in ("content", "summary", "description"):
                        contenido_raw = child.text or ""
                    elif tag == "link":
                        link_bruto = child.attrib.get("href") or child.text or ""
                    elif tag in ("published", "updated"):
                        fecha_raw = child.text or ""

                if not es_publicacion_reciente(fecha_raw, f"{titulo_raw} {contenido_raw}", dias_max=7):
                    continue

                link_real = limpiar_url_google_alert(link_bruto)
                if not link_real.startswith("http") or "google.com" in link_real:
                    continue

                url_canon = normalizar_url(link_real)
                if url_canon in urls_vistas:
                    continue
                urls_vistas.add(url_canon)

                titular_limpio = extraer_titular_limpio(titulo_raw)
                contenido_limpio = limpiar_html_texto(contenido_raw)
                medio = extraer_medio(link_real, fallback=extraer_medio_titulo(titulo_raw))

                resultados.append({
                    "medio": medio,
                    "url": link_real,
                    "titulo": titular_limpio or contenido_limpio[:140],
                    "texto": f"{titular_limpio}. {contenido_limpio}".strip()
                })
        except Exception as e:
            print(f"Aviso Google Alerts RSS: {e}")

        # 3. RSS DIRECTOS DE MEDIOS (saltea el filtro de relevancia de Google y revisa el cuerpo completo)
    for feed_url in FEEDS_RSS_DIRECTOS:
        time.sleep(PAUSA_RSS)
        try:
            resp = requests.get(feed_url, headers=headers_gnews, timeout=15)
            if resp.status_code != 200 or (b"<rss" not in resp.content[:500] and b"<feed" not in resp.content[:500]):
                print(f"Aviso RSS Directo ({feed_url}): no es XML (HTTP {resp.status_code})")
                continue
            root = ET.fromstring(resp.content)
            items = list(root.iter("item"))
            print(f"RSS Directo ({extraer_medio(feed_url)}) -> {len(items)} notas")

            for item in items:
                titulo_raw = item.findtext("title") or ""
                link_real = (item.findtext("link") or "").strip()
                if not link_real.startswith("http"):
                    continue

                url_canon = normalizar_url(link_real)
                if url_canon in urls_vistas:
                    continue
                urls_vistas.add(url_canon)

                titular_limpio = extraer_titular_limpio(titulo_raw)
                resultados.append({
                    "medio": extraer_medio(link_real),
                    "url": link_real,
                    "titulo": titular_limpio,
                    "texto": titular_limpio
                })
        except Exception as e:
            print(f"Aviso RSS Directo ({feed_url}): {e}")

    return resultados


def analizar_noticia(texto: str) -> EvaluacionNoticia:
    client = genai.Client(api_key=GEMINI_KEY)
    prompt = f"""
    Analiza esta noticia o publicación sobre "{PERSONA}" ({PERSONA_COMPLETA}).

    HECHOS VERIFICADOS SOBRE LA PERSONA:
    {HECHOS_VERIFICADOS}

    CONTENIDO:
    "{texto}"

    REGLAS ESTRICTAS DE FILTRADO:
    1. Marca es_sobre_la_persona = True si:
       a) Nombra, cita o hace referencia directa a Roly Santacroce o al intendente de Funes (en título o cuerpo).
       b) O es una noticia de POLÍTICA, GESTIÓN MUNICIPAL, OBRAS PÚBLICAS, ECONOMÍA LOCAL O PROVINCIAL (ej. anuncios de Pullaro, Provincia, Concejo, obras en escuelas o impacto económico municipal) que involucre a la ciudad de Funes o al departamento Rosario, aunque no mencione su apellido.
    2. Marca es_sobre_la_persona = False si es una nota social, deportiva/amateur, policial común (robos o conflictos privados), eventos privados (yoga, ferias comerciales sin marco municipal), inmobiliaria privada o noticias donde Funes ni la gestión política tengan relevancia.
    3. Resume brevemente de qué habla la nota (aclarando si menciona a Santacroce o si es contexto político/de gestión de Funes) y clasifica su veredicto y nivel de riesgo.
    """

    for intento in range(3):
        try:
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "response_schema": EvaluacionNoticia,
                },
            )
            time.sleep(PAUSA_IA)
            return EvaluacionNoticia.model_validate_json(resp.text)
        except Exception as e:
            espera = 4 * (intento + 1)
            print(f"Reintento IA {intento + 1}/3 en {espera}s ({e})...")
            time.sleep(espera)

    return EvaluacionNoticia(
        es_sobre_la_persona=False,
        veredicto="ERROR_IA_TEMPORAL",
        afirmacion_falsa="",
        explicacion="Omitido por saturación temporal de IA.",
        nivel_riesgo=1
    )


def ejecutar_escaneo(incluir_ddg: bool = True) -> dict:
    db = SessionLocal()
    noticias = buscar_noticias_y_web(incluir_ddg=incluir_ddg)
    nuevos = 0
    ya_existentes = 0

    ultimas = db.query(Mencion).order_by(Mencion.id.desc()).limit(200).all()
    vistos_por_medio = {
        (normalizar_medio_comparacion(m.plataforma or ""), limpiar_titulo_comparacion(m.texto or ""))
        for m in ultimas
    }
    titulos_vistos_global = {
        limpiar_titulo_comparacion(m.texto or "")
        for m in ultimas
        if limpiar_titulo_comparacion(m.texto or "")
    }

    for item in noticias:
        if nuevos >= MAX_NUEVOS_POR_CORRIDA:
            print(f"Tope de {MAX_NUEVOS_POR_CORRIDA} alertas alcanzado en esta corrida; el resto sale en el próximo ciclo.")
            break

        try:
            url = item["url"]
            if not url:
                continue

            url_canonica = normalizar_url(url)
            h = hashlib.sha256(url_canonica.encode("utf-8")).hexdigest()

            if db.query(Mencion).filter_by(hash_unico=h).first():
                ya_existentes += 1
                continue

            titulo_norm = limpiar_titulo_comparacion(item["titulo"])
            clave_medio_titulo = (
                normalizar_medio_comparacion(item["medio"]),
                titulo_norm
            )
            if titulo_norm and (clave_medio_titulo in vistos_por_medio or titulo_norm in titulos_vistos_global):
                ya_existentes += 1
                continue

            cuerpo_articulo = extraer_cuerpo_articulo(url)
            contenido_base = cuerpo_articulo or item["texto"]
            texto_para_buscar = f"TITULAR: {item['titulo']}\nCUERPO: {contenido_base}"

            if not menciona_objetivo(texto_para_buscar):
                #print(f"Descartado (no aparece ni en título ni en cuerpo): {item['titulo'][:65]}")
                continue

            texto_para_ia = f"TITULAR: {item['titulo']}\nFRAGMENTO: {extraer_fragmento_relevante(contenido_base)}"
            eval_ia = analizar_noticia(texto_para_ia)

            if not eval_ia.es_sobre_la_persona:
                print(f"Descartado por IA: {item['titulo'][:65]}")
                if eval_ia.veredicto != "ERROR_IA_TEMPORAL":
                    db.add(Mencion(
                        hash_unico=h,
                        plataforma=item["medio"],
                        autor=item["medio"],
                        url_origen=url,
                        texto=item["titulo"],
                        veredicto="DESCARTADO",
                        afirmacion_falsa="",
                        explicacion_ia=eval_ia.explicacion,
                        nivel_riesgo=0,
                    ))
                    db.commit()
                    vistos_por_medio.add(clave_medio_titulo)
                    if titulo_norm:
                        titulos_vistos_global.add(titulo_norm)
                continue

            if not enviar_telegram(item["medio"], item["titulo"], url, eval_ia):
                continue

            registro = Mencion(
                hash_unico=h,
                plataforma=item["medio"],
                autor=item["medio"],
                url_origen=url,
                texto=item["titulo"],
                veredicto=eval_ia.veredicto,
                afirmacion_falsa=eval_ia.afirmacion_falsa,
                explicacion_ia=eval_ia.explicacion,
                nivel_riesgo=eval_ia.nivel_riesgo,
            )
            db.add(registro)
            db.commit()
            vistos_por_medio.add(clave_medio_titulo)
            if titulo_norm:
                titulos_vistos_global.add(titulo_norm)
            nuevos += 1
        except Exception as e:
            db.rollback()
            print(f"Aviso procesando noticia ({item.get('medio')}): {e}")

    db.close()
    return {
        "procesados": len(noticias),
        "ya_en_bd": ya_existentes,
        "nuevos_guardados": nuevos
    }
