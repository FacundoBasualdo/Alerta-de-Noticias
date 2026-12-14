import os
import time
import html
import hashlib
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, parse_qs, urlsplit, urlunsplit
from datetime import datetime, timezone
from typing import Literal
import requests
from dotenv import load_dotenv
from ddgs import DDGS
from googlenewsdecoder import gnewsdecoder
from google import genai
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Text
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()

PERSONA = os.getenv("PERSONA_OBJETIVO", "Roly Santacroce")
PERSONA_COMPLETA = os.getenv("PERSONA_NOMBRE_COMPLETO", "Rolvíder Santacroce")
GEMINI_KEY = os.getenv("GEMINI_API_KEY")
HECHOS_VERIFICADOS = os.getenv("HECHOS_VERIFICADOS", "")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

DATABASE_URL = (os.getenv("DATABASE_URL") or "sqlite:///reputacion.db").strip().strip('"').strip("'")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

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
    explicacion: str = Field(description="Resumen breve de lo que dice la noticia y su tono.")
    nivel_riesgo: int = Field(description="Del 1 (nota neutral/positiva) al 10 (noticia falsa grave o escándalo).")

def normalizar_url(url: str) -> str:
    partes = urlsplit(url.strip())
    return urlunsplit((partes.scheme, partes.netloc.lower(), partes.path.rstrip("/"), "", ""))

def extraer_medio(url: str, fallback: str = "Web") -> str:
    dominio = urlsplit(url.strip()).netloc.lower()
    if dominio.startswith("www."):
        dominio = dominio[4:]
    return dominio if dominio and "." in dominio else fallback

def limpiar_url_ddg(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    if "duckduckgo.com/l/" in url or "uddg=" in url:
        qs = parse_qs(urlsplit(url).query)
        if "uddg" in qs and qs["uddg"]:
            return unquote(qs["uddg"][0])
    return url

def limpiar_url_google_news(url: str) -> str:
    if "news.google.com" not in url:
        return url
    try:
        decodificado = gnewsdecoder(url, interval=1)
        if decodificado.get("status") and decodificado.get("decoded_url"):
            return decodificado["decoded_url"]
    except Exception:
        pass
    return url

def enviar_telegram(medio: str, titulo: str, url: str, eval_ia: EvaluacionNoticia):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    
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

    if url_limpia.startswith("http"):
        url_safe = html.escape(url_limpia, quote=True)
        bloque_enlace = f'🔗 <a href="{url_safe}">Leer nota completa</a>\n<code>{html.escape(url_limpia)}</code>'
    else:
        bloque_enlace = "⚠️ <i>Enlace no disponible</i>"

    mensaje = (
        f"<b>{icono}</b> (Riesgo: {eval_ia.nivel_riesgo}/10)\n\n"
        f"📌 <b>Medio:</b> {medio_safe}\n"
        f"📝 <b>Titular:</b> {titulo_safe}\n\n"
        f"🤖 <b>Análisis:</b> {exp_safe}\n"
        f"{bloque_enlace}"
    )

    resp = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={
            "chat_id": TG_CHAT_ID,
            "text": mensaje,
            "parse_mode": "HTML",
            "disable_web_page_preview": False
        },
        timeout=10
    )
    if resp.status_code != 200:
        print(f"Error enviando a Telegram ({resp.status_code}): {resp.text}")

def buscar_noticias_y_web(incluir_ddg: bool = True) -> list:
    resultados = []
    urls_vistas = set()

    # 1. GOOGLE NEWS RSS (dos consultas limpias para que Google no rechace los paréntesis)
    consultas_gnews = [
        f'"{PERSONA}" OR "{PERSONA_COMPLETA}" when:7d',
        '"Santacroce" "Funes" when:7d'
    ]

    for q in consultas_gnews:
        try:
            rss_query = quote(q, safe="")
            rss_url = f"https://news.google.com/rss/search?q={rss_query}&hl=es-419&gl=AR&ceid=AR:es-419"
            resp = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            root = ET.fromstring(resp.content)
            items = list(root.iter("item"))
            print(f"Google News ({q}) -> status {resp.status_code}, {len(items)} notas encontradas")

            for item in items:
                titulo = item.findtext("title") or ""
                link_bruto = item.findtext("link") or ""
                link_real = limpiar_url_google_news(link_bruto)
                if not link_real.startswith("http") or link_real in urls_vistas:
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
            print(f"Error leyendo Google News RSS ({q}): {e}")

    # 2. DUCKDUCKGO WEB SEARCH (decodifica redirecciones y filtra URLs http válidas)
    if incluir_ddg:
        try:
            with DDGS() as ddgs:
                for r in ddgs.text(f'"{PERSONA}" Funes', region="ar-es", timelimit="w", max_results=25):
                    link_bruto = r.get("href", "")
                    link = limpiar_url_ddg(link_bruto)
                    if not link.startswith("http") or link in urls_vistas:
                        continue
                    urls_vistas.add(link)
                    resultados.append({
                        "medio": extraer_medio(link),
                        "url": link,
                        "texto": f"{r.get('title', '')} - {r.get('body', '')}"
                    })
        except Exception as e:
            print(f"Aviso DuckDuckGo: {e}")

    return resultados

def analizar_noticia(texto: str) -> EvaluacionNoticia:
    client = genai.Client(api_key=GEMINI_KEY)
    prompt = f"""
    Analiza esta noticia publicada sobre "{PERSONA}" ({PERSONA_COMPLETA}).
    
    HECHOS VERIFICADOS SOBRE LA PERSONA:
    {HECHOS_VERIFICADOS}
    
    NOTICIA:
    "{texto}"
    
    Dictamina si trata sobre él, resume brevemente de qué habla y clasifica si dice algo falso respecto a los hechos verificados, si lanza acusaciones sin pruebas, si es crítica periodística o si es una nota informativa/positiva.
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
            return EvaluacionNoticia.model_validate_json(resp.text)
        except Exception as e:
            print(f"Reintento IA {intento + 1}/3 ({e})...")
            time.sleep(4)

    return EvaluacionNoticia(
        es_sobre_la_persona=True,
        veredicto="VERDADERO_O_NEUTRO",
        afirmacion_falsa="",
        explicacion="Noticia detectada (análisis IA omitido por saturación temporal del servidor).",
        nivel_riesgo=3
    )

def ejecutar_escaneo(incluir_ddg: bool = True) -> dict:
    db = SessionLocal()
    noticias = buscar_noticias_y_web(incluir_ddg=incluir_ddg)
    nuevos = 0
    ya_existentes = 0

    for item in noticias:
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

        enviar_telegram(item["medio"], item["texto"], url, eval_ia)

    db.close()
    return {
        "procesados": len(noticias),
        "ya_en_bd": ya_existentes,
        "nuevos_guardados": nuevos
    }