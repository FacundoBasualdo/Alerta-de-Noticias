import os
import time
import html
import hashlib
import xml.etree.ElementTree as ET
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
    es_sobre_la_persona: bool = Field(description="True si habla sobre Rolvíder 'Roly' Santacroce (Intendente de Funes), False si es homónimo.")
    veredicto: Literal["MENTIRA_DETECTADA", "SOSPECHOSO_SIN_PRUEBAS", "OPINION_CRITICA", "VERDADERO_O_NEUTRO"]
    afirmacion_falsa: str = Field(description="Cita de la falsedad o acusación sin sustento si existe; sino vacío.")
    explicacion: str = Field(description="Resumen breve de lo que dice la noticia o publicación y su tono.")
    nivel_riesgo: int = Field(description="Del 1 (nota neutral/positiva) al 10 (noticia falsa grave o escándalo).")

def normalizar_url(url: str) -> str:
    partes = urlsplit(url.strip())
    netloc = partes.netloc.lower()
    if netloc == "www.google.com" and partes.path == "/search":
        return url.strip()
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
    return dominio if dominio and "." in dominio and dominio != "google.com" else fallback

def extraer_medio_titulo(titulo: str, fallback: str = "Web") -> str:
    partes = titulo.split(" - ")
    if len(partes) >= 2:
        candidato = partes[1].split("·")[0].strip()
        if candidato and len(candidato) < 50 and "ago" not in candidato.lower():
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

    consultas_gnews = [
        f'"{PERSONA}" when:1d',
        f'"{PERSONA_COMPLETA}" when:1d',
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
                titulo = item.findtext("title") or ""
                link_bruto = item.findtext("link") or ""
                link_real = limpiar_url_google_news(link_bruto)
                if not link_real or link_real in urls_vistas:
                    continue
                urls_vistas.add(link_real)

                source_el = item.find("source")
                medio = source_el.text if source_el is not None and source_el.text else extraer_medio(link_real)
                resultados.append({
                    "medio": medio,
                    "url": link_real,
                    "texto": titulo
                })
        except Exception as e:
            print(f"Aviso Google News RSS ({q}): {e}")

    if incluir_ddg:
        consultas_ddg = [
            (f'"{PERSONA}" Funes', 15),
            (f'site:x.com "{PERSONA}" Funes', 8),
            (f'site:instagram.com "{PERSONA}" Funes', 8),
            (f'site:facebook.com "{PERSONA}" Funes', 8),
        ]
        try:
            with DDGS() as ddgs:
                for idx_ddg, (consulta, limite) in enumerate(consultas_ddg):
                    if idx_ddg > 0:
                        time.sleep(PAUSA_DDG)
                    try:
                        ddg_items = list(ddgs.text(consulta, region="ar-es", timelimit="d", max_results=limite))
                        print(f"DuckDuckGo ({consulta}) -> {len(ddg_items)} resultados crudos")
                        for r in ddg_items:
                            titulo_raw = r.get("title", "")
                            link_bruto = r.get("href", "")
                            link = limpiar_url_ddg(link_bruto)

                            if link.startswith("http"):
                                medio = extraer_medio(link, fallback=extraer_medio_titulo(titulo_raw))
                            else:
                                titular_base = titulo_raw.split(" - ")[0].strip()
                                if not titular_base:
                                    continue
                                medio = extraer_medio_titulo(titulo_raw)
                                link = f"https://www.google.com/search?q={quote(titular_base)}"

                            if link in urls_vistas:
                                continue
                            urls_vistas.add(link)

                            resultados.append({
                                "medio": medio,
                                "url": link,
                                "texto": f"{titulo_raw} - {r.get('body', '')}"
                            })
                    except Exception as e_q:
                        print(f"Aviso DuckDuckGo ({consulta}): {e_q}")
        except Exception as e:
            print(f"Aviso general DuckDuckGo: {e}")

    return resultados


def analizar_noticia(texto: str) -> EvaluacionNoticia:
    client = genai.Client(api_key=GEMINI_KEY)
    prompt = f"""
    Analiza esta noticia o publicación en redes sociales sobre "{PERSONA}" ({PERSONA_COMPLETA}).
    
    HECHOS VERIFICADOS SOBRE LA PERSONA:
    {HECHOS_VERIFICADOS}
    
    CONTENIDO:
    "{texto}"
    
    Dictamina si trata sobre él, resume brevemente de qué habla y clasifica si dice algo falso respecto a los hechos verificados, si lanza acusaciones sin pruebas, si es crítica periodística o si es una nota/posteo informativo o positivo.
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

            eval_ia = analizar_noticia(item["texto"])
            if not eval_ia.es_sobre_la_persona:
                continue

            if not enviar_telegram(item["medio"], item["texto"], url, eval_ia):
                continue

            registro = Mencion(
                hash_unico=h,
                plataforma=item["medio"],
                autor=item["medio"],
                url_origen=url,
                texto=item["texto"],
                veredicto=eval_ia.veredicto,
                afirmacion_falsa=eval_ia.afirmacion_falsa,
                explicacion_ia=eval_ia.explicacion,
                nivel_riesgo=eval_ia.nivel_riesgo,
            )
            db.add(registro)
            db.commit()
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