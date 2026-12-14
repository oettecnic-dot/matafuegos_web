import json
import os
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

WEBHOOK_URL = os.environ.get(
    "APPS_SCRIPT_WEBHOOK_URL",
    "https://script.google.com/macros/s/AKfycbyVtppQ3VzR-rSjRIWhn16ggKnvDCV1pL8BsONKBmt54YHiDrUMRV12w7zsJ_JP3gd6/exec",
)

EMPRESA_NOMBRE = "L y L MATAGUEGOS — SEGURIDAD"
WHATSAPP_NUMERO = os.environ.get("WHATSAPP_NUMERO", "5491161726657")
EMAIL_DESTINO = os.environ.get("EMAIL_DESTINO", "oettecnic@gmail.com")

_CATALOGO_ACTUAL = []
_ULTIMA_CARGA_TS = 0.0
_ULTIMO_ERROR_CATALOGO = None
_ULTIMO_RAW_PREVIEW = None
_CARGA_EN_CURSO = False
_LOCK_CATALOGO = threading.Lock()
TTL_CACHE_SEGUNDOS = 300

STOPWORDS_BUSQUEDA = {
    "y", "e", "o", "u", "de", "del", "la", "el", "los", "las", "con", "para", "en", "por", "a",
}


def _limpiar_texto_crudo(val) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    for _ in range(3):
        s = s.replace('\\"', '"').replace("\\\\", "\\").strip()
        while len(s) >= 2 and (
            (s.startswith('"') and s.endswith('"'))
            or (s.startswith("'") and s.endswith("'"))
        ):
            s = s[1:-1].strip()
    return s.strip()


