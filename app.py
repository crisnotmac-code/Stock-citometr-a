import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta
import uuid

st.set_page_config(page_title="Stock Citometría de Flujo", layout="wide")

ESQUEMA = {
    "productos": ["codigo_barras", "nombre", "tipo", "det_por_unidad", "stock_objetivo_det"],
    "inventario": ["id_vial", "codigo_barras", "lote", "caducidad", "det_restantes", "estado"],
    "movimientos": ["fecha", "codigo_barras", "det_variacion", "motivo"],
    "paneles": ["nombre_panel", "codigo_barras", "det_requeridas"]
}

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

def obtener_hoja_segura(nombre_hoja):
    try:
        ws = sheet.worksheet(nombre_hoja)
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title=nombre_hoja, rows=1000, cols=10)
    
    cabeceras_esperadas = ESQUEMA[nombre_hoja]
    fila_1 = [c.strip().lower() for c in ws.row_values(1)]
    if fila_1 != cabeceras_esperadas:
        ws.update("A1", [cabeceras_esperadas])
    return ws

def leer_tabla(nombre_hoja):
    ws = obtener_hoja_segura(nombre_hoja)
    datos = ws.get_all_records()
    if not datos:
        return pd.DataFrame(columns=ESQUEMA[nombre_hoja])
    df = pd.DataFrame(datos)
    df.columns = [str(c).strip().lower() for c in df.columns]
    return df

def agregar_fila(nombre_hoja, fila_lista):
    ws = obtener_hoja_segura(nombre_hoja)
    ws.append_row(fila_lista, value_input_option="USER_ENTERED")

# --- FUNCIONES DE LÓGICA DE NEGOCIO ---
def registrar_entrada(codigo, lote, caducidad, cantidad_unidades):
    df_prod = leer_tabla("productos")
    if df_prod.empty or str(codigo) not in df_prod["codigo_barras"].astype(str).values:
        return False, "Producto no registrado en el catálogo."
    
    fila_prod = df_prod[df_prod["codigo_barras"].astype(str) == str(codigo)].iloc[0]
    det_por_u = int(fila_prod["det_por_unidad"])
    det_totales = det_por_u * cantidad_unidades
    
    ws_inv = obtener_hoja_segura("inventario")
    nuevas_filas = []
    for _ in range(cantidad_unidades):
        id_vial = str(uuid.uuid4())[:8]
        nuevas_filas.append([id_vial, str(codigo), lote, str(caducidad), det_por_u, "DISPONIBLE"])
    ws_inv.append_rows(nuevas_filas, value_input_option="USER_ENTERED")
    
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    agregar_fila("movimientos", [ahora, str(codigo), det_totales, f"Entrada Lote {lote}"])
    return True, f"Añadidas {cantidad_unidades} unidades ({det_totales} det.)."

def descontar_determinaciones(codigo, det_a_restar, motivo="Consumo"):
    ws_inv = obtener_hoja_segura("inventario")
    registros = ws_inv.get_all_records()
    
    candidatos = []
    for idx, r in enumerate(registros, start=2):
        r_norm = {str(k).strip().lower(): v for k, v in r.items()}
        if str(r_norm.get("codigo_barras")) == str(codigo) and r_norm.get("estado") != "AGOTADO" and int(r_norm.get("det_restantes", 0)) > 0:
            candidatos.append((idx, r_norm))
            
    candidatos.sort(key=lambda x: (0 if x[1]["estado"] == "EN_USO" else 1, str(x[1]["caducidad"])))
    
    restante = det_a_restar
    for fila_num, vial in candidatos:
        if restante <= 0:
            break
        disp = int(vial["det_restantes"])
        if disp <= restante:
            restante -= disp
            ws_inv.update(f"E{fila_num}:F{fila_num}", [[0, "AGOTADO"]])
        else:
            nuevo_saldo = disp - restante
            ws_inv.update(f"E{fila_num}:F{fila_num}", [[nuevo_saldo, "EN_USO"]])
            restante = 0
            
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    agregar_fila("movimientos", [ahora, str(codigo), -det_a_restar, motivo])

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
                descontar_determinaciones(scan_out.strip(), det_manual, "Escaneo directo")
            st.success(f"Descontadas {det_manual} det. del código {scan_out}")
            
    with col2:
        st.subheader("Entrada de Material")
        scan_in = st.text_input("Escanea el código de barras (Entrada):", key="scan_in")
        lote_in = st.text_input("Número de Lote")
        cad_in = st.date_input("Fecha de Caducidad")
        unidades_in = st.number_input("Cajas / Viales recibidos", min_value=1, value=1)
        if st.button("Registrar Entrada") and scan_in:
            with st.spinner("Registrando entrada..."):
                ok, msg = registrar_entrada(scan_in.strip(), lote_in, cad_in, unidades_in)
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
                    total_det = int(row["det_requeridas"]) * num_muestras
                    descontar_determinaciones(str(row["codigo_barras"]), total_det, f"Panel {panel_sel} (x{num_muestras})")
            st.success(f"Stock actualizado para {num_muestras} muestras del panel {panel_sel}.")
    else:
        st.info("No hay paneles configurados. Añádelos en la pestaña 'Catálogo y Paneles'.")

