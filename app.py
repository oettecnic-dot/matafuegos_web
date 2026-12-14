import json
import os
import re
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

_ULTIMO_CATALOGO_VALIDO = []
_ULTIMA_CARGA_TS = 0.0
_ULTIMO_ERROR_CATALOGO = None
_ULTIMO_RAW_PREVIEW = None
TTL_CACHE_SEGUNDOS = 180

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


def cargar_catalogo_desde_sheets(webhook_url: str = WEBHOOK_URL, forzar: bool = False) -> list:
    global _ULTIMO_CATALOGO_VALIDO, _ULTIMA_CARGA_TS, _ULTIMO_ERROR_CATALOGO, _ULTIMO_RAW_PREVIEW

    if forzar:
        _ULTIMO_CATALOGO_VALIDO = []
        _ULTIMA_CARGA_TS = 0.0

    ahora = time.time()
    if not forzar and _ULTIMO_CATALOGO_VALIDO and (ahora - _ULTIMA_CARGA_TS) < TTL_CACHE_SEGUNDOS:
        return _ULTIMO_CATALOGO_VALIDO

    productos = []
    try:
        req = urllib.request.Request(webhook_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
            _ULTIMO_RAW_PREVIEW = raw_txt[:600]
            raw_data = json.loads(raw_txt)
            if isinstance(raw_data, str):
                raw_data = json.loads(raw_data)

        filas = _extraer_filas_webhook(raw_data)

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

        _ULTIMO_ERROR_CATALOGO = None
        if len(productos) > 9:
            _ULTIMO_CATALOGO_VALIDO = productos
            _ULTIMA_CARGA_TS = ahora
        print(f"[CATALOGO] Productos cargados desde Sheets: {len(productos)}")
    except Exception as e:
        _ULTIMO_ERROR_CATALOGO = f"{type(e).__name__}: {e}"
        print(f"[CATALOGO] Error al leer Apps Script ({webhook_url}): {_ULTIMO_ERROR_CATALOGO}")

    if len(productos) > 9:
        return productos

    if _ULTIMO_CATALOGO_VALIDO:
        return _ULTIMO_CATALOGO_VALIDO

    if productos:
        return productos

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
