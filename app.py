import json
import os
import re
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

WEBHOOK_URL = os.environ.get(
    "APPS_SCRIPT_WEBHOOK_URL",
    "https://script.google.com/macros/s/AKfycbxJxyBiIjhkJCXBrulXxen-1qvO8LvcZvKUhyc047qudHsRrwfvJjnsJkjbeG1QKLG9/exec",
)

EMPRESA_NOMBRE = "L y L MATAGUEGOS — SEGURIDAD"
WHATSAPP_NUMERO = os.environ.get("WHATSAPP_NUMERO", "5491161726657")
EMAIL_DESTINO = os.environ.get("EMAIL_DESTINO", "oettecnic@gmail.com")

RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
MAIL_FROM = os.environ.get("MAIL_FROM", "onboarding@resend.dev").strip()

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


def _extraer_primitivo(val):
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    if isinstance(val, dict):
        for k in ("value", "val", "text", "label", "v"):
            if k in val and val[k] is not None:
                return _extraer_primitivo(val[k])
        for v in val.values():
            if v is not None and str(v).strip() != "":
                return _extraer_primitivo(v)
        return ""
    if isinstance(val, (list, tuple)):
        for item in val:
            res = _extraer_primitivo(item)
            if res is not None and str(res).strip() != "":
                return res
        return ""
    return str(val)


def _limpiar_texto_crudo(val) -> str:
    prim = _extraer_primitivo(val)
    if prim is None:
        return ""
    s = str(prim).strip()
    for _ in range(4):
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


def _clave_canonica(clave: str) -> str:
    return normalizar_texto(clave)


def _limpiar_numero_precio(valor) -> float:
    prim = _extraer_primitivo(valor)
    if prim is None:
        return 0.0
    if isinstance(prim, (int, float)):
        return float(prim)
    txt = _limpiar_texto_crudo(prim)
    if not txt:
        return 0.0
    if "%" in txt:
        return 0.0
    if re.search(r"\b(kg|g|gr|lts?|l|ml|mm|cm|iram|dps|opds|nfpa|gcba|bar)\b", txt.lower()) and "$" not in txt:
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
    val = round(float(valor_num), 2)
    if abs(val - round(val)) < 0.01:
        return f"${int(round(val)):,}".replace(",", ".")
    return f"${val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _normalizar_diccionario_fila(fila: dict) -> dict:
    normalizada = {}
    for k, v in fila.items():
        clave_limpia = _limpiar_texto_crudo(k)
        if clave_limpia:
            normalizada[clave_limpia] = v
            canon = _clave_canonica(clave_limpia)
            if canon and canon not in normalizada:
                normalizada[canon] = v
    return normalizada


def _obtener_valor(fila: dict, claves: list, default: str = "") -> str:
    for clave in claves:
        candidatos = [clave, _clave_canonica(clave)]
        for cand in candidatos:
            if cand in fila and fila[cand] is not None:
                val = _limpiar_texto_crudo(fila[cand])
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


def _parsear_porcentaje(valor) -> float:
    prim = _extraer_primitivo(valor)
    if prim is None or prim == "":
        return 0.0
    if isinstance(prim, (int, float)):
        num = float(prim)
        return num * 100.0 if 0 < abs(num) < 1 else num
    txt = _limpiar_texto_crudo(prim).replace("%", "").replace(",", ".").strip()
    try:
        return float(txt)
    except ValueError:
        return 0.0


def _calcular_precio_desde_costo_y_margen(fila: dict) -> float:
    costo_txt = _obtener_valor(
        fila, ["Costo Unit.", "Costo Unitario", "Costo", "costo", "costo_unitario"]
    )
    margen_txt = _obtener_valor(
        fila, ["Margen %", "Margen", "margen", "margen_pct"]
    )
    costo = _limpiar_numero_precio(costo_txt)
    margen = _parsear_porcentaje(margen_txt)
    if costo > 0 and margen > 0:
        return round(costo * (1.0 + (margen / 100.0)), 2)
    return 0.0


