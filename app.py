from datetime import datetime
import json
import os
import re
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo
from flask import Flask, render_template, request

app = Flask(__name__)

WHATSAPP_NUMBER = "5491161726657"
EMAIL_DESTINO = os.environ.get("EMAIL_DESTINO", "oettecnic@gmail.com").strip()
EMPRESA_NOMBRE = "L y L MATAGUEGOS — SEGURIDAD"

# Datos de cobro (podés sobrescribirlos con variables de entorno en Render)
ALIAS_PAGO = os.environ.get("ALIAS_PAGO", "lyl.matafuegos.mp").strip()
CBU_PAGO = os.environ.get("CBU_PAGO", "0000000000000000000000").strip()
TITULAR_PAGO = os.environ.get("TITULAR_PAGO", EMPRESA_NOMBRE).strip()
PORCENTAJE_SENA = int(os.environ.get("PORCENTAJE_SENA", "50"))

# Webhook de Google Apps Script para guardar cotizaciones en la pestaña "Cotizaciones"
LEADS_WEBHOOK_URL = os.environ.get("LEADS_WEBHOOK_URL", "").strip()


def parsear_entero_precio(valor) -> int:
    if valor is None or isinstance(valor, bool):
        return 0
    if isinstance(valor, (int, float)):
        return int(round(valor)) if valor > 0 else 0

    texto = str(valor).strip()
    if not texto:
        return 0

    limpio = re.sub(r"[^\d.,-]", "", texto)
    if not limpio:
        return 0

    if re.search(r",\d{1,2}$", limpio):
        limpio = limpio.split(",")[0]
    elif re.search(r"\.\d{1,2}$", limpio):
        limpio = limpio.split(".")[0]

    solo_digitos = re.sub(r"[^\d]", "", limpio)
    return int(solo_digitos) if solo_digitos else 0


def obtener_campo(fila: dict, *claves, default=""):
    for clave in claves:
        if clave in fila and fila[clave] is not None and str(fila[clave]).strip() != "":
            return str(fila[clave]).strip()

    mapa_lower = {str(k).strip().lower(): v for k, v in fila.items()}
    for clave in claves:
        val = mapa_lower.get(str(clave).strip().lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()

    return default


def cargar_catalogo_desde_sheets():
    productos = []
    webhook_url = os.environ.get("CATALOG_WEBHOOK_URL", "").strip()

    if webhook_url:
        try:
            req = urllib.request.Request(
                webhook_url,
                headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_data = resp.read().decode("utf-8")
                registros = json.loads(raw_data)

            if isinstance(registros, dict):
                for key in ("data", "items", "productos", "records"):
                    if isinstance(registros.get(key), list):
                        registros = registros[key]
                        break

            if isinstance(registros, list):
                for index, fila in enumerate(registros):
                    if not isinstance(fila, dict):
                        continue

                    nombre_prod = obtener_campo(
                        fila,
                        "Descripción del Producto",
                        "Descripcion del Producto",
                        "Producto/ Variedad",
                        "Nombre",
                        default=""
                    )
                    precio_raw = obtener_campo(
                        fila,
                        "Precio Venta",
                        "Precio ($)",
                        "Precio",
                        "precio_venta",
                        "precio",
                        default="0"
                    )
                    precio_val = parsear_entero_precio(precio_raw)

                    if not nombre_prod or nombre_prod.lower() == "artículo" or precio_val <= 0:
                        continue

                    precio_str = str(precio_raw).replace("$", "").replace(".", "").replace(",", ".").strip()
                        precio_raw
                        if "$" in precio_raw
