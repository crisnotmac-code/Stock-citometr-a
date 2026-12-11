import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta, date
import uuid
import re

try:
    from PIL import Image
    from pyzbar.pyzbar import decode as decode_barcode
    CAMARA_DISPONIBLE = True
except Exception:
    CAMARA_DISPONIBLE = False

st.set_page_config(page_title="Stock Citometría de Flujo", layout="wide")

FACTOR_MERMA_ANTICUERPOS = 1.15

ESQUEMA = {
    "productos": [
        "id_producto", "codigo_barras", "anticuerpo", "fluorocromo",
        "tipo", "unidad", "clon", "catalogo", "laboratorio", "stock_objetivo"
    ],
    "inventario": [
        "id_vial", "id_producto", "codigo_barras", "lote",
        "caducidad", "cantidad_inicial", "cantidad_restante", "estado"
    ],
    "movimientos": [
        "fecha", "id_producto", "cantidad_nominal",
        "cantidad_real", "unidad", "motivo"
    ],
    "paneles": [
        "panel", "tubo", "id_producto", "anticuerpo",
        "fluorocromo", "cantidad_nominal"
    ]
}

def normalizar_codigo(cod):
    if cod is None:
        return ""
    limpio = str(cod).strip()
    limpio = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', limpio)
    if limpio.isdigit():
        limpio = limpio.lstrip("0") or "0"
    return limpio

def parsear_gs1(codigo_raw):
    """Extrae GTIN (01), caducidad (17) y lote (10) de códigos GS1-128 / DataMatrix."""
    if not codigo_raw:
        return {"gtin": "", "caducidad": None, "lote": "", "es_gs1": False}

    s = str(codigo_raw).strip()
    s = re.sub(r'^(\]C1|\]d2|\]Q3)', '', s)

    if s.startswith("01") and len(s) >= 16 and s[2:16].isdigit():
        gtin = s[2:16]
        resto = s[16:]
        caducidad = None
        lote = ""

        if resto.startswith("17") and len(resto) >= 8 and resto[2:8].isdigit():
            yy = int("20" + resto[2:4])
            mm = int(resto[4:6])
            dd = int(resto[6:8])
            if dd == 0:
                dd = 28
            try:
                caducidad = date(yy, mm, dd)
            except ValueError:
                caducidad = None
            resto = resto[8:]

        if resto.startswith("10"):
            lote_raw = resto[2:]
            lote = lote_raw.split("\x1d")[0].strip()

        return {"gtin": gtin, "caducidad": caducidad, "lote": lote, "es_gs1": True}

    return {"gtin": normalizar_codigo(s), "caducidad": None, "lote": "", "es_gs1": False}

def leer_codigo_desde_camara(clave_widget):
    if not CAMARA_DISPONIBLE:
        st.info("Cámara no disponible (revisa requirements.txt y packages.txt).")
        return ""
    img_file = st.camera_input("Enfoca el código de barras", key=clave_widget)
    if img_file is not None:
        img = Image.open(img_file)
        resultados = decode_barcode(img)
        if resultados:
            codigo = resultados[0].data.decode("utf-8").strip()
            st.success(f"Código detectado: {codigo}")
            return codigo
        else:
            st.warning("No se detectó ningún código. Acerca la cámara o mejora la luz.")
    return ""

@st.cache_resource
def conectar_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    client = gspread.authorize(creds)
    return client.open("Stock_Citometria_DB")

sheet = conectar_sheets()

@st.cache_data(ttl=120, show_spinner=False)
def cargar_todas_las_tablas():
    rangos = [f"{hoja}!A:Z" for hoja in ESQUEMA.keys()]
    try:
        respuesta = sheet.values_batch_get(rangos)
    except gspread.exceptions.APIError as e:
        detalle = getattr(e.response, "text", str(e))
        if "429" in detalle or "Quota" in detalle:
            st.warning("Límite temporal de Google Sheets. Espera 30s y pulsa Reintentar.")
            if st.button("Reintentar ahora"):
                st.cache_data.clear()
                st.rerun()
            st.stop()
        else:
            st.error(f"Error de API de Google Sheets: {detalle}")
            st.stop()

    tablas = {}
    value_ranges = respuesta.get("valueRanges", [])
    for idx, (nombre_hoja, cabeceras_def) in enumerate(ESQUEMA.items()):
        valores = value_ranges[idx].get("values", []) if idx < len(value_ranges) else []
        if len(valores) <= 1:
            tablas[nombre_hoja] = pd.DataFrame(columns=cabeceras_def)
        else:
            cabeceras = [str(c).strip().lower() for c in valores[0]]
            num_cols = len(cabeceras)
            filas_norm = [
                f[:num_cols] + [""] * max(0, num_cols - len(f))
                for f in valores[1:]
            ]
            tablas[nombre_hoja] = pd.DataFrame(filas_norm, columns=cabeceras)
    return tablas