def _buscar_precio_en_fila(fila: dict) -> float:
    claves_precio_venta = [
        "Precio Venta",
        "precio_venta",
        "precioVenta",
        "Precio de Venta",
        "Precio ($)",
        "Precio Unitario",
        "Precio",
        "precio",
        "Importe",
        "Valor",
    ]
    for clave in claves_precio_venta:
        for cand in (clave, _clave_canonica(clave)):
            if cand in fila and fila[cand] is not None:
                num = _limpiar_numero_precio(fila[cand])
                if num > 0:
                    return num

    calculado = _calcular_precio_desde_costo_y_margen(fila)
    if calculado > 0:
        return calculado

    claves_excluidas = {
        _clave_canonica(c)
        for c in [
            "SKU", "Sku", "sku", "Código", "Codigo", "codigo",
            "Categoría", "Categoria", "categoria",
            "Subcategoría / Tipo", "Subcategoria / Tipo", "Subcategoria/Tipo", "Tipo", "tipo",
            "Descripción del Producto", "Descripcion del Producto", "Descripción Del Producto",
            "Descripcion", "Descripción", "Nombre", "Producto",
            "Capacidad / Medida", "Capacidad/Medida", "Capacidad", "Medida", "Peso", "Kilos", "peso",
            "Stock Actual", "Stock", "stock",
            "Costo Unit.", "Costo Unitario", "Costo", "costo", "costo_unitario",
            "Margen %", "Margen", "margen", "margen_pct",
            "Estado", "estado",
            "Norma / Certificación", "Norma / Certificacion", "Norma", "norma",
        ]
    }
    for clave, val in fila.items():
        if _clave_canonica(clave) in claves_excluidas or val is None:
            continue
        num = _limpiar_numero_precio(val)
        if num > 0:
            return num

    return 0.0


