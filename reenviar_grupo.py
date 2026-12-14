import time
from engine import SessionLocal, Mencion, EvaluacionNoticia, enviar_telegram

# Cantidad de menciones históricas que querés publicar en el grupo nuevo
CANTIDAD = 30

db = SessionLocal()
# Trae las últimas N ordenadas de la más vieja a la más nueva para mantener el orden cronológico
ultimas = db.query(Mencion).order_by(Mencion.id.desc()).limit(CANTIDAD).all()
ultimas.reverse()

print(f"Reenviando {len(ultimas)} menciones guardadas al grupo nuevo...")

enviadas = 0
for m in ultimas:
    eval_reconstruida = EvaluacionNoticia(
        es_sobre_la_persona=True,
        veredicto=m.veredicto or "VERDADERO_O_NEUTRO",
        afirmacion_falsa=m.afirmacion_falsa or "",
        explicacion=m.explicacion_ia or "",
        nivel_riesgo=m.nivel_riesgo or 1
    )
    if enviar_telegram(m.plataforma or "Web", m.texto or "", m.url_origen or "", eval_reconstruida):
        enviadas += 1
        print(f"[{enviadas}/{len(ultimas)}] Enviada: {(m.texto or '')[:60]}...")
    # Pausa de 2.5s para evitar límite de spam de Telegram (máx 20 msgs/min en grupos)
    time.sleep(2.5)

db.close()
print(f"\nListo: {enviadas} menciones publicadas en el grupo.")