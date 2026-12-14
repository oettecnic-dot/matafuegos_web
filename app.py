import re
import unicodedata


def normalizar_texto(texto: str) -> str:
    """Pasa a minúsculas, quita tildes, normaliza unidades pegadas (ej. 50kg -> 50 kg) y limpia espacios."""
    s = str(texto or "").strip().lower()
    s = "".join(
        ch for ch in unicodedata.normalize("NFD", s)
        if unicodedata.category(ch) != "Mn"
    )
    # Separa número de unidad común (50kg -> 50 kg, 10lts -> 10 lts)
    s = re.sub(r"(\d+(?:[.,]\d+)?)\s*(kg|g|gr|lts?|l|ml|mm|cm)\b", r"\1 \2", s)
    # Reemplaza puntuación por espacio para que "50kg" y "50 kg" coincidan igual
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _limpiar_numero_precio(valor) -> float:
    """Convierte valores como '320000', '$ 320.000' o '120150.00000000001' a float limpio."""
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    txt = str(valor).strip()
    if not txt:
        return 0.0
    txt = txt.replace("$", "").replace("ARS", "").replace("ars", "").strip()
    # Si tiene punto como miles y coma como decimal (ej. 320.000,50)
    if "." in txt and "," in txt:
        txt = txt.replace(".", "").replace(",", ".")
    elif "." in txt:
        # Si hay varios puntos o el punto separa miles (ej. 320.000)
        partes = txt.split(".")
        if len(partes) > 2 or (len(partes) == 2 and len(partes[1]) == 3 and partes[0] != "0"):
            txt = "".join(partes)
    elif "," in txt:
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


def _obtener_valor(fila: dict, claves: list, default: str = "") -> str:
    for clave in claves:
        if clave in fila and fila[clave] is not None:
            val = str(fila[clave]).strip()
            if val != "":
                return val
    return default


def cargar_catalogo_desde_sheets(webhook_url: str) -> list:
    """
    Lee el JSON del webhook de Apps Script (estructura Columna_2..Columna_12),
    omite filas de título/encabezado/resumen y devuelve todos los productos del catálogo.
    Solo usa los 9 ítems de respaldo si falla la carga o no vienen filas válidas.
    """
    productos = []

    try:
        # Si ya usás requests o urllib en tu app.py, mantené tu llamada HTTP existente
        import urllib.request
        import json

        req = urllib.request.Request(webhook_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw_data = json.loads(resp.read().decode("utf-8"))

        filas = raw_data if isinstance(raw_data, list) else raw_data.get("items", raw_data.get("data", []))

        for fila in filas:
            if not isinstance(fila, dict):
                continue

            sku = _obtener_valor(fila, ["Columna_2", "SKU", "Sku", "sku", "Código", "Codigo"])
            categoria = _obtener_valor(fila, ["Columna_3", "Categoría", "Categoria", "categoria"])
            tipo = _obtener_valor(fila, ["Columna_4", "Subcategoría / Tipo", "Subcategoria / Tipo", "Tipo", "tipo"])
            nombre = _obtener_valor(fila, ["Columna_5", "Descripción del Producto", "Descripcion del Producto", "Nombre", "Producto"])
            peso = _obtener_valor(fila, ["Columna_6", "Capacidad / Medida", "Capacidad", "Peso", "peso"])
            stock = _obtener_valor(fila, ["Columna_7", "Stock Actual", "Stock", "stock"])
            precio_raw = _obtener_valor(fila, ["Columna_10", "Precio Venta", "Precio ($)", "Precio", "precio_venta", "precio"], default="0")
            estado = _obtener_valor(fila, ["Columna_11", "Estado", "estado"])
            norma = _obtener_valor(fila, ["Columna_12", "Norma / Certificación", "Norma", "norma"])

            sku_norm = sku.strip().upper()
            # Omite encabezados de portada, totales o filas sin SKU/nombre real
            if (
                not nombre
                or not sku_norm
                or sku_norm in {"SKU", "TOTAL PRODUCTOS", "ITEMS REGISTRADOS", "STOCK TOTAL DISPONIBLE"}
                or not re.match(r"^[A-Z]{2,5}[-_ ]?\d+", sku_norm)
            ):
                continue

            precio_num = _limpiar_numero_precio(precio_raw)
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
                "estado": estado,
                "norma": norma,
                "_busqueda": texto_busqueda,
            })

        print(f"[CATALOGO] Productos cargados desde Sheets: {len(productos)}")

    except Exception as e:
        print(f"[CATALOGO] Error al leer Apps Script ({webhook_url}): {e}")

    # Respaldo mínimo solo si no se pudo cargar ningún producto real desde la hoja
    if not productos:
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
            item["_busqueda"] = normalizar_texto(
                f"{item['sku']} {item['categoria']} {item['tipo']} {item['nombre']} {item['peso']} {item['norma']}"
            )
        return respaldo

    return productos


def filtrar_catalogo(productos: list, consulta: str) -> list:
    """
    Filtra sobre todos los productos cargados otorgando puntaje por coincidencias de palabras/tokens.
    Tolera búsquedas sin tildes, mayúsculas, con o sin espacio en unidades (ej. 'Polvo Quimico Rodante 50kg').
    """
    q_norm = normalizar_texto(consulta)
    if not q_norm:
        return productos

    tokens = q_norm.split()
    resultados = []

    for prod in productos:
        base = prod.get("_busqueda") or normalizar_texto(
            f"{prod.get('sku', '')} {prod.get('categoria', '')} {prod.get('tipo', '')} "
            f"{prod.get('nombre', '')} {prod.get('peso', '')} {prod.get('norma', '')}"
        )

        puntaje = 0
        if q_norm in base:
            puntaje += 100

        coincidencias_tokens = 0
        for tok in tokens:
            if tok in base:
                coincidencias_tokens += 1
                puntaje += 15
            elif any(tok in palabra for palabra in base.split()):
                coincidencias_tokens += 1
                puntaje += 8

        # Si hay varios tokens, exigimos que coincidan al menos la mayoría (o todos si son 1 o 2)
        minimo_requerido = len(tokens) if len(tokens) <= 2 else max(2, (len(tokens) + 1) // 2)
        if coincidencias_tokens >= minimo_requerido and puntaje > 0:
            resultados.append((puntaje, prod))

    resultados.sort(key=lambda par: par[0], reverse=True)
    return [prod for _, prod in resultados]