def limpiar_cache():
    cargar_todas_las_tablas.clear()

def buscar_producto_por_codigo(codigo_raw, df_prod):
    if not codigo_raw or df_prod.empty:
        return None
    gs1 = parsear_gs1(codigo_raw)
    cod_norm = normalizar_codigo(gs1["gtin"])
    raw_upper = str(codigo_raw).strip().upper()

    # 1. Coincidencia exacta con cualquiera de los códigos guardados (separados por /)
    for _, row in df_prod.iterrows():
        guardados = str(row.get("codigo_barras", ""))
        for g in re.split(r'[/,;]+', guardados):
            if cod_norm and normalizar_codigo(g) == cod_norm:
                return row

    # 2. Coincidencia por nº de catálogo contenido en el GTIN o en la lectura bruta
    for _, row in df_prod.iterrows():
        cat_str = str(row.get("catalogo", ""))
        for parte in re.split(r'[/\s,;]+', cat_str):
            p_limpia = parte.strip().upper()
            if len(p_limpia) >= 4 and p_limpia.isalnum():
                if (gs1["gtin"] and p_limpia in gs1["gtin"].upper()) or (p_limpia in raw_upper):
                    return row
    return None

def actualizar_codigo_barras_producto(id_producto, nuevo_gtin):
    nuevo_gtin = str(nuevo_gtin).strip()
    if not nuevo_gtin:
        return
    ws = sheet.worksheet("productos")
    valores = ws.get_all_values()
    if len(valores) <= 1:
        return
    cab = [c.strip().lower() for c in valores[0]]
    idx_id = cab.index("id_producto")
    idx_cb = cab.index("codigo_barras")
    for fila_num, fila in enumerate(valores[1:], start=2):
        if len(fila) > idx_id and fila[idx_id].strip() == id_producto.strip():
            actual = fila[idx_cb].strip() if len(fila) > idx_cb else ""
            existentes = [x.strip() for x in actual.split("/") if x.strip()]
            if normalizar_codigo(nuevo_gtin) not in [normalizar_codigo(x) for x in existentes]:
                existentes.append(nuevo_gtin)
                ws.update_cell(fila_num, idx_cb + 1, " / ".join(existentes))
                limpiar_cache()
            return

def registrar_entrada(id_producto, gtin_fijo, lote, caducidad, cant_vial, num_viales, unidad, vincular=False):
    if vincular and gtin_fijo:
        actualizar_codigo_barras_producto(id_producto, gtin_fijo)

    ws_inv = sheet.worksheet("inventario")
    nuevas_filas = []
    for _ in range(int(num_viales)):
        id_vial = str(uuid.uuid4())[:8]
        nuevas_filas.append([
            id_vial, id_producto, str(gtin_fijo).strip(),
            str(lote).strip(), str(caducidad),
            round(float(cant_vial), 2),
            round(float(cant_vial), 2),
            "DISPONIBLE"
        ])
    ws_inv.append_rows(nuevas_filas, value_input_option="RAW")

    total_entrada = round(float(cant_vial) * int(num_viales), 2)
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ws_mov = sheet.worksheet("movimientos")
    ws_mov.append_row([
        ahora, id_producto, total_entrada, total_entrada,
        unidad, f"Entrada Lote {lote} ({num_viales}x {cant_vial} {unidad})"
    ], value_input_option="RAW")

    limpiar_cache()
    return True, f"Añadido {id_producto}: {num_viales} vial(es) de {cant_vial} {unidad}."