def _catalogo_respaldo() -> list:
    respaldo = [
        {"sku": "MAT-0002", "categoria": "Matafuegos", "tipo": "Polvo Químico ABC", "nombre": "Matafuego Polvo Químico Seco ABC", "peso": "5 kg", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": "IRAM 3523 / DPS"},
        {"sku": "MAT-0004", "categoria": "Matafuegos", "tipo": "Polvo Químico ABC", "nombre": "Matafuego Polvo Químico Seco ABC Manual", "peso": "10 kg", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": "IRAM 3523 / DPS"},
        {"sku": "REC-0015", "categoria": "Recargas", "tipo": "Mantenimiento", "nombre": "Servicio Recarga Polvo ABC 5kg", "peso": "5 kg", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
        {"sku": "REC-0018", "categoria": "Recargas", "tipo": "Mantenimiento", "nombre": "Servicio Recarga Polvo ABC 10kg", "peso": "10 kg", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
        {"sku": "REC-0020", "categoria": "Recargas", "tipo": "Prueba Hidráulica", "nombre": "Ensayo Presión Hidrostática Quinquenal", "peso": "Unidad", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
        {"sku": "SEG-0101", "categoria": "Seguridad", "tipo": "Iluminación", "nombre": "Luz de Emergencia LED 60 Leds Autonomía 6hs", "peso": "Unidad", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
        {"sku": "CAR-0201", "categoria": "Cartelería", "tipo": "Señalización", "nombre": "Cartel Señalización Salida / Emergencia Fotoluminiscente", "peso": "Unidad", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
        {"sku": "CAR-0202", "categoria": "Cartelería", "tipo": "Señalización", "nombre": "Cartel Chapa Matafuego ABC reglamentario", "peso": "25x25 cm", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
        {"sku": "SEG-0105", "categoria": "Seguridad", "tipo": "Accesorios", "nombre": "Soporte Baliza / Gancho Pared para Matafuego", "peso": "Unidad", "stock": "", "precio_num": 0.0, "precio_str": "A consultar", "estado": "", "norma": ""},
    ]
    for item in respaldo:
        item["precio"] = item["precio_str"]
        item["precio_venta"] = item["precio_str"]
        item["_busqueda"] = normalizar_texto(
            f"{item['sku']} {item['categoria']} {item['tipo']} {item['nombre']} {item['peso']} {item['norma']}"
        )
    return respaldo


def _fila_lista_a_dict(fila_lista: list) -> dict:
    if len(fila_lista) >= 12 and _limpiar_texto_crudo(fila_lista[0]) == "":
        cols = fila_lista[1:12]
    else:
        cols = fila_lista[:11]

    def _at(idx):
        return cols[idx] if idx < len(cols) else ""

    return {
        "Sku": _at(0),
        "Categoría": _at(1),
        "Subcategoria / Tipo": _at(2),
        "Descripción Del Producto": _at(3),
        "Capacidad / Medida": _at(4),
        "Stock Actual": _at(5),
        "Costo Unit.": _at(6),
        "Margen %": _at(7),
        "Precio Venta": _at(8),
        "Estado": _at(9),
        "Norma / Certificación": _at(10),
    }


def _parsear_filas_a_productos(filas: list) -> list:
    productos = []
    for fila_raw in filas:
        if isinstance(fila_raw, (list, tuple)):
            fila_dict = _fila_lista_a_dict(list(fila_raw))
        elif isinstance(fila_raw, dict):
            fila_dict = fila_raw
        else:
            continue

        fila = _normalizar_diccionario_fila(fila_dict)

        sku = _obtener_valor(
            fila, ["Sku", "SKU", "sku", "Código", "Codigo", "codigo"]
        )
        categoria = _obtener_valor(
            fila, ["Categoría", "Categoria", "categoria"]
        )
        tipo = _obtener_valor(
            fila, ["Subcategoria / Tipo", "Subcategoría / Tipo", "Subcategoria/Tipo", "subcategoria", "Tipo", "tipo"]
        )
        nombre = _obtener_valor(
            fila,
            [
                "Descripción Del Producto",
                "Descripción del Producto",
                "Descripcion del Producto",
                "Descripción",
                "Descripcion",
                "descripcion",
                "Nombre",
                "Producto",
                "nombre",
                "producto",
            ],
        )
        peso = _obtener_valor(
            fila,
            ["Capacidad / Medida", "Capacidad/Medida", "capacidad", "Capacidad", "Medida", "Peso", "Kilos", "peso"],
        )
        stock = _obtener_valor(
            fila, ["Stock Actual", "Stock", "stock"]
        )
        estado = _obtener_valor(fila, ["Estado", "estado"])
        norma = _obtener_valor(
            fila, ["Norma / Certificación", "Norma / Certificacion", "Norma/Certificación", "Norma", "norma"]
        )

        sku_norm = sku.strip().upper()
        nombre_norm = nombre.strip().upper()

        if (
            not sku
            or not nombre
            or nombre_norm in {
                "DESCRIPCIÓN DEL PRODUCTO",
                "DESCRIPCION DEL PRODUCTO",
                "PRODUCTO",
                "NOMBRE",
            }
            or sku_norm in {
                "SKU",
                "TOTAL PRODUCTOS",
                "CATEGORÍAS ACTIVAS",
                "CATEGORIAS ACTIVAS",
                "STOCK TOTAL DISPONIBLE",
                "PRECIO PROMEDIO VENTA",
                "ITEMS REGISTRADOS",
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
    return productos


def _refrescar_en_segundo_plano(webhook_url: str) -> None:
    global _CATALOGO_ACTUAL, _ULTIMA_CARGA_TS, _ULTIMO_ERROR_CATALOGO, _ULTIMO_RAW_PREVIEW, _CARGA_EN_CURSO
    try:
        req = urllib.request.Request(webhook_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
            raw_data = json.loads(raw_txt)
            if isinstance(raw_data, str):
                raw_data = json.loads(raw_data)

        filas = _extraer_filas_webhook(raw_data)
        productos = _parsear_filas_a_productos(filas)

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
    global _CATALOGO_ACTUAL, _ULTIMA_CARGA_TS, _ULTIMO_ERROR_CATALOGO, _CARGA_EN_CURSO
    ahora = time.time()

    try:
        with _LOCK_CATALOGO:
            if forzar:
                _ULTIMA_CARGA_TS = 0.0
            tiene_cache = len(_CATALOGO_ACTUAL) > 9
            vencido = (ahora - _ULTIMA_CARGA_TS) >= TTL_CACHE_SEGUNDOS
            if (forzar or not tiene_cache or vencido) and not _CARGA_EN_CURSO:
                _CARGA_EN_CURSO = True
                hilo = threading.Thread(target=_refrescar_en_segundo_plano, args=(webhook_url,), daemon=True)
                hilo.start()

            if tiene_cache:
                return list(_CATALOGO_ACTUAL)

        req = urllib.request.Request(webhook_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw_txt = resp.read().decode("utf-8", errors="replace")
            raw_data = json.loads(raw_txt)
            if isinstance(raw_data, str):
                raw_data = json.loads(raw_data)
        productos = _parsear_filas_a_productos(_extraer_filas_webhook(raw_data))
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
        with urllib.request.urlopen(req, timeout=12) as resp:
            return 200 <= resp.status < 300
    except Exception as e:
        print(f"Error al guardar cotización en Sheets: {e}")
        return False


def enviar_correo_ticket(asunto: str, cuerpo: str) -> tuple:
    if not RESEND_API_KEY:
        return False, "Falta configurar RESEND_API_KEY en Render."
    try:
        payload = {
            "from": MAIL_FROM,
            "to": [EMAIL_DESTINO],
            "subject": asunto,
            "text": cuerpo,
        }
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", errors="replace")
        print(f"Error HTTP Resend: {e.code} {detalle}")
        return False, f"HTTP {e.code}: {detalle}"
    except Exception as e:
        print(f"Error al enviar correo Resend: {e}")
        return False, f"{type(e).__name__}: {e}"


@app.route("/", methods=["GET", "POST"])
def index():
    try:
        forzar = request.args.get("refresh") == "1"
        catalogo = cargar_catalogo_desde_sheets(forzar=forzar)
        busqueda = (request.values.get("q") or request.form.get("busqueda") or "").strip()
        productos_visibles = filtrar_catalogo(catalogo, busqueda) if busqueda else catalogo

        whatsapp_url = None
        email_url = None
        asunto_ticket = ""
        resumen_items = []
        total_estimado = 0.0
        monto_sena = 0.0
        mensaje_preview = ""
        cotizacion_guardada = False
        email_enviado = False
        email_error = ""

        if request.method == "POST" and request.form.get("accion") != "buscar":
            nombre = (request.form.get("nombre") or "").strip()
            empresa_cliente = (request.form.get("empresa") or "").strip()
            servicio = (request.form.get("servicio") or "").strip()
            detalles = (request.form.get("detalles") or "").strip()
            skus_seleccionados = request.form.getlist("sku")

            for sku_sel in skus_seleccionados:
                cant_raw = request.form.get(f"cant_{sku_sel}", "1")
                cant_val = max(1, int(_limpiar_numero_precio(cant_raw) or 1))
                prod = next(
                    (p for p in catalogo if str(p.get("sku", "")).strip() == str(sku_sel).strip()),
                    None,
                )
                if prod:
                    precio_u = float(prod.get("precio_num") or 0.0)
                    subtotal = round(precio_u * cant_val, 2)
                    total_estimado = round(total_estimado + subtotal, 2)
                    resumen_items.append({
                        "sku": prod.get("sku", ""),
                        "nombre": prod.get("nombre", ""),
                        "peso": prod.get("peso", ""),
                        "cantidad": cant_val,
                        "precio_str": prod.get("precio_str", "A consultar"),
                        "subtotal": subtotal,
                        "subtotal_str": _formatear_precio(subtotal),
                    })

            if not resumen_items and detalles:
                for segmento in re.split(r"[,;\n]+", detalles):
                    seg_limpio = segmento.strip()
                    if not seg_limpio:
                        continue
                    m_peso = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(kg|g|gr|lts?|l|ml)\b", seg_limpio.lower())
                    peso_pedido = normalizar_texto(m_peso.group(0)) if m_peso else ""
                    texto_sin_peso = (
                        seg_limpio[:m_peso.start()] + " " + seg_limpio[m_peso.end():]
                        if m_peso else seg_limpio
                    )
                    m_cant = re.search(r"\b(\d+)\b", texto_sin_peso)
                    cant_est = max(1, int(m_cant.group(1))) if m_cant else 1
                    candidatos = filtrar_catalogo(catalogo, seg_limpio)
                    if candidatos:
                        if peso_pedido:
                            coincidentes_peso = [
                                c for c in candidatos
                                if peso_pedido in normalizar_texto(f"{c.get('peso', '')} {c.get('nombre', '')}")
                            ]
                            prod = coincidentes_peso[0] if coincidentes_peso else candidatos[0]
                        else:
                            prod = candidatos[0]
                        precio_u = float(prod.get("precio_num") or 0.0)
                        subtotal = round(precio_u * cant_est, 2)
                        total_estimado = round(total_estimado + subtotal, 2)
                        resumen_items.append({
                            "sku": prod.get("sku", ""),
                            "nombre": prod.get("nombre", ""),
                            "peso": prod.get("peso", ""),
                            "cantidad": cant_est,
                            "precio_str": prod.get("precio_str", "A consultar"),
                            "subtotal": subtotal,
                            "subtotal_str": _formatear_precio(subtotal),
                        })

            monto_sena = round(total_estimado * 0.5, 2)
            lineas_items = [
                f"- [{it['sku']}] {it['nombre']} ({it['peso']}) x{it['cantidad']} | Unit: {it['precio_str']} | Subtotal: {_formatear_precio(it['subtotal'])}"
                for it in resumen_items
            ]
            mensaje_preview = (
                f"Consulta de cotización - {EMPRESA_NOMBRE}\n"
                f"Cliente: {nombre or 'No especificado'}\n"
                f"Empresa/Consorcio: {empresa_cliente or 'No especificado'}\n"
                f"Servicio/Consulta: {servicio or 'Cotización catálogo'}\n"
                + ("\n".join(lineas_items) + "\n" if lineas_items else "")
                + (f"Detalles: {detalles}\n" if detalles else "")
                + f"Total estimado: {_formatear_precio(total_estimado)}\n"
                + f"Seña (50%): {_formatear_precio(monto_sena)}"
            )

            whatsapp_url = f"https://wa.me/{WHATSAPP_NUMERO}?text={urllib.parse.quote(mensaje_preview)}"
            asunto_ticket = f"Cotización {EMPRESA_NOMBRE} - {nombre or empresa_cliente or 'Cliente'}"
            asunto_mail = urllib.parse.quote(asunto_ticket, safe="")
            cuerpo_mail = urllib.parse.quote(mensaje_preview, safe="")
            email_url = f"mailto:{EMAIL_DESTINO}?subject={asunto_mail}&body={cuerpo_mail}"

            cotizacion_guardada = guardar_cotizacion_en_sheets({
                "accion": "guardar_cotizacion",
                "nombre": nombre,
                "empresa": empresa_cliente,
                "servicio": servicio,
                "detalles": detalles,
                "total_estimado": total_estimado,
                "monto_sena": monto_sena,
                "sena": monto_sena,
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
            asunto_ticket=asunto_ticket,
            resumen_items=resumen_items,
            total_estimado=total_estimado,
            monto_sena=monto_sena,
            mensaje_preview=mensaje_preview,
            cotizacion_guardada=cotizacion_guardada,
            email_enviado=email_enviado,
            email_error=email_error,
        )
    except Exception:
        print("[ERROR /] Traceback:\n" + traceback.format_exc())
        respaldo = _catalogo_respaldo()
        return render_template(
            "index.html",
            empresa_nombre=EMPRESA_NOMBRE,
            catalogo=respaldo,
            productos=respaldo,
            productos_visibles=respaldo,
            busqueda="",
            whatsapp_url=None,
            email_url=None,
            asunto_ticket="",
            resumen_items=[],
            total_estimado=0.0,
            monto_sena=0.0,
            mensaje_preview="",
            cotizacion_guardada=False,
            email_enviado=False,
            email_error="",
        )


@app.route("/enviar-correo", methods=["POST"])
def enviar_correo():
    try:
        asunto = (request.form.get("asunto") or f"Cotización {EMPRESA_NOMBRE}").strip()
        mensaje = (request.form.get("mensaje") or "").strip()
        if not mensaje:
            return render_template(
                "index.html",
                empresa_nombre=EMPRESA_NOMBRE,
                catalogo=cargar_catalogo_desde_sheets(),
                productos=cargar_catalogo_desde_sheets(),
                productos_visibles=cargar_catalogo_desde_sheets(),
                busqueda="",
                whatsapp_url=None,
                email_url=None,
                asunto_ticket="",
                resumen_items=[],
                total_estimado=0.0,
                monto_sena=0.0,
                mensaje_preview="",
                cotizacion_guardada=False,
                email_enviado=False,
                email_error="No hay ticket de cotización para enviar.",
            )

        ok, err = enviar_correo_ticket(asunto, mensaje)
        catalogo = cargar_catalogo_desde_sheets()
        whatsapp_url = f"https://wa.me/{WHATSAPP_NUMERO}?text={urllib.parse.quote(mensaje)}"
        return render_template(
            "index.html",
            empresa_nombre=EMPRESA_NOMBRE,
            catalogo=catalogo,
            productos=catalogo,
            productos_visibles=catalogo,
            busqueda="",
            whatsapp_url=whatsapp_url,
            email_url=None,
            asunto_ticket=asunto,
            resumen_items=[],
            total_estimado=0.0,
            monto_sena=0.0,
            mensaje_preview=mensaje,
            cotizacion_guardada=False,
            email_enviado=ok,
            email_error=err,
        )
    except Exception:
        print("[ERROR /enviar-correo] Traceback:\n" + traceback.format_exc())
        catalogo = cargar_catalogo_desde_sheets()
        return render_template(
            "index.html",
            empresa_nombre=EMPRESA_NOMBRE,
            catalogo=catalogo,
            productos=catalogo,
            productos_visibles=catalogo,
            busqueda="",
            whatsapp_url=None,
            email_url=None,
            asunto_ticket="",
            resumen_items=[],
            total_estimado=0.0,
            monto_sena=0.0,
            mensaje_preview="",
            cotizacion_guardada=False,
            email_enviado=False,
            email_error="Error inesperado al intentar enviar el correo.",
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
