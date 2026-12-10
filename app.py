import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta
import uuid
import re

st.set_page_config(page_title="Stock Citometría de Flujo", layout="wide")

ESQUEMA = {
    "productos": ["codigo_barras", "nombre", "tipo", "det_por_unidad", "stock_objetivo_det"],
    "inventario": ["id_vial", "codigo_barras", "lote", "caducidad", "det_restantes", "estado"],
    "movimientos": ["fecha", "codigo_barras", "det_variacion", "motivo"],
    "paneles": ["nombre_panel", "codigo_barras", "det_requeridas"]
}

def normalizar_codigo(cod):
    """Limpia espacios, caracteres ocultos del escáner y ceros iniciales si Sheets los quitó."""
    if cod is None:
        return ""
    limpio = str(cod).strip()
    limpio = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', limpio)
    if limpio.isdigit():
        limpio = limpio.lstrip("0") or "0"
    return limpio

# --- CONEXIÓN A GOOGLE SHEETS ---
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

# --- LECTURA CON CACHÉ (EVITA ERROR 429 DE CUOTA DE GOOGLE SHEETS) ---
@st.cache_data(ttl=60, show_spinner=False)
def leer_tabla(nombre_hoja):
    try:
        ws = sheet.worksheet(nombre_hoja)
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title=nombre_hoja, rows=1000, cols=10)
        ws.update("A1", [ESQUEMA[nombre_hoja]])
        return pd.DataFrame(columns=ESQUEMA[nombre_hoja])

    valores = ws.get_all_values()
    if not valores:
        ws.update("A1", [ESQUEMA[nombre_hoja]])
        return pd.DataFrame(columns=ESQUEMA[nombre_hoja])
    if len(valores) == 1:
        return pd.DataFrame(columns=ESQUEMA[nombre_hoja])

    cabeceras = [str(c).strip().lower() for c in valores[0]]
    return pd.DataFrame(valores[1:], columns=cabeceras)

def limpiar_cache():
    leer_tabla.clear()

def agregar_fila(nombre_hoja, fila_lista):
    ws = sheet.worksheet(nombre_hoja)
    ws.append_row(fila_lista, value_input_option="RAW")
    limpiar_cache()

# --- FUNCIONES DE LÓGICA DE NEGOCIO ---
def registrar_entrada(codigo, lote, caducidad, cantidad_unidades):
    cod_norm = normalizar_codigo(codigo)
    df_prod = leer_tabla("productos")
    
    if df_prod.empty:
        return False, "El catálogo está vacío."
        
    df_prod["cod_norm"] = df_prod["codigo_barras"].apply(normalizar_codigo)
    coincidencias = df_prod[df_prod["cod_norm"] == cod_norm]
    
    if coincidencias.empty:
        codigos_existentes = ", ".join(df_prod["codigo_barras"].tolist())
        return False, f"Código '{cod_norm}' no encontrado. Códigos en catálogo: [{codigos_existentes}]"
    
    fila_prod = coincidencias.iloc[0]
    cod_guardado = str(fila_prod["codigo_barras"]).strip()
    det_por_u = int(float(fila_prod["det_por_unidad"]))
    det_totales = det_por_u * cantidad_unidades
    
    ws_inv = sheet.worksheet("inventario")
    nuevas_filas = []
    for _ in range(cantidad_unidades):
        id_vial = str(uuid.uuid4())[:8]
        nuevas_filas.append([id_vial, cod_guardado, str(lote), str(caducidad), det_por_u, "DISPONIBLE"])
    ws_inv.append_rows(nuevas_filas, value_input_option="RAW")
    
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ws_mov = sheet.worksheet("movimientos")
    ws_mov.append_row([ahora, cod_guardado, det_totales, f"Entrada Lote {lote}"], value_input_option="RAW")
    
    limpiar_cache()
    return True, f"Añadidas {cantidad_unidades} unidades de '{fila_prod['nombre']}' ({det_totales} det.)."