def descontar_stock(id_producto, cantidad_nominal, tipo_prod, unidad, motivo="Consumo", aplicar_merma=True):
    factor = FACTOR_MERMA_ANTICUERPOS if (tipo_prod == "ANTICUERPO" and aplicar_merma) else 1.0
    cantidad_real = round(float(cantidad_nominal) * factor, 2)

    ws_inv = sheet.worksheet("inventario")
    valores = ws_inv.get_all_values()
    if len(valores) <= 1:
        return False, "No hay stock registrado en inventario."

    cab = [c.strip().lower() for c in valores[0]]
    idx_id = cab.index("id_producto")
    idx_cad = cab.index("caducidad")
    idx_rest = cab.index("cantidad_restante")
    idx_est = cab.index("estado")

    candidatos = []
    for fila_num, fila in enumerate(valores[1:], start=2):
        if len(fila) <= idx_est:
            continue
        disp = float(str(fila[idx_rest] or 0).replace(",", "."))
        if fila[idx_id].strip() == id_producto.strip() and fila[idx_est] != "AGOTADO" and disp > 0:
            candidatos.append((fila_num, fila, disp))

    candidatos.sort(key=lambda x: (0 if x[1][idx_est] == "EN_USO" else 1, str(x[1][idx_cad])))

    restante = cantidad_real
    actualizaciones = []
    for fila_num, vial, disp in candidatos:
        if restante <= 0:
            break
        if disp <= restante:
            restante = round(restante - disp, 2)
            actualizaciones.append({
                "range": f"G{fila_num}:H{fila_num}",
                "values": [[0, "AGOTADO"]]
            })
        else:
            nuevo_saldo = round(disp - restante, 2)
            actualizaciones.append({
                "range": f"G{fila_num}:H{fila_num}",
                "values": [[nuevo_saldo, "EN_USO"]]
            })
            restante = 0

    if actualizaciones:
        ws_inv.batch_update(actualizaciones, value_input_option="RAW")

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sufijo = " [+15% merma]" if factor > 1.0 else ""
    ws_mov = sheet.worksheet("movimientos")
    ws_mov.append_row([
        ahora, id_producto, -round(float(cantidad_nominal), 2),
        -cantidad_real, unidad, f"{motivo}{sufijo}"
    ], value_input_option="RAW")

    limpiar_cache()
    aviso = f" (Faltaron {restante} {unidad})" if restante > 0 else ""
    return True, f"Descontados {cantidad_real} {unidad} de {id_producto}{aviso}."

# --- CARGA INICIAL ---
tablas = cargar_todas_las_tablas()
df_prod = tablas["productos"].copy()
df_paneles = tablas["paneles"].copy()

st.title("Gestión de Inventario - Citometría de Flujo")
st.caption("Volumen (µL) + 15% merma en anticuerpos | Lectura automática GS1-128")

tab_op, tab_paneles, tab_prev, tab_cat = st.tabs([
    "Entradas / Salidas",
    "Ejecutar Panel / Tubos",
    "Alertas (<30%) y Previsión",
    "Catálogo"
])

lista_ids = sorted(df_prod["id_producto"].tolist()) if not df_prod.empty else []

# ==================== PESTAÑA 1: ENTRADAS Y SALIDAS ====================
with tab_op:
    if "last_scan_in" not in st.session_state:
        st.session_state["last_scan_in"] = ""
    if "last_scan_out" not in st.session_state:
        st.session_state["last_scan_out"] = ""

    col_in, col_out = st.columns(2)

    with col_in:
        st.subheader("Entrada de Material")
        usar_cam_in = st.checkbox("Usar cámara del móvil (Entrada)", key="chk_cam_in")
        cod_cam_in = leer_codigo_desde_camara("cam_in") if usar_cam_in else ""

        scan_in = st.text_input("Código de barras (USB o cámara):", value=cod_cam_in, key="scan_in")
        gs1_in = parsear_gs1(scan_in)
        prod_det_in = buscar_producto_por_codigo(scan_in, df_prod) if scan_in else None

        if scan_in and scan_in != st.session_state["last_scan_in"]:
            st.session_state["last_scan_in"] = scan_in
            if prod_det_in is not None and prod_det_in["id_producto"] in lista_ids:
                st.session_state["sel_in"] = prod_det_in["id_producto"]

        if gs1_in["es_gs1"]:
            cad_txt = str(gs1_in["caducidad"]) if gs1_in["caducidad"] else "No detectada"
            st.success(f"GS1 leído -> GTIN: {gs1_in['gtin']} | Cad: {cad_txt} | Lote: {gs1_in['lote']}")

        if prod_det_in is not None:
            st.info(f"Producto identificado: {prod_det_in['id_producto']}")
        elif scan_in:
            st.warning("Código no reconocido aún. Selecciónalo abajo y deja marcada la casilla para guardarlo.")

        prod_sel_in = st.selectbox("Producto (Anticuerpo | Fluorocromo):", lista_ids, key="sel_in")
        vincular_cb = st.checkbox("Guardar GTIN en el catálogo de este producto", value=bool(scan_in))

        if prod_sel_in:
            info_p = df_prod[df_prod["id_producto"] == prod_sel_in].iloc[0]
            unidad_in = info_p.get("unidad", "uL")
            val_def = 500.0 if unidad_in == "uL" else 1.0
            paso = 50.0 if unidad_in == "uL" else 1.0

            cant_vial = st.number_input(f"Volumen/Cantidad por vial ({unidad_in}):", min_value=0.5, value=val_def, step=paso)
            num_viales = st.number_input("Número de viales / cajas:", min_value=1, value=1, step=1)
            lote_in = st.text_input("
