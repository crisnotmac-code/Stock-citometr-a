import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta
import uuid
import re
import time

st.set_page_config(page_title="Stock Citometría de Flujo", layout="wide")

ESQUEMA = {
    "productos": ["codigo_barras", "nombre", "tipo", "det_por_unidad", "stock_objetivo_det"],
    "inventario": ["id_vial", "codigo_barras", "lote", "caducidad", "det_restantes", "estado"],
    "movimientos": ["fecha", "codigo_barras", "det_variacion", "motivo"],
    "paneles": ["nombre_panel", "codigo_barras", "det_requeridas"]
}

def normalizar_codigo(cod):
    if cod is None:
        return ""
    limpio = str(cod).strip()
    limpio = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', limpio)
    if limpio.isdigit():
        limpio = limpio.lstrip("0") or "0"
    return limpio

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

# --- LECTURA ÚNICA EN LOTE (1 SOLA PETICIÓN PARA LAS 4 TABLAS) ---
@st.cache_data(ttl=120, show_spinner=False)
def cargar_todas_las_tablas():
    rangos = [f"{hoja}!A:Z" for hoja in ESQUEMA.keys()]
    try:
        respuesta = sheet.values_batch_get(rangos)
    except gspread.exceptions.APIError as e:
        detalle = getattr(e.response, "text", str(e))
        if "429" in detalle or "Quota" in detalle:
            st.warning("Límite temporal de Google Sheets alcanzado (60 lecturas/min). Espera 30 segundos y pulsa Reintentar.")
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

def agregar_fila(nombre_hoja, fila_lista):
    ws = sheet.worksheet(nombre_hoja)
    ws.append_row(fila_lista, value_input_option="RAW")
    limpiar_cache()

def registrar_entrada(codigo, lote, caducidad, cantidad_unidades, tablas):
    cod_norm = normalizar_codigo(codigo)
    df_prod = tablas["productos"].copy()
    
    if df_prod.empty:
        return False, "El catálogo está vacío."
        
    df_prod["cod_norm"] = df_prod["codigo_barras"].apply(normalizar_codigo)
    coincidencias = df_prod[df_prod["cod_norm"] == cod_norm]
    
    if coincidencias.empty:
        existentes = ", ".join(df_prod["codigo_barras"].tolist())
        return False, f"Código '{cod_norm}' no encontrado. En catálogo: [{existentes}]"
    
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
    return True, f"Añadidas {cantidad_unidades} uds. de {fila_prod['nombre']} ({det_totales} det.)."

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

# --- CARGA ÚNICA DE DATOS ---
tablas = cargar_todas_las_tablas()

st.title("Gestión de Inventario - Citometría de Flujo")