with tab_prev:
    st.subheader("Estado de Stock y Previsión Histórica (Últimos 30 días)")
    if st.button("Actualizar Datos"):
        st.rerun()
        
    df_prod = leer_tabla("productos")
    df_inv = leer_tabla("inventario")
    df_mov = leer_tabla("movimientos")
    
    if not df_prod.empty:
        df_prod["codigo_barras"] = df_prod["codigo_barras"].astype(str)
        df_prod["stock_objetivo_det"] = pd.to_numeric(df_prod["stock_objetivo_det"], errors="coerce").fillna(1)
        
        if not df_inv.empty:
            df_inv["codigo_barras"] = df_inv["codigo_barras"].astype(str)
            df_inv["det_restantes"] = pd.to_numeric(df_inv["det_restantes"], errors="coerce").fillna(0)
            activos = df_inv[df_inv["estado"] != "AGOTADO"]
            stock_sum = activos.groupby("codigo_barras")["det_restantes"].sum().reset_index()
        else:
            stock_sum = pd.DataFrame(columns=["codigo_barras", "det_restantes"])
            
        resumen = pd.merge(df_prod, stock_sum, on="codigo_barras", how="left")
        resumen["det_restantes"] = resumen["det_restantes"].fillna(0).astype(int)
        resumen["porcentaje_stock"] = (resumen["det_restantes"] * 100.0 / resumen["stock_objetivo_det"]).round(1)
        
        hace_30 = datetime.now() - timedelta(days=30)
        if not df_mov.empty:
            df_mov["codigo_barras"] = df_mov["codigo_barras"].astype(str)
            df_mov["det_variacion"] = pd.to_numeric(df_mov["det_variacion"], errors="coerce").fillna(0)
            df_mov["fecha_dt"] = pd.to_datetime(df_mov["fecha"], errors="coerce")
            salidas_30d = df_mov[(df_mov["det_variacion"] < 0) & (df_mov["fecha_dt"] >= hace_30)]
            consumo_sum = salidas_30d.groupby("codigo_barras")["det_variacion"].sum().abs().reset_index()
            consumo_sum.rename(columns={"det_variacion": "consumo_30d"}, inplace=True)
            resumen = pd.merge(resumen, consumo_sum, on="codigo_barras", how="left")
            resumen["consumo_30d"] = resumen["consumo_30d"].fillna(0).astype(int)
        else:
            resumen["consumo_30d"] = 0
            
        resumen["consumo_diario_est"] = (resumen["consumo_30d"] / 22.0).round(2)
        resumen["dias_autonomia"] = resumen.apply(
            lambda r: round(r["det_restantes"] / r["consumo_diario_est"], 1) if r["consumo_diario_est"] > 0 else 999.0, axis=1
        )
        
        alertas = resumen[resumen["porcentaje_stock"] < 30.0]
        if not alertas.empty:
            st.error(f"ALERTA DE REPOSICIÓN: {len(alertas)} reactivos están por debajo del 30% de stock.")
            st.dataframe(alertas[["nombre", "tipo", "det_restantes", "stock_objetivo_det", "porcentaje_stock", "dias_autonomia"]], hide_index=True)
        else:
            st.success("Todos los reactivos superan el 30% de stock mínimo.")
            
        st.markdown("### Inventario Completo")
        st.dataframe(resumen, hide_index=True)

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
                agregar_fila("productos", [cod.strip(), nom, tipo, det_u, obj])
                st.success(f"Producto '{nom}' añadido.")
                
    with c2:
        st.subheader("2. Configurar Panel de Citometría")
        with st.form("form_panel"):
            nom_p = st.text_input("Nombre del Panel (ej. Leucemia Aguda B)")
            cod_p = st.text_input("Código de Barras del Anticuerpo")
            det_p = st.number_input("Determinaciones que consume por tubo", min_value=1, value=1)
            if st.form_submit_button("Añadir Anticuerpo al Panel") and nom_p and cod_p:
                agregar_fila("paneles", [nom_p.strip(), cod_p.strip(), det_p])
                st.success(f"Añadido a '{nom_p}'.")
