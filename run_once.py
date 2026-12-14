from datetime import datetime
from engine import ejecutar_escaneo

if __name__ == "__main__":
    resultado = ejecutar_escaneo(incluir_ddg=True)
    print(f"[{datetime.now()}] Escaneo finalizado:", resultado)