tab_op, tab_paneles, tab_prev, tab_cat = st.tabs([
    "Escáner (Entradas / Salidas)",
    "Ejecutar Panel",
    "Alertas (<30%) y Previsión",
    "Catálogo y Paneles"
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
            if ok:
                st.success(f"Descontadas {det_manual} det. del código {scan_out}")
            else:
                st.error(msg)
            
    with col2:
        st.subheader("Entrada de Material")
        scan_in = st.text_input("Escanea el código de barras (Entrada):", key="scan_in")
        lote_in = st.text_input("Número de Lote")
        cad_in = st.date_input("Fecha de Caducidad")
        unidades_in = st.number_input("Cajas / Viales recibidos", min_value=1, value=1)
        if st.button("Registrar Entrada") and scan_in:
            with st.spinner("Registrando entrada..."):
                ok, msg = registrar_entrada(scan_in, lote_in, cad_in, unidades_in, tablas)
            if ok:
                st.success(msg)
            else:
                st.error(msg)

with tab_paneles:
    st.subheader("Descuento por Panel de Citometría")
    df_paneles = tablas["paneles"]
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
        st.info("No hay paneles configurados. Añádelos en Catálogo y Paneles.")

with tab_prev:
    st.subheader("Estado de Stock y Previsión Histórica (30 días)")
    if st.button("Actualizar Datos desde Google Sheets"):
        limpiar_cache()
        st.rerun()
        
    df_prod = tablas["productos"].copy()
    df_inv = tablas["inventario"].copy()
    df_mov = tablas["movimientos"].copy()
    
    if not df_prod.empty:
        df_prod["cod_norm"] = df_prod["codigo_barras"].apply(normalizar_codigo)
        df_prod["stock_objetivo_det"] = pd.to_numeric(df_prod["stock_objetivo_det"], errors="coerce").fillna(1)
        
        if not df_inv.empty:
            df_inv["cod_norm"] = df_inv["codigo_barras"].apply(normalizar_codigo)
            df_inv["det_restantes"] = pd.to_numeric(df_inv["det_restantes"], errors="coerce").fillna(0)
            activos = df_inv[df_inv["estado"] != "AGOTADO"]
            stock_sum = activos.groupby("cod_norm")["det_restantes"].sum().reset_index()
        else:
            stock_sum = pd.DataFrame(columns=["cod_norm", "det_restantes"])
            
        resumen = pd.merge(df_prod, stock_sum, on="cod_norm", how="left")
        resumen["det_restantes"] = resumen["det_restantes"].fillna(0).astype(int)
        resumen["porcentaje_stock"] = (resumen["det_restantes"] * 100.0 / resumen["stock_objetivo_det"]).round(1)
        
        hace_30 = datetime.now() - timedelta(days=30)
        if not df_mov.empty:
            df_mov["cod_norm"] = df_mov["codigo_barras"].apply(normalizar_codigo)
            df_mov["det_variacion"] = pd.to_numeric(df_mov["det_variacion"], errors="coerce").fillna(0)
            df_mov["fecha_dt"] = pd.to_datetime(df_mov["fecha"], errors="coerce")
            salidas_30d = df_mov[(df_mov["det_variacion"] < 0) & (df_mov["fecha_dt"] >= hace_30)]
            consumo_sum = salidas_30d.groupby("cod_norm")["det_variacion"].sum().abs().reset_index()
            consumo_sum.rename(columns={"det_variacion": "consumo_30d"}, inplace=True)
            resumen = pd.merge(resumen, consumo_sum, on="cod_norm", how="left")
            resumen["consumo_30d"] = resumen["consumo_30d"].fillna(0).astype(int)
        else:
            resumen["consumo_30d"] = 0
            
        resumen["consumo_diario_est"] = (resumen["consumo_30d"] / 22.0).round(2)
        resumen["dias_autonomia"] = resumen.apply(
            lambda r: round(r["det_restantes"] / r["consumo_diario_est"], 1) if r["consumo_diario_est"] > 0 else 999.0, axis=1
        )
        
        alertas = resumen[resumen["porcentaje_stock"] < 30.0]
        if not alertas.empty:
            st.error(f"ALERTA DE REPOSICIÓN: {len(alertas)} reactivos bajo el 30% de stock.")
            cols_alerta = ["nombre", "tipo", "det_restantes", "stock_objetivo_det", "porcentaje_stock", "dias_autonomia"]
            st.dataframe(alertas[cols_alerta], hide_index=True)
        else:
            st.success("Todos los reactivos superan el 30% de stock mínimo.")
            
        st.markdown("### Inventario Completo")
        cols_mostrar = [c for c in resumen.columns if c != "cod_norm"]
        st.dataframe(resumen[cols_mostrar], hide_index=True)

with tab_cat:
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("1. Registrar Nuevo Producto")
        with st.form("form_prod"):
            cod = st.text_input("Código de Barras")
            nom = st.text_input("Nombre (ej. CD45 FITC, Tubo Seco 5mL)")
            tipo = st.selectbox("Tipo", ["ANTICUERPO", "TUBO_SECO", "REACTIVO"])
            det_u = st.number_input("Determinaciones por vial/unidad", min_value=1, value=100)
            obj = st.number_input("Stock objetivo (determinaciones)", min_value=1, value=200)
            if st.form_submit_button("Guardar Producto") and cod and nom:
                agregar_fila("productos", [str(cod).strip(), nom, tipo, det_u, obj])
                st.success(f"Producto '{nom}' añadido.")
                
    with c2:
        st.subheader("2. Configurar Panel de Citometría")
        with st.form("form_panel"):
            nom_p = st.text_input("Nombre del Panel (ej. Leucemia Aguda B)")
            cod_p = st.text_input("Código de Barras del Anticuerpo")
            det_p = st.number_input("Determinaciones que consume por tubo", min_value=1, value=1)
            if st.form_submit_button("Añadir Anticuerpo al Panel") and nom_p and cod_p:
                agregar_fila("paneles", [nom_p.strip(), str(cod_p).strip(), det_p])
                st.success(f"Añadido a '{nom_p}'.")
