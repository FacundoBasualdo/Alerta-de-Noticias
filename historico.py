import time
import hashlib
from ddgs import DDGS
from engine import (
    SessionLocal, Mencion, normalizar_url,
    extraer_medio, extraer_titular_limpio, menciona_objetivo,
    analizar_noticia, enviar_telegram
)

consultas = [
    'site:instagram.com ("Santacroce" OR "Roly" OR "intendente de Funes" OR ("Santacroce" "Funes"))',
    'site:facebook.com ("Santacroce" OR "Roly" OR "intendente de Funes" OR ("Santacroce" "Funes"))',
    'site:x.com ("Santacroce" OR "Roly" OR "intendente de Funes" OR ("Santacroce" "Funes"))',
]

db = SessionLocal()
nuevos = 0

with DDGS() as ddgs:
    for q in consultas:
        print(f"Buscando en {q}...")
        try:
            # max_results=50 y sin timelimit para traer todo el historial indexado posible
            resultados = list(ddgs.text(q, region="ar-es", max_results=50))
            print(f" -> Encontrados {len(resultados)} enlaces crudos.")
            
            for r in resultados:
                url = r.get("href", "")
                if not url.startswith("http"):
                    continue
                    
                h = hashlib.sha256(normalizar_url(url).encode("utf-8")).hexdigest()
                if db.query(Mencion).filter_by(hash_unico=h).first():
                    continue
                    
                titulo = extraer_titular_limpio(r.get("title", ""))
                texto = f"{titulo}. {r.get('body', '')}"
                
                if not menciona_objetivo(texto):
                    continue
                    
                eval_ia = analizar_noticia(texto)
                if eval_ia.es_sobre_la_persona:
                    medio = extraer_medio(url)
                    if enviar_telegram(medio, titulo, url, eval_ia):
                        db.add(Mencion(
                            hash_unico=h, plataforma=medio, autor=medio,
                            url_origen=url, texto=titulo, veredicto=eval_ia.veredicto,
                            afirmacion_falsa=eval_ia.afirmacion_falsa,
                            explicacion_ia=eval_ia.explicacion, nivel_riesgo=eval_ia.nivel_riesgo
                        ))
                        db.commit()
                        nuevos += 1
                        print(f" [+] Enviado: {medio} - {titulo[:50]}...")
        except Exception as e:
            print(f"Error en consulta {q}: {e}")
        time.sleep(3)

db.close()
print(f"\nBarrida finalizada. Se enviaron y guardaron {nuevos} menciones históricas nuevas.")