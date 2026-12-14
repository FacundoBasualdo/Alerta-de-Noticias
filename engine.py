import os
import re
import time
import html
import hashlib
import unicodedata
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from urllib.parse import quote, unquote, parse_qs, urlsplit, urlunsplit
from datetime import datetime, timezone
from typing import Literal
import requests
import urllib3.util.connection
from dotenv import load_dotenv
from ddgs import DDGS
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

# Ritmo calibrado por servicio
PAUSA_RSS = 1.5
PAUSA_DDG = 2.0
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

# Sesión HTTPS reutilizable para no repetir handshakes SSL con Telegram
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
        description="True SOLO si nombra o hace referencia directa a Rolvíder 'Roly' Santacroce o al intendente de Funes. False si es una nota general de Funes donde no lo nombran o si es homónimo."
    )
    veredicto: Literal["MENTIRA_DETECTADA", "SOSPECHOSO_SIN_PRUEBAS", "OPINION_CRITICA", "VERDADERO_O_NEUTRO"]
    afirmacion_falsa: str = Field(description="Cita de la falsedad o acusación sin sustento si existe; sino vacío.")
    explicacion: str = Field(description="Resumen breve de lo que dice la noticia o publicación y su tono.")
    nivel_riesgo: int = Field(description="Del 1 (nota neutral/positiva) al 10 (noticia falsa grave o escándalo).")

def quitar_acentos(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )

def extraer_titular_limpio(titulo_raw: str) -> str:
    partes = (titulo_raw or "").rsplit(" - ", 1)
    if len(partes) == 2 and len(partes[1].strip()) < 45:
        return partes[0].strip()
    return (titulo_raw or "").strip()

def limpiar_titulo_comparacion(titulo: str) -> str:
    base = extraer_titular_limpio(titulo).lower()
    base = quitar_acentos(base)
    base = re.sub(r"[^a-z0-9\s]", "", base)
    return " ".join(base.split())

def es_titulo_repetido(titulo_nuevo: str, titulos_recientes: list[str], umbral: float = 0.82) -> bool:
    norm_nuevo = limpiar_titulo_comparacion(titulo_nuevo)
    if len(norm_nuevo) < 12:
        return False
    for norm_viejo in titulos_recientes:
        if not norm_viejo:
            continue
        if norm_nuevo == norm_viejo:
            return True
        if SequenceMatcher(None, norm_nuevo, norm_viejo).ratio() >= umbral:
            return True
    return False

def menciona_objetivo(texto: str) -> bool:
    t = quitar_acentos((texto or "").lower())
    if any(palabra in t for palabra in ["santacroce", "roly", "rolvider"]):
        return True
    if "intendente" in t and "funes" in t:
        return True
    return False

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

