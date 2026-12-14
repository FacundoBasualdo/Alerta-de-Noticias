from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from engine import SessionLocal, Mencion, ejecutar_escaneo, PERSONA

app = FastAPI(title="Monitor de Prensa y Alertas")

@app.post("/api/escanear")
def api_escanear():
    return JSONResponse(ejecutar_escaneo())

@app.get("/", response_class=HTMLResponse)
def dashboard(filtro: str = "TODOS"):
    db = SessionLocal()
    query = db.query(Mencion).order_by(Mencion.fecha_deteccion.desc())
    if filtro != "TODOS":
        query = query.filter(Mencion.veredicto == filtro)
    menciones = query.limit(100).all()
    total_mentiras = db.query(Mencion).filter(Mencion.veredicto == "MENTIRA_DETECTADA").count()
    db.close()

    filas_html = ""
    for m in menciones:
        badge_color = {
            "MENTIRA_DETECTADA": "bg-red-600 text-white",
            "SOSPECHOSO_SIN_PRUEBAS": "bg-amber-500 text-black",
            "OPINION_CRITICA": "bg-slate-600 text-white",
            "VERDADERO_O_NEUTRO": "bg-emerald-600 text-white"
        }.get(m.veredicto, "bg-gray-500 text-white")

        filas_html += f"""
        <tr class="border-b border-slate-800 hover:bg-slate-800/50">
            <td class="p-3 text-sm font-bold text-sky-400">{m.plataforma}</td>
            <td class="p-3 text-sm max-w-xl">
                <p class="text-slate-200">{m.texto}</p>
                {f'<p class="mt-1 text-xs text-red-400 font-semibold">Falsedad: "{m.afirmacion_falsa}"</p>' if m.afirmacion_falsa else ''}
                <p class="mt-1 text-xs text-slate-400 italic">{m.explicacion_ia}</p>
            </td>
            <td class="p-3 text-sm"><span class="px-2 py-1 rounded text-xs font-bold {badge_color}">{m.veredicto}</span></td>
            <td class="p-3 text-sm font-bold text-center">{m.nivel_riesgo}/10</td>
            <td class="p-3 text-sm"><a href="{m.url_origen}" target="_blank" class="text-sky-400 underline">Abrir nota</a></td>
        </tr>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="es">
    <head>
        <meta charset="UTF-8">
        <title>Alertas de Prensa - {PERSONA}</title>
        <script src="https://cdn.tailwindcss.com"></script>
    </head>
    <body class="bg-slate-950 text-slate-100 min-h-screen p-6">
        <div class="max-w-6xl mx-auto">
            <div class="flex justify-between items-center mb-6">
                <div>
                    <h1 class="text-2xl font-bold">Monitor de Noticias y Alertas</h1>
                    <p class="text-slate-400 text-sm">Persona monitoreada: <strong class="text-white">{PERSONA}</strong></p>
                </div>
                <button id="btnScan" onclick="escanear()" class="bg-sky-600 hover:bg-sky-500 px-5 py-2.5 rounded-lg font-semibold">
                    Buscar Noticias Ahora
                </button>
            </div>
            <div class="bg-slate-900 rounded-lg border border-slate-800 overflow-x-auto">
                <table class="w-full text-left border-collapse">
                    <thead>
                        <tr class="border-b border-slate-700 text-slate-400 text-xs uppercase">
                            <th class="p-3">Medio</th>
                            <th class="p-3">Titular y Análisis IA</th>
                            <th class="p-3">Clasificación</th>
                            <th class="p-3 text-center">Riesgo</th>
                            <th class="p-3">Link</th>
                        </tr>
                    </thead>
                    <tbody>{filas_html or '<tr><td colspan="5" class="p-6 text-center text-slate-500">Sin noticias registradas aún.</td></tr>'}</tbody>
                </table>
            </div>
        </div>
        <script>
            async function escanear() {{
                const btn = document.getElementById('btnScan');
                btn.disabled = true;
                btn.innerText = 'Buscando en medios...';
                const res = await fetch('/api/escanear', {{ method: 'POST' }});
                const data = await res.json();
                alert(`Listo. Noticias revisadas: ${{data.procesados}} | Nuevas notificadas: ${{data.nuevos_guardados}}`);
                location.reload();
            }}
        </script>
    </body>
    </html>
    """