def descontar_determinaciones(codigo, det_a_restar, motivo="Consumo"):
    cod_norm = normalizar_codigo(codigo)
    ws_inv = sheet.worksheet("inventario")
    valores = ws_inv.get_all_values()
    if len(valores) <= 1:
        return False, "No hay inventario registrado."
        
    cabeceras = [str(c).strip().lower() for c in valores[0]]
    idx_cod = cabeceras.index("codigo_barras")
    idx_cad = cabeceras.index("caducidad")
    idx_det = cabeceras.index("det_restantes")
    idx_est = cabeceras.index("estado")
    
    candidatos = []
    for fila_num, fila in enumerate(valores[1:], start=2):
        if len(fila) <= idx_est:
            continue
        if normalizar_codigo(fila[idx_cod]) == cod_norm and fila[idx_est] != "AGOTADO" and int(float(fila[idx_det] or 0)) > 0:
            candidatos.append((fila_num, fila))
            
    candidatos.sort(key=lambda x: (0 if x[1][idx_est] == "EN_USO" else 1, str(x[1][idx_cad])))
    
    restante = det_a_restar
    cod_real = cod_norm
    for fila_num, vial in candidatos:
        if restante <= 0:
            break
        cod_real = vial[idx_cod]
        disp = int(float(vial[idx_det]))
        if disp <= restante:
            restante -= disp
            ws_inv.update(f"E{fila_num}:F{fila_num}", [[0, "AGOTADO"]], value_input_option="RAW")
        else:
            nuevo_saldo = disp - restante
            ws_inv.update(f"E{fila_num}:F{fila_num}", [[nuevo_saldo, "EN_USO"]], value_input_option="RAW")
            restante = 0
            
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ws_mov = sheet.worksheet("movimientos")
    ws_mov.append_row([ahora, cod_real, -det_a_restar, motivo], value_input_option="RAW")
    
    limpiar_cache()
    return True, "Descuento registrado."

# --- INTERFAZ DE USUARIO ---
st.title("Gestión de Inventario - Laboratorio de Citometría")

tab_op, tab_paneles, tab_prev, tab_cat = st.tabs([
    "Escáner (Entradas / Salidas)", "Ejecutar Panel", "Alertas (<30%) y Previsión", "Catálogo y Paneles"
])

with tab_op:
    col1, col2 = st.columns(2)
    with col1:
        st.subheader("Salida Rápida por Escáner")
        scan_out = st.text_input("Escanea el código de barras (Salida):", key="scan_out")
        det_manual = st.number_input("Determinaciones / Unidades a descontar", min_value=1, value=1)
        if st.button("Registrar Salida") and scan_out:
            with st.spinner("Actualizando inventario..."):
                ok, msg = descontar_determinaciones(scan_out, det_manual, "Escaneo directo")
            st.success(f"Descontadas {det_manual} det. del código {scan_out}") if ok else st.error(msg)
            
    with col2:
        st.subheader("Entrada de Material")
        scan_in = st.text_input("Escanea el código de barras (Entrada):", key="scan_in")
        lote_in = st.text_input("Número de Lote")
        cad_in = st.date_input("Fecha de Caducidad")
        unidades_in = st.number_input("Cajas / Viales recibidos", min_value=1, value=1)
        if st.button("Registrar Entrada") and scan_in:
            with st.spinner("Registrando entrada..."):
                ok, msg = registrar_entrada(scan_in, lote_in, cad_in, unidades_in)
            st.success(msg) if ok else st.error(msg)

with tab_paneles:
    st.subheader("Descuento por Panel de Citometría")
    df_paneles = leer_tabla("paneles")
    if not df_paneles.empty:
        lista_paneles = df_paneles["nombre_panel"].unique().tolist()
        panel_sel = st.selectbox("Selecciona Panel", lista_paneles)
        num_muestras = st.number_input("Número de muestras / pacientes", min_value=1, value=1)
        
        componentes = df_paneles[df_paneles["nombre_panel"] == panel_sel]
        st.caption("Reactivos incluidos en este panel:")
        st.dataframe(componentes[["codigo_barras", "det_requeridas"]], hide_index=True)
        
        if st.button("Descontar Reactivos del Panel"):
            with st.spinner("Descontando viales del panel..."):
                for _, row in componentes.iterrows():
                    total_det = int(float(row["det_requeridas"])) * num_muestras
                    descontar_determinaciones(str(row["codigo_barras"]), total_det, f"Panel {panel_sel} (x{num_muestras})")
            st.success(f"Stock actualizado para {num_muestras} muestras del panel {panel_sel}.")
    else:
   st.info("No hay paneles configurados. Añádelos en la pestaña Catálogo y Paneles.")