def limpiar_url_ddg(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    qs = parse_qs(urlsplit(url).query)
    if "uddg" in qs and qs["uddg"]:
        return unquote(qs["uddg"][0])
    if "ru" in qs and qs["ru"]:
        return unquote(qs["ru"][0])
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

    enlace = f'🔗 <a href="{url_safe}">Leer nota completa</a>' if url_limpia.startswith("http") else ""

    mensaje = (
        f"<b>{icono}</b> (Riesgo: {eval_ia.nivel_riesgo}/10)\n\n"
        f"📌 <b>Medio:</b> {medio_safe}\n"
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

    # Busca por nombre aunque la nota no mencione "Funes", más variante por cargo
    consultas_gnews = [
        f'"{PERSONA}" when:1d',
        f'"{PERSONA_COMPLETA}" when:1d',
        '"Santacroce" "intendente" when:1d',
        '"Santacroce" "Funes" when:1d'
    ]

    for idx, q in enumerate(consultas_gnews):
        if idx > 0:
            time.sleep(PAUSA_RSS)
        try:
            rss_query = quote(q, safe="")
            rss_url = f"https://news.google.com/rss/search?q={rss_query}&hl=es-419&gl=AR&ceid=AR:es-419"
            resp = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if b"<rss" not in resp.content and b"<feed" not in resp.content:
                print(f"Aviso Google News ({q}): sin XML (status {resp.status_code})")
                continue

            root = ET.fromstring(resp.content)
            items = list(root.iter("item"))
            print(f"Google News ({q}) -> status {resp.status_code}, {len(items)} notas")

            for item in items:
                titulo_raw = item.findtext("title") or ""
                link_bruto = item.findtext("link") or ""
                link_real = limpiar_url_google_news(link_bruto)
                if not link_real or not link_real.startswith("http") or "news.google.com" in link_real:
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
            print(f"Aviso Google News RSS ({q}): {e}")

    if incluir_ddg:
        # (consulta, límite, ventana_tiempo: "d"=día, "w"=semana, "m"=mes)
        consultas_ddg = [
            (f'"{PERSONA}"', 15, "d"),
            (f'site:x.com "Santacroce" Funes', 10, "w"),
            (f'site:x.com "{PERSONA}"', 10, "w"),
            (f'site:instagram.com "Santacroce" Funes', 10, "w"),
            (f'site:facebook.com "Santacroce" Funes', 10, "w"),
        ]
        try:
            with DDGS() as ddgs:
                for idx_ddg, (consulta, limite, ventana) in enumerate(consultas_ddg):
                    if idx_ddg > 0:
                        time.sleep(PAUSA_DDG)
                    try:
                        ddg_items = list(ddgs.text(consulta, region="ar-es", timelimit=ventana, max_results=limite))
                        print(f"DuckDuckGo ({consulta}) -> {len(ddg_items)} resultados crudos")
                        for r in ddg_items:
                            titulo_raw = r.get("title", "")
                            body_raw = r.get("body", "")
                            link_bruto = r.get("href", "")
                            link = limpiar_url_ddg(link_bruto)

                            if not link.startswith("http") or "google.com/search" in link or "duckduckgo.com" in link:
                                continue

                            url_canon = normalizar_url(link)
                            if url_canon in urls_vistas:
                                continue
                            urls_vistas.add(url_canon)

                            medio = extraer_medio(link, fallback=extraer_medio_titulo(titulo_raw))
                            titular_limpio = extraer_titular_limpio(titulo_raw) or titulo_raw.strip()

                            resultados.append({
                                "medio": medio,
                                "url": link,
                                "titulo": titular_limpio,
                                "texto": f"{titular_limpio}. {body_raw}".strip()
                            })
                    except Exception as e_q:
                        print(f"Aviso DuckDuckGo ({consulta}): {e_q}")
        except Exception as e:
            print(f"Aviso general DuckDuckGo: {e}")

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
    1. Marca es_sobre_la_persona = True ÚNICAMENTE si el contenido nombra o hace referencia directa a Rolvíder "Roly" Santacroce o al intendente de Funes (aunque la noticia trate sobre Rosario, Santa Fe, política provincial/nacional o un evento fuera de Funes).
    2. Marca es_sobre_la_persona = False si es una noticia general sobre la ciudad de Funes, su municipalidad o terceros donde NO se nombra ni se habla de Santacroce/Roly/intendente, o si se trata de un homónimo.
    3. Resume brevemente de qué habla y clasifica si dice algo falso respecto a los hechos verificados, si lanza acusaciones sin pruebas, si es crítica periodística o si es una nota/posteo informativo o positivo.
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
        es_sobre_la_persona=True,
        veredicto="VERDADERO_O_NEUTRO",
        afirmacion_falsa="",
        explicacion="Mención detectada (análisis IA omitido por saturación temporal del servidor).",
        nivel_riesgo=3
    )

def ejecutar_escaneo(incluir_ddg: bool = True) -> dict:
    db = SessionLocal()
    noticias = buscar_noticias_y_web(incluir_ddg=incluir_ddg)
    nuevos = 0
    ya_existentes = 0

    # Solo evita que el MISMO medio mande la misma nota dos veces por distinta URL
    ultimas = db.query(Mencion).order_by(Mencion.id.desc()).limit(100).all()
    vistos_por_medio = {
        ((m.plataforma or "").lower().strip(), limpiar_titulo_comparacion(m.texto or ""))
        for m in ultimas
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

            clave_medio_titulo = (
                item["medio"].lower().strip(),
                limpiar_titulo_comparacion(item["titulo"])
            )
            if clave_medio_titulo[1] and clave_medio_titulo in vistos_por_medio:
                ya_existentes += 1
                continue

            # Descarta notas generales de Funes que no nombran a Roly/Santacroce/intendente
            if not menciona_objetivo(item["texto"]):
                continue

            eval_ia = analizar_noticia(item["texto"])
            if not eval_ia.es_sobre_la_persona:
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