def normalizar_texto(texto: str) -> str:
    s = _limpiar_texto_crudo(texto).lower()
    s = "".join(
        ch for ch in unicodedata.normalize("NFD", s)
        if unicodedata.category(ch) != "Mn"
    )
    s = re.sub(r"(\d+(?:[.,]\d+)?)\s*(kg|g|gr|lts?|l|ml|mm|cm)\b", r"\1 \2", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _limpiar_numero_precio(valor) -> float:
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    txt = _limpiar_texto_crudo(valor)
    if not txt:
        return 0.0
    if re.search(r"\b(kg|g|gr|lts?|l|ml|mm|cm|iram|dps|opds|nfpa|gcba)\b", txt.lower()) and "$" not in txt:
        return 0.0
    txt = txt.replace("$", "").replace("ARS", "").replace("ars", "").replace(" ", "").strip()
    if "." in txt and "," in txt:
        txt = txt.replace(".", "").replace(",", ".")
    elif "." in txt:
        partes = txt.split(".")
        if len(partes) > 2 or (len(partes) == 2 and len(partes[1]) == 3 and partes[0] != "0"):
            txt = "".join(partes)
    elif "," in txt:
        partes = txt.split(",")
        if len(partes) == 2 and len(partes[1]) == 3 and partes[0] != "0":
            txt = "".join(partes)
        else:
            txt = txt.replace(",", ".")
    try:
        return float(txt)
    except ValueError:
        nums = re.findall(r"\d+(?:[.,]\d+)?", txt)
        if not nums:
            return 0.0
        try:
            return float(nums[0].replace(",", "."))
        except ValueError:
            return 0.0


def _formatear_precio(valor_num: float) -> str:
    if valor_num <= 0:
        return "A consultar"
    if valor_num.is_integer():
        return f"${int(round(valor_num)):,}".replace(",", ".")
    return f"${valor_num:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _normalizar_diccionario_fila(fila: dict) -> dict:
    return {_limpiar_texto_crudo(k): v for k, v in fila.items()}


def _obtener_valor(fila: dict, claves: list, default: str = "") -> str:
    for clave in claves:
        if clave in fila and fila[clave] is not None:
            val = _limpiar_texto_crudo(fila[clave])
            if val != "":
                return val
    return default


def _extraer_filas_webhook(raw_data) -> list:
    if isinstance(raw_data, list):
        return raw_data
    if isinstance(raw_data, dict):
        for clave in ("items", "data", "rows", "productos", "catalogo", "records"):
            val = raw_data.get(clave)
            if isinstance(val, list):
                return val
    return []


def _buscar_precio_en_fila(fila: dict) -> float:
    claves_prioritarias = [
        "Columna_10", "Columna_9", "Columna_8", "Columna_11", "Columna_12",
        "Columna_13", "Columna_14", "Columna_15",
        "Precio Venta", "Precio ($)", "Precio Unitario", "Importe", "Valor",
        "Precio", "precio_venta", "precio",
    ]
    for clave in claves_prioritarias:
        if clave in fila and fila[clave] is not None:
            num = _limpiar_numero_precio(fila[clave])
            if num > 0:
                return num

    claves_excluidas = {
        "Columna_2", "Columna_3", "Columna_4", "Columna_5", "Columna_6", "Columna_7",
        "SKU", "Sku", "sku", "Código", "Codigo", "codigo",
        "Categoría", "Categoria", "categoria",
        "Subcategoría / Tipo", "Subcategoria / Tipo", "Tipo", "tipo",
        "Descripción del Producto", "Descripcion del Producto", "Nombre", "Producto",
        "Capacidad / Medida", "Capacidad", "Medida", "Peso", "Kilos", "peso",
        "Stock Actual", "Stock", "stock",
    }
    for clave, val in fila.items():
        if clave in claves_excluidas or val is None:
            continue
        num = _limpiar_numero_precio(val)
        if num > 0:
            return num

    return 0.0


def _catalogo_respaldo() -> list:
    respaldo = [
        {"sku": "MAT-0002", "categoria": "Matafuegos", "tipo": "Polvo Químico ABC", "nombre": "Matafuego Polvo Químico Seco ABC", "peso": "5 kg", "precio_num": 0, "precio_str": "A consultar", "norma": "IRAM 3523 / DPS"},
        {"sku": "MAT-0004", "categoria": "Matafuegos", "tipo": "Polvo Químico ABC", "nombre": "Matafuego Polvo Químico Seco ABC Manual", "peso": "10 kg", "precio_num": 0, "precio_str": "A consultar", "norma": "IRAM 3523 / DPS"},
        {"sku": "REC-0015", "categoria": "Recargas", "tipo": "Mantenimiento", "nombre": "Servicio Recarga Polvo ABC 5kg", "peso": "5 kg", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
        {"sku": "REC-0018", "categoria": "Recargas", "tipo": "Mantenimiento", "nombre": "Servicio Recarga Polvo ABC 10kg", "peso": "10 kg", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
        {"sku": "REC-0020", "categoria": "Recargas", "tipo": "Prueba Hidráulica", "nombre": "Ensayo Presión Hidrostática Quinquenal", "peso": "Unidad", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
        {"sku": "SEG-0101", "categoria": "Seguridad", "tipo": "Iluminación", "nombre": "Luz de Emergencia LED 60 Leds Autonomía 6hs", "peso": "Unidad", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
        {"sku": "CAR-0201", "categoria": "Cartelería", "tipo": "Señalización", "nombre": "Cartel Señalización Salida / Emergencia Fotoluminiscente", "peso": "Unidad", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
        {"sku": "CAR-0202", "categoria": "Cartelería", "tipo": "Señalización", "nombre": "Cartel Chapa Matafuego ABC reglamentario", "peso": "25x25 cm", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
        {"sku": "SEG-0105", "categoria": "Seguridad", "tipo": "Accesorios", "nombre": "Soporte Baliza / Gancho Pared para Matafuego", "peso": "Unidad", "precio_num": 0, "precio_str": "A consultar", "norma": ""},
    ]
    for item in respaldo:
        item["precio"] = item["precio_str"]
        item["precio_venta"] = item["precio_str"]
        item["_busqueda"] = normalizar_texto(
            f"{item['sku']} {item['categoria']} {item['tipo']} {item['nombre']} {item['peso']} {item['norma']}"
        )
    return respaldo


def _refrescar_en_segundo_plano(webhook_url: str) -> None:
    global _CATALOGO_ACTUAL, _ULTIMA_CARGA_TS, _ULTIMO_ERROR_CATALOGO, _ULTIMO_RAW_PREVIEW, _CARGA_EN_CURSO
    try:
        req = urllib.request.Request(webhook_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
            raw_data = json.loads(raw_txt)
            if isinstance(raw_data, str):
                raw_data = json.loads(raw_data)

        filas = _extraer_filas_webhook(raw_data)
        productos = []

        for fila_raw in filas:
            if not isinstance(fila_raw, dict):
                continue
            fila = _normalizar_diccionario_fila(fila_raw)

            sku = _obtener_valor(
                fila, ["Columna_2", "SKU", "Sku", "sku", "Código", "Codigo", "codigo", "Columna_1"]
            )
            categoria = _obtener_valor(
                fila, ["Columna_3", "Categoría", "Categoria", "categoria"]
            )
            tipo = _obtener_valor(
                fila, ["Columna_4", "Subcategoría / Tipo", "Subcategoria / Tipo", "Tipo", "tipo"]
            )
            nombre = _obtener_valor(
                fila,
                [
                    "Columna_5",
                    "Descripción del Producto",
                    "Descripcion del Producto",
                    "Descripción",
                    "Descripcion",
                    "Nombre",
                    "Producto",
                    "nombre",
                    "producto",
                ],
            )
            if not nombre:
                nombre = _obtener_valor(
                    fila, ["Columna_12", "Norma / Certificación", "Norma", "Columna_4", "Columna_3"]
                )

            peso = _obtener_valor(
                fila,
                ["Columna_6", "Capacidad / Medida", "Capacidad", "Medida", "Peso", "Kilos", "peso"],
            )
            stock = _obtener_valor(
                fila, ["Columna_7", "Stock Actual", "Stock", "stock"]
            )
            estado = _obtener_valor(fila, ["Columna_11", "Estado", "estado"])
            norma = _obtener_valor(
                fila, ["Columna_12", "Norma / Certificación", "Norma / Certificacion", "Norma", "norma"]
            )

            sku_norm = sku.strip().upper()
            nombre_norm = nombre.strip().upper()

            if (
                not nombre
                or nombre_norm in {
                    "DESCRIPCIÓN DEL PRODUCTO",
                    "DESCRIPCION DEL PRODUCTO",
                    "PRODUCTO",
                    "NOMBRE",
                }
                or sku_norm in {
                    "SKU",
                    "TOTAL PRODUCTOS",
                    "ITEMS REGISTRADOS",
                    "STOCK TOTAL DISPONIBLE",
                    "CODIGO",
                    "CÓDIGO",
                }
            ):
                continue

            precio_num = _buscar_precio_en_fila(fila)
            precio_str = _formatear_precio(precio_num)
            texto_busqueda = normalizar_texto(
                f"{sku} {categoria} {tipo} {nombre} {peso} {norma} {estado}"
            )

            productos.append({
                "sku": sku,
                "categoria": categoria,
                "tipo": tipo,
                "nombre": nombre,
                "peso": peso,
                "stock": stock,
                "precio_num": precio_num,
                "precio_str": precio_str,
                "precio": precio_str,
                "precio_venta": precio_str,
                "estado": estado,
                "norma": norma,
                "_busqueda": texto_busqueda,
            })

        with _LOCK_CATALOGO:
            _ULTIMO_RAW_PREVIEW = raw_txt[:600]
            _ULTIMO_ERROR_CATALOGO = None
            if len(productos) > 9:
                _CATALOGO_ACTUAL = productos
                _ULTIMA_CARGA_TS = time.time()
        print(f"[CATALOGO] Productos cargados desde Sheets: {len(productos)}")
    except Exception as e:
        with _LOCK_CATALOGO:
            _ULTIMO_ERROR_CATALOGO = f"{type(e).__name__}: {e}"
        print(f"[CATALOGO] Error al leer Apps Script ({webhook_url}): {type(e).__name__}: {e}")
    finally:
        with _LOCK_CATALOGO:
            _CARGA_EN_CURSO = False


def cargar_catalogo_desde_sheets(webhook_url: str = WEBHOOK_URL, forzar: bool = False) -> list:
    global _CARGA_EN_CURSO
    ahora = time.time()

    with _LOCK_CATALOGO:
        tiene_cache = len(_CATALOGO_ACTUAL) > 9
        vencido = (ahora - _ULTIMA_CARGA_TS) >= TTL_CACHE_SEGUNDOS
        if (forzar or not tiene_cache or vencido) and not _CARGA_EN_CURSO:
            _CARGA_EN_CURSO = True
            hilo = threading.Thread(target=_refrescar_en_segundo_plano, args=(webhook_url,), daemon=True)
            hilo.start()

        if tiene_cache:
            return list(_CATALOGO_ACTUAL)

    # Si aún no hay caché cargada, intentamos una lectura rápida de 8s sin bloquear más
    try:
        req = urllib.request.Request(webhook_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
            raw_data = json.loads(raw_txt)
            if isinstance(raw_data, str):
                raw_data = json.loads(raw_data)
        filas = _extraer_filas_webhook(raw_data)
        productos = []
        for fila_raw in filas:
            if not isinstance(fila_raw, dict):
                continue
            fila = _normalizar_diccionario_fila(fila_raw)
            sku = _obtener_valor(fila, ["Columna_2", "SKU", "Sku", "sku", "Código", "Codigo", "codigo", "Columna_1"])
            categoria = _obtener_valor(fila, ["Columna_3", "Categoría", "Categoria", "categoria"])
            tipo = _obtener_valor(fila, ["Columna_4", "Subcategoría / Tipo", "Subcategoria / Tipo", "Tipo", "tipo"])
            nombre = _obtener_valor(fila, ["Columna_5", "Descripción del Producto", "Descripcion del Producto", "Nombre", "Producto"])
            if not nombre:
                nombre = _obtener_valor(fila, ["Columna_12", "Norma / Certificación", "Norma", "Columna_4", "Columna_3"])
            peso = _obtener_valor(fila, ["Columna_6", "Capacidad / Medida", "Capacidad", "Medida", "Peso", "Kilos", "peso"])
            stock = _obtener_valor(fila, ["Columna_7", "Stock Actual", "Stock", "stock"])
            estado = _obtener_valor(fila, ["Columna_11", "Estado", "estado"])
            norma = _obtener_valor(fila, ["Columna_12", "Norma / Certificación", "Norma", "norma"])
            if not nombre:
                continue
            precio_num = _buscar_precio_en_fila(fila)
            precio_str = _formatear_precio(precio_num)
            productos.append({
                "sku": sku,
                "categoria": categoria,
                "tipo": tipo,
                "nombre": nombre,
                "peso": peso,
                "stock": stock,
                "precio_num": precio_num,
                "precio_str": precio_str,
                "precio": precio_str,
                "precio_venta": precio_str,
                "estado": estado,
                "norma": norma,
                "_busqueda": normalizar_texto(f"{sku} {categoria} {tipo} {nombre} {peso} {norma} {estado}"),
            })
        if len(productos) > 9:
            with _LOCK_CATALOGO:
                _CATALOGO_ACTUAL = productos
                _ULTIMA_CARGA_TS = time.time()
                _ULTIMO_ERROR_CATALOGO = None
            return productos
    except Exception:
        pass

    return _catalogo_respaldo()


def _variantes_token(tok: str) -> list:
    variantes = {tok}
    if len(tok) > 4 and tok.endswith("es"):
        variantes.add(tok[:-2])
    if len(tok) > 3 and tok.endswith("s"):
        variantes.add(tok[:-1])
    variantes.add(tok + "s")
    variantes.add(tok + "es")
    return [v for v in variantes if len(v) >= 2]


def filtrar_catalogo(productos: list, consulta: str) -> list:
    consulta_limpia = (consulta or "").strip()
    q_norm = normalizar_texto(consulta_limpia)
    if not q_norm:
        return productos

    q_compacto = re.sub(r"[^a-z0-9]+", "", consulta_limpia.lower())
    tokens_raw = q_norm.split()
    tokens_utiles = [t for t in tokens_raw if t not in STOPWORDS_BUSQUEDA]
    tokens = tokens_utiles if tokens_utiles else tokens_raw

    resultados = []
    for prod in productos:
        sku_compacto = re.sub(r"[^a-z0-9]+", "", str(prod.get("sku", "")).lower())
        base = prod.get("_busqueda") or normalizar_texto(
            f"{prod.get('sku', '')} {prod.get('categoria', '')} {prod.get('tipo', '')} "
            f"{prod.get('nombre', '')} {prod.get('peso', '')} {prod.get('norma', '')}"
        )

        puntaje = 0
        if q_compacto and q_compacto in sku_compacto:
            puntaje += 200
        if q_norm in base:
            puntaje += 100

        matches = 0
        for tok in tokens:
            if any(v in base for v in _variantes_token(tok)):
                matches += 1
                puntaje += 20

        if matches >= 1 or puntaje > 0:
            resultados.append((puntaje + matches * 5, prod))

    resultados.sort(key=lambda par: par[0], reverse=True)
    return [prod for _, prod in resultados]


def guardar_cotizacion_en_sheets(payload: dict) -> bool:
    try:
        data_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            WEBHOOK_URL,
            data=data_bytes,
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception as e:
        print(f"Error al guardar cotización en Sheets: {e}")
        return False


@app.route("/", methods=["GET", "POST"])
def index():
    forzar = request.args.get("refresh") == "1"
    catalogo = cargar_catalogo_desde_sheets(forzar=forzar)
    busqueda = (request.values.get("q") or request.form.get("busqueda") or "").strip()
    productos_visibles = filtrar_catalogo(catalogo, busqueda) if busqueda else catalogo

    whatsapp_url = None
    email_url = None
    resumen_items = []
    total_estimado = 0.0
    monto_sena = 0.0
    mensaje_preview = ""
    cotizacion_guardada = False

    if request.method == "POST" and request.form.get("accion") != "buscar":
        nombre = (request.form.get("nombre") or "").strip()
        empresa_cliente = (request.form.get("empresa") or "").strip()
        servicio = (request.form.get("servicio") or "").strip()
        detalles = (request.form.get("detalles") or "").strip()
        skus_seleccionados = request.form.getlist("sku")

        for sku_sel in skus_seleccionados:
            cant_raw = request.form.get(f"cant_{sku_sel}", "1")
            cant_val = max(1, int(_limpiar_numero_precio(cant_raw) or 1))
            prod = next((p for p in catalogo if str(p.get("sku", "")).strip() == str(sku_sel).strip()), None)
            if prod:
                subtotal = float(prod.get("precio_num") or 0.0) * cant_val
                total_estimado += subtotal
                resumen_items.append({
                    "sku": prod.get("sku", ""),
                    "nombre": prod.get("nombre", ""),
                    "peso": prod.get("peso", ""),
                    "cantidad": cant_val,
                    "precio_str": prod.get("precio_str", "A consultar"),
                    "subtotal": subtotal,
                })

        monto_sena = round(total_estimado * 0.5, 2)
        lineas_items = [
            f"- [{it['sku']}] {it['nombre']} ({it['peso']}) x{it['cantidad']} ({it['precio_str']})"
            for it in resumen_items
        ]
        mensaje_preview = (
            f"Consulta de cotización - {EMPRESA_NOMBRE}\n"
            f"Cliente: {nombre or 'No especificado'}\n"
            f"Empresa/Consorcio: {empresa_cliente or 'No especificado'}\n"
            f"Servicio/Consulta: {servicio or 'Cotización catálogo'}\n"
            + ("\n".join(lineas_items) + "\n" if lineas_items else "")
            + (f"Detalles: {detalles}\n" if detalles else "")
            + f"Total estimado: {_formatear_precio(total_estimado)}"
        )

        whatsapp_url = f"https://wa.me/{WHATSAPP_NUMERO}?text={urllib.parse.quote(mensaje_preview)}"
        asunto_mail = urllib.parse.quote(f"Cotización {EMPRESA_NOMBRE} - {nombre or empresa_cliente or 'Cliente'}")
        cuerpo_mail = urllib.parse.quote(mensaje_preview)
        email_url = f"mailto:{EMAIL_DESTINO}?subject={asunto_mail}&body={cuerpo_mail}"

        cotizacion_guardada = guardar_cotizacion_en_sheets({
            "accion": "guardar_cotizacion",
            "nombre": nombre,
            "empresa": empresa_cliente,
            "servicio": servicio,
            "detalles": detalles,
            "total_estimado": total_estimado,
            "mensaje": mensaje_preview,
        })

    return render_template(
        "index.html",
        empresa_nombre=EMPRESA_NOMBRE,
        catalogo=catalogo,
        productos=productos_visibles,
        productos_visibles=productos_visibles,
        busqueda=busqueda,
        whatsapp_url=whatsapp_url,
        email_url=email_url,
        resumen_items=resumen_items,
        total_estimado=total_estimado,
        monto_sena=monto_sena,
        mensaje_preview=mensaje_preview,
        cotizacion_guardada=cotizacion_guardada,
    )


@app.route("/debug-catalogo")
def debug_catalogo():
    catalogo = cargar_catalogo_desde_sheets(forzar=request.args.get("refresh") == "1")
    with _LOCK_CATALOGO:
        err = _ULTIMO_ERROR_CATALOGO
        raw_prev = _ULTIMO_RAW_PREVIEW
        en_curso = _CARGA_EN_CURSO
    return jsonify({
        "total_items": len(catalogo),
        "carga_en_curso": en_curso,
        "ultimo_error": err,
        "ultimo_raw_preview": raw_prev,
        "primeros_5": catalogo[:5],
    })


@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "matafuegos_web"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
