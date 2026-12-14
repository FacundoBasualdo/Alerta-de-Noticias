import time
from datetime import datetime
from engine import ejecutar_escaneo

INTERVALO_MINUTOS = 3
ciclo = 0

print(f"Monitor activo: Google News cada {INTERVALO_MINUTOS} min | Web profunda cada {INTERVALO_MINUTOS * 5} min...")

while True:
    ahora = datetime.now().strftime("%H:%M:%S")
    usar_ddg = (ciclo % 5 == 0)  # Cada 5 ciclos (15 min) consulta también DuckDuckGo
    try:
        resultado = ejecutar_escaneo(incluir_ddg=usar_ddg)
        print(f"[{ahora}] Escaneo (DDG={usar_ddg}): {resultado}")
    except Exception as e:
        print(f"[{ahora}] Error en el ciclo: {e}")

    ciclo += 1
    time.sleep(INTERVALO_MINUTOS * 60)