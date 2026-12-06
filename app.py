import base64
import calendar
import concurrent.futures
import hashlib
import hmac
import html
import io
import json
import math
import os
import re
import tempfile
import time as time_mod
import unicodedata
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote, urlencode

import streamlit as st
from PIL import Image
from supabase import Client, create_client

try:
    from fpdf import FPDF
    PDF_DISPONIVEL = True
except ImportError:
    PDF_DISPONIVEL = False

try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    GCAL_LIBS_OK = True
except ImportError:
    GCAL_LIBS_OK = False


# =========================================================
# CONFIGURAÇÃO DA PÁGINA, FUSO HORÁRIO (BRASIL) E LOGIN
# =========================================================
st.set_page_config(
    page_title="Controle de Vistorias",
    page_icon="🚗",
    layout="centered",
    initial_sidebar_state="collapsed",
)

FUSO_BR = timezone(timedelta(hours=-3))
GCAL_ESCOPOS = ["https://www.googleapis.com/auth/calendar"]
GCAL_TIMEZONE = "America/Fortaleza"
GCAL_ALARMES_MINUTOS = [720, 120, 30]  # 12h, 2h e 30 min antes


def agora_br() -> datetime:
    return datetime.now(FUSO_BR)


def hoje_br() -> date:
    return agora_br().date()


LOGIN_USUARIO = "AD Vistoria"
LOGIN_SENHA = "55496449100084"
SESSAO_TIMEOUT_SEGUNDOS = 3600  # 1 hora de inatividade

CATEGORIAS_EMPRESA = ["Vistoria", "Rastreamento"]
TIPOS_VISTORIA_OPCOES = ["Cautelar", "Sinistro", "Seguro", "Outra"]
TIPOS_RASTREAMENTO_OPCOES = ["Instalação", "Manutenção", "Retirada"]
DURACAO_ATENDIMENTO_MIN = 90
HORARIOS_PADRAO = ["07:00", "08:30", "10:00", "13:00", "14:30", "16:00"]
STATUS_ATIVOS = ("Agendada", "Pré-agendada")

COLUNAS_VISTORIA_LEVE = (
    "id, agendamento_id, empresa_id, empresa_nome, cliente_nome, endereco, "
    "veiculo, placa, data_vistoria, valor, tipo_vistoria, status_pagamento, "
    "data_recebimento, created_at"
)

MESES_PT = {
    1: "Janeiro",
    2: "Fevereiro",
    3: "Março",
    4: "Abril",
    5: "Maio",
    6: "Junho",
    7: "Julho",
    8: "Agosto",
    9: "Setembro",
    10: "Outubro",
    11: "Novembro",
    12: "Dezembro",
}

DIAS_SEMANA_COMPLETO = [
    "Segunda-feira",
    "Terça-feira",
    "Quarta-feira",
    "Quinta-feira",
    "Sexta-feira",
    "Sábado",
    "Domingo",
]

DIAS_SEMANA_RADAR = [
    "Segunda",
    "Terça",
    "Quarta",
    "Quinta",
    "Sexta",
    "Sábado",
    "Domingo",
]

DIAS_SEMANA_CURTO = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]


def render_html(bloco_html: str):
    """Remove linhas em branco e recuos para o Markdown nunca quebrar o HTML."""
    limpo = "\n".join(linha.strip() for linha in bloco_html.splitlines() if linha.strip())
    st.markdown(limpo, unsafe_allow_html=True)


def esc(texto) -> str:
    return html.escape(str(texto or ""))


# =========================================================
# CONTROLE DE SESSÃO PERSISTENTE (1 HORA DE INATIVIDADE)
# =========================================================
def _chave_assinatura() -> bytes:
    segredo_extra = str(st.secrets.get("SUPABASE_KEY", "ad-vistoria-key"))
    return f"{LOGIN_SENHA}:{segredo_extra}".encode("utf-8")


def _criar_token_sessao() -> str:
    exp = int(time_mod.time()) + SESSAO_TIMEOUT_SEGUNDOS
    msg = f"{LOGIN_USUARIO}|{exp}".encode("utf-8")
    sig = hmac.new(_chave_assinatura(), msg, hashlib.sha256).hexdigest()[:24]
    return f"{exp}.{sig}"


def _validar_token_sessao(token: str):
    if not token or "." not in str(token):
        return False, 0
    try:
        exp_str, sig = str(token).split(".", 1)
        exp = int(exp_str)
        if exp <= int(time_mod.time()):
            return False, exp
        msg = f"{LOGIN_USUARIO}|{exp}".encode("utf-8")
        esperada = hmac.new(_chave_assinatura(), msg, hashlib.sha256).hexdigest()[:24]
        return hmac.compare_digest(sig, esperada), exp
    except Exception:
        return False, 0


def _ler_token_url():
    try:
        val = st.query_params.get("sessao")
        if isinstance(val, list):
            return val[0] if val else None
        return val
    except Exception:
        return None


def _definir_token_url(token: str):
    try:
        st.query_params["sessao"] = token
    except Exception:
        pass


def _limpar_token_url():
    try:
        if "sessao" in st.query_params:
            del st.query_params["sessao"]
    except Exception:
        pass


def sincronizar_sessao():
    """Mantém o login ativo por até 1 hora de inatividade mesmo ao sair e voltar no celular."""
    agora = int(time_mod.time())
    token_url = _ler_token_url()

    if st.session_state.autenticado:
        ultimo = st.session_state.get("ultimo_acesso", agora)
        if agora - ultimo > SESSAO_TIMEOUT_SEGUNDOS:
            st.session_state.autenticado = False
            fechar_paineis_abertos()
            st.session_state.aviso_expirado = True
            _limpar_token_url()
            return

        st.session_state.ultimo_acesso = agora
        if st.session_state.get("manter_conectado", True):
            valido, exp_atual = _validar_token_sessao(token_url)
            if (not valido) or (exp_atual - agora < SESSAO_TIMEOUT_SEGUNDOS - 300):
                _definir_token_url(_criar_token_sessao())
    else:
        if token_url:
            valido, exp_atual = _validar_token_sessao(token_url)
            if valido:
                st.session_state.autenticado = True
                st.session_state.manter_conectado = True
                st.session_state.ultimo_acesso = agora
                st.session_state.aviso_expirado = False
                if exp_atual - agora < SESSAO_TIMEOUT_SEGUNDOS - 300:
                    _definir_token_url(_criar_token_sessao())
            else:
                _limpar_token_url()
                st.session_state.aviso_expirado = True


# =========================================================
# ESTADO INICIAL DA SESSÃO
# =========================================================
DEFAULTS_SESSAO = {
    "autenticado": False,
    "manter_conectado": True,
    "ultimo_acesso": int(time_mod.time()),
    "aviso_expirado": False,
    "tema": "claro",
    "pagina": "Agenda",
    "mostrar_novo_ag": False,
    "mostrar_nova_os": False,
    "mostrar_nova_emp": False,
    "os_card_aberto_id": None,
    "ag_edit_aberto_id": None,
    "ag_edit_modo": "Corrigir",
    "os_concl_aberto_id": None,
    "emp_edit_aberto_id": None,
    "fin_edit_aberto_id": None,
    "pdf_card_aberto_id": None,
    "modalidade_os_map": {},
    "os_subaba": "OS do Dia",
    "fin_mes": hoje_br().month,
    "fin_ano": hoje_br().year,
    "agenda_filtro": "Hoje",
    "cal_mes": hoje_br().month,
    "cal_ano": hoje_br().year,
    "cal_data_selecionada": hoje_br(),
    "cal_filtro_emp": None,
    "form_emp_ver": 0,
    "form_ag_ver": 0,
    "form_os_ver": 0,
    "form_fer_ver": 0,
    "fin_edit_ver": 0,
    "aviso_sucesso": None,
    "aviso_alerta": None,
    "aviso_wa_acao": None,
    "fotos_abertas": set(),
    "pdfs_prontos": {},
    "gcal_ultima_sync": 0.0,
}

for _k, _v in DEFAULTS_SESSAO.items():
    if _k not in st.session_state:
        st.session_state[_k] = _v


def fechar_paineis_abertos():
    st.session_state.os_card_aberto_id = None
    st.session_state.ag_edit_aberto_id = None
    st.session_state.os_concl_aberto_id = None
    st.session_state.emp_edit_aberto_id = None
    st.session_state.fin_edit_aberto_id = None
    st.session_state.pdf_card_aberto_id = None
    st.session_state.mostrar_novo_ag = False
    st.session_state.mostrar_nova_os = False
    st.session_state.mostrar_nova_emp = False


# =========================================================
# TEMA DINÂMICO (MODO CLARO E MODO ESCURO) + FERIADOS
# =========================================================
def aplicar_tema(modo: str):
    if modo == "escuro":
        cores = {
            "bg": "#0F1117",
            "surface": "#191C26",
            "surface_soft": "#151822",
            "border": "#2E3345",
            "text": "#F3F4F6",
            "muted": "#9CA3AF",
            "input_bg": "#131620",
            "purple": "#5E2285",
            "purple_hover": "#4B1A6B",
            "purple_soft_bg": "#2B193D",
            "purple_soft_text": "#E9D5FF",
            "purple_soft_border": "#4C2570",
            "red": "#C8102E",
            "red_hover": "#A50D26",
            "red_soft_bg": "#3A1820",
            "red_soft_text": "#FCA5A5",
            "late_card_bg": "#3B1219",
            "late_card_border": "#EF4444",
            "late_card_text": "#FEE2E2",
            "late_card_sub": "#FCA5A5",
            "green": "#22B85E",
            "green_hover": "#199A4C",
            "green_card_bg": "#10281E",
            "green_card_border": "#1F573C",
            "green_card_text": "#A7F3D0",
            "green_badge_bg": "#153D2A",
            "green_badge_text": "#6EE7B7",
            "amber_bg": "#33260E",
            "amber_text": "#FDE68A",
            "next_card_bg": "#271F12",
            "next_card_border": "#D97706",
            "next_pill_bg": "#452A0C",
            "next_pill_text": "#FCD34D",
            "slate_tile_bg": "#1E293B",
            "slate_tile_text": "#CBD5E1",
            "total_pill_bg": "#374151",
            "total_pill_text": "#F9FAFB",
            "sec_btn_bg": "#222634",
            "sec_btn_text": "#E5E7EB",
            "sec_btn_border": "#363C52",
            "nav_active_line": "#C084FC",
            "dot_bg": "#E9D5FF",
            "dot_border": "#E9D5FF",
            "shadow": "0 4px 14px rgba(0, 0, 0, 0.35)",
            "nav_shadow": "0 -4px 20px rgba(0, 0, 0, 0.45)",
        }
    else:
        cores = {
            "bg": "#F4F5F7",
            "surface": "#FFFFFF",
            "surface_soft": "#F9FAFB",
            "border": "#E5E7EB",
            "text": "#1F2937",
            "muted": "#6B7280",
            "input_bg": "#F9FAFB",
            "purple": "#4E1A6B",
            "purple_hover": "#3D1355",
            "purple_soft_bg": "#EFE6F8",
            "purple_soft_text": "#4E1A6B",
            "purple_soft_border": "#D8C2EE",
            "red": "#C41230",
            "red_hover": "#A10E27",
            "red_soft_bg": "#FDE8EC",
            "red_soft_text": "#B91C1C",
            "late_card_bg": "#FEE2E2",
            "late_card_border": "#DC2626",
            "late_card_text": "#7F1D1D",
            "late_card_sub": "#991B1B",
            "green": "#28B85B",
            "green_hover": "#1E9B4B",
            "green_card_bg": "#EAF8EF",
            "green_card_border": "#BCE8CC",
            "green_card_text": "#065F46",
            "green_badge_bg": "#D1FAE5",
            "green_badge_text": "#047857",
            "amber_bg": "#FEF3C7",
            "amber_text": "#92400E",
            "next_card_bg": "#FFFBEB",
            "next_card_border": "#D97706",
            "next_pill_bg": "#FDE68A",
            "next_pill_text": "#92400E",
            "slate_tile_bg": "#E2E8F0",
            "slate_tile_text": "#334155",
            "total_pill_bg": "#374151",
            "total_pill_text": "#FFFFFF",
            "sec_btn_bg": "#FFFFFF",
            "sec_btn_text": "#374151",
            "sec_btn_border": "#D1D5DB",
            "nav_active_line": "#4E1A6B",
            "dot_bg": "#FFFFFF",
            "dot_border": "#4E1A6B",
            "shadow": "0 2px 10px rgba(17, 24, 39, 0.06)",
            "nav_shadow": "0 -4px 18px rgba(17, 24, 39, 0.10)",
        }

    st.markdown(
        f"""
        <style>
        :root {{
            --bg: {cores['bg']};
            --surface: {cores['surface']};
            --surface-soft: {cores['surface_soft']};
            --border: {cores['border']};
            --text: {cores['text']};
            --muted: {cores['muted']};
            --input-bg: {cores['input_bg']};
            --purple: {cores['purple']};
            --purple-hover: {cores['purple_hover']};
            --purple-soft-bg: {cores['purple_soft_bg']};
            --purple-soft-text: {cores['purple_soft_text']};
            --purple-soft-border: {cores['purple_soft_border']};
            --red: {cores['red']};
            --red-hover: {cores['red_hover']};
            --red-soft-bg: {cores['red_soft_bg']};
            --red-soft-text: {cores['red_soft_text']};
            --late-card-bg: {cores['late_card_bg']};
            --late-card-border: {cores['late_card_border']};
            --late-card-text: {cores['late_card_text']};
            --late-card-sub: {cores['late_card_sub']};
            --green: {cores['green']};
            --green-hover: {cores['green_hover']};
            --green-card-bg: {cores['green_card_bg']};
            --green-card-border: {cores['green_card_border']};
            --green-card-text: {cores['green_card_text']};
            --green-badge-bg: {cores['green_badge_bg']};
            --green-badge-text: {cores['green_badge_text']};
            --amber-bg: {cores['amber_bg']};
            --amber-text: {cores['amber_text']};
            --next-card-bg: {cores['next_card_bg']};
            --next-card-border: {cores['next_card_border']};
            --next-pill-bg: {cores['next_pill_bg']};
            --next-pill-text: {cores['next_pill_text']};
            --slate-tile-bg: {cores['slate_tile_bg']};
            --slate-tile-text: {cores['slate_tile_text']};
            --total-pill-bg: {cores['total_pill_bg']};
            --total-pill-text: {cores['total_pill_text']};
            --sec-btn-bg: {cores['sec_btn_bg']};
            --sec-btn-text: {cores['sec_btn_text']};
            --sec-btn-border: {cores['sec_btn_border']};
            --nav-active-line: {cores['nav_active_line']};
            --dot-bg: {cores['dot_bg']};
            --dot-border: {cores['dot_border']};
            --shadow: {cores['shadow']};
            --nav-shadow: {cores['nav_shadow']};
        }}

        .stApp, [data-testid="stAppViewContainer"] {{
            background-color: var(--bg) !important;
            color: var(--text) !important;
        }}
        [data-testid="stHeader"] {{
            background-color: transparent !important;
            height: 2.5rem !important;
        }}
        .block-container {{
            max-width: 860px !important;
            padding-top: 3.2rem !important;
            padding-bottom: 6.5rem !important;
        }}

        h1, h2, h3, h4, h5, h6,
        .stMarkdown p, .stMarkdown li,
        label, [data-testid="stWidgetLabel"] p,
        [data-testid="stCheckbox"] label p,
        [data-testid="stRadio"] label p {{
            color: var(--text) !important;
        }}
        .stCaption, [data-testid="stCaptionContainer"] p {{
            color: var(--muted) !important;
        }}

        [data-testid="stForm"] {{
            background-color: var(--surface) !important;
            border: 1px solid var(--border) !important;
            border-radius: 16px !important;
            padding: 16px !important;
            box-shadow: var(--shadow) !important;
        }}

        [data-testid="stVerticalBlockBorderWrapper"] {{
            background-color: var(--surface) !important;
            border-color: var(--border) !important;
            border-radius: 16px !important;
            box-shadow: var(--shadow) !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-emp-card-purple) {{
            background-color: var(--surface-soft) !important;
            border: 1px solid var(--border) !important;
            border-left: 5px solid var(--purple) !important;
            border-radius: 13px !important;
            box-shadow: none !important;
            margin-bottom: 6px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-emp-card-red) {{
            background-color: var(--surface-soft) !important;
            border: 1px solid var(--border) !important;
            border-left: 5px solid var(--red) !important;
            border-radius: 13px !important;
            box-shadow: none !important;
            margin-bottom: 6px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-fer-card-open) {{
            background-color: var(--green-card-bg) !important;
            border: 1px solid var(--green-card-border) !important;
            border-left: 5px solid var(--green) !important;
            border-radius: 12px !important;
            box-shadow: none !important;
            margin-bottom: 6px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-fer-card-closed) {{
            background-color: var(--surface-soft) !important;
            border: 1px solid var(--border) !important;
            border-left: 5px solid var(--red) !important;
            border-radius: 12px !important;
            box-shadow: none !important;
            margin-bottom: 6px !important;
        }}

        [data-baseweb="input"],
        [data-baseweb="base-input"],
        [data-baseweb="select"] > div,
        [data-testid="stFileUploader"] section,
        textarea {{
            background-color: var(--input-bg) !important;
            border-color: var(--border) !important;
            border-radius: 10px !important;
            color: var(--text) !important;
        }}
        input, textarea, [data-baseweb="select"] span {{
            color: var(--text) !important;
            -webkit-text-fill-color: var(--text) !important;
        }}

        [data-testid="stExpander"] {{
            background-color: var(--surface) !important;
            border: 1px solid var(--border) !important;
            border-radius: 14px !important;
            margin-bottom: 8px;
            box-shadow: var(--shadow);
        }}
        [data-testid="stExpander"] summary p {{
            color: var(--text) !important;
            font-weight: 700;
        }}
        [data-testid="stExpander"]:has(.cv-route-inner-marker) {{
            border-left: 5px solid var(--green) !important;
            border-radius: 14px !important;
            margin-bottom: 10px !important;
        }}
        [data-testid="stExpander"]:has(.cv-emp-summary-marker) {{
            border-left: 5px solid var(--purple) !important;
            border-radius: 14px !important;
            margin-bottom: 10px !important;
        }}
        [data-testid="stExpander"]:has(.cv-fer-expander-marker) {{
            border-left: 5px solid var(--red) !important;
            border-radius: 14px !important;
            margin-bottom: 10px !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-hidden),
        div.element-container:has(.marker-hidden) {{
            display: none !important;
        }}

        /* TOPO FIXO EM LINHA ÚNICA (MARCA + BOLINHA + SAIR) */
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            justify-content: space-between !important;
            gap: 8px !important;
            margin-bottom: 2px !important;
            padding-bottom: 6px !important;
            border-bottom: 1px solid var(--border) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
            display: flex !important;
            align-items: center !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="stColumn"]:nth-child(1),
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="column"]:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="stColumn"]:nth-child(2),
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="column"]:nth-child(2) {{
            flex: 0 0 38px !important;
            justify-content: center !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="stColumn"]:nth-child(3),
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="column"]:nth-child(3) {{
            flex: 0 0 auto !important;
        }}

        div[data-testid="stHorizontalBlock"]:has(.cv-login-top-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            justify-content: flex-end !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-login-top-marker) > div[data-testid="stColumn"]:nth-child(1),
        div[data-testid="stHorizontalBlock"]:has(.cv-login-top-marker) > div[data-testid="column"]:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-login-top-marker) > div[data-testid="stColumn"]:nth-child(2),
        div[data-testid="stHorizontalBlock"]:has(.cv-login-top-marker) > div[data-testid="column"]:nth-child(2) {{
            flex: 0 0 38px !important;
        }}

        /* BOLINHA TEMA CLARO (VAZIA) / ESCURO (PREENCHIDA) */
        div[data-testid="stElementContainer"]:has(.marker-theme-dot) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-theme-dot) + div.element-container button {{
            width: 28px !important;
            height: 28px !important;
            min-width: 28px !important;
            min-height: 28px !important;
            padding: 0 !important;
            margin: 0 auto !important;
            border-radius: 50% !important;
            background-color: var(--dot-bg) !important;
            border: 2.5px solid var(--dot-border) !important;
            box-shadow: var(--shadow) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-theme-dot) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-theme-dot) + div.element-container button p {{
            font-size: 1px !important;
            color: transparent !important;
            margin: 0 !important;
        }}

        /* PÍLULAS DE FILTRO COMPACTAS EM 1 LINHA */
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            gap: 6px !important;
            margin-bottom: 4px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) > div[data-testid="column"] {{
            flex: 1 1 0% !important;
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button {{
            border-radius: 999px !important;
            padding: 4px 6px !important;
            min-height: 35px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button p {{
            font-size: 0.78rem !important;
        }}

        /* LINHA COMPACTA: + NOVO AGENDAMENTO | SYNC GOOGLE */
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            gap: 8px !important;
            margin-bottom: 6px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) > div[data-testid="stColumn"]:nth-child(1),
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) > div[data-testid="column"]:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) > div[data-testid="stColumn"]:nth-child(2),
        div[data-testid="stHorizontalBlock"]:has(.cv-util-row-marker) > div[data-testid="column"]:nth-child(2) {{
            flex: 0 0 48px !important;
        }}

        /* LINHA DE CONTROLE DE FERIADO (TOGGLE + EXCLUIR) */
        div[data-testid="stHorizontalBlock"]:has(.cv-fer-ctrl-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            justify-content: space-between !important;
            gap: 8px !important;
            margin-top: 4px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-fer-ctrl-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-fer-ctrl-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-fer-ctrl-marker) > div:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-fer-ctrl-marker) > div:nth-child(2) {{
            flex: 0 0 46px !important;
        }}

        /* DESTAQUE: PRÓXIMO ATENDIMENTO + RADAR PRÓXIMOS DIAS */
        .cv-next-card {{
            background: var(--next-card-bg);
            border: 1.5px solid var(--next-card-border);
            border-left: 6px solid var(--next-card-border);
            border-radius: 15px;
            padding: 13px 15px;
            margin-bottom: 10px;
            box-shadow: var(--shadow);
        }}
        .cv-next-card-late {{
            background: var(--late-card-bg);
            border: 1.5px solid var(--late-card-border);
            border-left: 6px solid var(--red);
            border-radius: 15px;
            padding: 13px 15px;
            margin-bottom: 10px;
            box-shadow: var(--shadow);
        }}
        .cv-next-top {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
            margin-bottom: 6px;
        }}
        .cv-next-kicker {{
            font-size: 0.78rem;
            font-weight: 800;
            letter-spacing: 0.3px;
            color: var(--text);
            text-transform: uppercase;
        }}
        .cv-next-countdown {{
            background: var(--next-pill-bg);
            color: var(--next-pill-text);
            font-weight: 800;
            font-size: 0.76rem;
            padding: 3px 10px;
            border-radius: 999px;
            display: inline-block;
            white-space: nowrap;
        }}
        .cv-radar-head {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
            margin-bottom: 6px;
            padding-bottom: 6px;
            border-bottom: 1px solid var(--border);
        }}
        .cv-radar-title {{
            font-weight: 800;
            font-size: 0.95rem;
            color: var(--text);
        }}
        .cv-radar-alarm-pill {{
            background: var(--surface-soft);
            border: 1px solid var(--border);
            color: var(--muted);
            font-size: 0.72rem;
            font-weight: 700;
            padding: 3px 9px;
            border-radius: 999px;
            white-space: nowrap;
        }}
        .cv-radar-day-title {{
            font-weight: 800;
            font-size: 0.88rem;
            color: var(--text);
            line-height: 1.25;
        }}
        .cv-radar-times {{
            font-size: 0.80rem;
            color: var(--muted);
            margin-top: 2px;
            line-height: 1.3;
        }}
        .cv-radar-divider {{
            height: 1px;
            background-color: var(--border);
            margin: 6px 0;
            opacity: 0.75;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            justify-content: space-between !important;
            gap: 8px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) > div[data-testid="stColumn"]:nth-child(1),
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) > div[data-testid="column"]:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) > div[data-testid="stColumn"]:nth-child(2),
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) > div[data-testid="column"]:nth-child(2) {{
            flex: 0 0 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) button {{
            border-radius: 999px !important;
            padding: 4px 10px !important;
            min-height: 32px !important;
            background-color: var(--surface-soft) !important;
            border: 1px solid var(--border) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-radar-row-marker) button p {{
            font-size: 0.75rem !important;
            font-weight: 700 !important;
            color: var(--text) !important;
        }}

        /* RESUMO POR EMPRESA (GAVETA COM BOTÕES CLICÁVEIS) */
        .cv-emp-summary-pills {{
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            margin-bottom: 10px;
        }}
        .cv-emp-pill-todo {{
            background: var(--purple-soft-bg);
            color: var(--purple-soft-text);
            font-weight: 800;
            font-size: 0.78rem;
            padding: 5px 11px;
            border-radius: 10px;
            flex: 1;
            text-align: center;
            white-space: nowrap;
        }}
        .cv-emp-pill-done {{
            background: var(--green-badge-bg);
            color: var(--green-badge-text);
            font-weight: 800;
            font-size: 0.78rem;
            padding: 5px 11px;
            border-radius: 10px;
            flex: 1;
            text-align: center;
            white-space: nowrap;
        }}
        .cv-emp-pill-total {{
            background: var(--total-pill-bg);
            color: var(--total-pill-text);
            font-weight: 800;
            font-size: 0.78rem;
            padding: 5px 11px;
            border-radius: 10px;
            flex: 1;
            text-align: center;
            white-space: nowrap;
        }}
        .cv-emp-mini-head {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
            margin-bottom: 3px;
        }}
        .cv-emp-mini-total {{
            font-weight: 800;
            font-size: 0.92rem;
            color: var(--text);
            white-space: nowrap;
        }}
        .cv-emp-mini-types {{
            font-size: 0.78rem;
            color: var(--muted);
            font-weight: 600;
            margin-bottom: 6px;
        }}

        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: stretch !important;
            gap: 6px !important;
            margin-top: 2px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div[data-testid="column"] {{
            flex: 1 1 0% !important;
            min-width: 0 !important;
            width: auto !important;
            padding: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button {{
            border-radius: 10px !important;
            padding: 6px 3px !important;
            min-height: 50px !important;
            height: 50px !important;
            border: none !important;
            box-shadow: none !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button p {{
            font-size: 1.02rem !important;
            font-weight: 800 !important;
            line-height: 1.25 !important;
            white-space: pre-line !important;
            text-align: center !important;
            margin: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button p::first-line {{
            font-size: 0.68rem !important;
            font-weight: 700 !important;
            line-height: 1.3 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div:nth-child(1) button {{
            background-color: var(--purple-soft-bg) !important;
            color: var(--purple-soft-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div:nth-child(1) button p {{
            color: var(--purple-soft-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div:nth-child(2) button {{
            background-color: var(--slate-tile-bg) !important;
            color: var(--slate-tile-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div:nth-child(2) button p {{
            color: var(--slate-tile-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div:nth-child(3) button {{
            background-color: var(--green-badge-bg) !important;
            color: var(--green-badge-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) > div:nth-child(3) button p {{
            color: var(--green-badge-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button:disabled {{
            opacity: 0.50 !important;
        }}

        /* FAIXA DE FILTRO ATIVO NO CALENDÁRIO */
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            gap: 8px !important;
            background-color: var(--purple-soft-bg) !important;
            border: 1.5px solid var(--purple-soft-border) !important;
            border-radius: 13px !important;
            padding: 8px 10px !important;
            margin-bottom: 8px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) > div:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) > div:nth-child(2) {{
            flex: 0 0 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) button {{
            border-radius: 999px !important;
            min-height: 32px !important;
            padding: 3px 12px !important;
            background-color: var(--surface) !important;
            border: 1px solid var(--purple-soft-border) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-filter-row-marker) button p {{
            font-size: 0.76rem !important;
            font-weight: 700 !important;
            color: var(--purple-soft-text) !important;
        }}
        .cv-cal-filter-text {{
            color: var(--purple-soft-text);
            font-size: 0.84rem;
            font-weight: 800;
            line-height: 1.25;
        }}
        .cv-cal-filter-sub {{
            color: var(--purple-soft-text);
            opacity: 0.85;
            font-size: 0.74rem;
            font-weight: 600;
        }}

        /* CALENDÁRIO VISUAL MENSAL (GRADE 7 COLUNAS SEMPRE LADO A LADO) */
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: stretch !important;
            gap: 4px !important;
            margin-bottom: 4px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) > div[data-testid="column"] {{
            flex: 1 1 0% !important;
            min-width: 0 !important;
            width: auto !important;
            padding: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button {{
            border-radius: 10px !important;
            padding: 4px 1px !important;
            min-height: 46px !important;
            height: 46px !important;
            line-height: 1.15 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button p {{
            font-size: 0.56rem !important;
            line-height: 1.2 !important;
            text-align: center !important;
            margin: 0 !important;
            white-space: pre-line !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button p::first-line {{
            font-size: 0.92rem !important;
            font-weight: 800 !important;
            line-height: 1.35 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button:disabled {{
            background-color: var(--surface-soft) !important;
            border: 1px solid var(--border) !important;
            color: var(--muted) !important;
            opacity: 0.48 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button:disabled p {{
            color: var(--muted) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-today) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-cal-today) + div.element-container button {{
            border: 2px solid var(--purple) !important;
            background-color: var(--purple-soft-bg) !important;
            color: var(--purple-soft-text) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-today) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-cal-today) + div.element-container button p {{
            color: var(--purple-soft-text) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-holiday) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-cal-holiday) + div.element-container button {{
            background-color: var(--red-soft-bg) !important;
            border: 1.5px solid var(--red) !important;
            color: var(--red-soft-text) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-holiday) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-cal-holiday) + div.element-container button p {{
            color: var(--red-soft-text) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-holiday-open) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-cal-holiday-open) + div.element-container button {{
            background-color: var(--green-card-bg) !important;
            border: 1.5px solid var(--green) !important;
            color: var(--green-card-text) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-holiday-open) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-cal-holiday-open) + div.element-container button p {{
            color: var(--green-card-text) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-faded) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-cal-faded) + div.element-container button {{
            opacity: 0.46 !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-match-red) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-cal-match-red) + div.element-container button {{
            background-color: var(--red) !important;
            border: 1px solid var(--red) !important;
            color: #FFFFFF !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-cal-match-red) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-cal-match-red) + div.element-container button p {{
            color: #FFFFFF !important;
        }}
        .cv-cal-wk {{
            text-align: center;
            font-size: 0.76rem;
            font-weight: 700;
            color: var(--muted);
            padding: 2px 0 4px 0;
        }}
        .cv-cal-empty {{
            height: 46px;
            border-radius: 10px;
            background-color: var(--surface-soft);
            opacity: 0.42;
        }}
        .cv-cal-legend {{
            display: flex;
            justify-content: center;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
            font-size: 0.76rem;
            font-weight: 600;
            color: var(--muted);
            margin: 4px 0 6px 0;
        }}
        .cv-slots-bar {{
            display: flex;
            flex-wrap: wrap;
            gap: 5px;
            margin: 0 0 8px 0;
        }}

        /* PARES DE BOTÕES SEMPRE LADO A LADO */
        div[data-testid="stHorizontalBlock"]:has(.cv-inline-pair-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            gap: 8px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-inline-pair-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-inline-pair-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-lavender) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-lavender) + div.element-container button {{
            background-color: var(--purple-soft-bg) !important;
            border: 1px solid var(--purple-soft-border) !important;
            color: var(--purple-soft-text) !important;
            border-radius: 11px !important;
            font-weight: 700 !important;
            min-height: 40px !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-lavender) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-lavender) + div.element-container button p {{
            color: var(--purple-soft-text) !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-drawer) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-drawer) + div.element-container button {{
            background-color: var(--surface) !important;
            border: 1px solid var(--border) !important;
            color: var(--muted) !important;
            border-radius: 10px !important;
            font-weight: 600 !important;
            min-height: 36px !important;
            padding-top: 0.25rem !important;
            padding-bottom: 0.25rem !important;
            margin-bottom: 6px !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-drawer) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-drawer) + div.element-container button p {{
            color: var(--muted) !important;
            font-size: 0.84rem !important;
        }}

        .cv-day-summary-slim {{
            background: var(--purple-soft-bg);
            border: 1px solid var(--purple-soft-border);
            border-radius: 12px;
            padding: 8px 14px;
            margin: 4px 0 8px 0;
            color: var(--purple-soft-text);
            font-size: 0.87rem;
            font-weight: 700;
        }}

        /* SÍMBOLOS / LOGOS PEQUENAS DAS EMPRESAS */
        .cv-badge-emp {{
            display: inline-flex !important;
            align-items: center !important;
            gap: 5px !important;
            padding: 2px 9px 2px 4px !important;
        }}
        .cv-logo-pill {{
            width: 17px;
            height: 17px;
            border-radius: 50%;
            object-fit: contain;
            background: #FFFFFF;
            padding: 1px;
            flex-shrink: 0;
            display: inline-block;
        }}
        .cv-logo-title-wrap {{
            display: inline-flex;
            align-items: center;
            gap: 7px;
        }}
        .cv-logo-title {{
            width: 24px;
            height: 24px;
            border-radius: 50%;
            object-fit: contain;
            background: #FFFFFF;
            border: 1px solid var(--border);
            padding: 1.5px;
            flex-shrink: 0;
            display: inline-block;
        }}
        .cv-logo-inline {{
            width: 16px;
            height: 16px;
            border-radius: 50%;
            object-fit: contain;
            background: #FFFFFF;
            border: 1px solid var(--border);
            padding: 1px;
            vertical-align: -3px;
            margin-right: 4px;
            display: inline-block;
        }}

        /* BARRA DE NAVEGAÇÃO INFERIOR ESTILO APP */
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) {{
            position: fixed !important;
            bottom: 0 !important;
            left: 50% !important;
            transform: translateX(-50%) !important;
            width: 100% !important;
            max-width: 780px !important;
            z-index: 9999 !important;
            background-color: var(--surface) !important;
            border-top: 1px solid var(--border) !important;
            border-left: 1px solid var(--border) !important;
            border-right: 1px solid var(--border) !important;
            border-radius: 18px 18px 0 0 !important;
            box-shadow: var(--nav-shadow) !important;
            padding: 6px 6px calc(8px + env(safe-area-inset-bottom)) 6px !important;
            margin: 0 !important;
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: stretch !important;
            justify-content: space-between !important;
            gap: 2px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) > div[data-testid="column"] {{
            flex: 1 1 0% !important;
            min-width: 0 !important;
            width: auto !important;
            padding: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button {{
            border-radius: 12px !important;
            padding: 5px 2px !important;
            min-height: 52px !important;
            height: 100% !important;
            box-shadow: none !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="secondary"],
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-secondary"] {{
            background-color: transparent !important;
            border: none !important;
            border-top: 3px solid transparent !important;
            color: var(--muted) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="secondary"] p,
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-secondary"] p {{
            color: var(--muted) !important;
            font-size: 0.72rem !important;
            font-weight: 600 !important;
            line-height: 1.15 !important;
            white-space: nowrap !important;
            text-align: center !important;
            margin: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="primary"],
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-primary"] {{
            background-color: var(--purple-soft-bg) !important;
            border: none !important;
            border-top: 3px solid var(--nav-active-line) !important;
            color: var(--purple-soft-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="primary"] p,
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-primary"] p {{
            color: var(--purple-soft-text) !important;
            font-size: 0.72rem !important;
            font-weight: 800 !important;
            line-height: 1.15 !important;
            white-space: nowrap !important;
            text-align: center !important;
            margin: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button p::first-line {{
            font-size: 1.22rem !important;
            line-height: 1.32 !important;
        }}

        @media (max-width: 640px) {{
            .block-container {{
                padding-top: 2.8rem !important;
                padding-left: 0.75rem !important;
                padding-right: 0.75rem !important;
                padding-bottom: 6.5rem !important;
            }}
            .brand-bar {{
                font-size: 1.04rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) {{
                gap: 4px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button {{
                padding: 3px 3px !important;
                min-height: 33px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button p {{
                font-size: 0.69rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button {{
                min-height: 46px !important;
                height: 46px !important;
                padding: 4px 2px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button p {{
                font-size: 0.94rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-emp-stat-row-marker) button p::first-line {{
                font-size: 0.61rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) {{
                gap: 3px !important;
                margin-bottom: 3px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button {{
                min-height: 42px !important;
                height: 42px !important;
                padding: 2px 0px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button p {{
                font-size: 0.50rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-cal-row-marker) button p::first-line {{
                font-size: 0.82rem !important;
            }}
            .cv-cal-empty {{
                height: 42px;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) {{
                max-width: 100% !important;
                border-left: none !important;
                border-right: none !important;
                border-radius: 16px 16px 0 0 !important;
                padding: 5px 3px calc(8px + env(safe-area-inset-bottom)) 3px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button {{
                min-height: 50px !important;
                padding: 4px 1px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="secondary"] p,
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-secondary"] p,
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="primary"] p,
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-primary"] p {{
                font-size: 0.62rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button p::first-line {{
                font-size: 1.12rem !important;
            }}
        }}

        /* CARDS, BADGES E BOTÕES */
        .cv-card {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-booked {{
            background: var(--surface);
            border: 1px solid var(--purple-soft-border);
            border-left: 5px solid var(--purple);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-booked-red {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-left: 5px solid var(--red);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-pre {{
            background: var(--next-card-bg);
            border: 1.5px solid var(--next-card-border);
            border-left: 6px solid var(--next-card-border);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-closest {{
            background: var(--surface);
            border: 1.5px solid var(--green);
            border-left: 6px solid var(--green);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-late {{
            background: var(--late-card-bg);
            border: 1.5px solid var(--late-card-border);
            border-left: 6px solid var(--red);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-late-title {{
            font-weight: 800;
            font-size: 1.02rem;
            color: var(--late-card-text);
        }}
        .cv-card-late-sub {{
            color: var(--late-card-sub);
            font-size: 0.85rem;
            margin-top: 3px;
            font-weight: 500;
        }}
        .cv-badge-danger {{
            background: var(--red);
            color: #FFFFFF;
            font-weight: 800;
            font-size: 0.74rem;
            padding: 3px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-badge-site {{
            background: var(--purple);
            color: #FFFFFF;
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-slots-pills {{
            display: flex;
            flex-wrap: wrap;
            gap: 5px;
            margin-top: 6px;
        }}
        .cv-slot-pill-free {{
            background: var(--green-badge-bg);
            color: var(--green-badge-text);
            font-weight: 700;
            font-size: 0.76rem;
            padding: 3px 9px;
            border-radius: 8px;
            display: inline-block;
        }}
        .cv-route-item {{
            padding: 6px 0;
            border-bottom: 1px dashed var(--border);
            font-size: 0.85rem;
            color: var(--text);
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
        }}
        .cv-route-item:last-child {{
            border-bottom: none;
            padding-bottom: 0;
        }}
        .cv-dist-pill {{
            background: var(--purple-soft-bg);
            color: var(--purple-soft-text);
            border: 1px solid var(--purple-soft-border);
            font-weight: 700;
            font-size: 0.76rem;
            padding: 3px 9px;
            border-radius: 999px;
            white-space: nowrap;
            display: inline-block;
        }}
        .cv-dist-pill-closest {{
            background: var(--green-badge-bg);
            color: var(--green-badge-text);
            border: 1px solid var(--green-card-border);
            font-weight: 800;
            font-size: 0.76rem;
            padding: 3px 9px;
            border-radius: 999px;
            white-space: nowrap;
            display: inline-block;
        }}
        .cv-card-title {{
            font-weight: 800;
            font-size: 1.02rem;
            color: var(--text);
        }}
        .cv-card-sub {{
            color: var(--muted);
            font-size: 0.85rem;
            margin-top: 3px;
        }}
        .cv-card-green {{
            background: var(--green-card-bg);
            border: 1px solid var(--green-card-border);
            border-left: 5px solid var(--green);
            border-radius: 15px;
            padding: 14px 16px;
            margin-bottom: 6px;
        }}
        .cv-card-green-title {{
            font-weight: 800;
            font-size: 1.02rem;
            color: var(--green-card-text);
        }}
        .cv-card-green-sub {{
            color: var(--green-card-text);
            opacity: 0.9;
            font-size: 0.85rem;
            margin-top: 3px;
        }}
        .cv-card-links-row {{
            display: flex;
            gap: 8px;
            margin-top: 10px;
        }}
        .wa-btn-wide {{
            flex: 1;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
            background-color: #25D366;
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.85rem;
            padding: 8px 10px;
            border-radius: 10px;
            white-space: nowrap;
        }}
        .wa-btn-wide:hover {{
            background-color: #1EBE5D;
            color: #FFFFFF !important;
        }}
        .maps-btn-wide {{
            flex: 1;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
            background-color: var(--purple);
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.85rem;
            padding: 8px 10px;
            border-radius: 10px;
            white-space: nowrap;
        }}
        .maps-btn-wide:hover {{
            background-color: var(--purple-hover);
            color: #FFFFFF !important;
        }}
        .wa-btn {{
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 4px;
            background-color: #25D366;
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.78rem;
            padding: 6px 12px;
            border-radius: 999px;
            white-space: nowrap;
        }}
        .wa-btn:hover {{
            background-color: #1EBE5D;
            color: #FFFFFF !important;
        }}
        .cv-hero-purple {{
            background: linear-gradient(135deg, #3D1259 0%, #561D7A 55%, #6E2899 100%);
            color: #FFFFFF;
            border-radius: 18px;
            padding: 18px 20px;
            margin: 10px 0 14px 0;
            box-shadow: 0 8px 22px rgba(78, 26, 107, 0.30);
        }}
        .cv-hero-label {{
            font-size: 0.90rem;
            color: rgba(255, 255, 255, 0.92);
            margin-bottom: 2px;
        }}
        .cv-hero-value {{
            font-size: 2.1rem;
            font-weight: 800;
            letter-spacing: -0.5px;
            color: #FFFFFF;
            margin: 2px 0 4px 0;
        }}
        .cv-hero-sub {{
            font-size: 0.84rem;
            color: rgba(255, 255, 255, 0.86);
            margin-bottom: 12px;
        }}
        .cv-pill-row {{
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .cv-pill-light {{
            background: #F3E8FF;
            color: #4E1A6B;
            font-weight: 700;
            font-size: 0.8rem;
            padding: 4px 12px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-pill-green {{
            background: #28B85B;
            color: #FFFFFF;
            font-weight: 700;
            font-size: 0.8rem;
            padding: 4px 12px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-badge-purple {{
            background: var(--purple-soft-bg);
            color: var(--purple-soft-text);
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-badge-red {{
            background: var(--red-soft-bg);
            color: var(--red-soft-text);
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-badge-green {{
            background: var(--green-badge-bg);
            color: var(--green-badge-text);
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-badge-amber {{
            background: var(--amber-bg);
            color: var(--amber-text);
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-banner-import {{
            background: var(--purple-soft-bg);
            color: var(--purple-soft-text);
            border: 1px solid var(--purple-soft-border);
            border-radius: 10px;
            padding: 8px 12px;
            font-weight: 700;
            font-size: 0.88rem;
            margin-bottom: 8px;
        }}
        .cv-month-bar {{
            text-align: center;
            font-weight: 700;
            font-size: 1.05rem;
            padding: 7px 10px;
            background: var(--surface);
            color: var(--text);
            border: 1px solid var(--border);
            border-radius: 12px;
            box-shadow: var(--shadow);
        }}
        .login-box {{
            text-align: center;
            padding: 8px 0 12px 0;
        }}
        .login-icon {{
            width: 68px;
            height: 68px;
            background: var(--purple-soft-bg);
            border: 2px solid var(--purple-soft-border);
            border-radius: 18px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-size: 32px;
            margin-bottom: 10px;
        }}
        .login-title {{
            color: var(--purple-soft-text) !important;
            font-size: 1.65rem;
            font-weight: 800;
            margin: 0;
        }}
        .login-sub-title {{
            color: var(--text);
            font-size: 1.15rem;
            font-weight: 700;
            margin-top: 10px;
        }}
        .login-sub {{
            color: var(--muted);
            font-size: 0.9rem;
            margin-top: 2px;
        }}
        div.stButton > button[kind="primary"],
        div.stFormSubmitButton > button[kind="primary"],
        div.stDownloadButton > button[kind="primary"] {{
            background-color: var(--purple) !important;
            border: 1px solid var(--purple) !important;
            color: #FFFFFF !important;
            border-radius: 11px !important;
            font-weight: 700 !important;
            padding-left: 0.45rem !important;
            padding-right: 0.45rem !important;
        }}
        div.stButton > button[kind="primary"] p,
        div.stFormSubmitButton > button[kind="primary"] p,
        div.stDownloadButton > button[kind="primary"] p {{
            color: #FFFFFF !important;
            white-space: nowrap !important;
        }}
        div.stButton > button[kind="primary"]:hover,
        div.stFormSubmitButton > button[kind="primary"]:hover {{
            background-color: var(--purple-hover) !important;
            border-color: var(--purple-hover) !important;
        }}
        div.stButton > button[kind="secondary"],
        div.stFormSubmitButton > button[kind="secondary"],
        div.stDownloadButton > button[kind="secondary"] {{
            background-color: var(--sec-btn-bg) !important;
            border: 1px solid var(--sec-btn-border) !important;
            color: var(--sec-btn-text) !important;
            border-radius: 11px !important;
            font-weight: 600 !important;
            padding-left: 0.45rem !important;
            padding-right: 0.45rem !important;
        }}
        div.stButton > button[kind="secondary"] p,
        div.stFormSubmitButton > button[kind="secondary"] p,
        div.stDownloadButton > button[kind="secondary"] p {{
            color: var(--sec-btn-text) !important;
            white-space: nowrap !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-red) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-red) + div.element-container button {{
            background-color: var(--red) !important;
            border: 1px solid var(--red) !important;
            color: #FFFFFF !important;
            border-radius: 11px !important;
            font-weight: 700 !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-red) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-red) + div.element-container button p {{
            color: #FFFFFF !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-red) + div[data-testid="stElementContainer"] button:hover,
        div.element-container:has(.marker-red) + div.element-container button:hover {{
            background-color: var(--red-hover) !important;
            border-color: var(--red-hover) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-green) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-green) + div.element-container button {{
            background-color: var(--green) !important;
            border: 1px solid var(--green) !important;
            color: #FFFFFF !important;
            border-radius: 11px !important;
            font-weight: 700 !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-green) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-green) + div.element-container button p {{
            color: #FFFFFF !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-green) + div[data-testid="stElementContainer"] button:hover,
        div.element-container:has(.marker-green) + div.element-container button:hover {{
            background-color: var(--green-hover) !important;
            border-color: var(--green-hover) !important;
        }}
        .brand-bar {{
            font-weight: 800;
            font-size: 1.18rem;
            color: var(--purple-soft-text);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }}
        .cv-card-sep {{
            height: 8px;
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )


aplicar_tema(st.session_state.tema)


# =========================================================
# CONEXÃO SUPABASE E FUNÇÕES AUXILIARES
# =========================================================
@st.cache_resource
def get_supabase() -> Client:
    url = st.secrets.get("SUPABASE_URL", "").strip()
    key = st.secrets.get("SUPABASE_KEY", "").strip()
    if not url or not key:
        st.error("Configure SUPABASE_URL e SUPABASE_KEY nos Secrets do Streamlit.")
        st.stop()
    return create_client(url, key)


@st.cache_resource
def get_geo_store() -> dict:
    return {"geo": {}, "rota": {}}


supabase = get_supabase()
GEO_STORE = get_geo_store()


def fmt_moeda(valor: float) -> str:
    try:
        v = float(valor or 0)
    except (TypeError, ValueError):
        v = 0.0
    texto = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {texto}"


def fmt_km(km: float) -> str:
    return f"{km:.1f}".replace(".", ",") + " km"


def fmt_tempo(minutos: int) -> str:
    m = max(1, int(minutos or 1))
    if m >= 60:
        h, r = m // 60, m % 60
        return f"{h}h{r:02d}" if r else f"{h}h"
    return f"{m} min"


def fmt_data_br(data_str: str) -> str:
    if not data_str:
        return "-"
    try:
        return datetime.strptime(str(data_str)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return str(data_str)


def fmt_data_curta(data_str: str) -> str:
    if not data_str:
        return "-"
    try:
        return datetime.strptime(str(data_str)[:10], "%Y-%m-%d").strftime("%d/%m")
    except ValueError:
        return str(data_str)


def parse_data(data_str: str) -> date:
    try:
        return datetime.strptime(str(data_str)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return hoje_br()


def parse_hora(hora_str: str) -> time:
    try:
        partes = str(hora_str or "08:30").split(":")
        return time(int(partes[0]), int(partes[1]))
    except (ValueError, IndexError, TypeError):
        return time(8, 30)


def normalizar_hora(hora_str: str) -> str:
    return parse_hora(hora_str).strftime("%H:%M")


def hora_para_minutos(hora_str: str) -> int:
    h = parse_hora(hora_str)
    return h.hour * 60 + h.minute


def horarios_colidem(hora_a: str, hora_b: str, duracao_min: int = DURACAO_ATENDIMENTO_MIN) -> bool:
    """Verifica sobreposição de janelas de atendimento (padrão: 90 minutos)."""
    ini_a = hora_para_minutos(hora_a)
    ini_b = hora_para_minutos(hora_b)
    return ini_a < (ini_b + duracao_min) and ini_b < (ini_a + duracao_min)


def agendamento_ativo(ag: dict) -> bool:
    return ag.get("status") in STATUS_ATIVOS


# =========================================================
# FERIADOS E DATAS SEM ATENDIMENTO (COM CHAVE DE LIBERAÇÃO)
# =========================================================
@st.cache_data(ttl=120, show_spinner=False)
def carregar_feriados():
    try:
        return supabase.table("vistorias_feriados").select("*").execute().data or []
    except Exception:
        return []


def limpar_cache_feriados():
    carregar_feriados.clear()


def obter_feriado_data(data_obj: date, feriados: list = None):
    """Retorna o registro do feriado para uma data (priorizando data específica sobre recorrente)."""
    lista = feriados if feriados is not None else carregar_feriados()
    if not lista:
        return None
    data_iso = data_obj.isoformat()
    match_rec = None
    for f in lista:
        if not f.get("recorrente"):
            if str(f.get("data_especifica") or "")[:10] == data_iso:
                return f
        else:
            if int(f.get("mes") or 0) == data_obj.month and int(f.get("dia") or 0) == data_obj.day:
                match_rec = f
    return match_rec


def feriado_bloqueia_data(data_obj: date, feriados: list = None):
    """Retorna (True, feriado) se for feriado fechado; (False, feriado_ou_None) se estiver liberado ou não for feriado."""
    fer = obter_feriado_data(data_obj, feriados)
    if fer and not bool(fer.get("trabalhar")):
        return True, fer
    return False, fer


def proxima_ocorrencia_feriado(fer: dict, ref: date) -> date:
    """Calcula a próxima data a partir de ref para ordenar os feriados em ordem cronológica."""
    if fer.get("recorrente"):
        m = int(fer.get("mes") or 1)
        d = int(fer.get("dia") or 1)
        for ano_try in (ref.year, ref.year + 1):
            try:
                cand = date(ano_try, m, d)
            except ValueError:
                cand = date(ano_try, m, min(d, 28))
            if cand >= ref:
                return cand
        return date(ref.year + 1, m, min(d, 28))
    return parse_data(fer.get("data_especifica"))


def validar_horario_atendimento(data_obj: date, hora_hhmm: str, feriados: list = None):
    """Permite agendamentos de segunda a sábado (exceto feriados fechados), 07:00 às 16:00, com almoço 11:30–13:00."""
    if data_obj.weekday() == 6:
        return False, "⛔ Domingos bloqueados: os atendimentos funcionam de segunda a sábado, das 07:00 às 17:30 (último início às 16:00)."
    bloq_fer, fer = feriado_bloqueia_data(data_obj, feriados)
    if bloq_fer:
        return (
            False,
            f"⛔ Feriado sem atendimento ({fer.get('descricao', 'Feriado')}). "
            "Se quiser trabalhar nesta data, ative 'Trabalhar neste feriado' na gaveta de Feriados.",
        )
    h = parse_hora(hora_hhmm)
    if time(11, 30) <= h < time(13, 0):
        return False, "⛔ Intervalo de almoço (11:30 às 13:00): agende pela manhã (07:00, 08:30 ou 10:00) ou à tarde (13:00, 14:30 ou 16:00)."
    if h < time(7, 0) or h > time(16, 0):
        return False, "⛔ Horário fora do expediente: agende entre 07:00 e 16:00 (término às 17:30, de segunda a sábado)."
    return True, ""


def proximo_dia_util_atendimento(data_obj: date, feriados: list = None) -> date:
    """Se a data cair no domingo ou em feriado fechado, avança para o próximo dia com expediente."""
    lista_fer = feriados if feriados is not None else carregar_feriados()
    d = data_obj
    for _ in range(15):
        if d.weekday() != 6 and not feriado_bloqueia_data(d, lista_fer)[0]:
            return d
        d += timedelta(days=1)
    return d


def obter_horarios_status(todos_agendamentos: list, data_iso: str, ignorar_id=None, feriados: list = None):
    ocupados = sorted(
        {
            normalizar_hora(a.get("hora_agendamento"))
            for a in todos_agendamentos
            if str(a.get("data_agendamento", ""))[:10] == data_iso
            and a.get("status") != "Frustrada"
            and (ignorar_id is None or a.get("id") != ignorar_id)
        }
    )
    dt_obj = parse_data(data_iso)
    if dt_obj.weekday() == 6 or feriado_bloqueia_data(dt_obj, feriados)[0]:
        return ocupados, []
    disponiveis = [
        h for h in HORARIOS_PADRAO
        if not any(horarios_colidem(h, h_oc) for h_oc in ocupados)
    ]
    return ocupados, disponiveis


def agendamento_esta_atrasado(ag: dict) -> bool:
    if not agendamento_ativo(ag):
        return False
    dt_d = parse_data(ag.get("data_agendamento"))
    dt_h = parse_hora(ag.get("hora_agendamento"))
    return agora_br() > datetime(dt_d.year, dt_d.month, dt_d.day, dt_h.hour, dt_h.minute, tzinfo=FUSO_BR)


def opcoes_por_categoria(categoria: str) -> list:
    return TIPOS_RASTREAMENTO_OPCOES if categoria == "Rastreamento" else TIPOS_VISTORIA_OPCOES


def parse_tipos_empresa(texto: str, categoria: str = "Vistoria") -> list:
    validas = opcoes_por_categoria(categoria)
    if not texto:
        return [validas[0]]
    partes = [p.strip() for p in str(texto).split(",") if p.strip() in validas]
    return partes if partes else [validas[0]]


def extrair_servico_os(texto: str, categoria: str = "Vistoria") -> str:
    validas = opcoes_por_categoria(categoria)
    t = str(texto or "")
    for op in validas:
        if op.lower() in t.lower():
            return op
    return validas[0]


def normalizar_busca(texto: str) -> str:
    """Remove acentos e deixa minúsculo para busca inteligente."""
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", t).strip().lower()


def corresponde_busca(reg: dict, termo: str) -> bool:
    """Retorna True se todas as partes digitadas aparecerem em veículo, placa, cliente, empresa, OS, telefone ou endereço."""
    t_norm = normalizar_busca(termo)
    if not t_norm:
        return True
    placa_raw = str(reg.get("placa") or "")
    placa_limpa = re.sub(r"[^a-z0-9]", "", placa_raw.lower())
    campos = [
        str(reg.get("id") or ""),
        f"#{reg.get('id') or ''}",
        str(reg.get("veiculo") or ""),
        placa_raw,
        placa_limpa,
        str(reg.get("cliente_nome") or ""),
        str(reg.get("cliente_whatsapp") or ""),
        str(reg.get("empresa_nome") or ""),
        str(reg.get("tipo_vistoria") or ""),
        str(reg.get("tipo_servico") or ""),
        str(reg.get("endereco") or ""),
        fmt_data_br(reg.get("data_vistoria") or reg.get("data_agendamento") or ""),
    ]
    base = normalizar_busca(" ".join(campos))
    return all(parte in base for parte in t_norm.split())


def descrever_servico_whatsapp(categoria_emp: str, tipo_serv_ag: str) -> str:
    t = str(tipo_serv_ag or "").strip().lower()
    if "instala" in t:
        return "de instalação"
    if "retirad" in t:
        return "de retirada"
    if "manuten" in t:
        return "de manutenção"
    if categoria_emp == "Rastreamento":
        return "de rastreamento"
    return "de vistoria"


def eh_servico_vistoria(reg: dict, mapa_empresas: dict) -> bool:
    """Identifica se o atendimento/OS é de vistoria (diferencia Vistoria x Rastreamento)."""
    tipo = str(reg.get("tipo_vistoria") or reg.get("tipo_servico") or "").lower()
    if any(p in tipo for p in ("instala", "retirad", "manuten")):
        return False
    emp_nome = str(reg.get("empresa_nome") or "")
    emp_info = mapa_empresas.get(emp_nome, {})
    if emp_info.get("categoria_servico") == "Rastreamento":
        return False
    if "ad rastreamento" in emp_nome.lower():
        return False
    return True


def mensagem_a_caminho_whatsapp(
    nome_cli: str,
    categoria_emp: str,
    tipo_serv_ag: str,
    veiculo: str,
    placa: str,
) -> str:
    nome_limpo = str(nome_cli or "").strip()
    saudacao = f"Olá {nome_limpo}, tudo bem?" if nome_limpo else "Olá, tudo bem?"
    desc_servico = descrever_servico_whatsapp(categoria_emp, tipo_serv_ag)
    veic_txt = str(veiculo or "seu veículo").strip()
    placa_txt = str(placa or "").strip().upper()
    parte_placa = f" (Placa {placa_txt})" if placa_txt else ""
    return (
        f"{saudacao} O técnico já está a caminho para realizar o seu atendimento "
        f"{desc_servico} do veículo {veic_txt}{parte_placa}. Previsão de chegada em breve!"
    )


def mensagem_pre_agendamento_whatsapp(
    nome_cli: str,
    veiculo: str,
    placa: str,
    data_iso: str,
    hora_hhmm: str,
    obs: str = "",
) -> str:
    nome_limpo = str(nome_cli or "").strip()
    saudacao = f"Olá {nome_limpo}, tudo bem?" if nome_limpo else "Olá, tudo bem?"
    veic_txt = str(veiculo or "seu veículo").strip()
    placa_txt = str(placa or "").strip().upper()
    parte_placa = f" (Placa {placa_txt})" if placa_txt else ""
    detalhe_plano = f"\n{obs.strip()}" if (obs or "").strip() else ""
    return (
        f"{saudacao} Recebemos o seu pré-agendamento de instalação pelo site da AD Rastreamento Veicular "
        f"para o veículo {veic_txt}{parte_placa} no dia {fmt_data_br(data_iso)} às {hora_hhmm}.{detalhe_plano}\n\n"
        "O seu horário já está pré-reservado! Para gerarmos o contrato digital e confirmarmos definitivamente "
        "a instalação, por favor nos envie por aqui:\n"
        "• Documento com foto (CNH ou RG)\n"
        "• Documento do veículo\n"
        "• E-mail válido e contato de emergência"
    )


def mensagem_reagendamento_whatsapp(
    nome_cli: str,
    categoria_emp: str,
    tipo_serv_ag: str,
    veiculo: str,
    placa: str,
    data_iso: str,
    hora_hhmm: str,
) -> str:
    nome_limpo = str(nome_cli or "").strip()
    saudacao = f"Olá {nome_limpo}, tudo bem?" if nome_limpo else "Olá, tudo bem?"
    desc_servico = descrever_servico_whatsapp(categoria_emp, tipo_serv_ag)
    veic_txt = str(veiculo or "seu veículo").strip()
    placa_txt = str(placa or "").strip().upper()
    parte_placa = f" (Placa {placa_txt})" if placa_txt else ""
    return (
        f"{saudacao} Verifiquei aqui que o seu atendimento {desc_servico} do veículo "
        f"{veic_txt}{parte_placa} foi reagendado para o dia {fmt_data_br(data_iso)} às {hora_hhmm}.\n\n"
        "Está tudo certo, podemos confirmar?"
    )


def mensagem_cancelamento_whatsapp(
    nome_cli: str,
    categoria_emp: str,
    tipo_serv_ag: str,
    veiculo: str,
    placa: str,
    data_iso: str,
    hora_hhmm: str,
) -> str:
    nome_limpo = str(nome_cli or "").strip()
    saudacao = f"Olá {nome_limpo}, tudo bem?" if nome_limpo else "Olá, tudo bem?"
    desc_servico = descrever_servico_whatsapp(categoria_emp, tipo_serv_ag)
    veic_txt = str(veiculo or "seu veículo").strip()
    placa_txt = str(placa or "").strip().upper()
    parte_placa = f" (Placa {placa_txt})" if placa_txt else ""
    return (
        f"{saudacao} Verifiquei aqui que o seu agendamento {desc_servico} do veículo "
        f"{veic_txt}{parte_placa} do dia {fmt_data_br(data_iso)} às {hora_hhmm} foi cancelado.\n\n"
        "Está tudo certo com o cancelamento? Se quiser, já podemos reagendar para outro dia ou você prefere confirmar o cancelamento?"
    )


def mensagem_oferta_rastreador(nome_cli: str, veiculo: str, placa: str, data_iso: str) -> str:
    nome_limpo = str(nome_cli or "").strip()
    saudacao = f"Olá {nome_limpo}, tudo bem?" if nome_limpo else "Olá, tudo bem?"
    veic_txt = str(veiculo or "seu veículo").strip()
    placa_txt = str(placa or "").strip().upper()
    parte_placa = f" (Placa {placa_txt})" if placa_txt else ""
    data_txt = fmt_data_br(data_iso)
    return (
        f"{saudacao} Aqui é David Allan, o vistoriador que realizou a vistoria do seu veículo "
        f"{veic_txt}{parte_placa} no dia {data_txt}.\n\n"
        "Além das vistorias, eu tenho uma empresa própria de rastreamento, a AD Rastreamento Veicular. "
        "Como você já protegeu o seu veículo com o seguro, que tal agregar o rastreador para deixar a "
        "segurança mais completa? Ele permite acompanhar a localização em tempo real pelo celular, "
        "trazendo muito mais tranquilidade no dia a dia e agilidade em caso de imprevistos.\n\n"
        "Por ser cliente do nosso parceiro, estamos com uma condição especial para você: apenas R$ 40,00 "
        "mensais, com a primeira mensalidade só daqui a 30 dias.\n\n"
        "Se tiver interesse, é só responder por aqui que já agendamos a instalação!"
    )


def mapear_whatsapps_agendamentos(todos_ags: list):
    por_id = {}
    por_placa = {}
    for ag in todos_ags:
        wa = (ag.get("cliente_whatsapp") or "").strip()
        if not wa:
            continue
        if ag.get("id") is not None:
            por_id[ag["id"]] = wa
        placa_k = re.sub(r"[^A-Z0-9]", "", str(ag.get("placa") or "").upper())
        if placa_k:
            por_placa[placa_k] = wa
    return por_id, por_placa


def buscar_whatsapp_os(v: dict, mapa_wa_id: dict, mapa_wa_placa: dict) -> str:
    ag_id = v.get("agendamento_id")
    if ag_id and ag_id in mapa_wa_id:
        return mapa_wa_id[ag_id]
    placa_k = re.sub(r"[^A-Z0-9]", "", str(v.get("placa") or "").upper())
    return mapa_wa_placa.get(placa_k, "")


def link_whatsapp(telefone: str, mensagem: str = "") -> str:
    digitos = re.sub(r"\D", "", str(telefone or ""))
    if not digitos:
        return ""
    if len(digitos) in (10, 11):
        digitos = "55" + digitos
    return f"https://wa.me/{digitos}?text={quote(mensagem)}" if mensagem else f"https://wa.me/{digitos}"


def link_whatsapp_com_fallback(telefone: str, mensagem: str) -> str:
    url = link_whatsapp(telefone, mensagem)
    return url if url else f"https://wa.me/?text={quote(mensagem)}"


def link_rota_maps(destino: str) -> str:
    dest = str(destino or "").strip()
    if not dest:
        return ""
    return f"https://www.google.com/maps/dir/?api=1&destination={quote(dest)}&travelmode=driving"


def comprimir_imagem_para_base64(arquivo_upload) -> str:
    img = Image.open(arquivo_upload)
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    img.thumbnail((900, 900))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def comprimir_logo_para_base64(arquivo_upload) -> str:
    """Reduz a logo para um ícone bem leve (96x96 PNG) mantendo fundo transparente."""
    img = Image.open(arquivo_upload).convert("RGBA")
    resample = getattr(Image, "Resampling", Image).LANCZOS
    img.thumbnail((96, 96), resample)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def html_badge_empresa(emp_nome: str, mapa_empresas: dict, badge_cls: str) -> str:
    """Renderiza a pílula da empresa com o símbolo pequeno ao lado do nome (se cadastrado)."""
    logo_b64 = ((mapa_empresas.get(emp_nome) or {}).get("logo_base64") or "").strip()
    if logo_b64:
        return (
            f'<span class="{badge_cls} cv-badge-emp">'
            f'<img class="cv-logo-pill" src="data:image/png;base64,{logo_b64}" alt="" />'
            f'{esc(emp_nome)}</span>'
        )
    return f'<span class="{badge_cls}">{esc(emp_nome)}</span>'


def html_titulo_empresa(emp_nome: str, mapa_empresas: dict, titulo_cls: str = "cv-card-title") -> str:
    """Renderiza o título da empresa (Empresas/Financeiro) com a logo circular pequena."""
    logo_b64 = ((mapa_empresas.get(emp_nome) or {}).get("logo_base64") or "").strip()
    if logo_b64:
        return (
            f'<span class="cv-logo-title-wrap {titulo_cls}">'
            f'<img class="cv-logo-title" src="data:image/png;base64,{logo_b64}" alt="" />'
            f'{esc(emp_nome)}</span>'
        )
    return f'<span class="{titulo_cls}">🏢 {esc(emp_nome)}</span>'


def html_empresa_inline(emp_nome: str, mapa_empresas: dict) -> str:
    """Renderiza o símbolo pequenininho antes do nome da empresa nas linhas de OS concluída/PDF."""
    logo_b64 = ((mapa_empresas.get(emp_nome) or {}).get("logo_base64") or "").strip()
    if logo_b64:
        return f'<img class="cv-logo-inline" src="data:image/png;base64,{logo_b64}" alt="" />{esc(emp_nome)}'
    return f'🏢 {esc(emp_nome)}'


def base64_para_bytes(b64_str: str) -> bytes:
    return base64.b64decode(b64_str)


def limpar_latin1(texto: str) -> str:
    return str(texto or "").encode("latin-1", "replace").decode("latin-1")


def mostrar_aviso_pendente():
    if st.session_state.aviso_sucesso:
        st.success(st.session_state.aviso_sucesso)
        st.session_state.aviso_sucesso = None
    if st.session_state.get("aviso_alerta"):
        st.warning(st.session_state.aviso_alerta)
        st.session_state.aviso_alerta = None
    acao_wa = st.session_state.get("aviso_wa_acao")
    if acao_wa:
        card_cls = "cv-card-late" if acao_wa.get("tipo") == "cancelamento" else "cv-card-green"
        title_cls = "cv-card-late-title" if acao_wa.get("tipo") == "cancelamento" else "cv-card-green-title"
        sub_cls = "cv-card-late-sub" if acao_wa.get("tipo") == "cancelamento" else "cv-card-green-sub"
        render_html(
            f"""
            <div class="{card_cls}">
                <div class="{title_cls}">{esc(acao_wa.get('titulo', 'Enviar aviso ao cliente'))}</div>
                <div class="{sub_cls}">{esc(acao_wa.get('subtitulo', ''))}</div>
                <div class="cv-card-links-row">
                    <a class="wa-btn-wide" href="{acao_wa.get('url', '')}" target="_blank">{esc(acao_wa.get('rotulo', '💬 Enviar no WhatsApp'))}</a>
                </div>
            </div>
            """
        )
        st.session_state.aviso_wa_acao = None


# =========================================================
# INTEGRAÇÃO GOOGLE AGENDA (ALARMES 12H, 2H E 30M ANTES)
# =========================================================
def get_gcal_calendar_id() -> str:
    return str(st.secrets.get("CALENDAR_ID", "ad.rastreamentos@gmail.com")).strip()


@st.cache_resource
def get_gcal_service():
    """Inicializa a API do Google Calendar usando os Secrets do Streamlit."""
    if not GCAL_LIBS_OK:
        return None
    raw = st.secrets.get("GOOGLE_CREDENTIALS_JSON")
    if not raw:
        return None
    try:
        info = json.loads(raw) if isinstance(raw, str) else dict(raw)
        creds = service_account.Credentials.from_service_account_info(info, scopes=GCAL_ESCOPOS)
        return build("calendar", "v3", credentials=creds, cache_discovery=False)
    except Exception:
        return None


def _gcal_reminders_payload() -> dict:
    return {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": m} for m in GCAL_ALARMES_MINUTOS],
    }


def _gcal_montar_corpo_evento(ag: dict, mapa_empresas: dict = None, concluida: bool = False) -> dict:
    dt_d = parse_data(ag.get("data_agendamento"))
    dt_h = parse_hora(ag.get("hora_agendamento"))
    dt_ini = datetime(dt_d.year, dt_d.month, dt_d.day, dt_h.hour, dt_h.minute, tzinfo=FUSO_BR)
    dt_fim = dt_ini + timedelta(minutes=DURACAO_ATENDIMENTO_MIN)

    emp = (ag.get("empresa_nome") or "").strip()
    serv = (ag.get("tipo_servico") or "Vistoria").strip()
    cli = (ag.get("cliente_nome") or "").strip()
    wa = (ag.get("cliente_whatsapp") or "").strip()
    veic = (ag.get("veiculo") or "").strip()
    placa = (ag.get("placa") or "").strip().upper()
    end = (ag.get("endereco") or "").strip()
    obs = (ag.get("observacao") or "").strip()

    prefixo = "✅ [CONCLUÍDA] " if concluida else ""
    detalhe_veic = f"{veic} ({placa})" if (veic and placa) else (veic or placa or cli)
    titulo = f"{prefixo}[{serv.upper()}] {emp} - {detalhe_veic}" if emp else f"{prefixo}[{serv.upper()}] {detalhe_veic}"

    linhas_desc = [
        f"Serviço: {serv}",
        f"Empresa: {emp or '-'}",
        f"Cliente: {cli or '-'}",
        f"WhatsApp: {wa or '-'}",
        f"Veículo: {veic or '-'} | Placa: {placa or '-'}",
    ]
    if obs:
        linhas_desc.append(f"Observação: {obs}")
    linhas_desc.append("Sincronizado via App Controle de Vistorias")

    cat_emp = ((mapa_empresas or {}).get(emp) or {}).get("categoria_servico") or "Vistoria"
    if concluida:
        cor_id = "10"  # Verde
    elif cat_emp == "Rastreamento" or any(p in serv.lower() for p in ("instala", "manuten", "retirad")):
        cor_id = "11"  # Vermelho
    else:
        cor_id = "3"   # Roxo

    return {
        "summary": titulo,
        "location": end,
        "description": "\n".join(linhas_desc),
        "start": {"dateTime": dt_ini.isoformat(), "timeZone": GCAL_TIMEZONE},
        "end": {"dateTime": dt_fim.isoformat(), "timeZone": GCAL_TIMEZONE},
        "colorId": cor_id,
        "reminders": _gcal_reminders_payload(),
    }


def gcal_aplicar_lembretes(event_id: str):
    """Aplica os 3 alarmes (12h, 2h e 30m) em eventos criados fora do app (ex.: IA WhatsApp)."""
    if not event_id:
        return
    service = get_gcal_service()
    if not service:
        return
    try:
        service.events().patch(
            calendarId=get_gcal_calendar_id(),
            eventId=event_id,
            body={"reminders": _gcal_reminders_payload()},
        ).execute()
    except Exception:
        pass


def gcal_criar_evento(ag: dict, mapa_empresas: dict = None):
    service = get_gcal_service()
    if not service:
        return None, "Google Agenda não configurado."
    try:
        body = _gcal_montar_corpo_evento(ag, mapa_empresas=mapa_empresas, concluida=False)
        criado = service.events().insert(calendarId=get_gcal_calendar_id(), body=body).execute()
        return criado.get("id"), None
    except Exception as e:
        return None, str(e)


def gcal_atualizar_evento(event_id: str, ag: dict, mapa_empresas: dict = None, concluida: bool = False):
    service = get_gcal_service()
    if not service:
        return event_id, "Google Agenda não configurado."
    cal_id = get_gcal_calendar_id()
    body = _gcal_montar_corpo_evento(ag, mapa_empresas=mapa_empresas, concluida=concluida)
    if event_id:
        try:
            atualizado = service.events().update(calendarId=cal_id, eventId=event_id, body=body).execute()
            return atualizado.get("id", event_id), None
        except Exception:
            pass
    try:
        criado = service.events().insert(calendarId=cal_id, body=body).execute()
        return criado.get("id"), None
    except Exception as e:
        return event_id, str(e)


def gcal_excluir_evento(event_id: str):
    if not event_id:
        return True
    service = get_gcal_service()
    if not service:
        return False
    try:
        service.events().delete(calendarId=get_gcal_calendar_id(), eventId=event_id).execute()
        return True
    except Exception:
        return False


def _limpar_telefone_google(texto: str) -> str:
    digitos = re.sub(r"\D", "", str(texto or ""))
    if not digitos:
        return ""
    if digitos.startswith("55") and len(digitos) in (12, 13):
        digitos = digitos[2:]
    return digitos


def _extrair_campo_rotulado(texto: str, rotulos: list) -> str:
    if not texto:
        return ""
    alvos = "|".join(re.escape(r) for r in rotulos)
    proximos = (
        r"(?=\s*\||\r?\n|\s+(?:Servi[çc]o|Tipo(?:\s+de\s+Servi[çc]o)?|Empresa|Cliente|Nome|"
        r"WhatsApp|Telefone|Ve[íi]culo|Placa|Endere[çc]o|Obs(?:erva[çc][ãa]o)?)\s*:|$)"
    )
    m = re.search(rf"(?:^|[\|\n\s\-])(?:{alvos})\s*:\s*(.+?){proximos}", texto, flags=re.IGNORECASE)
    return m.group(1).strip(" |-;,") if m else ""


def _encontrar_empresa_ad(mapa_empresas: dict = None) -> str:
    for nome_emp in (mapa_empresas or {}).keys():
        if "ad rastreamento" in nome_emp.lower():
            return nome_emp
    return "AD Rastreamento Veicular"


def _parse_evento_google(ev: dict, mapa_empresas: dict = None) -> dict:
    """Separa os campos de eventos do Google Agenda e da IA do WhatsApp Business."""
    titulo_ev = (ev.get("summary") or "").strip()
    desc_raw = (ev.get("description") or "").strip()
    loc_ev = (ev.get("location") or "").strip()
    desc_low = desc_raw.lower()
    eh_wa_ai = ("booking notes:" in desc_low) or ("customer phone:" in desc_low)

    wa_cli = ""
    for padrao_wa in (
        r"Chat\s+with\s+customer:\s*https?://wa\.me/(\d+)",
        r"Customer\s+phone:\s*([+\d\s\-()]+)",
        r"(?:WhatsApp|Telefone)\s*:\s*([+\d\s\-()]+)",
    ):
        m_wa = re.search(padrao_wa, desc_raw, flags=re.IGNORECASE)
        if m_wa:
            wa_cli = _limpar_telefone_google(m_wa.group(1))
            if wa_cli:
                break

    m_notes = re.search(r"Booking\s+notes:\s*(.+)", desc_raw, flags=re.IGNORECASE | re.DOTALL)
    texto_util = m_notes.group(1).strip() if m_notes else desc_raw

    serv_rot = _extrair_campo_rotulado(texto_util, ["Serviço", "Servico", "Tipo de Serviço", "Tipo"])
    emp_rot = _extrair_campo_rotulado(texto_util, ["Empresa"])
    cli_rot = _extrair_campo_rotulado(texto_util, ["Cliente", "Nome"])
    veic_rot = _extrair_campo_rotulado(texto_util, ["Veículo", "Veiculo"])
    placa_rot = _extrair_campo_rotulado(texto_util, ["Placa"])
    end_rot = _extrair_campo_rotulado(texto_util, ["Endereço", "Endereco", "Local"])
    obs_rot = _extrair_campo_rotulado(texto_util, ["Observação", "Observacao", "Obs"])

    base_deteccao = f"{titulo_ev} {serv_rot} {texto_util}".lower()

    serv_final = ""
    for op in TIPOS_RASTREAMENTO_OPCOES + TIPOS_VISTORIA_OPCOES:
        if op.lower() in (serv_rot or "").lower():
            serv_final = op
            break
    if not serv_final:
        if "instala" in base_deteccao:
            serv_final = "Instalação"
        elif "manuten" in base_deteccao:
            serv_final = "Manutenção"
        elif "retirad" in base_deteccao:
            serv_final = "Retirada"
        else:
            for op in TIPOS_VISTORIA_OPCOES:
                if op.lower() in base_deteccao:
                    serv_final = op
                    break
    if not serv_final:
        serv_final = "Instalação" if (eh_wa_ai or "rastrea" in base_deteccao) else "Cautelar"

    emp_final = ""
    if emp_rot:
        for nome_emp in (mapa_empresas or {}).keys():
            if emp_rot.lower() in nome_emp.lower() or nome_emp.lower() in emp_rot.lower():
                emp_final = nome_emp
                break
        if not emp_final:
            emp_final = emp_rot
    if not emp_final:
        for nome_emp in (mapa_empresas or {}).keys():
            if nome_emp and nome_emp.lower() in base_deteccao:
                emp_final = nome_emp
                break
    if not emp_final:
        if eh_wa_ai or serv_final in TIPOS_RASTREAMENTO_OPCOES or "rastrea" in base_deteccao:
            emp_final = _encontrar_empresa_ad(mapa_empresas)
        else:
            emp_final = "Google Agenda"

    placa_final = re.sub(r"[^A-Z0-9]", "", (placa_rot or "").upper())
    if not placa_final:
        m_pl = re.search(r"\b([A-Z]{3}-?\d[A-Z0-9]\d{2})\b", f"{titulo_ev} {texto_util}".upper())
        if m_pl:
            placa_final = m_pl.group(1).replace("-", "")

    veic_final = veic_rot
    end_final = end_rot or loc_ev
    if (not veic_final or not end_final) and " - " in texto_util:
        partes_traco = [p.strip() for p in texto_util.split(" - ") if p.strip()]
        partes_livres = [
            p for p in partes_traco
            if ":" not in p
            and not any(k in p.lower() for k in ("instala", "manuten", "retirad", "rastrea", "vistoria"))
        ]
        if not veic_final and partes_livres:
            veic_final = partes_livres.pop(0)
        if not end_final and partes_livres:
            end_final = " - ".join(partes_livres)

    if not veic_final:
        veic_final = titulo_ev if (titulo_ev and titulo_ev.lower() != "agenda") else "Veículo a confirmar"

    cli_final = cli_rot or ("" if titulo_ev.lower() == "agenda" else titulo_ev)

    if obs_rot:
        obs_final = obs_rot[:300]
    elif eh_wa_ai:
        obs_final = "" if (veic_rot or end_rot or cli_rot) else texto_util[:300]
    else:
        obs_final = texto_util[:300] if texto_util != titulo_ev else ""

    return {
        "empresa_nome": emp_final,
        "tipo_servico": serv_final,
        "cliente_nome": cli_final,
        "cliente_whatsapp": wa_cli,
        "endereco": end_final,
        "veiculo": veic_final,
        "placa": placa_final,
        "observacao": obs_final,
    }


def sincronizar_google_agenda(mapa_empresas: dict = None):
    """Sincroniza eventos nos dois sentidos entre Google Agenda e Supabase (com checagem de 90 min)."""
    service = get_gcal_service()
    if not service:
        return False, "Google Agenda não conectado (verifique Secrets e requirements.txt)."

    cal_id = get_gcal_calendar_id()
    agora = agora_br()
    time_min = (agora - timedelta(days=7)).isoformat()
    time_max = (agora + timedelta(days=90)).isoformat()

    try:
        resp = (
            service.events()
            .list(
                calendarId=cal_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                showDeleted=True,
                maxResults=250,
            )
            .execute()
        )
    except Exception as e:
        return False, f"Erro ao consultar Google Agenda: {e}"

    try:
        todos_ags = supabase.table("agendamentos").select("*").execute().data or []
    except Exception as e:
        return False, f"Erro ao ler agendamentos: {e}"

    por_google_id = {a["google_event_id"]: a for a in todos_ags if a.get("google_event_id")}
    ocupados_por_dia = {}
    for a in todos_ags:
        if a.get("status") != "Frustrada":
            d_iso = str(a.get("data_agendamento", ""))[:10]
            ocupados_por_dia.setdefault(d_iso, []).append(normalizar_hora(a.get("hora_agendamento")))

    importados = 0
    atualizados = 0
    enviados = 0

    for ev in resp.get("items", []):
        ev_id = ev.get("id")
        if not ev_id:
            continue
        st_ev = ev.get("status", "confirmed")

        if st_ev == "cancelled":
            reg = por_google_id.get(ev_id)
            if reg and agendamento_ativo(reg):
                try:
                    supabase.table("agendamentos").update(
                        {
                            "status": "Frustrada",
                            "observacao": "Cancelado/removido diretamente no Google Agenda",
                            "google_event_id": None,
                        }
                    ).eq("id", reg["id"]).execute()
                    atualizados += 1
                except Exception:
                    pass
            continue

        start_info = ev.get("start") or {}
        if "dateTime" not in start_info:
            continue

        try:
            dt_ini = datetime.fromisoformat(start_info["dateTime"].replace("Z", "+00:00")).astimezone(FUSO_BR)
        except Exception:
            continue

        data_iso = dt_ini.date().isoformat()
        hora_hhmm = dt_ini.strftime("%H:%M")

        if ev_id in por_google_id:
            reg = por_google_id[ev_id]
            if agendamento_ativo(reg):
                upd = {}
                if (
                    str(reg.get("data_agendamento", ""))[:10] != data_iso
                    or normalizar_hora(reg.get("hora_agendamento")) != hora_hhmm
                ):
                    upd["data_agendamento"] = data_iso
                    upd["hora_agendamento"] = hora_hhmm

                if reg.get("origem") == "Google Agenda" and (
                    reg.get("veiculo") == "Evento Google Agenda"
                    or "Business phone:" in str(reg.get("observacao") or "")
                ):
                    upd.update(_parse_evento_google(ev, mapa_empresas=mapa_empresas))

                if upd:
                    try:
                        supabase.table("agendamentos").update(upd).eq("id", reg["id"]).execute()
                        atualizados += 1
                    except Exception:
                        pass

                # Garante que eventos futuros no Google Agenda já tenham os 3 alarmes (12h, 2h, 30m)
                if dt_ini > agora:
                    rem_atual = (ev.get("reminders") or {}).get("overrides") or []
                    mins_atuais = {int(r.get("minutes", -1)) for r in rem_atual if r.get("method") == "popup"}
                    if not set(GCAL_ALARMES_MINUTOS).issubset(mins_atuais):
                        gcal_aplicar_lembretes(ev_id)
        else:
            if any(horarios_colidem(hora_hhmm, h_oc) for h_oc in ocupados_por_dia.get(data_iso, [])):
                continue
            dados_ev = _parse_evento_google(ev, mapa_empresas=mapa_empresas)
            try:
                supabase.table("agendamentos").insert(
                    {
                        "empresa_id": None,
                        "empresa_nome": dados_ev["empresa_nome"],
                        "tipo_servico": dados_ev["tipo_servico"],
                        "cliente_nome": dados_ev["cliente_nome"],
                        "cliente_whatsapp": dados_ev["cliente_whatsapp"],
                        "endereco": dados_ev["endereco"],
                        "veiculo": dados_ev["veiculo"],
                        "placa": dados_ev["placa"],
                        "data_agendamento": data_iso,
                        "hora_agendamento": hora_hhmm,
                        "status": "Agendada",
                        "observacao": dados_ev["observacao"],
                        "google_event_id": ev_id,
                        "origem": "Google Agenda",
                    }
                ).execute()
                if dt_ini > agora:
                    gcal_aplicar_lembretes(ev_id)
                ocupados_por_dia.setdefault(data_iso, []).append(hora_hhmm)
                importados += 1
            except Exception:
                pass

    hoje_iso = hoje_br().isoformat()
    for ag in todos_ags:
        # Envia apenas agendamentos confirmados ("Agendada") — Pré-agendadas só sobem ao confirmar contrato
        if (
            ag.get("status") == "Agendada"
            and not ag.get("google_event_id")
            and str(ag.get("data_agendamento", ""))[:10] >= hoje_iso
        ):
            ev_id_novo, _ = gcal_criar_evento(ag, mapa_empresas=mapa_empresas)
            if ev_id_novo:
                try:
                    supabase.table("agendamentos").update(
                        {"google_event_id": ev_id_novo, "origem": ag.get("origem") or "App"}
                    ).eq("id", ag["id"]).execute()
                    enviados += 1
                except Exception:
                    pass

    if importados or atualizados or enviados:
        limpar_cache_agendamentos()

    return True, f"Sincronizado com Google Agenda ({importados} importado(s), {atualizados} atualizado(s), {enviados} enviado(s))."


# =========================================================
# GEOLOCALIZAÇÃO ULTRA-RÁPIDA, PARALELA E COM CACHE
# =========================================================
def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _normalizar_endereco_br(texto: str) -> str:
    t = str(texto or "").strip()
    t = re.sub(r"\b[Rr]\.\s*", "Rua ", t)
    t = re.sub(r"\b[Aa][Vv]\.\s*", "Avenida ", t)
    t = re.sub(r"\b[Tt][Vv]\.\s*", "Travessa ", t)
    t = re.sub(r"\b[Pp][çc]\.\s*", "Praça ", t)
    return re.sub(r"\s+", " ", t).strip()


def _extrair_contexto_cidade(endereco_base: str) -> str:
    partes = [p.strip() for p in str(endereco_base or "").split(",") if p.strip()]
    return ", ".join(partes[-2:]) if len(partes) >= 2 else ""


def _resolver_cep_viacep(texto: str) -> str:
    m = re.search(r"\b(\d{5})-?(\d{3})\b", str(texto or ""))
    if not m:
        return ""
    cep = m.group(1) + m.group(2)
    try:
        req = urllib.request.Request(
            f"https://viacep.com.br/ws/{cep}/json/",
            headers={"User-Agent": "ControleDeVistoriasAD/4.2"},
        )
        with urllib.request.urlopen(req, timeout=1.8) as resp:
            d = json.loads(resp.read().decode("utf-8"))
            if not d.get("erro"):
                return ", ".join(p for p in (d.get("logradouro"), d.get("bairro"), d.get("localidade"), d.get("uf")) if p)
    except Exception:
        return ""
    return ""


def _buscar_photon(query: str, bias_coord=None):
    params = {"q": query, "limit": 1}
    if bias_coord:
        params["lat"] = f"{bias_coord[0]:.5f}"
        params["lon"] = f"{bias_coord[1]:.5f}"
    url = f"https://photon.komoot.io/api/?{urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "ControleDeVistoriasAD/4.2"})
    try:
        with urllib.request.urlopen(req, timeout=1.8) as resp:
            dados = json.loads(resp.read().decode("utf-8"))
            feats = dados.get("features") or []
            if feats:
                lon, lat = feats[0]["geometry"]["coordinates"]
                return float(lat), float(lon)
    except Exception:
        return None
    return None


def _buscar_nominatim(query: str):
    params = urlencode({"q": query, "format": "json", "limit": 1, "countrycodes": "br"})
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "ControleDeVistoriasAD/4.2 (adrastreamentos@gmail.com)"}
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            dados = json.loads(resp.read().decode("utf-8"))
            if dados:
                return float(dados[0]["lat"]), float(dados[0]["lon"])
    except Exception:
        return None
    return None


def geocodificar_endereco(endereco: str, bias_coord=None, contexto_cidade: str = ""):
    texto = _normalizar_endereco_br(endereco)
    if len(texto) < 3:
        return None

    chave = f"{texto.lower()}|{contexto_cidade.lower()}"
    agora = time_mod.time()
    entrada = GEO_STORE["geo"].get(chave)
    if entrada is not None and agora < entrada[1]:
        return entrada[0]

    tentativas = []
    via_cep = _resolver_cep_viacep(texto)
    if via_cep:
        tentativas.append(via_cep)
    if contexto_cidade and contexto_cidade.lower() not in texto.lower():
        tentativas.append(f"{texto}, {contexto_cidade}")
    tentativas.append(texto)

    sem_num = re.sub(r"\b(?:n[º°]?\.?\s*)?\d+[A-Za-z]?\b", "", texto).strip(" ,-")
    if sem_num and sem_num != texto and len(sem_num) >= 4:
        tentativas.append(
            f"{sem_num}, {contexto_cidade}"
            if (contexto_cidade and contexto_cidade.lower() not in sem_num.lower())
            else sem_num
        )

    for t in tentativas[:2]:
        coord = _buscar_photon(t, bias_coord=bias_coord)
        if coord:
            GEO_STORE["geo"][chave] = (coord, agora + 86400)
            return coord

    coord = _buscar_nominatim(tentativas[0])
    if coord:
        GEO_STORE["geo"][chave] = (coord, agora + 86400)
        return coord

    GEO_STORE["geo"][chave] = (None, agora + 1200)
    return None


def calcular_distancia_rota(origem_end: str, destino_end: str, c_orig_pre=None):
    orig, dest = str(origem_end or "").strip(), str(destino_end or "").strip()
    if len(orig) < 3 or len(dest) < 3:
        return None

    chave_rota = f"{orig.lower()}=>{dest.lower()}"
    agora = time_mod.time()
    entrada = GEO_STORE["rota"].get(chave_rota)
    if entrada is not None and agora < entrada[1]:
        return entrada[0]

    c_orig = c_orig_pre if c_orig_pre else geocodificar_endereco(orig)
    if not c_orig:
        return None

    c_dest = geocodificar_endereco(dest, bias_coord=c_orig, contexto_cidade=_extrair_contexto_cidade(orig))
    if not c_dest:
        GEO_STORE["rota"][chave_rota] = (None, agora + 1200)
        return None

    lat1, lon1 = c_orig
    lat2, lon2 = c_dest
    url = f"https://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=false"
    req = urllib.request.Request(url, headers={"User-Agent": "ControleDeVistoriasAD/4.2"})
    try:
        with urllib.request.urlopen(req, timeout=1.8) as resp:
            dados = json.loads(resp.read().decode("utf-8"))
            if dados.get("code") == "Ok" and dados.get("routes"):
                rota = dados["routes"][0]
                res = {
                    "km": float(rota["distance"]) / 1000.0,
                    "minutos": max(2, round(float(rota["duration"]) / 60.0)),
                    "estimada": False,
                }
                GEO_STORE["rota"][chave_rota] = (res, agora + 86400)
                return res
    except Exception:
        pass

    km_est = _haversine_km(lat1, lon1, lat2, lon2) * 1.25
    res = {"km": km_est, "minutos": max(2, round((km_est / 30.0) * 60.0)), "estimada": True}
    GEO_STORE["rota"][chave_rota] = (res, agora + 86400)
    return res


def calcular_distancias_em_lote(ponto_base: str, lista_ags: list) -> dict:
    if not ponto_base or not lista_ags:
        return {}
    c_orig = geocodificar_endereco(ponto_base)
    if not c_orig:
        return {}

    enderecos_unicos = list(
        {(ag.get("endereco") or "").strip() for ag in lista_ags if (ag.get("endereco") or "").strip()}
    )
    if not enderecos_unicos:
        return {}

    por_endereco = {}
    if len(enderecos_unicos) == 1:
        end0 = enderecos_unicos[0]
        por_endereco[end0] = calcular_distancia_rota(ponto_base, end0, c_orig_pre=c_orig)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futuros = {ex.submit(calcular_distancia_rota, ponto_base, end, c_orig): end for end in enderecos_unicos}
            for fut in concurrent.futures.as_completed(futuros):
                end = futuros[fut]
                try:
                    por_endereco[end] = fut.result()
                except Exception:
                    por_endereco[end] = None

    return {
        ag["id"]: por_endereco[(ag.get("endereco") or "").strip()]
        for ag in lista_ags
        if (ag.get("endereco") or "").strip() and por_endereco.get((ag.get("endereco") or "").strip())
    }


# =========================================================
# CONSULTAS AO BANCO COM CACHE SEGMENTADO E RÁPIDO
# =========================================================
@st.cache_data(ttl=300, show_spinner=False)
def carregar_perfil():
    try:
        res = supabase.table("vistorias_perfil").select("*").order("id").limit(1).execute()
        return res.data[0] if res.data else {"id": None, "nome": "", "telefone": "", "ponto_base": ""}
    except Exception:
        return {"id": None, "nome": "", "telefone": "", "ponto_base": "", "_erro_tabela": True}


@st.cache_data(ttl=300, show_spinner=False)
def carregar_empresas():
    try:
        return supabase.table("vistorias_empresas").select("*").order("nome").execute().data or []
    except Exception as e:
        st.error(f"Erro ao carregar empresas: {e}")
        return []


@st.cache_data(ttl=120, show_spinner=False)
def carregar_agendamentos(apenas_agendadas=True):
    try:
        q = supabase.table("agendamentos").select("*")
        if apenas_agendadas:
            q = q.in_("status", list(STATUS_ATIVOS))
        return q.order("data_agendamento").order("hora_agendamento").execute().data or []
    except Exception as e:
        st.error(f"Erro ao carregar agendamentos: {e}")
        return []


@st.cache_data(ttl=120, show_spinner=False)
def carregar_vistorias(ano=None, mes=None):
    try:
        q = supabase.table("vistorias").select(COLUNAS_VISTORIA_LEVE)
        if ano and mes:
            inicio = date(ano, mes, 1)
            fim = date(ano + 1, 1, 1) if mes == 12 else date(ano, mes + 1, 1)
            q = q.gte("data_vistoria", inicio.isoformat()).lt("data_vistoria", fim.isoformat())
        return q.order("data_vistoria", desc=True).order("id", desc=True).execute().data or []
    except Exception as e:
        st.error(f"Erro ao carregar vistorias: {e}")
        return []


@st.cache_data(ttl=600, show_spinner=False)
def carregar_foto_os(os_id: int):
    try:
        res = supabase.table("vistorias").select("foto_base64").eq("id", os_id).limit(1).execute()
        return res.data[0].get("foto_base64") if res.data else None
    except Exception:
        return None


def limpar_cache_perfil():
    carregar_perfil.clear()


def limpar_cache_empresas():
    carregar_empresas.clear()


def limpar_cache_agendamentos():
    carregar_agendamentos.clear()


def limpar_cache_vistorias():
    carregar_vistorias.clear()
    gerar_pdf_lote_cached.clear()


def verificar_conflito_horario(data_iso: str, hora_hhmm: str, ignorar_id=None):
    alvo = normalizar_hora(hora_hhmm)
    try:
        res = (
            supabase.table("agendamentos")
            .select("id, empresa_nome, cliente_nome, veiculo, placa, hora_agendamento, tipo_servico, status")
            .eq("data_agendamento", data_iso)
            .execute()
        )
        for item in res.data or []:
            if ignorar_id is not None and item.get("id") == ignorar_id:
                continue
            if item.get("status") == "Frustrada":
                continue
            if horarios_colidem(item.get("hora_agendamento"), alvo):
                return item
    except Exception:
        return None
    return None

# ===== FIM DA PARTE 1 — COLE A PARTE 2 LOGO ABAIXO =====
# =========================================================
# FORMULÁRIO DE ORDEM DE SERVIÇO (INLINE EMBAIXO DO CARD)
# =========================================================
def render_formulario_os(mapa_empresas: dict, nomes_empresas: list, chave_prefixo: str, ag: dict = None):
    hoje = hoje_br()
    ver = st.session_state.form_os_ver
    mod_key = f"{chave_prefixo}_{ver}"
    if mod_key not in st.session_state.modalidade_os_map:
        st.session_state.modalidade_os_map[mod_key] = "Nova"

    imp = None
    if ag is not None:
        emp_nome_ag = ag.get("empresa_nome", "")
        emp_info_ag = mapa_empresas.get(emp_nome_ag, {})
        cat_ag = emp_info_ag.get("categoria_servico") or "Vistoria"
        tipos_ag = parse_tipos_empresa(emp_info_ag.get("tipo_vistoria"), cat_ag)
        imp = {
            "agendamento_id": ag["id"],
            "empresa_nome": emp_nome_ag,
            "cliente_nome": ag.get("cliente_nome", ""),
            "endereco": ag.get("endereco", ""),
            "veiculo": ag.get("veiculo", ""),
            "placa": ag.get("placa", ""),
            "data_vistoria": ag.get("data_agendamento", hoje.isoformat()),
            "valor_padrao": float(emp_info_ag.get("valor_padrao") or 0.0),
            "tipo_padrao": ag.get("tipo_servico") or tipos_ag[0],
        }

    with st.container(border=True):
        render_html(
            '<div class="cv-banner-import">📋 Ordem de Serviço — Dados do Atendimento</div>'
            if imp
            else '<div class="cv-banner-import">➕ Nova Ordem de Serviço (Avulsa)</div>'
        )

        emp_padrao = imp["empresa_nome"] if imp else (nomes_empresas[0] if nomes_empresas else "")
        if nomes_empresas:
            idx_emp = nomes_empresas.index(emp_padrao) if emp_padrao in nomes_empresas else 0
            empresa_sel = st.selectbox("Empresa", nomes_empresas, index=idx_emp, key=f"os_emp_{chave_prefixo}_{ver}")
            emp_atual_obj = mapa_empresas[empresa_sel]
            categoria_emp = emp_atual_obj.get("categoria_servico") or "Vistoria"
            sem_financeiro = bool(emp_atual_obj.get("sem_financeiro"))
            valor_sugerido = float(emp_atual_obj.get("valor_padrao") or 0.0)
            opcoes_serv = opcoes_por_categoria(categoria_emp)
            tipo_sugerido = parse_tipos_empresa(emp_atual_obj.get("tipo_vistoria"), categoria_emp)[0]
            if imp and empresa_sel == imp.get("empresa_nome"):
                if imp.get("valor_padrao"):
                    valor_sugerido = float(imp["valor_padrao"])
                if imp.get("tipo_padrao") in opcoes_serv:
                    tipo_sugerido = imp["tipo_padrao"]
        else:
            empresa_sel = st.text_input("Empresa", value=emp_padrao, key=f"os_emp_txt_{chave_prefixo}_{ver}")
            categoria_emp, sem_financeiro = "Vistoria", False
            valor_sugerido = float(imp["valor_padrao"]) if imp else 0.0
            opcoes_serv = TIPOS_VISTORIA_OPCOES
            tipo_sugerido = imp.get("tipo_padrao", "Cautelar") if imp else "Cautelar"

        if sem_financeiro:
            st.info("📡 Empresa sem controle financeiro: salva apenas no Histórico/PDF (sem cobrança).")

        rotulo_serv = "Tipo de Serviço (Rastreamento)" if categoria_emp == "Rastreamento" else "Tipo de Vistoria"
        idx_tipo = opcoes_serv.index(tipo_sugerido) if tipo_sugerido in opcoes_serv else 0
        servico_escolhido = st.selectbox(
            rotulo_serv,
            opcoes_serv,
            index=idx_tipo,
            key=f"os_cat_{chave_prefixo}_{ver}_{empresa_sel}_{categoria_emp}",
        )

        cliente_val = st.text_input(
            "Cliente / Segurado (opcional)",
            value=imp.get("cliente_nome", "") if imp else "",
            key=f"os_cli_{chave_prefixo}_{ver}",
        )
        endereco_val = st.text_input(
            "Endereço do Cliente",
            value=imp.get("endereco", "") if imp else "",
            key=f"os_end_{chave_prefixo}_{ver}",
        )

        v1, v2 = st.columns([2, 1])
        with v1:
            veiculo_val = st.text_input(
                "Veículo",
                value=imp.get("veiculo", "") if imp else "",
                key=f"os_veic_{chave_prefixo}_{ver}",
            )
        with v2:
            placa_val = st.text_input(
                "Placa",
                value=imp.get("placa", "") if imp else "",
                key=f"os_placa_{chave_prefixo}_{ver}",
            )

        data_ini = parse_data(imp["data_vistoria"]) if (imp and imp.get("data_vistoria")) else hoje
        if sem_financeiro:
            data_val = st.date_input("Data", value=data_ini, format="DD/MM/YYYY", key=f"os_data_{chave_prefixo}_{ver}")
            valor_val = 0.0
        else:
            c1, c2 = st.columns(2)
            with c1:
                data_val = st.date_input("Data", value=data_ini, format="DD/MM/YYYY", key=f"os_data_{chave_prefixo}_{ver}")
            with c2:
                valor_val = st.number_input(
                    "Valor (R$)",
                    min_value=0.0,
                    value=valor_sugerido,
                    step=1.0,
                    format="%.2f",
                    key=f"os_valor_{chave_prefixo}_{ver}_{empresa_sel}",
                )

        if categoria_emp == "Vistoria":
            st.markdown("**Modalidade**")
            mod_atual = st.session_state.modalidade_os_map[mod_key]
            tv1, tv2 = st.columns(2)
            with tv1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                if st.button(
                    "Nova",
                    key=f"btn_mod_nova_{chave_prefixo}_{ver}",
                    type="primary" if mod_atual == "Nova" else "secondary",
                    use_container_width=True,
                ):
                    st.session_state.modalidade_os_map[mod_key] = "Nova"
                    st.rerun()
            with tv2:
                if st.button(
                    "Renovação",
                    key=f"btn_mod_renov_{chave_prefixo}_{ver}",
                    type="primary" if mod_atual == "Renovação" else "secondary",
                    use_container_width=True,
                ):
                    st.session_state.modalidade_os_map[mod_key] = "Renovação"
                    st.rerun()

        st.markdown("**Foto do Veículo**")
        modo_foto = st.radio(
            "Origem da foto",
            ["Galeria / Arquivo", "Câmera"],
            horizontal=True,
            label_visibility="collapsed",
            key=f"os_modo_foto_{chave_prefixo}_{ver}",
        )
        foto_arquivo = (
            st.file_uploader(
                "Anexar foto do veículo",
                type=["jpg", "jpeg", "png", "webp"],
                label_visibility="collapsed",
                key=f"os_upload_{chave_prefixo}_{ver}",
            )
            if modo_foto == "Galeria / Arquivo"
            else st.camera_input("Capturar foto do veículo", key=f"os_cam_{chave_prefixo}_{ver}")
        )

        if foto_arquivo is not None:
            p1, p2 = st.columns([1, 2])
            with p1:
                st.image(foto_arquivo, width=140)
            with p2:
                render_html('<span class="cv-badge-purple">✔ 1 foto anexada</span>')

        render_html('<span class="marker-red marker-hidden"></span>')
        if st.button("✔ Concluir Ordem de Serviço", key=f"btn_concluir_os_{chave_prefixo}_{ver}", use_container_width=True):
            if not empresa_sel.strip() or not veiculo_val.strip() or not placa_val.strip():
                st.warning("Preencha Empresa, Veículo e Placa antes de concluir.")
            else:
                foto_b64 = None
                if foto_arquivo is not None:
                    try:
                        foto_b64 = comprimir_imagem_para_base64(foto_arquivo)
                    except Exception as e:
                        st.error(f"Erro ao processar foto: {e}")
                        return

                mod_escolhida = st.session_state.modalidade_os_map.get(mod_key, "Nova")
                tipo_final = f"{servico_escolhido} ({mod_escolhida})" if categoria_emp == "Vistoria" else servico_escolhido
                status_final = "Sem Cobrança" if sem_financeiro else "Pendente"

                payload = {
                    "agendamento_id": imp["agendamento_id"] if imp else None,
                    "empresa_id": None,
                    "empresa_nome": empresa_sel.strip(),
                    "cliente_nome": cliente_val.strip(),
                    "endereco": endereco_val.strip(),
                    "veiculo": veiculo_val.strip(),
                    "placa": placa_val.strip().upper(),
                    "data_vistoria": data_val.isoformat(),
                    "valor": 0.0 if sem_financeiro else float(valor_val),
                    "tipo_vistoria": tipo_final,
                    "foto_base64": foto_b64,
                    "status_pagamento": status_final,
                    "data_recebimento": None,
                }
                try:
                    supabase.table("vistorias").insert(payload).execute()
                    if imp and imp.get("agendamento_id"):
                        supabase.table("agendamentos").update({"status": "Concluida"}).eq("id", imp["agendamento_id"]).execute()
                        if ag and ag.get("google_event_id"):
                            gcal_atualizar_evento(ag.get("google_event_id"), ag, mapa_empresas=mapa_empresas, concluida=True)
                        limpar_cache_agendamentos()
                    limpar_cache_vistorias()
                    st.session_state.os_card_aberto_id = None
                    st.session_state.mostrar_nova_os = False
                    st.session_state.form_os_ver += 1
                    st.session_state.aviso_sucesso = (
                        "Serviço concluído e salvo no Histórico (sem cobrança no Financeiro)!"
                        if sem_financeiro
                        else "Ordem de Serviço concluída e enviada para o Financeiro!"
                    )
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao concluir Ordem de Serviço: {e}")


# =========================================================
# PAINEL FIXO DE EDITAR / REAGENDAR / FRUSTRADA
# =========================================================
def render_painel_edicao_agendamento(ag: dict, mapa_empresas: dict, nomes_empresas: list, prefixo: str):
    ver = st.session_state.form_ag_ver
    feriados_edit = carregar_feriados()
    emp_nome = ag.get("empresa_nome", "")
    emp_info_ag = mapa_empresas.get(emp_nome, {})
    cat_emp_ag = emp_info_ag.get("categoria_servico") or "Vistoria"
    endereco_cli = (ag.get("endereco") or "").strip()
    tipo_serv_ag = (ag.get("tipo_servico") or "").strip()
    obs_txt = (ag.get("observacao") or "").strip()
    eh_pre_ag = ag.get("status") == "Pré-agendada"
    modo_atual = st.session_state.ag_edit_modo
    if modo_atual not in ("Corrigir", "Reagendar", "Frustrada"):
        modo_atual = "Corrigir"

    with st.container(border=True):
        m1, m2, m3 = st.columns(3)
        for idx, (col, chave_m, rotulo_m) in enumerate(
            [(m1, "Corrigir", "✏️ Corrigir"), (m2, "Reagendar", "🔄 Reagendar"), (m3, "Frustrada", "❌ Frustrada")]
        ):
            with col:
                if idx == 0:
                    render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
                if st.button(
                    rotulo_m,
                    key=f"{prefixo}_modo_{chave_m}_{ag['id']}_{ver}",
                    type="primary" if modo_atual == chave_m else "secondary",
                    use_container_width=True,
                ):
                    st.session_state.ag_edit_modo = chave_m
                    st.rerun()

        if modo_atual == "Corrigir":
            opcoes_ag_emp = sorted({e for e in (nomes_empresas + [emp_nome]) if e})
            if opcoes_ag_emp:
                idx_ae = opcoes_ag_emp.index(emp_nome) if emp_nome in opcoes_ag_emp else 0
                ea_emp = st.selectbox("Empresa", opcoes_ag_emp, index=idx_ae, key=f"{prefixo}_ea_emp_{ag['id']}_{ver}")
            else:
                ea_emp = st.text_input("Empresa", value=emp_nome, key=f"{prefixo}_ea_emp_t_{ag['id']}_{ver}")

            ea_cat = (mapa_empresas.get(ea_emp, {})).get("categoria_servico") or (
                "Rastreamento" if "ad rastreamento" in str(ea_emp).lower() else "Vistoria"
            )
            ea_opcoes_serv = opcoes_por_categoria(ea_cat)
            rotulo_serv = "Tipo de Serviço" if ea_cat == "Rastreamento" else "Tipo de Vistoria"
            idx_ts = ea_opcoes_serv.index(tipo_serv_ag) if tipo_serv_ag in ea_opcoes_serv else 0
            ea_serv = st.selectbox(rotulo_serv, ea_opcoes_serv, index=idx_ts, key=f"{prefixo}_ea_serv_{ag['id']}_{ver}_{ea_cat}")

            ac1, ac2 = st.columns(2)
            with ac1:
                ea_cli = st.text_input("Cliente", value=ag.get("cliente_nome") or "", key=f"{prefixo}_ea_cli_{ag['id']}_{ver}")
            with ac2:
                ea_wa = st.text_input("WhatsApp do Cliente", value=ag.get("cliente_whatsapp") or "", key=f"{prefixo}_ea_wa_{ag['id']}_{ver}")

            ea_end = st.text_input("Endereço do Cliente", value=endereco_cli, key=f"{prefixo}_ea_end_{ag['id']}_{ver}")

            av1, av2 = st.columns([2, 1])
            with av1:
                ea_veic = st.text_input("Veículo", value=ag.get("veiculo") or "", key=f"{prefixo}_ea_veic_{ag['id']}_{ver}")
            with av2:
                ea_placa = st.text_input("Placa", value=ag.get("placa") or "", key=f"{prefixo}_ea_placa_{ag['id']}_{ver}")

            ad1, ad2 = st.columns(2)
            with ad1:
                ea_data = st.date_input("Data", value=parse_data(ag.get("data_agendamento")), format="DD/MM/YYYY", key=f"{prefixo}_ea_data_{ag['id']}_{ver}")
            with ad2:
                ea_hora = st.time_input("Horário", value=parse_hora(ag.get("hora_agendamento")), key=f"{prefixo}_ea_hora_{ag['id']}_{ver}")

            ea_obs = st.text_input("Observação / Motivo", value=obs_txt, key=f"{prefixo}_ea_obs_{ag['id']}_{ver}")

            b1, b2 = st.columns([2.2, 1.0])
            with b1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                if st.button("💾 Salvar Alterações", key=f"{prefixo}_ea_save_{ag['id']}_{ver}", type="primary", use_container_width=True):
                    hora_fmt = ea_hora.strftime("%H:%M")
                    valido_h, msg_h = validar_horario_atendimento(ea_data, hora_fmt, feriados=feriados_edit)
                    if not valido_h:
                        st.error(msg_h)
                    else:
                        conflito = verificar_conflito_horario(ea_data.isoformat(), hora_fmt, ignorar_id=ag["id"])
                        if conflito:
                            st.error(
                                f"⛔ Horário indisponível (faixa de 1h30)! Conflito em {ea_data.strftime('%d/%m/%Y')} às "
                                f"{conflito.get('hora_agendamento', '')} ({conflito.get('empresa_nome', '')} — {conflito.get('veiculo', '')})."
                            )
                        else:
                            mudou_data_hora = (
                                str(ag.get("data_agendamento", ""))[:10] != ea_data.isoformat()
                                or normalizar_hora(ag.get("hora_agendamento")) != hora_fmt
                            )
                            payload_upd = {
                                "empresa_nome": ea_emp.strip(),
                                "tipo_servico": ea_serv,
                                "cliente_nome": ea_cli.strip(),
                                "cliente_whatsapp": ea_wa.strip(),
                                "endereco": ea_end.strip(),
                                "veiculo": ea_veic.strip(),
                                "placa": ea_placa.strip().upper(),
                                "data_agendamento": ea_data.isoformat(),
                                "hora_agendamento": hora_fmt,
                                "observacao": ea_obs.strip(),
                            }
                            try:
                                err_g = None
                                if (not eh_pre_ag) or ag.get("google_event_id"):
                                    novo_ev_id, err_g = gcal_atualizar_evento(
                                        ag.get("google_event_id"),
                                        payload_upd,
                                        mapa_empresas=mapa_empresas,
                                        concluida=False,
                                    )
                                    if novo_ev_id:
                                        payload_upd["google_event_id"] = novo_ev_id
                                supabase.table("agendamentos").update(payload_upd).eq("id", ag["id"]).execute()
                                limpar_cache_agendamentos()
                                st.session_state.ag_edit_aberto_id = None
                                st.session_state.form_ag_ver += 1
                                st.session_state.aviso_sucesso = (
                                    "Pré-agendamento atualizado!"
                                    if eh_pre_ag
                                    else "Agendamento atualizado e sincronizado com o Google Agenda!"
                                )
                                if mudou_data_hora:
                                    msg_alt = mensagem_reagendamento_whatsapp(
                                        ea_cli.strip(),
                                        ea_cat,
                                        ea_serv,
                                        ea_veic.strip(),
                                        ea_placa.strip().upper(),
                                        ea_data.isoformat(),
                                        hora_fmt,
                                    )
                                    st.session_state.aviso_wa_acao = {
                                        "tipo": "reagendamento",
                                        "titulo": f"🔄 Horário alterado para {ea_data.strftime('%d/%m/%Y')} às {hora_fmt}",
                                        "subtitulo": f"{ea_cli.strip() or 'Cliente'} • {ea_veic.strip()} — toque abaixo para avisar o cliente no WhatsApp:",
                                        "url": link_whatsapp_com_fallback(ea_wa.strip(), msg_alt),
                                        "rotulo": "💬 Avisar Reagendamento no WhatsApp",
                                    }
                                if err_g:
                                    st.session_state.aviso_alerta = f"Salvo no app, mas aviso no Google Agenda: {err_g}"
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao salvar alterações: {e}")
            with b2:
                render_html('<span class="marker-red marker-hidden"></span>')
                if st.button("🗑️ Excluir", key=f"{prefixo}_ea_del_{ag['id']}_{ver}", use_container_width=True):
                    msg_canc_del = mensagem_cancelamento_whatsapp(
                        ag.get("cliente_nome", ""),
                        cat_emp_ag,
                        tipo_serv_ag,
                        ag.get("veiculo", ""),
                        ag.get("placa", ""),
                        ag.get("data_agendamento", ""),
                        ag.get("hora_agendamento", ""),
                    )
                    gcal_excluir_evento(ag.get("google_event_id"))
                    supabase.table("agendamentos").delete().eq("id", ag["id"]).execute()
                    limpar_cache_agendamentos()
                    st.session_state.ag_edit_aberto_id = None
                    st.session_state.os_card_aberto_id = None
                    st.session_state.aviso_sucesso = "Agendamento excluído do app e do Google Agenda."
                    st.session_state.aviso_wa_acao = {
                        "tipo": "cancelamento",
                        "titulo": "❌ Agendamento cancelado / excluído",
                        "subtitulo": f"{ag.get('cliente_nome') or 'Cliente'} • {ag.get('veiculo') or ''} ({fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}) — toque abaixo para avisar no WhatsApp:",
                        "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_canc_del),
                        "rotulo": "💬 Avisar Cancelamento no WhatsApp",
                    }
                    st.rerun()

        elif modo_atual == "Reagendar":
            todos_ags_cache = carregar_agendamentos(apenas_agendadas=False)
            st.caption(f"Agendamento atual: **{fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}**")
            data_base_r = hoje_br() + timedelta(days=1) if parse_data(ag.get("data_agendamento")) <= hoje_br() else parse_data(ag.get("data_agendamento"))
            data_padrao_reag = proximo_dia_util_atendimento(data_base_r, feriados=feriados_edit)

            rc1, rc2 = st.columns(2)
            with rc1:
                nova_data_r = st.date_input("Nova Data", value=data_padrao_reag, format="DD/MM/YYYY", key=f"{prefixo}_reag_data_{ag['id']}_{ver}")
            _, disp_reag = obter_horarios_status(todos_ags_cache, nova_data_r.isoformat(), ignorar_id=ag["id"], feriados=feriados_edit)
            with rc2:
                hora_r_sel = st.selectbox("Novo Horário Disponível", disp_reag + ["Outro horário..."], key=f"{prefixo}_reag_hsel_{ag['id']}_{ver}_{nova_data_r.isoformat()}")

            if hora_r_sel == "Outro horário...":
                nova_hora_fmt = st.time_input("Informe o novo horário", value=parse_hora(ag.get("hora_agendamento")), key=f"{prefixo}_reag_hcustom_{ag['id']}_{ver}_{nova_data_r.isoformat()}").strftime("%H:%M")
            else:
                nova_hora_fmt = hora_r_sel

            bloq_fer_r, fer_r = feriado_bloqueia_data(nova_data_r, feriados_edit)
            if nova_data_r.weekday() == 6:
                st.error("⛔ Domingos bloqueados: escolha uma data de segunda a sábado.")
            elif bloq_fer_r:
                st.error(f"🚫 Feriado sem atendimento: {fer_r.get('descricao', 'Feriado')}. Libere este feriado na gaveta de Feriados se quiser atender nesta data.")
            elif fer_r:
                st.info(f"✅ Feriado com atendimento liberado: {fer_r.get('descricao', 'Feriado')}.")

            motivo_reag = st.text_area("Motivo do Reagendamento (Observação)", placeholder="Ex: Não deu tempo de chegar / Cliente pediu para remarcar / Imprevisto na rota", height=78, key=f"{prefixo}_reag_obs_{ag['id']}_{ver}")

            if st.button("🔄 Confirmar Reagendamento", key=f"{prefixo}_reag_btn_{ag['id']}_{ver}", type="primary", use_container_width=True):
                valido_r, msg_r = validar_horario_atendimento(nova_data_r, nova_hora_fmt, feriados=feriados_edit)
                if not valido_r:
                    st.error(msg_r)
                else:
                    conflito_r = verificar_conflito_horario(nova_data_r.isoformat(), nova_hora_fmt, ignorar_id=ag["id"])
                    if conflito_r:
                        st.error(
                            f"⛔ Horário indisponível (faixa de 1h30)! Conflito em {nova_data_r.strftime('%d/%m/%Y')} às "
                            f"{conflito_r.get('hora_agendamento', '')} ({conflito_r.get('empresa_nome', '')} — {conflito_r.get('veiculo', '')})."
                        )
                    else:
                        data_ant = fmt_data_br(ag.get("data_agendamento"))
                        hora_ant = ag.get("hora_agendamento", "")
                        obs_final = f"Reagendado de {data_ant} {hora_ant}: {motivo_reag.strip()}" if motivo_reag.strip() else f"Reagendado de {data_ant} {hora_ant}"
                        novo_status_r = "Pré-agendada" if eh_pre_ag else "Agendada"
                        ag_reag = {
                            **ag,
                            "data_agendamento": nova_data_r.isoformat(),
                            "hora_agendamento": nova_hora_fmt,
                            "status": novo_status_r,
                            "observacao": obs_final,
                        }
                        try:
                            err_g = None
                            upd_reag = {
                                "data_agendamento": nova_data_r.isoformat(),
                                "hora_agendamento": nova_hora_fmt,
                                "status": novo_status_r,
                                "observacao": obs_final,
                            }
                            if novo_status_r == "Agendada" or ag.get("google_event_id"):
                                novo_ev_id, err_g = gcal_atualizar_evento(
                                    ag.get("google_event_id"),
                                    ag_reag,
                                    mapa_empresas=mapa_empresas,
                                    concluida=False,
                                )
                                if novo_ev_id:
                                    upd_reag["google_event_id"] = novo_ev_id
                            supabase.table("agendamentos").update(upd_reag).eq("id", ag["id"]).execute()
                            limpar_cache_agendamentos()
                            st.session_state.ag_edit_aberto_id = None
                            st.session_state.form_ag_ver += 1
                            st.session_state.cal_data_selecionada = nova_data_r
                            st.session_state.cal_mes = nova_data_r.month
                            st.session_state.cal_ano = nova_data_r.year
                            st.session_state.aviso_sucesso = (
                                f"Pré-agendamento remarcado para {nova_data_r.strftime('%d/%m/%Y')} às {nova_hora_fmt}!"
                                if eh_pre_ag
                                else f"Atendimento reagendado para {nova_data_r.strftime('%d/%m/%Y')} às {nova_hora_fmt} e atualizado no Google Agenda!"
                            )
                            msg_reag_wa = mensagem_reagendamento_whatsapp(
                                ag.get("cliente_nome", ""),
                                cat_emp_ag,
                                tipo_serv_ag,
                                ag.get("veiculo", ""),
                                ag.get("placa", ""),
                                nova_data_r.isoformat(),
                                nova_hora_fmt,
                            )
                            st.session_state.aviso_wa_acao = {
                                "tipo": "reagendamento",
                                "titulo": f"🔄 Reagendado para {nova_data_r.strftime('%d/%m/%Y')} às {nova_hora_fmt}",
                                "subtitulo": f"{ag.get('cliente_nome') or 'Cliente'} • {ag.get('veiculo') or ''} — toque abaixo para enviar a confirmação ao cliente no WhatsApp:",
                                "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_reag_wa),
                                "rotulo": "💬 Avisar Reagendamento no WhatsApp",
                            }
                            if err_g:
                                st.session_state.aviso_alerta = f"Reagendado no app, mas aviso no Google Agenda: {err_g}"
                            st.rerun()
                        except Exception as e:
                            st.error(f"Erro ao reagendar: {e}")

        else:
            st.caption("Marca o atendimento em vermelho com o motivo e libera o horário antigo na agenda.")
            motivo_frust = st.text_area("Motivo / Observação", value=obs_txt, placeholder="Ex: Não deu tempo de atender hoje / Cliente não estava no local / Aguardando reagendamento", height=78, key=f"{prefixo}_frust_obs_{ag['id']}_{ver}")
            render_html('<span class="marker-red marker-hidden"></span>')
            if st.button("❌ Marcar como Frustrada", key=f"{prefixo}_frust_btn_{ag['id']}_{ver}", use_container_width=True):
                obs_f = motivo_frust.strip() or "Atendimento frustrado — aguardando reagendamento"
                try:
                    gcal_excluir_evento(ag.get("google_event_id"))
                    supabase.table("agendamentos").update(
                        {"status": "Frustrada", "observacao": obs_f, "google_event_id": None}
                    ).eq("id", ag["id"]).execute()
                    limpar_cache_agendamentos()
                    st.session_state.ag_edit_aberto_id = None
                    st.session_state.form_ag_ver += 1
                    st.session_state.aviso_sucesso = "Atendimento marcado como Frustrada e horário liberado na agenda."
                    msg_frust_wa = mensagem_cancelamento_whatsapp(
                        ag.get("cliente_nome", ""),
                        cat_emp_ag,
                        tipo_serv_ag,
                        ag.get("veiculo", ""),
                        ag.get("placa", ""),
                        ag.get("data_agendamento", ""),
                        ag.get("hora_agendamento", ""),
                    )
                    st.session_state.aviso_wa_acao = {
                        "tipo": "cancelamento",
                        "titulo": "❌ Atendimento marcado como Cancelado / Frustrado",
                        "subtitulo": f"{ag.get('cliente_nome') or 'Cliente'} • {ag.get('veiculo') or ''} — toque abaixo para avisar o cliente no WhatsApp:",
                        "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_frust_wa),
                        "rotulo": "💬 Avisar Cancelamento no WhatsApp",
                    }
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao marcar como frustrada: {e}")


# =========================================================
# CARD DE AGENDAMENTO (COM PRÉ-AGENDAMENTO + SITE + ROTA)
# =========================================================
def render_card_agendamento(
    ag: dict,
    mapa_empresas: dict,
    nomes_empresas: list,
    prefixo: str,
    ponto_base: str = "",
    dist_info: dict = None,
    eh_mais_proximo: bool = False,
    mostrar_data: bool = False,
):
    emp_nome = ag.get("empresa_nome", "")
    emp_info = mapa_empresas.get(emp_nome, {})
    categoria_emp = emp_info.get("categoria_servico") or (
        "Rastreamento" if "ad rastreamento" in emp_nome.lower() else "Vistoria"
    )
    sem_fin = bool(emp_info.get("sem_financeiro")) or ("ad rastreamento" in emp_nome.lower())
    eh_rastreamento = not eh_servico_vistoria(ag, mapa_empresas)
    badge_cls = "cv-badge-red" if eh_rastreamento else "cv-badge-purple"
    emp_badge_html = html_badge_empresa(emp_nome, mapa_empresas, badge_cls)

    status_ag = ag.get("status") or "Agendada"
    concluida = status_ag == "Concluida"
    frustrada = status_ag == "Frustrada"
    pre_agendada = status_ag == "Pré-agendada"
    atrasada = agendamento_esta_atrasado(ag)
    alerta_vermelho = frustrada or atrasada

    endereco_cli = (ag.get("endereco") or "").strip()
    tipo_serv_ag = (ag.get("tipo_servico") or "").strip()
    obs_txt = (ag.get("observacao") or "").strip()
    reagendada = (not concluida) and (not frustrada) and ("reagendado de" in obs_txt.lower())

    card_uid = f"{prefixo}_{ag['id']}"
    os_aberta_neste_card = st.session_state.os_card_aberto_id == card_uid
    edit_aberto_neste_card = st.session_state.ag_edit_aberto_id == card_uid

    nome_cli = (ag.get("cliente_nome") or "").strip()
    saudacao = f"Olá {nome_cli}, tudo bem?" if nome_cli else "Olá, tudo bem?"
    desc_servico = descrever_servico_whatsapp(categoria_emp, tipo_serv_ag)

    if concluida and eh_servico_vistoria(ag, mapa_empresas):
        msg_wa = mensagem_oferta_rastreador(nome_cli, ag.get("veiculo", ""), ag.get("placa", ""), ag.get("data_agendamento", ""))
        wa_url = link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_wa)
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">💬 Oferta Rastreador (R$ 40)</a>'
    elif pre_agendada:
        msg_wa = mensagem_pre_agendamento_whatsapp(
            nome_cli,
            ag.get("veiculo", ""),
            ag.get("placa", ""),
            ag.get("data_agendamento", ""),
            ag.get("hora_agendamento", ""),
            obs_txt,
        )
        wa_url = link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_wa)
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">💬 Pedir Docs / Contrato</a>'
    elif frustrada:
        msg_wa = mensagem_cancelamento_whatsapp(
            nome_cli,
            categoria_emp,
            tipo_serv_ag,
            ag.get("veiculo", ""),
            ag.get("placa", ""),
            ag.get("data_agendamento", ""),
            ag.get("hora_agendamento", ""),
        )
        wa_url = link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_wa)
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">❌ Avisar Cancelamento</a>'
    elif reagendada and not atrasada:
        msg_wa = mensagem_reagendamento_whatsapp(
            nome_cli,
            categoria_emp,
            tipo_serv_ag,
            ag.get("veiculo", ""),
            ag.get("placa", ""),
            ag.get("data_agendamento", ""),
            ag.get("hora_agendamento", ""),
        )
        wa_url = link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_wa)
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">🔄 Avisar Reagendamento</a>'
    else:
        placa_msg = f" (Placa {ag.get('placa', '')})" if (ag.get("placa") or "").strip() else ""
        if alerta_vermelho:
            msg_wa = (
                f"{saudacao} Sobre seu atendimento {desc_servico} do veículo {ag.get('veiculo', '')}"
                f"{placa_msg}, gostaria de combinar um novo horário/data com você."
            )
        else:
            msg_wa = (
                f"{saudacao} Confirmando seu atendimento {desc_servico} do veículo {ag.get('veiculo', '')}"
                f"{placa_msg} no dia {fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}."
            )
        wa_url = link_whatsapp(ag.get("cliente_whatsapp", ""), msg_wa)
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">💬 WhatsApp</a>' if wa_url else ""

    maps_url = link_rota_maps(endereco_cli)
    maps_html = f'<a class="maps-btn-wide" href="{maps_url}" target="_blank">🗺️ Rota</a>' if (maps_url and not concluida) else ""

    status_badge = ""
    if concluida:
        status_badge = '<span class="cv-badge-green">✅ Concluída</span>'
    elif frustrada:
        status_badge = '<span class="cv-badge-danger">❌ Frustrada</span>'
    elif pre_agendada:
        status_badge = '<span class="cv-badge-amber">⏳ Pré-agendado (Contrato)</span>'
        if atrasada:
            status_badge += ' <span class="cv-badge-danger">⚠️ Atrasada</span>'
    elif atrasada:
        status_badge = '<span class="cv-badge-danger">⚠️ Atrasada</span>'
    elif reagendada:
        status_badge = '<span class="cv-badge-amber">🔄 Reagendado</span>'

    origem_badge = ""
    if ag.get("origem") == "Site":
        origem_badge = '<span class="cv-badge-site">🌐 Site</span>'
    elif ag.get("origem") == "Google Agenda":
        origem_badge = '<span class="cv-badge-amber">📆 Google</span>'

    dist_badge_html = ""
    if dist_info and not concluida:
        aprox = "~" if dist_info.get("estimada") else ""
        pill_cls = "cv-dist-pill-closest" if eh_mais_proximo else "cv-dist-pill"
        star_txt = "⭐ Mais próximo • " if eh_mais_proximo else ""
        dist_badge_html = f'<span class="{pill_cls}">{star_txt}{aprox}{fmt_km(dist_info["km"])} • ~{fmt_tempo(dist_info["minutos"])}</span>'
    elif ponto_base and endereco_cli and not concluida:
        dist_badge_html = '<span class="cv-badge-amber">⚠️ Endereço não localizado</span>'

    if mostrar_data:
        dt_ag_obj = parse_data(ag.get("data_agendamento"))
        topo_tempo = f"📅 {DIAS_SEMANA_CURTO[dt_ag_obj.weekday()]} {dt_ag_obj.strftime('%d/%m')} • {esc(ag.get('hora_agendamento', ''))}"
    else:
        topo_tempo = f"{esc(ag.get('hora_agendamento', ''))}"

    if concluida:
        card_cls, title_cls, sub_cls = "cv-card-green", "cv-card-green-title", "cv-card-green-sub"
    elif alerta_vermelho:
        card_cls, title_cls, sub_cls = "cv-card-late", "cv-card-late-title", "cv-card-late-sub"
    elif pre_agendada:
        card_cls, title_cls, sub_cls = "cv-card-pre", "cv-card-title", "cv-card-sub"
    elif eh_mais_proximo:
        card_cls, title_cls, sub_cls = "cv-card-closest", "cv-card-title", "cv-card-sub"
    elif eh_rastreamento:
        card_cls, title_cls, sub_cls = "cv-card-booked-red", "cv-card-title", "cv-card-sub"
    else:
        card_cls, title_cls, sub_cls = "cv-card-booked", "cv-card-title", "cv-card-sub"

    veic_txt = (ag.get("veiculo") or "").strip()
    placa_txt = (ag.get("placa") or "").strip()
    titulo_veic_placa = f"{esc(veic_txt)} • {esc(placa_txt)}" if placa_txt else esc(veic_txt or "Veículo a confirmar")

    partes_info = []
    if nome_cli:
        partes_info.append(f"👤 {esc(nome_cli)}")
    if tipo_serv_ag:
        partes_info.append(f"🔧 {esc(tipo_serv_ag)}")
    if ag.get("cliente_whatsapp"):
        partes_info.append(f"📞 {esc(ag.get('cliente_whatsapp'))}")
    linha_info = " • ".join(partes_info)

    end_html = f'<div class="{sub_cls}">📍 {esc(endereco_cli)}</div>' if endereco_cli else ""
    obs_html = f'<div class="{sub_cls}">📝 <strong>Obs.:</strong> {esc(obs_txt)}</div>' if obs_txt else ""
    links_row_html = f'<div class="cv-card-links-row">{wa_html}{maps_html}</div>' if (wa_html or maps_html) else ""

    render_html(
        f"""
        <div class="{card_cls}">
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px;">
                <span style="font-size:1.0rem;font-weight:800;">{topo_tempo}</span>
                {status_badge}
                {emp_badge_html}
                {origem_badge}
                {dist_badge_html}
            </div>
            <div class="{title_cls}">{titulo_veic_placa}</div>
            <div class="{sub_cls}">{linha_info}</div>
            {end_html}
            {obs_html}
            {links_row_html}
        </div>
        """
    )

    if not concluida:
        if pre_agendada:
            render_html('<span class="marker-green marker-hidden"></span>')
            if st.button("✅ Confirmar Contrato e Agendar", key=f"{card_uid}_conf_pre", use_container_width=True):
                try:
                    ag_conf = {**ag, "status": "Agendada"}
                    ev_id_conf, err_g = gcal_atualizar_evento(
                        ag.get("google_event_id"),
                        ag_conf,
                        mapa_empresas=mapa_empresas,
                        concluida=False,
                    )
                    upd_conf = {"status": "Agendada"}
                    if ev_id_conf:
                        upd_conf["google_event_id"] = ev_id_conf
                    supabase.table("agendamentos").update(upd_conf).eq("id", ag["id"]).execute()
                    limpar_cache_agendamentos()
                    st.session_state.aviso_sucesso = (
                        f"Contrato confirmado! Instalação de {nome_cli or 'cliente'} confirmada para "
                        f"{fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')} com alarmes no Google Agenda."
                    )
                    msg_conf_wa = (
                        f"{saudacao} Contrato confirmado com sucesso! Sua instalação do veículo {veic_txt}"
                        f"{f' (Placa {placa_txt})' if placa_txt else ''} está confirmada para o dia "
                        f"{fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}."
                    )
                    st.session_state.aviso_wa_acao = {
                        "tipo": "reagendamento",
                        "titulo": f"✅ Instalação confirmada para {fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}",
                        "subtitulo": f"{nome_cli or 'Cliente'} • {veic_txt} — toque abaixo para enviar a confirmação no WhatsApp:",
                        "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_conf_wa),
                        "rotulo": "💬 Enviar Confirmação no WhatsApp",
                    }
                    if err_g:
                        st.session_state.aviso_alerta = f"Confirmado no app, mas aviso no Google Agenda: {err_g}"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao confirmar contrato: {e}")
        elif sem_fin:
            bc1, bc2 = st.columns(2)
            with bc1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                render_html('<span class="marker-green marker-hidden"></span>')
                if st.button("✔ Concluir (Sem Cobrança)", key=f"{card_uid}_conc_rap", use_container_width=True):
                    try:
                        supabase.table("vistorias").insert(
                            {
                                "agendamento_id": ag["id"],
                                "empresa_id": None,
                                "empresa_nome": emp_nome,
                                "cliente_nome": nome_cli,
                                "endereco": endereco_cli,
                                "veiculo": ag.get("veiculo") or "",
                                "placa": (ag.get("placa") or "").upper(),
                                "data_vistoria": ag.get("data_agendamento", hoje_br().isoformat()),
                                "valor": 0.0,
                                "tipo_vistoria": tipo_serv_ag or "Instalação",
                                "foto_base64": None,
                                "status_pagamento": "Sem Cobrança",
                                "data_recebimento": None,
                            }
                        ).execute()
                        supabase.table("agendamentos").update({"status": "Concluida"}).eq("id", ag["id"]).execute()
                        if ag.get("google_event_id"):
                            gcal_atualizar_evento(ag.get("google_event_id"), ag, mapa_empresas=mapa_empresas, concluida=True)
                        limpar_cache_agendamentos()
                        limpar_cache_vistorias()
                        st.session_state.os_card_aberto_id = None
                        st.session_state.ag_edit_aberto_id = None
                        st.session_state.aviso_sucesso = f"Atendimento de {emp_nome} ({tipo_serv_ag or 'Rastreamento'}) concluído!"
                        st.rerun()
                    except Exception as e:
                        st.error(f"Erro ao concluir: {e}")
            with bc2:
                if st.button("▲ Fechar OS" if os_aberta_neste_card else "📋 Abrir OS (com foto)", key=f"{card_uid}_iniciar", type="secondary" if os_aberta_neste_card else "primary", use_container_width=True):
                    st.session_state.ag_edit_aberto_id = None
                    st.session_state.os_card_aberto_id = None if os_aberta_neste_card else card_uid
                    st.rerun()
        else:
            if st.button("▲ Fechar Ordem de Serviço" if os_aberta_neste_card else "📋 Abrir Ordem de Serviço →", key=f"{card_uid}_iniciar", type="secondary" if os_aberta_neste_card else "primary", use_container_width=True):
                st.session_state.ag_edit_aberto_id = None
                st.session_state.os_card_aberto_id = None if os_aberta_neste_card else card_uid
                st.rerun()

        if os_aberta_neste_card:
            render_formulario_os(mapa_empresas, nomes_empresas, chave_prefixo=f"inline_{card_uid}", ag=ag)

        lbl_edit_btn = "▲ Fechar Editar / Reagendar" if edit_aberto_neste_card else ("🔄 Reagendar / Editar ▾" if alerta_vermelho else "⚙️ Editar / Reagendar ▾")
        render_html('<span class="marker-drawer marker-hidden"></span>')
        if st.button(lbl_edit_btn, key=f"{card_uid}_toggle_edit", use_container_width=True):
            if edit_aberto_neste_card:
                st.session_state.ag_edit_aberto_id = None
            else:
                st.session_state.os_card_aberto_id = None
                st.session_state.ag_edit_aberto_id = card_uid
                st.session_state.ag_edit_modo = "Reagendar" if alerta_vermelho else "Corrigir"
            st.rerun()

        if edit_aberto_neste_card:
            render_painel_edicao_agendamento(ag, mapa_empresas, nomes_empresas, prefixo=prefixo)

    render_html('<div class="cv-card-sep"></div>')


def render_editor_os(vistoria: dict, mapa_empresas: dict, nomes_empresas: list, prefixo_key: str):
    ver_edit = st.session_state.fin_edit_ver
    emp_atual = vistoria.get("empresa_nome") or ""
    opcoes_emp = sorted({e for e in (nomes_empresas + [emp_atual]) if e})
    cat_emp = (mapa_empresas.get(emp_atual, {})).get("categoria_servico") or "Vistoria"
    opcoes_serv = TIPOS_RASTREAMENTO_OPCOES if cat_emp == "Rastreamento" else TIPOS_VISTORIA_OPCOES

    with st.form(f"edit_os_{prefixo_key}_{vistoria['id']}_{ver_edit}"):
        st.markdown(f"**OS #{vistoria['id']} — {vistoria.get('veiculo', '')} ({vistoria.get('placa', '')})**")

        if opcoes_emp:
            e_emp = st.selectbox("Empresa", opcoes_emp, index=opcoes_emp.index(emp_atual) if emp_atual in opcoes_emp else 0)
        else:
            e_emp = st.text_input("Empresa", value=emp_atual)

        c1, c2 = st.columns(2)
        with c1:
            e_cli = st.text_input("Cliente / Segurado", value=vistoria.get("cliente_nome") or "")
        with c2:
            e_veic = st.text_input("Veículo", value=vistoria.get("veiculo") or "")

        e_end = st.text_input("Endereço do Cliente", value=vistoria.get("endereco") or "")

        c3, c4 = st.columns(2)
        with c3:
            e_placa = st.text_input("Placa", value=vistoria.get("placa") or "")
        with c4:
            e_data = st.date_input("Data", value=parse_data(vistoria.get("data_vistoria")), format="DD/MM/YYYY")

        c5, c6, c7 = st.columns(3)
        with c5:
            e_valor = st.number_input("Valor (R$)", min_value=0.0, value=float(vistoria.get("valor") or 0.0), step=1.0, format="%.2f")
        with c6:
            todas_op_serv = opcoes_serv + [o for o in (TIPOS_VISTORIA_OPCOES + TIPOS_RASTREAMENTO_OPCOES) if o not in opcoes_serv]
            serv_atual = extrair_servico_os(vistoria.get("tipo_vistoria"), cat_emp)
            e_serv = st.selectbox("Tipo de Serviço", todas_op_serv, index=todas_op_serv.index(serv_atual) if serv_atual in todas_op_serv else 0)
        with c7:
            statuses = ["Pendente", "Recebido", "Sem Cobrança"]
            s_atual = vistoria.get("status_pagamento") or "Pendente"
            e_status = st.selectbox("Status", statuses, index=statuses.index(s_atual) if s_atual in statuses else 0)

        b1, b2 = st.columns(2)
        with b1:
            salvar_ed = st.form_submit_button("💾 Salvar Correção", type="primary", use_container_width=True)
        with b2:
            excluir_os = st.form_submit_button("🗑️ Excluir OS", use_container_width=True)

        if salvar_ed:
            if not e_emp.strip() or not e_veic.strip() or not e_placa.strip():
                st.warning("Preencha Empresa, Veículo e Placa.")
            else:
                nova_data_rec = vistoria.get("data_recebimento")
                if e_status == "Recebido" and not nova_data_rec:
                    nova_data_rec = hoje_br().isoformat()
                elif e_status != "Recebido":
                    nova_data_rec = None
                try:
                    supabase.table("vistorias").update(
                        {
                            "empresa_nome": e_emp.strip(),
                            "cliente_nome": e_cli.strip(),
                            "endereco": e_end.strip(),
                            "veiculo": e_veic.strip(),
                            "placa": e_placa.strip().upper(),
                            "data_vistoria": e_data.isoformat(),
                            "valor": 0.0 if e_status == "Sem Cobrança" else float(e_valor),
                            "tipo_vistoria": e_serv,
                            "status_pagamento": e_status,
                            "data_recebimento": nova_data_rec,
                        }
                    ).eq("id", vistoria["id"]).execute()
                    limpar_cache_vistorias()
                    st.session_state.pdfs_prontos.pop(vistoria["id"], None)
                    st.session_state.fin_edit_ver += 1
                    st.session_state.aviso_sucesso = f"OS #{vistoria['id']} atualizada com sucesso!"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao atualizar OS: {e}")

        if excluir_os:
            try:
                supabase.table("vistorias").delete().eq("id", vistoria["id"]).execute()
                limpar_cache_vistorias()
                st.session_state.pdfs_prontos.pop(vistoria["id"], None)
                st.session_state.os_concl_aberto_id = None
                st.session_state.pdf_card_aberto_id = None
                st.session_state.fin_edit_ver += 1
                st.session_state.aviso_sucesso = f"OS #{vistoria['id']} excluída com sucesso!"
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao excluir OS: {e}")


# =========================================================
# GERADORES DE PDF (CORRIGIDO + CACHE)
# =========================================================
def gerar_pdf_individual(vistoria: dict, foto_base64: str = None) -> bytes:
    pdf = FPDF()
    pdf.set_margins(12, 12, 12)
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=22)

    pdf.set_fill_color(78, 26, 107)
    pdf.rect(0, 0, 210, 28, "F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 16)
    pdf.set_xy(12, 7)
    pdf.cell(186, 8, limpar_latin1("CONTROLE DE VISTORIAS - ORDEM DE SERVIÇO"), border=0)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_xy(12, 16)
    pdf.cell(186, 6, limpar_latin1(f"Relatório Individual | OS #{vistoria.get('id', '')}"), border=0)

    pdf.set_text_color(31, 41, 55)
    pdf.set_xy(12, 36)

    campos = [
        ("Empresa Parceira", vistoria.get("empresa_nome", "-")),
        ("Cliente / Segurado", vistoria.get("cliente_nome") or "-"),
        ("Endereço", vistoria.get("endereco") or "-"),
        ("Veículo", vistoria.get("veiculo", "-")),
        ("Placa", vistoria.get("placa", "-")),
        ("Data", fmt_data_br(vistoria.get("data_vistoria"))),
        ("Tipo de Serviço", vistoria.get("tipo_vistoria", "Cautelar")),
        ("Valor do Serviço", "Sem Cobrança" if vistoria.get("status_pagamento") == "Sem Cobrança" else fmt_moeda(vistoria.get("valor", 0))),
        ("Status Financeiro", vistoria.get("status_pagamento", "Pendente")),
    ]
    if vistoria.get("data_recebimento"):
        campos.append(("Data do Recebimento", fmt_data_br(vistoria.get("data_recebimento"))))

    for rotulo, valor in campos:
        y_linha = pdf.get_y()
        if y_linha > 260:
            pdf.add_page()
            y_linha = pdf.get_y()
        pdf.set_xy(12, y_linha)
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(52, 8, limpar_latin1(f"{rotulo}:"), border=0)
        pdf.set_xy(64, y_linha)
        pdf.set_font("Helvetica", "", 11)
        pdf.multi_cell(134, 8, limpar_latin1(str(valor or "-").strip() or "-"), border=0)

    if foto_base64:
        pdf.ln(6)
        if pdf.get_y() > 175:
            pdf.add_page()
        pdf.set_x(12)
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(186, 8, limpar_latin1("Registro Fotográfico do Veículo"), border=0)
        pdf.ln(10)
        tmp_path = None
        try:
            img_bytes = base64_para_bytes(foto_base64)
            with Image.open(io.BytesIO(img_bytes)) as im_dim:
                iw, ih = im_dim.size
            largura_mm = 130.0
            altura_max_mm = max(40.0, 268.0 - pdf.get_y())
            if iw > 0 and ih > 0 and (largura_mm * (ih / iw)) > altura_max_mm:
                largura_mm = altura_max_mm * (iw / ih)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp:
                tmp.write(img_bytes)
                tmp_path = tmp.name
            pdf.image(tmp_path, x=15, y=pdf.get_y(), w=largura_mm)
        except Exception:
            pdf.set_x(12)
            pdf.set_font("Helvetica", "I", 10)
            pdf.cell(186, 8, limpar_latin1("Não foi possível embutir a imagem no PDF."), border=0)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)

    pdf.set_auto_page_break(auto=False)
    pdf.set_xy(12, 278)
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(107, 114, 128)
    pdf.cell(186, 8, limpar_latin1(f"Emitido em {agora_br().strftime('%d/%m/%Y %H:%M')} - Controle de Vistorias"), align="C")
    return bytes(pdf.output())


@st.cache_data(ttl=300, show_spinner=False)
def gerar_pdf_lote_cached(vistorias_json: str, titulo_periodo: str, empresa_filtro: str = "Todas") -> bytes:
    vistorias = json.loads(vistorias_json)
    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    pdf.set_fill_color(78, 26, 107)
    pdf.rect(0, 0, 210, 28, "F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 15)
    pdf.set_xy(12, 8)
    pdf.cell(0, 8, limpar_latin1("CONTROLE DE VISTORIAS - RELATÓRIO EM LOTE"), ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_x(12)
    pdf.cell(0, 6, limpar_latin1(f"Período: {titulo_periodo} | Empresa: {empresa_filtro}"), ln=True)

    pdf.set_text_color(31, 41, 55)
    pdf.ln(12)

    cobraveis = [v for v in vistorias if v.get("status_pagamento") != "Sem Cobrança"]
    total_geral = sum(float(v.get("valor") or 0) for v in cobraveis)
    total_recebido = sum(float(v.get("valor") or 0) for v in cobraveis if v.get("status_pagamento") == "Recebido")
    total_pendente = total_geral - total_recebido

    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(
        0,
        7,
        limpar_latin1(
            f"Qtd. OS: {len(vistorias)}   |   Total Cobrável: {fmt_moeda(total_geral)}   |   "
            f"Recebido: {fmt_moeda(total_recebido)}   |   Pendente: {fmt_moeda(total_pendente)}"
        ),
        ln=True,
    )
    pdf.ln(4)

    pdf.set_fill_color(239, 230, 248)
    pdf.set_text_color(78, 26, 107)
    pdf.set_font("Helvetica", "B", 8.5)
    for nome_col, largura in [("Data", 20), ("Empresa", 38), ("Veículo", 39), ("Placa", 21), ("Serviço", 30), ("Status", 22), ("Valor", 20)]:
        pdf.cell(largura, 8, limpar_latin1(nome_col), border=1, fill=True, align="C")
    pdf.ln()

    pdf.set_text_color(31, 41, 55)
    pdf.set_font("Helvetica", "", 8)
    for v in vistorias:
        st_p = str(v.get("status_pagamento", "Pendente"))
        val_txt = "-" if st_p == "Sem Cobrança" else fmt_moeda(v.get("valor", 0))
        pdf.cell(20, 7, limpar_latin1(fmt_data_br(v.get("data_vistoria"))), border=1, align="C")
        pdf.cell(38, 7, limpar_latin1(str(v.get("empresa_nome", ""))[:20]), border=1)
        pdf.cell(39, 7, limpar_latin1(str(v.get("veiculo", ""))[:21]), border=1)
        pdf.cell(21, 7, limpar_latin1(str(v.get("placa", "")).upper()[:10]), border=1, align="C")
        pdf.cell(30, 7, limpar_latin1(str(v.get("tipo_vistoria", "Cautelar"))[:17]), border=1, align="C")
        pdf.cell(22, 7, limpar_latin1(st_p[:12]), border=1, align="C")
        pdf.cell(20, 7, limpar_latin1(val_txt), border=1, align="R")
        pdf.ln()

    pdf.ln(5)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 7, limpar_latin1(f"Total Líquido do Relatório: {fmt_moeda(total_geral)}"), align="R")
    return bytes(pdf.output())


def gerar_pdf_lote(vistorias: list, titulo_periodo: str, empresa_filtro: str = "Todas") -> bytes:
    return gerar_pdf_lote_cached(json.dumps(vistorias, sort_keys=True, default=str), titulo_periodo, empresa_filtro)

# ===== FIM DA PARTE 2 — COLE A PARTE 3 LOGO ABAIXO =====
# =========================================================
# BOTÃO BOLINHA CLARO / ESCURO
# =========================================================
def botao_alternar_tema(key_suffix: str = "topo"):
    eh_escuro = st.session_state.tema == "escuro"
    dica = "Modo Escuro (toque para mudar para Claro)" if eh_escuro else "Modo Claro (toque para mudar para Escuro)"
    render_html('<span class="marker-theme-dot marker-hidden"></span>')
    if st.button("\u00A0", key=f"toggle_tema_{key_suffix}", help=dica):
        st.session_state.tema = "claro" if eh_escuro else "escuro"
        st.rerun()


# =========================================================
# TELA 1: LOGIN
# =========================================================
def tela_login():
    t1, t2 = st.columns([5, 0.7])
    with t1:
        render_html('<span class="cv-login-top-marker marker-hidden"></span>')
    with t2:
        botao_alternar_tema("login")

    render_html(
        """
        <div class="login-box">
            <div class="login-icon">🚗</div>
            <h1 class="login-title">Controle de Vistorias</h1>
            <div class="login-sub-title">Acesso / Login</div>
            <div class="login-sub">Entre com as suas credenciais para continuar</div>
        </div>
        """
    )

    _, col_centro, _ = st.columns([0.08, 0.84, 0.08])
    with col_centro:
        if st.session_state.get("aviso_expirado"):
            st.info("⏱️ Sua sessão expirou após 1 hora de inatividade. Entre novamente.")
            st.session_state.aviso_expirado = False

        with st.form("form_login"):
            usuario = st.text_input("Usuário")
            senha = st.text_input("Senha", type="password")
            lembrar = st.checkbox("Manter conectado (1 hora de inatividade)", value=True)
            if st.form_submit_button("Entrar →", type="primary", use_container_width=True):
                if usuario.strip().lower() == LOGIN_USUARIO.lower() and senha.strip() == LOGIN_SENHA:
                    st.session_state.autenticado = True
                    st.session_state.manter_conectado = lembrar
                    st.session_state.ultimo_acesso = int(time_mod.time())
                    st.session_state.pagina = "Agenda"
                    if lembrar:
                        _definir_token_url(_criar_token_sessao())
                    else:
                        _limpar_token_url()
                    st.rerun()
                else:
                    st.error("Usuário ou senha inválidos. Verifique e tente novamente.")

        render_html("<p style='text-align:center;color:var(--muted);font-size:0.8rem;margin-top:16px;'>Vistorias Pro • AD Vistoria</p>")


# =========================================================
# TELA PERFIL
# =========================================================
def tela_perfil():
    mostrar_aviso_pendente()
    render_html('<div class="cv-day-summary-slim">👤 Meu Perfil & Ponto Base</div>')

    perfil = carregar_perfil()
    if perfil.get("_erro_tabela"):
        st.warning("Tabela `vistorias_perfil` ainda não encontrada no Supabase.")
        return

    with st.form("form_perfil_usuario"):
        st.markdown("**Dados do Vistoriador / Ponto de Partida**")
        p_nome = st.text_input("Seu Nome", value=perfil.get("nome") or "")
        p_tel = st.text_input("Seu Telefone / WhatsApp", value=perfil.get("telefone") or "")
        p_base = st.text_input("Ponto Base (Rua, Bairro, Cidade - UF ou CEP)", value=perfil.get("ponto_base") or "")
        if st.form_submit_button("💾 Salvar Perfil", type="primary", use_container_width=True):
            payload = {
                "nome": p_nome.strip(),
                "telefone": p_tel.strip(),
                "ponto_base": p_base.strip(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                if perfil.get("id"):
                    supabase.table("vistorias_perfil").update(payload).eq("id", perfil["id"]).execute()
                else:
                    supabase.table("vistorias_perfil").insert(payload).execute()
                GEO_STORE["geo"].clear()
                GEO_STORE["rota"].clear()
                limpar_cache_perfil()
                st.session_state.aviso_sucesso = "Perfil e Ponto Base salvos com sucesso!"
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao salvar perfil: {e}")

    base_atual = (perfil.get("ponto_base") or "").strip()
    if base_atual:
        if geocodificar_endereco(base_atual):
            render_html(
                f"""
                <div class="cv-card-green">
                    <div class="cv-card-green-title">✅ Ponto Base localizado no mapa</div>
                    <div class="cv-card-green-sub">
                        📍 {esc(base_atual)}<br>
                        As distâncias (km e tempo) usam este endereço como referência. Ao tocar em <strong>🗺️ Rota</strong>, o GPS usa sua localização atual.
                    </div>
                </div>
                """
            )
        else:
            st.warning("Não consegui localizar esse endereço exato no mapa. Tente colocar Rua, Bairro, Cidade - RN (ou o CEP).")
    else:
        st.info("Cadastre seu Ponto Base acima para ver a distância em km e minutos de cada atendimento.")

    render_html('<div class="cv-card-sep"></div>')
    if get_gcal_service():
        render_html(
            f"""
            <div class="cv-card-green">
                <div class="cv-card-green-title">📆 Google Agenda conectado</div>
                <div class="cv-card-green-sub">
                    Agenda sincronizada: <strong>{esc(get_gcal_calendar_id())}</strong><br>
                    🔔 Alarmes automáticos no celular: <strong>12h, 2h e 30 min antes</strong>.<br>
                    Horário técnico: Segunda a Sábado, blocos de 1h30 (07:00 às 17:30 • almoço 11:30 às 13:00).
                </div>
            </div>
            """
        )
    else:
        st.warning("Google Agenda ainda não conectado. Verifique `GOOGLE_CREDENTIALS_JSON` nos Secrets e as bibliotecas no `requirements.txt`.")


# =========================================================
# RADAR: PRÓXIMO ATENDIMENTO + PRÓXIMOS DIAS + RESUMO EMPRESAS
# =========================================================
def _formatar_contagem_regressiva(dt_ag: datetime, agora: datetime):
    diff_min = int((dt_ag - agora).total_seconds() // 60)
    hoje = agora.date()
    amanha = hoje + timedelta(days=1)

    if diff_min < -1:
        atraso = abs(diff_min)
        if atraso < 60:
            return f"⚠️ Atrasado há {atraso} min", True
        h, m = atraso // 60, atraso % 60
        return (f"⚠️ Atrasado há {h}h{m:02d}" if m else f"⚠️ Atrasado há {h}h"), True

    if diff_min <= 5:
        return "🚨 Começa agora", False
    if diff_min < 60:
        return f"⏳ Em {diff_min} min", False
    if dt_ag.date() == hoje:
        h, m = diff_min // 60, diff_min % 60
        return (f"⏳ Em {h}h{m:02d}" if m else f"⏳ Em {h}h"), False
    if dt_ag.date() == amanha:
        return f"📅 Amanhã • {dt_ag.strftime('%H:%M')}", False
    return f"📅 {DIAS_SEMANA_CURTO[dt_ag.weekday()]} {dt_ag.strftime('%d/%m')} • {dt_ag.strftime('%H:%M')}", False


def render_destaque_proximo_atendimento(todos_agendamentos: list, mapa_empresas: dict, ponto_base: str):
    agora = agora_br()
    hoje_iso = agora.date().isoformat()
    candidatos = [
        ag for ag in todos_agendamentos
        if agendamento_ativo(ag) and str(ag.get("data_agendamento", ""))[:10] >= hoje_iso
    ]
    if not candidatos:
        return

    candidatos.sort(key=lambda a: (str(a.get("data_agendamento", ""))[:10], normalizar_hora(a.get("hora_agendamento"))))
    prox = candidatos[0]

    dt_d = parse_data(prox.get("data_agendamento"))
    dt_h = parse_hora(prox.get("hora_agendamento"))
    dt_ag = datetime(dt_d.year, dt_d.month, dt_d.day, dt_h.hour, dt_h.minute, tzinfo=FUSO_BR)
    texto_contagem, esta_atrasado = _formatar_contagem_regressiva(dt_ag, agora)

    emp_nome = prox.get("empresa_nome", "")
    emp_info = mapa_empresas.get(emp_nome, {})
    cat_emp = emp_info.get("categoria_servico") or (
        "Rastreamento" if "ad rastreamento" in emp_nome.lower() else "Vistoria"
    )
    eh_rastreamento = not eh_servico_vistoria(prox, mapa_empresas)
    badge_cls = "cv-badge-red" if eh_rastreamento else "cv-badge-purple"
    emp_badge_html = html_badge_empresa(emp_nome, mapa_empresas, badge_cls)
    pre_badge_html = '<span class="cv-badge-amber">⏳ Pré-agendado</span>' if prox.get("status") == "Pré-agendada" else ""

    veic_txt = (prox.get("veiculo") or "").strip()
    placa_txt = (prox.get("placa") or "").strip()
    titulo_veic = f"{esc(veic_txt)} • {esc(placa_txt)}" if placa_txt else esc(veic_txt or "Veículo a confirmar")
    serv_txt = (prox.get("tipo_servico") or "").strip()
    cli_txt = (prox.get("cliente_nome") or "").strip()
    end_txt = (prox.get("endereco") or "").strip()

    dist_info = calcular_distancia_rota(ponto_base, end_txt) if (ponto_base and end_txt) else None
    partes_sub = []
    if serv_txt:
        partes_sub.append(esc(serv_txt))
    if cli_txt:
        partes_sub.append(esc(cli_txt))
    if end_txt:
        tempo_str = f" (~{fmt_tempo(dist_info['minutos'])})" if dist_info else ""
        partes_sub.append(f"📍 {esc(end_txt)}{tempo_str}")
    linha_sub = " • ".join(partes_sub)

    if prox.get("status") == "Pré-agendada":
        msg_cam = mensagem_pre_agendamento_whatsapp(
            cli_txt, veic_txt, placa_txt, prox.get("data_agendamento", ""), prox.get("hora_agendamento", ""), prox.get("observacao", "")
        )
        rotulo_wa_prox = "💬 Pedir Docs / Contrato"
    else:
        msg_cam = mensagem_a_caminho_whatsapp(cli_txt, cat_emp, serv_txt, veic_txt, placa_txt)
        rotulo_wa_prox = "💬 A caminho"

    wa_url = link_whatsapp_com_fallback(prox.get("cliente_whatsapp", ""), msg_cam)
    maps_url = link_rota_maps(end_txt)
    maps_html = f'<a class="maps-btn-wide" href="{maps_url}" target="_blank">🗺️ Abrir Rota</a>' if maps_url else ""

    card_cls = "cv-next-card-late" if esta_atrasado else "cv-next-card"
    kicker_txt = "🚨 ATENDIMENTO EM ATRASO" if esta_atrasado else "🔔 PRÓXIMO ATENDIMENTO"
    pill_cls = "cv-badge-danger" if esta_atrasado else "cv-next-countdown"
    title_cls = "cv-card-late-title" if esta_atrasado else "cv-card-title"
    sub_cls = "cv-card-late-sub" if esta_atrasado else "cv-card-sub"
    hora_label = normalizar_hora(prox.get("hora_agendamento"))

    render_html(
        f"""
        <div class="{card_cls}">
            <div class="cv-next-top">
                <span class="cv-next-kicker">{kicker_txt}</span>
                <span class="{pill_cls}">{esc(texto_contagem)}</span>
            </div>
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px;">
                <span style="font-size:1.08rem;font-weight:800;">{hora_label}</span>
                {emp_badge_html}
                {pre_badge_html}
            </div>
            <div class="{title_cls}">{titulo_veic}</div>
            <div class="{sub_cls}">{linha_sub}</div>
            <div class="cv-card-links-row">
                <a class="wa-btn-wide" href="{wa_url}" target="_blank">{rotulo_wa_prox}</a>
                {maps_html}
            </div>
        </div>
        """
    )


def render_radar_proximos_dias(todos_agendamentos: list, mapa_empresas: dict):
    hoje = hoje_br()
    amanha = hoje + timedelta(days=1)
    hoje_iso = hoje.isoformat()

    por_dia = {}
    for ag in todos_agendamentos:
        if not agendamento_ativo(ag):
            continue
        dt_iso = str(ag.get("data_agendamento", ""))[:10]
        if dt_iso >= hoje_iso:
            por_dia.setdefault(dt_iso, []).append(ag)

    datas_ordenadas = sorted(por_dia.keys())[:6]

    with st.container(border=True):
        render_html(
            """
            <div class="cv-radar-head">
                <span class="cv-radar-title">📋 Radar: Próximos Dias</span>
                <span class="cv-radar-alarm-pill">🔔 Alarmes: 12h, 2h e 30m</span>
            </div>
            """
        )
        if not datas_ordenadas:
            st.caption("Nenhum agendamento futuro registrado nos próximos dias.")
            return

        for idx_r, dt_iso in enumerate(datas_ordenadas):
            dt_obj = parse_data(dt_iso)
            lista = sorted(por_dia[dt_iso], key=lambda a: normalizar_hora(a.get("hora_agendamento")))

            tem_vist = any(eh_servico_vistoria(a, mapa_empresas) for a in lista)
            tem_rast = any(not eh_servico_vistoria(a, mapa_empresas) for a in lista)
            dots_dia = (" 🟣" if tem_vist else "") + (" 🔴" if tem_rast else "")

            if dt_obj == hoje:
                nome_dia = f"Hoje ({DIAS_SEMANA_CURTO[dt_obj.weekday()]} {dt_obj.strftime('%d/%m')})"
            elif dt_obj == amanha:
                nome_dia = f"Amanhã ({DIAS_SEMANA_CURTO[dt_obj.weekday()]} {dt_obj.strftime('%d/%m')})"
            else:
                nome_dia = f"{DIAS_SEMANA_RADAR[dt_obj.weekday()]} ({dt_obj.strftime('%d/%m')})"

            horarios_bolinhas = " • ".join(
                f"{normalizar_hora(a.get('hora_agendamento'))} {'⏳' if a.get('status') == 'Pré-agendada' else ('🟣' if eh_servico_vistoria(a, mapa_empresas) else '🔴')}"
                for a in lista
            )
            primeiro_h = normalizar_hora(lista[0].get("hora_agendamento"))[:2] + "h"
            rotulo_btn = f"{len(lista)} hoje ›" if dt_obj == hoje else f"{len(lista)} • 1º às {primeiro_h} ›"

            c_info, c_go = st.columns([3.2, 1.35])
            with c_info:
                render_html('<span class="cv-radar-row-marker marker-hidden"></span>')
                render_html(
                    f'<div class="cv-radar-day-title">{esc(nome_dia)}{dots_dia}</div>'
                    f'<div class="cv-radar-times">{horarios_bolinhas}</div>'
                )
            with c_go:
                if st.button(rotulo_btn, key=f"radar_ir_{dt_iso}", use_container_width=True):
                    st.session_state.os_card_aberto_id = None
                    st.session_state.ag_edit_aberto_id = None
                    st.session_state.cal_filtro_emp = None
                    st.session_state.cal_data_selecionada = dt_obj
                    st.session_state.cal_mes = dt_obj.month
                    st.session_state.cal_ano = dt_obj.year
                    if dt_obj == hoje:
                        st.session_state.agenda_filtro = "Hoje"
                    elif dt_obj == amanha:
                        st.session_state.agenda_filtro = "Amanhã"
                    else:
                        st.session_state.agenda_filtro = "Calendário"
                    st.rerun()

            if idx_r < len(datas_ordenadas) - 1:
                render_html('<div class="cv-radar-divider"></div>')


def render_resumo_por_empresa(todos_agendamentos: list, mapa_empresas: dict):
    """Gaveta retrátil na aba Agenda com botões clicáveis por empresa que filtram o Calendário."""
    hoje = hoje_br()
    inicio_sem = hoje - timedelta(days=hoje.weekday())
    sab_sem = inicio_sem + timedelta(days=5)
    fim_sem = inicio_sem + timedelta(days=6)
    inicio_prox_sem = fim_sem + timedelta(days=1)
    sab_prox_sem = inicio_prox_sem + timedelta(days=5)
    fim_prox_sem = inicio_prox_sem + timedelta(days=6)

    vistorias_mes = carregar_vistorias(hoje.year, hoje.month)
    stats = {}

    def _garantir_emp(nome_emp: str, eh_rast: bool):
        chave = (nome_emp or "Sem empresa").strip() or "Sem empresa"
        if chave not in stats:
            stats[chave] = {
                "esta_sem": 0,
                "prox_sem": 0,
                "concluidas": 0,
                "datas_sem": [],
                "datas_prox": [],
                "datas_concl": [],
                "tipos_pend": {},
                "tipos_concl": {},
                "eh_rast": eh_rast,
            }
        elif eh_rast:
            stats[chave]["eh_rast"] = True
        return stats[chave]

    for ag in todos_agendamentos:
        if not agendamento_ativo(ag):
            continue
        dt_iso = str(ag.get("data_agendamento", ""))[:10]
        if not dt_iso:
            continue
        na_sem = inicio_sem.isoformat() <= dt_iso <= fim_sem.isoformat()
        na_prox = inicio_prox_sem.isoformat() <= dt_iso <= fim_prox_sem.isoformat()
        if not (na_sem or na_prox):
            continue

        emp_nome = (ag.get("empresa_nome") or "Sem empresa").strip()
        eh_rast = not eh_servico_vistoria(ag, mapa_empresas)
        st_e = _garantir_emp(emp_nome, eh_rast)
        if na_sem:
            st_e["esta_sem"] += 1
            st_e["datas_sem"].append(dt_iso)
        else:
            st_e["prox_sem"] += 1
            st_e["datas_prox"].append(dt_iso)

        tipo_lbl = (ag.get("tipo_servico") or "").strip()
        if not tipo_lbl:
            tipo_lbl = "Rastreamento" if eh_rast else "Vistoria"
        st_e["tipos_pend"][tipo_lbl] = st_e["tipos_pend"].get(tipo_lbl, 0) + 1

    for v in vistorias_mes:
        emp_nome = (v.get("empresa_nome") or "Sem empresa").strip()
        eh_rast = not eh_servico_vistoria(v, mapa_empresas)
        st_e = _garantir_emp(emp_nome, eh_rast)
        st_e["concluidas"] += 1
        dt_v = str(v.get("data_vistoria", ""))[:10]
        if dt_v:
            st_e["datas_concl"].append(dt_v)
        tipo_raw = str(v.get("tipo_vistoria") or "").split("(")[0].strip()
        tipo_lbl = tipo_raw or ("Rastreamento" if eh_rast else "Vistoria")
        st_e["tipos_concl"][tipo_lbl] = st_e["tipos_concl"].get(tipo_lbl, 0) + 1

    total_a_fazer = sum(d["esta_sem"] + d["prox_sem"] for d in stats.values())
    total_concl = sum(d["concluidas"] for d in stats.values())
    total_geral = total_a_fazer + total_concl

    titulo_gaveta = f"📊 Resumo por Empresa • {total_a_fazer} a fazer • {total_concl} concluída(s)"

    with st.expander(titulo_gaveta, expanded=False):
        render_html('<span class="cv-emp-summary-marker marker-hidden"></span>')
        st.caption(
            f"Toque nos bloquinhos abaixo para abrir o Calendário filtrado — "
            f"Esta semana ({inicio_sem.strftime('%d/%m')} a {sab_sem.strftime('%d/%m')}), "
            f"próxima ({inicio_prox_sem.strftime('%d/%m')} a {sab_prox_sem.strftime('%d/%m')}) "
            f"e concluídas de {MESES_PT[hoje.month]}."
        )

        if not stats:
            st.info("Nenhum atendimento agendado nestas duas semanas ou concluído neste mês.")
            return

        render_html(
            f"""
            <div class="cv-emp-summary-pills">
                <span class="cv-emp-pill-todo">A fazer: {total_a_fazer}</span>
                <span class="cv-emp-pill-done">Concluídas: {total_concl}</span>
                <span class="cv-emp-pill-total">Total: {total_geral}</span>
            </div>
            """
        )

        empresas_ord = sorted(
            stats.items(),
            key=lambda kv: (-(kv[1]["esta_sem"] + kv[1]["prox_sem"]), -(kv[1]["esta_sem"] + kv[1]["prox_sem"] + kv[1]["concluidas"]), kv[0].lower()),
        )

        def _abrir_cal_filtrado(emp_alvo: str, tipo_f: str, ini_d: date, fim_d: date, rotulo_f: str, datas_lista: list, eh_rast_f: bool):
            alvo_dt = parse_data(min(datas_lista)) if datas_lista else ini_d
            st.session_state.os_card_aberto_id = None
            st.session_state.ag_edit_aberto_id = None
            st.session_state.os_concl_aberto_id = None
            st.session_state.agenda_filtro = "Calendário"
            st.session_state.cal_mes = alvo_dt.month
            st.session_state.cal_ano = alvo_dt.year
            st.session_state.cal_data_selecionada = alvo_dt
            st.session_state.cal_filtro_emp = {
                "empresa": emp_alvo,
                "tipo": tipo_f,
                "inicio": ini_d.isoformat(),
                "fim": fim_d.isoformat(),
                "ano": hoje.year,
                "mes": hoje.month,
                "rotulo": rotulo_f,
                "eh_rast": eh_rast_f,
                "dia_foco": None,
            }
            st.rerun()

        for idx_emp, (emp_nome, d) in enumerate(empresas_ord):
            total_emp = d["esta_sem"] + d["prox_sem"] + d["concluidas"]
            badge_cls = "cv-badge-red" if d["eh_rast"] else "cv-badge-purple"
            marker_card = "cv-emp-card-red" if d["eh_rast"] else "cv-emp-card-purple"
            emp_badge_html = html_badge_empresa(emp_nome, mapa_empresas, badge_cls)

            if d["tipos_pend"]:
                partes_tipos = [
                    f"<strong>{qtd}</strong> {esc(nome_t)}"
                    for nome_t, qtd in sorted(d["tipos_pend"].items(), key=lambda x: (-x[1], x[0]))
                ]
                linha_tipos = " • ".join(partes_tipos)
            elif d["tipos_concl"]:
                partes_tipos = [
                    f"<strong>{qtd}</strong> {esc(nome_t)}"
                    for nome_t, qtd in sorted(d["tipos_concl"].items(), key=lambda x: (-x[1], x[0]))
                ]
                linha_tipos = "Concluídas no mês: " + " • ".join(partes_tipos)
            else:
                linha_tipos = "Sem atendimentos no período"

            with st.container(border=True):
                render_html(
                    f"""
                    <span class="{marker_card} marker-hidden"></span>
                    <div class="cv-emp-mini-head">
                        <div>{emp_badge_html}</div>
                        <span class="cv-emp-mini-total">Total: {total_emp}</span>
                    </div>
                    <div class="cv-emp-mini-types">{linha_tipos}</div>
                    """
                )

                b_sem, b_prox, b_conc = st.columns(3)
                with b_sem:
                    render_html('<span class="cv-emp-stat-row-marker marker-hidden"></span>')
                    if st.button(
                        f"📅 Esta semana\n{d['esta_sem']}",
                        key=f"emp_stat_sem_{idx_emp}",
                        disabled=(d["esta_sem"] == 0),
                        help=f"Ver dias de {emp_nome} nesta semana no Calendário",
                        use_container_width=True,
                    ):
                        _abrir_cal_filtrado(
                            emp_nome,
                            "esta_semana",
                            inicio_sem,
                            fim_sem,
                            f"Esta semana ({inicio_sem.strftime('%d/%m')} a {sab_sem.strftime('%d/%m')})",
                            d["datas_sem"],
                            d["eh_rast"],
                        )
                with b_prox:
                    if st.button(
                        f"📆 Próxima sem.\n{d['prox_sem']}",
                        key=f"emp_stat_prox_{idx_emp}",
                        disabled=(d["prox_sem"] == 0),
                        help=f"Ver dias de {emp_nome} na próxima semana no Calendário",
                        use_container_width=True,
                    ):
                        _abrir_cal_filtrado(
                            emp_nome,
                            "prox_semana",
                            inicio_prox_sem,
                            fim_prox_sem,
                            f"Próxima semana ({inicio_prox_sem.strftime('%d/%m')} a {sab_prox_sem.strftime('%d/%m')})",
                            d["datas_prox"],
                            d["eh_rast"],
                        )
                with b_conc:
                    if st.button(
                        f"✅ Concluídas\n{d['concluidas']}",
                        key=f"emp_stat_conc_{idx_emp}",
                        disabled=(d["concluidas"] == 0),
                        help=f"Ver serviços concluídos de {emp_nome} em {MESES_PT[hoje.month]}",
                        use_container_width=True,
                    ):
                        ini_mes = date(hoje.year, hoje.month, 1)
                        ultimo_dia = calendar.monthrange(hoje.year, hoje.month)[1]
                        fim_mes = date(hoje.year, hoje.month, ultimo_dia)
                        _abrir_cal_filtrado(
                            emp_nome,
                            "concluidas",
                            ini_mes,
                            fim_mes,
                            f"Concluídas em {MESES_PT[hoje.month]}/{hoje.year}",
                            d["datas_concl"],
                            d["eh_rast"],
                        )


# =========================================================
# GERENCIADOR DE FERIADOS E DIAS SEM ATENDIMENTO
# =========================================================
def render_gerenciador_feriados(feriados: list, contexto: str = "cal"):
    """Gaveta na Agenda para liberar/fechar atendimento em feriados e cadastrar novas datas."""
    hoje = hoje_br()
    ver_f = st.session_state.form_fer_ver

    feriados_ativos = [
        f for f in feriados
        if f.get("recorrente") or parse_data(f.get("data_especifica")) >= hoje
    ]
    qtd_fechados = sum(1 for f in feriados_ativos if not bool(f.get("trabalhar")))
    qtd_abertos = sum(1 for f in feriados_ativos if bool(f.get("trabalhar")))

    titulo_exp = f"🚫 Feriados e Folgas • {qtd_fechados} fechado(s) • {qtd_abertos} liberado(s)"

    with st.expander(titulo_exp, expanded=False):
        render_html('<span class="cv-fer-expander-marker marker-hidden"></span>')
        st.caption(
            "Os feriados ficam bloqueados por padrão no app e no site. "
            "Ative **Trabalhar neste feriado** quando quiser liberar a data (o site passa a mostrar como feriado com atendimento)."
        )

        f_col1, f_col2 = st.columns([2.1, 1.4])
        with f_col1:
            termo_fer = st.text_input(
                "Buscar feriado",
                placeholder="🔍 Buscar feriado (ex: Natal, 01/01, Carnaval)...",
                label_visibility="collapsed",
                key=f"fer_busca_{contexto}",
            ).strip()
        with f_col2:
            filtro_st_fer = st.selectbox(
                "Filtro status feriado",
                ["Todos", "Fechados", "Liberados"],
                label_visibility="collapsed",
                key=f"fer_status_flt_{contexto}",
            )

        ordenados = sorted(feriados_ativos, key=lambda x: proxima_ocorrencia_feriado(x, hoje))
        filtrados = []
        t_norm = normalizar_busca(termo_fer)
        for fer in ordenados:
            trab = bool(fer.get("trabalhar"))
            if filtro_st_fer == "Fechados" and trab:
                continue
            if filtro_st_fer == "Liberados" and not trab:
                continue
            if fer.get("recorrente"):
                dt_label = f"{int(fer.get('dia') or 1):02d}/{int(fer.get('mes') or 1):02d}"
            else:
                dt_label = fmt_data_br(fer.get("data_especifica"))
            if t_norm:
                base_f = normalizar_busca(f"{dt_label} {fer.get('descricao', '')}")
                if not all(p in base_f for p in t_norm.split()):
                    continue
            filtrados.append((fer, dt_label))

        if not filtrados:
            st.info("Nenhum feriado encontrado com este filtro.")
        else:
            for fer, dt_label in filtrados:
                trab = bool(fer.get("trabalhar"))
                eh_rec = bool(fer.get("recorrente"))
                marker_c = "cv-fer-card-open" if trab else "cv-fer-card-closed"
                st_badge = (
                    '<span class="cv-badge-green">✅ Feriado com Atendimento</span>'
                    if trab
                    else '<span class="cv-badge-red">🚫 Fechado (Feriado)</span>'
                )
                rec_badge = '<span class="cv-badge-purple">Todo ano</span>' if eh_rec else '<span class="cv-badge-amber">Data fixa</span>'

                with st.container(border=True):
                    render_html(
                        f"""
                        <span class="{marker_c} marker-hidden"></span>
                        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px;">
                            <span style="font-weight:800;font-size:0.93rem;color:var(--text);">📅 {esc(dt_label)} — {esc(fer.get('descricao', ''))}</span>
                            <div style="display:flex;gap:5px;flex-wrap:wrap;">{rec_badge}{st_badge}</div>
                        </div>
                        """
                    )

                    c_tog, c_del = st.columns([4.2, 0.8])
                    with c_tog:
                        render_html('<span class="cv-fer-ctrl-marker marker-hidden"></span>')
                        novo_trab = st.toggle(
                            "Trabalhar neste feriado",
                            value=trab,
                            key=f"fer_tog_{contexto}_{fer['id']}_{ver_f}",
                        )
                        if novo_trab != trab:
                            try:
                                supabase.table("vistorias_feriados").update({"trabalhar": novo_trab}).eq("id", fer["id"]).execute()
                                limpar_cache_feriados()
                                st.session_state.form_fer_ver += 1
                                st.session_state.aviso_sucesso = (
                                    f"Agenda liberada para {dt_label} ({fer.get('descricao', '')}) no app e no site!"
                                    if novo_trab
                                    else f"Feriado {dt_label} ({fer.get('descricao', '')}) fechado novamente no app e no site."
                                )
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao atualizar feriado: {e}")
                    with c_del:
                        if st.button("🗑️", key=f"fer_del_{contexto}_{fer['id']}_{ver_f}", help="Remover feriado", use_container_width=True):
                            try:
                                supabase.table("vistorias_feriados").delete().eq("id", fer["id"]).execute()
                                limpar_cache_feriados()
                                st.session_state.form_fer_ver += 1
                                st.session_state.aviso_sucesso = f"Feriado '{fer.get('descricao', '')}' removido."
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao remover feriado: {e}")

        st.markdown("---")
        st.markdown("**➕ Cadastrar Feriado, Ponto Facultativo ou Folga**")
        nf_desc = st.text_input(
            "Descrição do feriado / folga",
            placeholder="Ex: Recesso de fim de ano, Feriado Municipal, Folga técnica",
            key=f"nf_desc_{contexto}_{ver_f}",
        )
        nf_c1, nf_c2 = st.columns(2)
        with nf_c1:
            Cole esta **Parte 3** logo abaixo da linha `# ===== FIM DA PARTE 2 — COLE A PARTE 3 LOGO ABAIXO =====`:

### App Streamlit (`app.py`) — Parte 3 de 4

```python
# =========================================================
# BOTÃO BOLINHA CLARO / ESCURO
# =========================================================
def botao_alternar_tema(key_suffix: str = "topo"):
    eh_escuro = st.session_state.tema == "escuro"
    dica = "Modo Escuro (toque para mudar para Claro)" if eh_escuro else "Modo Claro (toque para mudar para Escuro)"
    render_html('<span class="marker-theme-dot marker-hidden"></span>')
    if st.button("\u00A0", key=f"toggle_tema_{key_suffix}", help=dica):
        st.session_state.tema = "claro" if eh_escuro else "escuro"
        st.rerun()


# =========================================================
# TELA 1: LOGIN
# =========================================================
def tela_login():
    t1, t2 = st.columns([5, 0.7])
    with t1:
        render_html('<span class="cv-login-top-marker marker-hidden"></span>')
    with t2:
        botao_alternar_tema("login")

    render_html(
        """
        <div class="login-box">
            <div class="login-icon">🚗</div>
            <h1 class="login-title">Controle de Vistorias</h1>
            <div class="login-sub-title">Acesso / Login</div>
            <div class="login-sub">Entre com as suas credenciais para continuar</div>
        </div>
        """
    )

    _, col_centro, _ = st.columns([0.08, 0.84, 0.08])
    with col_centro:
        if st.session_state.get("aviso_expirado"):
            st.info("⏱️ Sua sessão expirou após 1 hora de inatividade. Entre novamente.")
            st.session_state.aviso_expirado = False

        with st.form("form_login"):
            usuario = st.text_input("Usuário")
            senha = st.text_input("Senha", type="password")
            lembrar = st.checkbox("Manter conectado (1 hora de inatividade)", value=True)
            if st.form_submit_button("Entrar →", type="primary", use_container_width=True):
                if usuario.strip().lower() == LOGIN_USUARIO.lower() and senha.strip() == LOGIN_SENHA:
                    st.session_state.autenticado = True
                    st.session_state.manter_conectado = lembrar
                    st.session_state.ultimo_acesso = int(time_mod.time())
                    st.session_state.pagina = "Agenda"
                    if lembrar:
                        _definir_token_url(_criar_token_sessao())
                    else:
                        _limpar_token_url()
                    st.rerun()
                else:
                    st.error("Usuário ou senha inválidos. Verifique e tente novamente.")

        render_html("<p style='text-align:center;color:var(--muted);font-size:0.8rem;margin-top:16px;'>Vistorias Pro • AD Vistoria</p>")


# =========================================================
# TELA PERFIL
# =========================================================
def tela_perfil():
    mostrar_aviso_pendente()
    render_html('<div class="cv-day-summary-slim">👤 Meu Perfil & Ponto Base</div>')

    perfil = carregar_perfil()
    if perfil.get("_erro_tabela"):
        st.warning("Tabela `vistorias_perfil` ainda não encontrada no Supabase.")
        return

    with st.form("form_perfil_usuario"):
        st.markdown("**Dados do Vistoriador / Ponto de Partida**")
        p_nome = st.text_input("Seu Nome", value=perfil.get("nome") or "")
        p_tel = st.text_input("Seu Telefone / WhatsApp", value=perfil.get("telefone") or "")
        p_base = st.text_input("Ponto Base (Rua, Bairro, Cidade - UF ou CEP)", value=perfil.get("ponto_base") or "")
        if st.form_submit_button("💾 Salvar Perfil", type="primary", use_container_width=True):
            payload = {
                "nome": p_nome.strip(),
                "telefone": p_tel.strip(),
                "ponto_base": p_base.strip(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                if perfil.get("id"):
                    supabase.table("vistorias_perfil").update(payload).eq("id", perfil["id"]).execute()
                else:
                    supabase.table("vistorias_perfil").insert(payload).execute()
                GEO_STORE["geo"].clear()
                GEO_STORE["rota"].clear()
                limpar_cache_perfil()
                st.session_state.aviso_sucesso = "Perfil e Ponto Base salvos com sucesso!"
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao salvar perfil: {e}")

    base_atual = (perfil.get("ponto_base") or "").strip()
    if base_atual:
        if geocodificar_endereco(base_atual):
            render_html(
                f"""
                <div class="cv-card-green">
                    <div class="cv-card-green-title">✅ Ponto Base localizado no mapa</div>
                    <div class="cv-card-green-sub">
                        📍 {esc(base_atual)}<br>
                        As distâncias (km e tempo) usam este endereço como referência. Ao tocar em <strong>🗺️ Rota</strong>, o GPS usa sua localização atual.
                    </div>
                </div>
                """
            )
        else:
            st.warning("Não consegui localizar esse endereço exato no mapa. Tente colocar Rua, Bairro, Cidade - RN (ou o CEP).")
    else:
        st.info("Cadastre seu Ponto Base acima para ver a distância em km e minutos de cada atendimento.")

    render_html('<div class="cv-card-sep"></div>')
    if get_gcal_service():
        render_html(
            f"""
            <div class="cv-card-green">
                <div class="cv-card-green-title">📆 Google Agenda conectado</div>
                <div class="cv-card-green-sub">
                    Agenda sincronizada: <strong>{esc(get_gcal_calendar_id())}</strong><br>
                    🔔 Alarmes automáticos no celular: <strong>12h, 2h e 30 min antes</strong>.<br>
                    Horário técnico: Segunda a Sábado, blocos de 1h30 (07:00 às 17:30 • almoço 11:30 às 13:00).
                </div>
            </div>
            """
        )
    else:
        st.warning("Google Agenda ainda não conectado. Verifique `GOOGLE_CREDENTIALS_JSON` nos Secrets e as bibliotecas no `requirements.txt`.")


# =========================================================
# RADAR: PRÓXIMO ATENDIMENTO + PRÓXIMOS DIAS + RESUMO EMPRESAS
# =========================================================
def _formatar_contagem_regressiva(dt_ag: datetime, agora: datetime):
    diff_min = int((dt_ag - agora).total_seconds() // 60)
    hoje = agora.date()
    amanha = hoje + timedelta(days=1)

    if diff_min < -1:
        atraso = abs(diff_min)
        if atraso < 60:
            return f"⚠️ Atrasado há {atraso} min", True
        h, m = atraso // 60, atraso % 60
        return (f"⚠️ Atrasado há {h}h{m:02d}" if m else f"⚠️ Atrasado há {h}h"), True

    if diff_min <= 5:
        return "🚨 Começa agora", False
    if diff_min < 60:
        return f"⏳ Em {diff_min} min", False
    if dt_ag.date() == hoje:
        h, m = diff_min // 60, diff_min % 60
        return (f"⏳ Em {h}h{m:02d}" if m else f"⏳ Em {h}h"), False
    if dt_ag.date() == amanha:
        return f"📅 Amanhã • {dt_ag.strftime('%H:%M')}", False
    return f"📅 {DIAS_SEMANA_CURTO[dt_ag.weekday()]} {dt_ag.strftime('%d/%m')} • {dt_ag.strftime('%H:%M')}", False


def render_destaque_proximo_atendimento(todos_agendamentos: list, mapa_empresas: dict, ponto_base: str):
    agora = agora_br()
    hoje_iso = agora.date().isoformat()
    candidatos = [
        ag for ag in todos_agendamentos
        if agendamento_ativo(ag) and str(ag.get("data_agendamento", ""))[:10] >= hoje_iso
    ]
    if not candidatos:
        return

    candidatos.sort(key=lambda a: (str(a.get("data_agendamento", ""))[:10], normalizar_hora(a.get("hora_agendamento"))))
    prox = candidatos[0]

    dt_d = parse_data(prox.get("data_agendamento"))
    dt_h = parse_hora(prox.get("hora_agendamento"))
    dt_ag = datetime(dt_d.year, dt_d.month, dt_d.day, dt_h.hour, dt_h.minute, tzinfo=FUSO_BR)
    texto_contagem, esta_atrasado = _formatar_contagem_regressiva(dt_ag, agora)

    emp_nome = prox.get("empresa_nome", "")
    emp_info = mapa_empresas.get(emp_nome, {})
    cat_emp = emp_info.get("categoria_servico") or (
        "Rastreamento" if "ad rastreamento" in emp_nome.lower() else "Vistoria"
    )
    eh_rastreamento = not eh_servico_vistoria(prox, mapa_empresas)
    badge_cls = "cv-badge-red" if eh_rastreamento else "cv-badge-purple"
    emp_badge_html = html_badge_empresa(emp_nome, mapa_empresas, badge_cls)
    pre_badge_html = '<span class="cv-badge-amber">⏳ Pré-agendado</span>' if prox.get("status") == "Pré-agendada" else ""

    veic_txt = (prox.get("veiculo") or "").strip()
    placa_txt = (prox.get("placa") or "").strip()
    titulo_veic = f"{esc(veic_txt)} • {esc(placa_txt)}" if placa_txt else esc(veic_txt or "Veículo a confirmar")
    serv_txt = (prox.get("tipo_servico") or "").strip()
    cli_txt = (prox.get("cliente_nome") or "").strip()
    end_txt = (prox.get("endereco") or "").strip()

    dist_info = calcular_distancia_rota(ponto_base, end_txt) if (ponto_base and end_txt) else None
    partes_sub = []
    if serv_txt:
        partes_sub.append(esc(serv_txt))
    if cli_txt:
        partes_sub.append(esc(cli_txt))
    if end_txt:
        tempo_str = f" (~{fmt_tempo(dist_info['minutos'])})" if dist_info else ""
        partes_sub.append(f"📍 {esc(end_txt)}{tempo_str}")
    linha_sub = " • ".join(partes_sub)

    if prox.get("status") == "Pré-agendada":
        msg_cam = mensagem_pre_agendamento_whatsapp(
            cli_txt, veic_txt, placa_txt, prox.get("data_agendamento", ""), prox.get("hora_agendamento", ""), prox.get("observacao", "")
        )
        rotulo_wa_prox = "💬 Pedir Docs / Contrato"
    else:
        msg_cam = mensagem_a_caminho_whatsapp(cli_txt, cat_emp, serv_txt, veic_txt, placa_txt)
        rotulo_wa_prox = "💬 A caminho"

    wa_url = link_whatsapp_com_fallback(prox.get("cliente_whatsapp", ""), msg_cam)
    maps_url = link_rota_maps(end_txt)
    maps_html = f'<a class="maps-btn-wide" href="{maps_url}" target="_blank">🗺️ Abrir Rota</a>' if maps_url else ""

    card_cls = "cv-next-card-late" if esta_atrasado else "cv-next-card"
    kicker_txt = "🚨 ATENDIMENTO EM ATRASO" if esta_atrasado else "🔔 PRÓXIMO ATENDIMENTO"
    pill_cls = "cv-badge-danger" if esta_atrasado else "cv-next-countdown"
    title_cls = "cv-card-late-title" if esta_atrasado else "cv-card-title"
    sub_cls = "cv-card-late-sub" if esta_atrasado else "cv-card-sub"
    hora_label = normalizar_hora(prox.get("hora_agendamento"))

    render_html(
        f"""
        <div class="{card_cls}">
            <div class="cv-next-top">
                <span class="cv-next-kicker">{kicker_txt}</span>
                <span class="{pill_cls}">{esc(texto_contagem)}</span>
            </div>
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px;">
                <span style="font-size:1.08rem;font-weight:800;">{hora_label}</span>
                {emp_badge_html}
                {pre_badge_html}
            </div>
            <div class="{title_cls}">{titulo_veic}</div>
            <div class="{sub_cls}">{linha_sub}</div>
            <div class="cv-card-links-row">
                <a class="wa-btn-wide" href="{wa_url}" target="_blank">{rotulo_wa_prox}</a>
                {maps_html}
            </div>
        </div>
        """
    )


def render_radar_proximos_dias(todos_agendamentos: list, mapa_empresas: dict):
    hoje = hoje_br()
    amanha = hoje + timedelta(days=1)
    hoje_iso = hoje.isoformat()

    por_dia = {}
    for ag in todos_agendamentos:
        if not agendamento_ativo(ag):
            continue
        dt_iso = str(ag.get("data_agendamento", ""))[:10]
        if dt_iso >= hoje_iso:
            por_dia.setdefault(dt_iso, []).append(ag)

    datas_ordenadas = sorted(por_dia.keys())[:6]

    with st.container(border=True):
        render_html(
            """
            <div class="cv-radar-head">
                <span class="cv-radar-title">📋 Radar: Próximos Dias</span>
                <span class="cv-radar-alarm-pill">🔔 Alarmes: 12h, 2h e 30m</span>
            </div>
            """
        )
        if not datas_ordenadas:
            st.caption("Nenhum agendamento futuro registrado nos próximos dias.")
            return

        for idx_r, dt_iso in enumerate(datas_ordenadas):
            dt_obj = parse_data(dt_iso)
            lista = sorted(por_dia[dt_iso], key=lambda a: normalizar_hora(a.get("hora_agendamento")))

            tem_vist = any(eh_servico_vistoria(a, mapa_empresas) for a in lista)
            tem_rast = any(not eh_servico_vistoria(a, mapa_empresas) for a in lista)
            dots_dia = (" 🟣" if tem_vist else "") + (" 🔴" if tem_rast else "")

            if dt_obj == hoje:
                nome_dia = f"Hoje ({DIAS_SEMANA_CURTO[dt_obj.weekday()]} {dt_obj.strftime('%d/%m')})"
            elif dt_obj == amanha:
                nome_dia = f"Amanhã ({DIAS_SEMANA_CURTO[dt_obj.weekday()]} {dt_obj.strftime('%d/%m')})"
            else:
                nome_dia = f"{DIAS_SEMANA_RADAR[dt_obj.weekday()]} ({dt_obj.strftime('%d/%m')})"

            horarios_bolinhas = " • ".join(
                f"{normalizar_hora(a.get('hora_agendamento'))} {'⏳' if a.get('status') == 'Pré-agendada' else ('🟣' if eh_servico_vistoria(a, mapa_empresas) else '🔴')}"
                for a in lista
            )
            primeiro_h = normalizar_hora(lista[0].get("hora_agendamento"))[:2] + "h"
            rotulo_btn = f"{len(lista)} hoje ›" if dt_obj == hoje else f"{len(lista)} • 1º às {primeiro_h} ›"

            c_info, c_go = st.columns([3.2, 1.35])
            with c_info:
                render_html('<span class="cv-radar-row-marker marker-hidden"></span>')
                render_html(
                    f'<div class="cv-radar-day-title">{esc(nome_dia)}{dots_dia}</div>'
                    f'<div class="cv-radar-times">{horarios_bolinhas}</div>'
                )
            with c_go:
                if st.button(rotulo_btn, key=f"radar_ir_{dt_iso}", use_container_width=True):
                    st.session_state.os_card_aberto_id = None
                    st.session_state.ag_edit_aberto_id = None
                    st.session_state.cal_filtro_emp = None
                    st.session_state.cal_data_selecionada = dt_obj
                    st.session_state.cal_mes = dt_obj.month
                    st.session_state.cal_ano = dt_obj.year
                    if dt_obj == hoje:
                        st.session_state.agenda_filtro = "Hoje"
                    elif dt_obj == amanha:
                        st.session_state.agenda_filtro = "Amanhã"
                    else:
                        st.session_state.agenda_filtro = "Calendário"
                    st.rerun()

            if idx_r < len(datas_ordenadas) - 1:
                render_html('<div class="cv-radar-divider"></div>')


def render_resumo_por_empresa(todos_agendamentos: list, mapa_empresas: dict):
    """Gaveta retrátil na aba Agenda com botões clicáveis por empresa que filtram o Calendário."""
    hoje = hoje_br()
    inicio_sem = hoje - timedelta(days=hoje.weekday())
    sab_sem = inicio_sem + timedelta(days=5)
    fim_sem = inicio_sem + timedelta(days=6)
    inicio_prox_sem = fim_sem + timedelta(days=1)
    sab_prox_sem = inicio_prox_sem + timedelta(days=5)
    fim_prox_sem = inicio_prox_sem + timedelta(days=6)

    vistorias_mes = carregar_vistorias(hoje.year, hoje.month)
    stats = {}

    def _garantir_emp(nome_emp: str, eh_rast: bool):
        chave = (nome_emp or "Sem empresa").strip() or "Sem empresa"
        if chave not in stats:
            stats[chave] = {
                "esta_sem": 0,
                "prox_sem": 0,
                "concluidas": 0,
                "datas_sem": [],
                "datas_prox": [],
                "datas_concl": [],
                "tipos_pend": {},
                "tipos_concl": {},
                "eh_rast": eh_rast,
            }
        elif eh_rast:
            stats[chave]["eh_rast"] = True
        return stats[chave]

    for ag in todos_agendamentos:
        if not agendamento_ativo(ag):
            continue
        dt_iso = str(ag.get("data_agendamento", ""))[:10]
        if not dt_iso:
            continue
        na_sem = inicio_sem.isoformat() <= dt_iso <= fim_sem.isoformat()
        na_prox = inicio_prox_sem.isoformat() <= dt_iso <= fim_prox_sem.isoformat()
        if not (na_sem or na_prox):
            continue

        emp_nome = (ag.get("empresa_nome") or "Sem empresa").strip()
        eh_rast = not eh_servico_vistoria(ag, mapa_empresas)
        st_e = _garantir_emp(emp_nome, eh_rast)
        if na_sem:
            st_e["esta_sem"] += 1
            st_e["datas_sem"].append(dt_iso)
        else:
            st_e["prox_sem"] += 1
            st_e["datas_prox"].append(dt_iso)

        tipo_lbl = (ag.get("tipo_servico") or "").strip()
        if not tipo_lbl:
            tipo_lbl = "Rastreamento" if eh_rast else "Vistoria"
        st_e["tipos_pend"][tipo_lbl] = st_e["tipos_pend"].get(tipo_lbl, 0) + 1

    for v in vistorias_mes:
        emp_nome = (v.get("empresa_nome") or "Sem empresa").strip()
        eh_rast = not eh_servico_vistoria(v, mapa_empresas)
        st_e = _garantir_emp(emp_nome, eh_rast)
        st_e["concluidas"] += 1
        dt_v = str(v.get("data_vistoria", ""))[:10]
        if dt_v:
            st_e["datas_concl"].append(dt_v)
        tipo_raw = str(v.get("tipo_vistoria") or "").split("(")[0].strip()
        tipo_lbl = tipo_raw or ("Rastreamento" if eh_rast else "Vistoria")
        st_e["tipos_concl"][tipo_lbl] = st_e["tipos_concl"].get(tipo_lbl, 0) + 1

    total_a_fazer = sum(d["esta_sem"] + d["prox_sem"] for d in stats.values())
    total_concl = sum(d["concluidas"] for d in stats.values())
    total_geral = total_a_fazer + total_concl

    titulo_gaveta = f"📊 Resumo por Empresa • {total_a_fazer} a fazer • {total_concl} concluída(s)"

    with st.expander(titulo_gaveta, expanded=False):
        render_html('<span class="cv-emp-summary-marker marker-hidden"></span>')
        st.caption(
            f"Toque nos bloquinhos abaixo para abrir o Calendário filtrado — "
            f"Esta semana ({inicio_sem.strftime('%d/%m')} a {sab_sem.strftime('%d/%m')}), "
            f"próxima ({inicio_prox_sem.strftime('%d/%m')} a {sab_prox_sem.strftime('%d/%m')}) "
            f"e concluídas de {MESES_PT[hoje.month]}."
        )

        if not stats:
            st.info("Nenhum atendimento agendado nestas duas semanas ou concluído neste mês.")
            return

        render_html(
            f"""
            <div class="cv-emp-summary-pills">
                <span class="cv-emp-pill-todo">A fazer: {total_a_fazer}</span>
                <span class="cv-emp-pill-done">Concluídas: {total_concl}</span>
                <span class="cv-emp-pill-total">Total: {total_geral}</span>
            </div>
            """
        )

        empresas_ord = sorted(
            stats.items(),
            key=lambda kv: (-(kv[1]["esta_sem"] + kv[1]["prox_sem"]), -(kv[1]["esta_sem"] + kv[1]["prox_sem"] + kv[1]["concluidas"]), kv[0].lower()),
        )

        def _abrir_cal_filtrado(emp_alvo: str, tipo_f: str, ini_d: date, fim_d: date, rotulo_f: str, datas_lista: list, eh_rast_f: bool):
            alvo_dt = parse_data(min(datas_lista)) if datas_lista else ini_d
            st.session_state.os_card_aberto_id = None
            st.session_state.ag_edit_aberto_id = None
            st.session_state.os_concl_aberto_id = None
            st.session_state.agenda_filtro = "Calendário"
            st.session_state.cal_mes = alvo_dt.month
            st.session_state.cal_ano = alvo_dt.year
            st.session_state.cal_data_selecionada = alvo_dt
            st.session_state.cal_filtro_emp = {
                "empresa": emp_alvo,
                "tipo": tipo_f,
                "inicio": ini_d.isoformat(),
                "fim": fim_d.isoformat(),
                "ano": hoje.year,
                "mes": hoje.month,
                "rotulo": rotulo_f,
                "eh_rast": eh_rast_f,
                "dia_foco": None,
            }
            st.rerun()

        for idx_emp, (emp_nome, d) in enumerate(empresas_ord):
            total_emp = d["esta_sem"] + d["prox_sem"] + d["concluidas"]
            badge_cls = "cv-badge-red" if d["eh_rast"] else "cv-badge-purple"
            marker_card = "cv-emp-card-red" if d["eh_rast"] else "cv-emp-card-purple"
            emp_badge_html = html_badge_empresa(emp_nome, mapa_empresas, badge_cls)

            if d["tipos_pend"]:
                partes_tipos = [
                    f"<strong>{qtd}</strong> {esc(nome_t)}"
                    for nome_t, qtd in sorted(d["tipos_pend"].items(), key=lambda x: (-x[1], x[0]))
                ]
                linha_tipos = " • ".join(partes_tipos)
            elif d["tipos_concl"]:
                partes_tipos = [
                    f"<strong>{qtd}</strong> {esc(nome_t)}"
                    for nome_t, qtd in sorted(d["tipos_concl"].items(), key=lambda x: (-x[1], x[0]))
                ]
                linha_tipos = "Concluídas no mês: " + " • ".join(partes_tipos)
            else:
                linha_tipos = "Sem atendimentos no período"

            with st.container(border=True):
                render_html(
                    f"""
                    <span class="{marker_card} marker-hidden"></span>
                    <div class="cv-emp-mini-head">
                        <div>{emp_badge_html}</div>
                        <span class="cv-emp-mini-total">Total: {total_emp}</span>
                    </div>
                    <div class="cv-emp-mini-types">{linha_tipos}</div>
                    """
                )

                b_sem, b_prox, b_conc = st.columns(3)
                with b_sem:
                    render_html('<span class="cv-emp-stat-row-marker marker-hidden"></span>')
                    if st.button(
                        f"📅 Esta semana\n{d['esta_sem']}",
                        key=f"emp_stat_sem_{idx_emp}",
                        disabled=(d["esta_sem"] == 0),
                        help=f"Ver dias de {emp_nome} nesta semana no Calendário",
                        use_container_width=True,
                    ):
                        _abrir_cal_filtrado(
                            emp_nome,
                            "esta_semana",
                            inicio_sem,
                            fim_sem,
                            f"Esta semana ({inicio_sem.strftime('%d/%m')} a {sab_sem.strftime('%d/%m')})",
                            d["datas_sem"],
                            d["eh_rast"],
                        )
                with b_prox:
                    if st.button(
                        f"📆 Próxima sem.\n{d['prox_sem']}",
                        key=f"emp_stat_prox_{idx_emp}",
                        disabled=(d["prox_sem"] == 0),
                        help=f"Ver dias de {emp_nome} na próxima semana no Calendário",
                        use_container_width=True,
                    ):
                        _abrir_cal_filtrado(
                            emp_nome,
                            "prox_semana",
                            inicio_prox_sem,
                            fim_prox_sem,
                            f"Próxima semana ({inicio_prox_sem.strftime('%d/%m')} a {sab_prox_sem.strftime('%d/%m')})",
                            d["datas_prox"],
                            d["eh_rast"],
                        )
                with b_conc:
                    if st.button(
                        f"✅ Concluídas\n{d['concluidas']}",
                        key=f"emp_stat_conc_{idx_emp}",
                        disabled=(d["concluidas"] == 0),
                        help=f"Ver serviços concluídos de {emp_nome} em {MESES_PT[hoje.month]}",
                        use_container_width=True,
                    ):
                        ini_mes = date(hoje.year, hoje.month, 1)
                        ultimo_dia = calendar.monthrange(hoje.year, hoje.month)[1]
                        fim_mes = date(hoje.year, hoje.month, ultimo_dia)
                        _abrir_cal_filtrado(
                            emp_nome,
                            "concluidas",
                            ini_mes,
                            fim_mes,
                            f"Concluídas em {MESES_PT[hoje.month]}/{hoje.year}",
                            d["datas_concl"],
                            d["eh_rast"],
                        )


# =========================================================
# GERENCIADOR DE FERIADOS E DIAS SEM ATENDIMENTO
# =========================================================
def render_gerenciador_feriados(feriados: list, contexto: str = "cal"):
    """Gaveta na Agenda para liberar/fechar atendimento em feriados e cadastrar novas datas."""
    hoje = hoje_br()
    ver_f = st.session_state.form_fer_ver

    feriados_ativos = [
        f for f in feriados
        if f.get("recorrente") or parse_data(f.get("data_especifica")) >= hoje
    ]
    qtd_fechados = sum(1 for f in feriados_ativos if not bool(f.get("trabalhar")))
    qtd_abertos = sum(1 for f in feriados_ativos if bool(f.get("trabalhar")))

    titulo_exp = f"🚫 Feriados e Folgas • {qtd_fechados} fechado(s) • {qtd_abertos} liberado(s)"

    with st.expander(titulo_exp, expanded=False):
        render_html('<span class="cv-fer-expander-marker marker-hidden"></span>')
        st.caption(
            "Os feriados ficam bloqueados por padrão no app e no site. "
            "Ative **Trabalhar neste feriado** quando quiser liberar a data (o site passa a mostrar como feriado com atendimento)."
        )

        f_col1, f_col2 = st.columns([2.1, 1.4])
        with f_col1:
            termo_fer = st.text_input(
                "Buscar feriado",
                placeholder="🔍 Buscar feriado (ex: Natal, 01/01, Carnaval)...",
                label_visibility="collapsed",
                key=f"fer_busca_{contexto}",
            ).strip()
        with f_col2:
            filtro_st_fer = st.selectbox(
                "Filtro status feriado",
                ["Todos", "Fechados", "Liberados"],
                label_visibility="collapsed",
                key=f"fer_status_flt_{contexto}",
            )

        ordenados = sorted(feriados_ativos, key=lambda x: proxima_ocorrencia_feriado(x, hoje))
        filtrados = []
        t_norm = normalizar_busca(termo_fer)
        for fer in ordenados:
            trab = bool(fer.get("trabalhar"))
            if filtro_st_fer == "Fechados" and trab:
                continue
            if filtro_st_fer == "Liberados" and not trab:
                continue
            if fer.get("recorrente"):
                dt_label = f"{int(fer.get('dia') or 1):02d}/{int(fer.get('mes') or 1):02d}"
            else:
                dt_label = fmt_data_br(fer.get("data_especifica"))
            if t_norm:
                base_f = normalizar_busca(f"{dt_label} {fer.get('descricao', '')}")
                if not all(p in base_f for p in t_norm.split()):
                    continue
            filtrados.append((fer, dt_label))

        if not filtrados:
            st.info("Nenhum feriado encontrado com este filtro.")
        else:
            for fer, dt_label in filtrados:
                trab = bool(fer.get("trabalhar"))
                eh_rec = bool(fer.get("recorrente"))
                marker_c = "cv-fer-card-open" if trab else "cv-fer-card-closed"
                st_badge = (
                    '<span class="cv-badge-green">✅ Feriado com Atendimento</span>'
                    if trab
                    else '<span class="cv-badge-red">🚫 Fechado (Feriado)</span>'
                )
                rec_badge = '<span class="cv-badge-purple">Todo ano</span>' if eh_rec else '<span class="cv-badge-amber">Data fixa</span>'

                with st.container(border=True):
                    render_html(
                        f"""
                        <span class="{marker_c} marker-hidden"></span>
                        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px;">
                            <span style="font-weight:800;font-size:0.93rem;color:var(--text);">📅 {esc(dt_label)} — {esc(fer.get('descricao', ''))}</span>
                            <div style="display:flex;gap:5px;flex-wrap:wrap;">{rec_badge}{st_badge}</div>
                        </div>
                        """
                    )

                    c_tog, c_del = st.columns([4.2, 0.8])
                    with c_tog:
                        render_html('<span class="cv-fer-ctrl-marker marker-hidden"></span>')
                        novo_trab = st.toggle(
                            "Trabalhar neste feriado",
                            value=trab,
                            key=f"fer_tog_{contexto}_{fer['id']}_{ver_f}",
                        )
                        if novo_trab != trab:
                            try:
                                supabase.table("vistorias_feriados").update({"trabalhar": novo_trab}).eq("id", fer["id"]).execute()
                                limpar_cache_feriados()
                                st.session_state.form_fer_ver += 1
                                st.session_state.aviso_sucesso = (
                                    f"Agenda liberada para {dt_label} ({fer.get('descricao', '')}) no app e no site!"
                                    if novo_trab
                                    else f"Feriado {dt_label} ({fer.get('descricao', '')}) fechado novamente no app e no site."
                                )
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao atualizar feriado: {e}")
                    with c_del:
                        if st.button("🗑️", key=f"fer_del_{contexto}_{fer['id']}_{ver_f}", help="Remover feriado", use_container_width=True):
                            try:
                                supabase.table("vistorias_feriados").delete().eq("id", fer["id"]).execute()
                                limpar_cache_feriados()
                                st.session_state.form_fer_ver += 1
                                st.session_state.aviso_sucesso = f"Feriado '{fer.get('descricao', '')}' removido."
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao remover feriado: {e}")

        st.markdown("---")
        st.markdown("**➕ Cadastrar Feriado, Ponto Facultativo ou Folga**")
        nf_desc = st.text_input(
            "Descrição do feriado / folga",
            placeholder="Ex: Recesso de fim de ano, Feriado Municipal, Folga técnica",
            key=f"nf_desc_{contexto}_{ver_f}",
        )
        nf_c1, nf_c2 = st.columns(2)
        with nf_c1:
            nf_data = st.date_input("Data", value=hoje, format="DD/MM/YYYY", key=f"nf_data_{contexto}_{ver_f}")
        with nf_c2:
            nf_rec = st.checkbox("Repetir todo ano nesta data", value=False, key=f"nf_rec_{contexto}_{ver_f}")
            nf_trab = st.checkbox("Liberar atendimento (trabalhar)", value=False, key=f"nf_trab_{contexto}_{ver_f}")

        if st.button("➕ Salvar Feriado / Folga", key=f"nf_btn_{contexto}_{ver_f}", type="primary", use_container_width=True):
            if not nf_desc.strip():
                st.warning("Informe a descrição do feriado ou folga.")
            else:
                payload_f = {
                    "descricao": nf_desc.strip(),
                    "recorrente": bool(nf_rec),
                    "dia": nf_data.day if nf_rec else None,
                    "mes": nf_data.month if nf_rec else None,
                    "data_especifica": None if nf_rec else nf_data.isoformat(),
                    "trabalhar": bool(nf_trab),
                }
                try:
                    supabase.table("vistorias_feriados").insert(payload_f).execute()
                    limpar_cache_feriados()
                    st.session_state.form_fer_ver += 1
                    st.session_state.aviso_sucesso = f"Data '{nf_desc.strip()}' cadastrada com sucesso!"
                    st.rerun()
                except Exception as e:
                    if "duplicate" in str(e).lower() or "unique" in str(e).lower():
                        st.warning("Já existe um feriado cadastrado para esta mesma data. Use a lista acima para liberar ou editar.")
                    else:
                        st.error(f"Erro ao cadastrar feriado: {e}")


# =========================================================
# CALENDÁRIO VISUAL MENSAL (COM FERIADOS E FILTRO EMPRESA)
# =========================================================
def render_calendario_mensal(todos_agendamentos: list, mapa_empresas: dict, filtro_emp: dict = None, feriados: list = None):
    hoje = hoje_br()
    cal_ano = st.session_state.cal_ano
    cal_mes = st.session_state.cal_mes
    data_sel = st.session_state.cal_data_selecionada or hoje
    prefixo_mes = f"{cal_ano:04d}-{cal_mes:02d}-"
    lista_fer = feriados if feriados is not None else carregar_feriados()

    datas_filtradas = set()
    mapa_dias = {}

    if filtro_emp:
        f_emp = filtro_emp["empresa"]
        f_tipo = filtro_emp["tipo"]
        f_ini = filtro_emp["inicio"]
        f_fim = filtro_emp["fim"]
        f_eh_rast = bool(filtro_emp.get("eh_rast"))
        f_dia_foco = filtro_emp.get("dia_foco")

        if f_tipo == "concluidas":
            vists_f = carregar_vistorias(filtro_emp.get("ano", hoje.year), filtro_emp.get("mes", hoje.month))
            for v in vists_f:
                if (v.get("empresa_nome") or "Sem empresa").strip() != f_emp:
                    continue
                dt_str = str(v.get("data_vistoria", ""))[:10]
                if not dt_str:
                    continue
                datas_filtradas.add(dt_str)
                if dt_str.startswith(prefixo_mes):
                    info_d = mapa_dias.setdefault(dt_str, {"vist": False, "rast": False, "qtd": 0})
                    if eh_servico_vistoria(v, mapa_empresas):
                        info_d["vist"] = True
                    else:
                        info_d["rast"] = True
                    info_d["qtd"] += 1
        else:
            for ag in todos_agendamentos:
                if not agendamento_ativo(ag):
                    continue
                if (ag.get("empresa_nome") or "Sem empresa").strip() != f_emp:
                    continue
                dt_str = str(ag.get("data_agendamento", ""))[:10]
                if not (f_ini <= dt_str <= f_fim):
                    continue
                datas_filtradas.add(dt_str)
                if dt_str.startswith(prefixo_mes):
                    info_d = mapa_dias.setdefault(dt_str, {"vist": False, "rast": False, "qtd": 0})
                    if eh_servico_vistoria(ag, mapa_empresas):
                        info_d["vist"] = True
                    else:
                        info_d["rast"] = True
                    info_d["qtd"] += 1

        cf1, cf2 = st.columns([3.4, 1.1])
        with cf1:
            render_html('<span class="cv-cal-filter-row-marker marker-hidden"></span>')
            foco_txt = f" • Dia {fmt_data_curta(f_dia_foco)}" if f_dia_foco else ""
            render_html(
                f'<div class="cv-cal-filter-text">🔍 {esc(f_emp)}</div>'
                f'<div class="cv-cal-filter-sub">{esc(filtro_emp.get("rotulo", ""))}{foco_txt}</div>'
            )
        with cf2:
            if st.button("✕ Limpar", key="btn_limpar_filtro_cal", use_container_width=True):
                st.session_state.cal_filtro_emp = None
                st.rerun()
    else:
        f_eh_rast = False
        f_dia_foco = None
        for ag in todos_agendamentos:
            if ag.get("status") == "Frustrada":
                continue
            dt_str = str(ag.get("data_agendamento", ""))[:10]
            if not dt_str.startswith(prefixo_mes):
                continue
            info_d = mapa_dias.setdefault(dt_str, {"vist": False, "rast": False, "qtd": 0})
            if eh_servico_vistoria(ag, mapa_empresas):
                info_d["vist"] = True
            else:
                info_d["rast"] = True
            info_d["qtd"] += 1

    with st.container(border=True):
        m1, m2, m3 = st.columns([0.8, 3.4, 0.8])
        with m1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            if st.button("◀", key="cal_mes_ant", use_container_width=True):
                if st.session_state.cal_mes == 1:
                    st.session_state.cal_mes, st.session_state.cal_ano = 12, st.session_state.cal_ano - 1
                else:
                    st.session_state.cal_mes -= 1
                st.rerun()
        with m2:
            render_html(f'<div class="cv-month-bar">📅 {MESES_PT[cal_mes]} {cal_ano}</div>')
        with m3:
            if st.button("▶", key="cal_mes_prox", use_container_width=True):
                if st.session_state.cal_mes == 12:
                    st.session_state.cal_mes, st.session_state.cal_ano = 1, st.session_state.cal_ano + 1
                else:
                    st.session_state.cal_mes += 1
                st.rerun()

        render_html('<div class="cv-cal-legend"><span>🟣 Vistoria</span><span>🔴 Rastreamento</span><span>🚫 Feriado</span><span>🟢 Feriado (Atend.)</span></div>')

        cols_wk = st.columns(7)
        for idx_wk, (col_w, nome_wk) in enumerate(zip(cols_wk, DIAS_SEMANA_CURTO)):
            with col_w:
                if idx_wk == 0:
                    render_html('<span class="cv-cal-row-marker marker-hidden"></span>')
                render_html(f'<div class="cv-cal-wk">{nome_wk}</div>')

        semanas = calendar.monthcalendar(cal_ano, cal_mes)
        for idx_sem, semana in enumerate(semanas):
            cols_d = st.columns(7)
            for idx_col, (col_d, dia_num) in enumerate(zip(cols_d, semana)):
                with col_d:
                    if idx_col == 0:
                        render_html('<span class="cv-cal-row-marker marker-hidden"></span>')
                    if dia_num == 0:
                        render_html('<div class="cv-cal-empty"></div>')
                    else:
                        dt_dia = date(cal_ano, cal_mes, dia_num)
                        dt_iso = dt_dia.isoformat()
                        eh_domingo = idx_col == 6
                        eh_hoje = dt_dia == hoje
                        info_d = mapa_dias.get(dt_iso, {"vist": False, "rast": False, "qtd": 0})
                        fer_dia = obter_feriado_data(dt_dia, lista_fer)
                        fer_fechado = bool(fer_dia and not fer_dia.get("trabalhar"))
                        fer_aberto = bool(fer_dia and fer_dia.get("trabalhar"))

                        dots = ("🟣" if info_d["vist"] else "") + ("🔴" if info_d["rast"] else "")
                        if fer_fechado:
                            dots = f"🚫{dots}" if dots else "🚫"
                        elif fer_aberto and not dots:
                            dots = "🟢"
                        if not dots:
                            dots = "\u00A0"
                        rotulo_dia = f"{dia_num}\n{dots}"

                        if filtro_emp:
                            eh_match = dt_iso in datas_filtradas
                            destacar_foco = eh_match and (not f_dia_foco or f_dia_foco == dt_iso)
                            btn_tipo = "primary" if destacar_foco else "secondary"
                            if destacar_foco and f_eh_rast:
                                render_html('<span class="marker-cal-match-red marker-hidden"></span>')
                            elif (not eh_match) and (not eh_domingo):
                                render_html('<span class="marker-cal-faded marker-hidden"></span>')
                        else:
                            eh_selecionado = dt_dia == data_sel
                            btn_tipo = "primary" if eh_selecionado else "secondary"
                            if not eh_selecionado and not eh_domingo:
                                if fer_fechado:
                                    render_html('<span class="marker-cal-holiday marker-hidden"></span>')
                                elif fer_aberto:
                                    render_html('<span class="marker-cal-holiday-open marker-hidden"></span>')
                                elif eh_hoje:
                                    render_html('<span class="marker-cal-today marker-hidden"></span>')

                        if eh_domingo:
                            dica_dia = "Domingo (sem expediente)"
                        elif fer_fechado:
                            dica_dia = f"Feriado (Sem atendimento): {fer_dia.get('descricao', '')}"
                        elif fer_aberto:
                            dica_dia = f"Feriado com atendimento liberado: {fer_dia.get('descricao', '')}"
                        elif info_d["qtd"]:
                            dica_dia = f"{info_d['qtd']} atendimento(s) em {dt_dia.strftime('%d/%m')}"
                        else:
                            dica_dia = f"Dia livre ({dt_dia.strftime('%d/%m')})"

                        if st.button(
                            rotulo_dia,
                            key=f"cal_d_{cal_ano}_{cal_mes}_{idx_sem}_{dia_num}",
                            type=btn_tipo,
                            disabled=eh_domingo,
                            help=dica_dia,
                            use_container_width=True,
                        ):
                            st.session_state.os_card_aberto_id = None
                            st.session_state.ag_edit_aberto_id = None
                            st.session_state.os_concl_aberto_id = None
                            st.session_state.cal_data_selecionada = dt_dia
                            if filtro_emp:
                                if dt_iso in datas_filtradas:
                                    novo_foco = None if filtro_emp.get("dia_foco") == dt_iso else dt_iso
                                    st.session_state.cal_filtro_emp["dia_foco"] = novo_foco
                                else:
                                    st.session_state.cal_filtro_emp = None
                            st.rerun()


# =========================================================
# TELA 2: AGENDA (RADAR + RESUMO EMPRESAS + FERIADOS + CALENDÁRIO)
# =========================================================
def tela_agenda():
    mostrar_aviso_pendente()

    hoje = hoje_br()
    amanha = hoje + timedelta(days=1)

    ponto_base = (carregar_perfil().get("ponto_base") or "").strip()
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    feriados = carregar_feriados()

    if get_gcal_service() and (time_mod.time() - st.session_state.gcal_ultima_sync > 300):
        sincronizar_google_agenda(mapa_empresas=mapa_empresas)
        st.session_state.gcal_ultima_sync = time_mod.time()

    todos_agendamentos = carregar_agendamentos(apenas_agendadas=False)
    atrasadas_ou_frustradas = [ag for ag in todos_agendamentos if ag.get("status") == "Frustrada" or agendamento_esta_atrasado(ag)]
    ver = st.session_state.form_ag_ver

    qtd_alerta = len(atrasadas_ou_frustradas)
    rotulo_alerta = f"Atrasadas ({qtd_alerta})" if qtd_alerta else "Atrasadas"

    fc1, fc2, fc3, fc4 = st.columns(4)
    for idx, (col, chave_f, label_f) in enumerate(
        [(fc1, "Hoje", "Hoje"), (fc2, "Amanhã", "Amanhã"), (fc3, "Calendário", "Calendário"), (fc4, "Atrasadas", rotulo_alerta)]
    ):
        with col:
            if idx == 0:
                render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
            if st.button(label_f, key=f"flt_{chave_f}", type="primary" if st.session_state.agenda_filtro == chave_f else "secondary", use_container_width=True):
                st.session_state.agenda_filtro = chave_f
                st.session_state.cal_filtro_emp = None
                st.session_state.os_card_aberto_id = None
                st.session_state.ag_edit_aberto_id = None
                st.session_state.os_concl_aberto_id = None
                if chave_f == "Hoje":
                    st.session_state.cal_data_selecionada = hoje
                    st.session_state.cal_mes = hoje.month
                    st.session_state.cal_ano = hoje.year
                elif chave_f == "Amanhã":
                    st.session_state.cal_data_selecionada = amanha
                    st.session_state.cal_mes = amanha.month
                    st.session_state.cal_ano = amanha.year
                st.rerun()

    u1, u2 = st.columns([4.5, 0.7])
    with u1:
        render_html('<span class="cv-util-row-marker marker-hidden"></span>')
        if not st.session_state.mostrar_novo_ag:
            render_html('<span class="marker-lavender marker-hidden"></span>')
        if st.button("▲ Fechar Novo Agendamento" if st.session_state.mostrar_novo_ag else "+ Novo Agendamento", key="btn_toggle_novo_ag", type="primary" if st.session_state.mostrar_novo_ag else "secondary", use_container_width=True):
            st.session_state.mostrar_novo_ag = not st.session_state.mostrar_novo_ag
            st.rerun()
    with u2:
        if st.button("🔄", key="btn_sync_gcal", help="Sincronizar agora com Google Agenda", use_container_width=True):
            ok_sync, msg_sync = sincronizar_google_agenda(mapa_empresas=mapa_empresas)
            st.session_state.gcal_ultima_sync = time_mod.time()
            if ok_sync:
                st.session_state.aviso_sucesso = msg_sync
            else:
                st.session_state.aviso_alerta = msg_sync
            st.rerun()

    if st.session_state.mostrar_novo_ag:
        if st.session_state.agenda_filtro == "Amanhã":
            data_default_novo = proximo_dia_util_atendimento(amanha, feriados=feriados)
        elif st.session_state.agenda_filtro == "Calendário":
            data_default_novo = proximo_dia_util_atendimento(st.session_state.cal_data_selecionada or hoje, feriados=feriados)
        else:
            data_default_novo = proximo_dia_util_atendimento(hoje, feriados=feriados)

        with st.container(border=True):
            st.markdown("**📅 Novo Agendamento (Seg a Sáb • 07:00 às 17:30 • blocos de 1h30)**")
            if nomes_empresas:
                empresa_sel = st.selectbox("Empresa", nomes_empresas, key=f"ag_emp_{ver}")
                emp_obj = mapa_empresas.get(empresa_sel, {})
                cat_emp = emp_obj.get("categoria_servico") or "Vistoria"
                opcoes_serv = parse_tipos_empresa(emp_obj.get("tipo_vistoria"), cat_emp)
                if len(opcoes_serv) == 1:
                    opcoes_serv = opcoes_por_categoria(cat_emp)
            else:
                empresa_sel = st.text_input("Empresa", key=f"ag_emp_txt_{ver}")
                cat_emp, opcoes_serv = "Vistoria", TIPOS_VISTORIA_OPCOES

            rotulo_serv = "Tipo de Serviço (Rastreamento)" if cat_emp == "Rastreamento" else "Tipo de Vistoria"
            tipo_serv_sel = st.selectbox(rotulo_serv, opcoes_serv, key=f"ag_serv_{ver}_{empresa_sel}_{cat_emp}")

            c1, c2 = st.columns(2)
            with c1:
                cliente_nome = st.text_input("Cliente", key=f"ag_cli_{ver}")
            with c2:
                cliente_wa = st.text_input("WhatsApp do Cliente", key=f"ag_wa_{ver}")

            endereco_cli = st.text_input("Endereço do Cliente (rua, bairro e cidade ou CEP para cálculo de km)", key=f"ag_end_{ver}")

            v1, v2 = st.columns([2, 1])
            with v1:
                veiculo = st.text_input("Veículo", key=f"ag_veic_{ver}")
            with v2:
                placa = st.text_input("Placa", key=f"ag_placa_{ver}")

            d1, d2 = st.columns(2)
            with d1:
                data_ag = st.date_input("Data", value=data_default_novo, format="DD/MM/YYYY", key=f"ag_data_{ver}")
            ocupados_data, disponiveis_data = obter_horarios_status(todos_agendamentos, data_ag.isoformat(), feriados=feriados)
            with d2:
                hora_sel_op = st.selectbox("Horário Disponível", disponiveis_data + ["Outro horário..."], key=f"ag_hora_sel_{ver}_{data_ag.isoformat()}")

            if hora_sel_op == "Outro horário...":
                hora_escolhida_fmt = st.time_input("Informe o horário", value=time(8, 30), key=f"ag_hora_custom_{ver}_{data_ag.isoformat()}").strftime("%H:%M")
            else:
                hora_escolhida_fmt = hora_sel_op

            bloq_fer_n, fer_n = feriado_bloqueia_data(data_ag, feriados)
            if data_ag.weekday() == 6:
                st.error("⛔ Domingos bloqueados: os atendimentos funcionam de segunda a sábado, das 07:00 às 17:30 (último início às 16:00).")
            elif bloq_fer_n:
                st.error(f"🚫 Feriado sem atendimento: {fer_n.get('descricao', 'Feriado')}. Ative 'Trabalhar neste feriado' na gaveta de Feriados se quiser abrir esta data.")
            else:
                if fer_n:
                    st.info(f"✅ Feriado com atendimento liberado: {fer_n.get('descricao', 'Feriado')}.")
                if disponiveis_data:
                    st.caption(f"🟢 {len(disponiveis_data)} horário(s) livre(s) em {data_ag.strftime('%d/%m/%Y')}: {', '.join(disponiveis_data)}")
                else:
                    st.warning(f"Todos os horários padrão (07:00 às 16:00) estão preenchidos em {data_ag.strftime('%d/%m/%Y')}.")

            if any(horarios_colidem(hora_escolhida_fmt, h_oc) for h_oc in ocupados_data):
                st.error(f"⛔ O horário **{hora_escolhida_fmt}** em **{data_ag.strftime('%d/%m/%Y')}** conflita com um atendimento já marcado (janela de 1h30)!")

            if st.button("📅 Salvar na Agenda", key=f"btn_salvar_ag_{ver}", type="primary", use_container_width=True):
                if not empresa_sel or not cliente_nome.strip() or not veiculo.strip() or not placa.strip():
                    st.warning("Preencha Empresa, Cliente, Veículo e Placa.")
                else:
                    valido_h, msg_h = validar_horario_atendimento(data_ag, hora_escolhida_fmt, feriados=feriados)
                    if not valido_h:
                        st.error(msg_h)
                    else:
                        conflito = verificar_conflito_horario(data_ag.isoformat(), hora_escolhida_fmt)
                        if conflito:
                            st.error(
                                f"⛔ Não é possível agendar! A faixa de 1h30 conflita com o atendimento em "
                                f"**{data_ag.strftime('%d/%m/%Y')}** às **{conflito.get('hora_agendamento', '')}** "
                                f"({conflito.get('empresa_nome', '')} — {conflito.get('veiculo', '')})."
                            )
                        else:
                            payload_novo = {
                                "empresa_id": None,
                                "empresa_nome": empresa_sel.strip(),
                                "tipo_servico": tipo_serv_sel,
                                "cliente_nome": cliente_nome.strip(),
                                "cliente_whatsapp": cliente_wa.strip(),
                                "endereco": endereco_cli.strip(),
                                "veiculo": veiculo.strip(),
                                "placa": placa.strip().upper(),
                                "data_agendamento": data_ag.isoformat(),
                                "hora_agendamento": hora_escolhida_fmt,
                                "status": "Agendada",
                                "origem": "App",
                            }
                            try:
                                ev_id_novo, err_g = gcal_criar_evento(payload_novo, mapa_empresas=mapa_empresas)
                                payload_novo["google_event_id"] = ev_id_novo
                                supabase.table("agendamentos").insert(payload_novo).execute()
                                limpar_cache_agendamentos()
                                st.session_state.form_ag_ver += 1
                                st.session_state.mostrar_novo_ag = False
                                st.session_state.cal_filtro_emp = None
                                st.session_state.cal_data_selecionada = data_ag
                                st.session_state.cal_mes = data_ag.month
                                st.session_state.cal_ano = data_ag.year
                                if data_ag == hoje:
                                    st.session_state.agenda_filtro = "Hoje"
                                elif data_ag == amanha:
                                    st.session_state.agenda_filtro = "Amanhã"
                                else:
                                    st.session_state.agenda_filtro = "Calendário"
                                st.session_state.aviso_sucesso = f"Agendamento salvo para {data_ag.strftime('%d/%m/%Y')} às {hora_escolhida_fmt} com alarmes (12h, 2h e 30m) no Google Agenda!"
                                if err_g:
                                    st.session_state.aviso_alerta = f"Salvo no app, mas aviso no Google Agenda: {err_g}"
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao salvar agendamento: {e}")

    if st.session_state.agenda_filtro == "Atrasadas":
        render_html(f'<div class="cv-day-summary-slim">⚠️ Atrasadas / Frustradas • {len(atrasadas_ou_frustradas)} atendimento(s)</div>')
        if not atrasadas_ou_frustradas:
            st.success("Nenhum atendimento atrasado ou frustrado no momento!")
            return
        dists_atraso = calcular_distancias_em_lote(ponto_base, atrasadas_ou_frustradas)
        for ag in atrasadas_ou_frustradas:
            render_card_agendamento(ag, mapa_empresas, nomes_empresas, prefixo="ag_atraso", ponto_base=ponto_base, dist_info=dists_atraso.get(ag["id"]), mostrar_data=True)
        return

    if st.session_state.agenda_filtro == "Calendário":
        filtro_emp = st.session_state.get("cal_filtro_emp")
        render_calendario_mensal(todos_agendamentos, mapa_empresas, filtro_emp=filtro_emp, feriados=feriados)
        render_gerenciador_feriados(feriados, contexto="cal")

        if filtro_emp:
            f_emp = filtro_emp["empresa"]
            f_tipo = filtro_emp["tipo"]
            f_ini = filtro_emp["inicio"]
            f_fim = filtro_emp["fim"]
            f_rot = filtro_emp.get("rotulo", "")
            f_dia_foco = filtro_emp.get("dia_foco")
            sufixo_foco = f" • Dia {fmt_data_curta(f_dia_foco)}" if f_dia_foco else ""

            if f_tipo == "concluidas":
                vists_mes = carregar_vistorias(filtro_emp.get("ano", hoje.year), filtro_emp.get("mes", hoje.month))
                vists_f = [
                    v for v in vists_mes
                    if (v.get("empresa_nome") or "Sem empresa").strip() == f_emp
                    and (not f_dia_foco or str(v.get("data_vistoria", ""))[:10] == f_dia_foco)
                ]
                render_html(
                    f'<div class="cv-day-summary-slim">✅ {esc(f_emp)} • {len(vists_f)} concluída(s) ({esc(f_rot)}){sufixo_foco}</div>'
                )
                if not vists_f:
                    st.info("Nenhum serviço concluído encontrado para este filtro.")
                else:
                    mapa_wa_id, mapa_wa_placa = mapear_whatsapps_agendamentos(todos_agendamentos)
                    for v in vists_f:
                        _render_card_os_concluida(
                            v,
                            mapa_empresas,
                            nomes_empresas,
                            prefixo="cal_emp_conc",
                            mapa_wa_id=mapa_wa_id,
                            mapa_wa_placa=mapa_wa_placa,
                        )
            else:
                ags_f = sorted(
                    [
                        ag for ag in todos_agendamentos
                        if agendamento_ativo(ag)
                        and (ag.get("empresa_nome") or "Sem empresa").strip() == f_emp
                        and f_ini <= str(ag.get("data_agendamento", ""))[:10] <= f_fim
                        and (not f_dia_foco or str(ag.get("data_agendamento", ""))[:10] == f_dia_foco)
                    ],
                    key=lambda x: (str(x.get("data_agendamento", ""))[:10], normalizar_hora(x.get("hora_agendamento"))),
                )
                render_html(
                    f'<div class="cv-day-summary-slim">📋 {esc(f_emp)} • {len(ags_f)} agendamento(s) ({esc(f_rot)}){sufixo_foco}</div>'
                )
                if not ags_f:
                    st.info("Nenhum agendamento encontrado para este filtro.")
                else:
                    dists_f = calcular_distancias_em_lote(ponto_base, ags_f)
                    for ag in ags_f:
                        render_card_agendamento(
                            ag,
                            mapa_empresas,
                            nomes_empresas,
                            prefixo="cal_emp_flt",
                            ponto_base=ponto_base,
                            dist_info=dists_f.get(ag["id"]),
                            mostrar_data=True,
                        )
            return

        data_ref = st.session_state.cal_data_selecionada or hoje
    elif st.session_state.agenda_filtro == "Hoje":
        render_destaque_proximo_atendimento(todos_agendamentos, mapa_empresas, ponto_base)
        render_radar_proximos_dias(todos_agendamentos, mapa_empresas)
        render_resumo_por_empresa(todos_agendamentos, mapa_empresas)
        render_gerenciador_feriados(feriados, contexto="hoje")
        data_ref = hoje
    else:
        data_ref = amanha

    ags_do_dia = sorted(
        [ag for ag in todos_agendamentos if str(ag.get("data_agendamento", ""))[:10] == data_ref.isoformat()],
        key=lambda x: normalizar_hora(x.get("hora_agendamento")),
    )

    distancias_dia = calcular_distancias_em_lote(ponto_base, ags_do_dia)
    todos_com_dist = sorted([(ag, distancias_dia[ag["id"]]) for ag in ags_do_dia if ag["id"] in distancias_dia], key=lambda par: par[1]["km"])
    pendentes_com_dist = [(ag, d) for ag, d in todos_com_dist if agendamento_ativo(ag)]
    id_mais_proximo = pendentes_com_dist[0][0]["id"] if pendentes_com_dist else None
    dist_mais_proximo = pendentes_com_dist[0][1] if pendentes_com_dist else None
    horarios_preenchidos, horarios_disponiveis = obter_horarios_status(todos_agendamentos, data_ref.isoformat(), feriados=feriados)
    fer_ref = obter_feriado_data(data_ref, feriados)
    fer_ref_fechado = bool(fer_ref and not fer_ref.get("trabalhar"))

    render_html(
        f'<div class="cv-day-summary-slim">📅 {DIAS_SEMANA_COMPLETO[data_ref.weekday()]}, {data_ref.strftime("%d/%m")} • '
        f'{len(ags_do_dia)} agendado(s) • {len(horarios_disponiveis)} livre(s)</div>'
    )

    # Banner de controle rápido quando a data selecionada é feriado
    if fer_ref:
        if fer_ref_fechado:
            render_html(
                f"""
                <div class="cv-card-late">
                    <div class="cv-card-late-title">🚫 Feriado — Sem atendimento</div>
                    <div class="cv-card-late-sub">{esc(fer_ref.get('descricao', 'Feriado'))} • Bloqueado no app e no site.</div>
                </div>
                """
            )
            render_html('<span class="marker-green marker-hidden"></span>')
            if st.button("✅ Liberar atendimento neste feriado", key=f"btn_lib_fer_{data_ref.isoformat()}_{fer_ref['id']}", use_container_width=True):
                try:
                    supabase.table("vistorias_feriados").update({"trabalhar": True}).eq("id", fer_ref["id"]).execute()
                    limpar_cache_feriados()
                    st.session_state.form_fer_ver += 1
                    st.session_state.aviso_sucesso = f"Atendimento liberado em {data_ref.strftime('%d/%m/%Y')} ({fer_ref.get('descricao', '')}) no app e no site!"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao liberar feriado: {e}")
        else:
            render_html(
                f"""
                <div class="cv-card-green">
                    <div class="cv-card-green-title">✅ Feriado com Atendimento Liberado</div>
                    <div class="cv-card-green-sub">{esc(fer_ref.get('descricao', 'Feriado'))} • Horários abertos no app e no site.</div>
                </div>
                """
            )
            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("🚫 Fechar este feriado (sem atendimento)", key=f"btn_fechar_fer_{data_ref.isoformat()}_{fer_ref['id']}", use_container_width=True):
                try:
                    supabase.table("vistorias_feriados").update({"trabalhar": False}).eq("id", fer_ref["id"]).execute()
                    limpar_cache_feriados()
                    st.session_state.form_fer_ver += 1
                    st.session_state.aviso_sucesso = f"Feriado {data_ref.strftime('%d/%m/%Y')} fechado novamente no app e no site."
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao fechar feriado: {e}")

    if data_ref.weekday() != 6 and (not fer_ref_fechado) and horarios_disponiveis:
        pills_livres = "".join(f'<span class="cv-slot-pill-free">{h}</span>' for h in horarios_disponiveis)
        render_html(f'<div class="cv-slots-bar">{pills_livres}</div>')

    if ponto_base and ags_do_dia:
        if dist_mais_proximo:
            aprox_m = "~" if dist_mais_proximo.get("estimada") else ""
            titulo_gaveta = f"🧭 Distância do Ponto Base • Mais próximo: {aprox_m}{fmt_km(dist_mais_proximo['km'])} (~{fmt_tempo(dist_mais_proximo['minutos'])})"
        else:
            titulo_gaveta = "🧭 Distância do Ponto Base"

        with st.expander(titulo_gaveta, expanded=False):
            render_html('<span class="cv-route-inner-marker marker-hidden"></span>')
            st.caption(f"Referência: {ponto_base}")
            linhas_rota = []
            for idx, (ag_r, d_r) in enumerate(todos_com_dist, start=1):
                eh_top = ag_r["id"] == id_mais_proximo
                tag = '<span class="cv-badge-green">⭐ Mais próximo</span> ' if eh_top else f"<strong>{idx}º</strong> "
                pill_cls = "cv-dist-pill-closest" if eh_top else "cv-dist-pill"
                aprox = "~" if d_r.get("estimada") else ""
                linhas_rota.append(
                    f'<div class="cv-route-item"><div>{tag}⏰ <strong>{esc(ag_r.get("hora_agendamento", ""))}</strong> • '
                    f'{esc(ag_r.get("veiculo", ""))} ({esc(ag_r.get("cliente_nome", ""))}) '
                    f'<span style="color:var(--muted);">— {esc(ag_r.get("endereco", ""))}</span></div>'
                    f'<span class="{pill_cls}">📍 {aprox}{fmt_km(d_r["km"])} • ⏱️ ~{fmt_tempo(d_r["minutos"])}</span></div>'
                )
            for ag_s in [ag for ag in ags_do_dia if ag["id"] not in distancias_dia]:
                motivo = "Endereço não informado" if not (ag_s.get("endereco") or "").strip() else "Endereço não localizado no mapa"
                linhas_rota.append(
                    f'<div class="cv-route-item"><div>⏰ <strong>{esc(ag_s.get("hora_agendamento", ""))}</strong> • '
                    f'{esc(ag_s.get("veiculo", ""))} ({esc(ag_s.get("cliente_nome", ""))})</div>'
                    f'<span class="cv-badge-amber">⚠️ {motivo}</span></div>'
                )
            render_html("".join(linhas_rota))
            if horarios_preenchidos:
                st.caption(f"Horários preenchidos: {', '.join(horarios_preenchidos)}")

    if not ags_do_dia:
        if data_ref.weekday() == 6:
            st.info("Domingo sem atendimentos técnicos (expediente: segunda a sábado, 07:00 às 17:30).")
        elif fer_ref_fechado:
            st.info("Dia bloqueado como feriado. Toque no botão verde acima se desejar liberar o atendimento nesta data.")
        else:
            st.info("Nenhum agendamento para este dia — todos os horários (07:00, 08:30, 10:00, 13:00, 14:30 e 16:00) estão livres.")
    else:
        for ag in ags_do_dia:
            render_card_agendamento(
                ag,
                mapa_empresas,
                nomes_empresas,
                prefixo=f"dia_{data_ref.isoformat()}",
                ponto_base=ponto_base,
                dist_info=distancias_dia.get(ag["id"]),
                eh_mais_proximo=(ag["id"] == id_mais_proximo),
                mostrar_data=False,
            )

# ===== FIM DA PARTE 3 — COLE A PARTE 4 LOGO ABAIXO =====
# =========================================================
# TELA 3: OS (BUSCA INTELIGENTE + LOGOS + OFERTA RASTREADOR)
# =========================================================
def tela_ordem_servico():
    mostrar_aviso_pendente()

    ponto_base = (carregar_perfil().get("ponto_base") or "").strip()
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    hoje = hoje_br()

    todos_ags = carregar_agendamentos(apenas_agendadas=False)
    mapa_wa_id, mapa_wa_placa = mapear_whatsapps_agendamentos(todos_ags)
    agendadas = [a for a in todos_ags if agendamento_ativo(a)]
    atrasadas_frust = [a for a in todos_ags if a.get("status") == "Frustrada" or agendamento_esta_atrasado(a)]

    termo_os = st.text_input(
        "Pesquisar OS",
        placeholder="🔍 Pesquisar veículo, placa, cliente, empresa ou nº da OS...",
        label_visibility="collapsed",
        key="busca_os_inteligente",
    ).strip()

    if termo_os:
        vistorias = carregar_vistorias()
        ags_encontradas = [a for a in todos_ags if a.get("status") in ("Agendada", "Pré-agendada", "Frustrada") and corresponde_busca(a, termo_os)]
        os_encontradas = [v for v in vistorias if corresponde_busca(v, termo_os)]
        total_achados = len(ags_encontradas) + len(os_encontradas)

        render_html(
            f'<div class="cv-day-summary-slim">🔍 Busca por "{esc(termo_os)}" • '
            f'{total_achados} resultado(s) ({len(ags_encontradas)} pendente(s), {len(os_encontradas)} concluída(s))</div>'
        )

        if total_achados == 0:
            st.info(f"Nenhuma OS encontrada com '{termo_os}'. Tente outro trecho de placa, veículo ou cliente.")
        else:
            if ags_encontradas:
                st.markdown(f"#### 📌 Agendadas / Pendentes ({len(ags_encontradas)})")
                dists_busca = calcular_distancias_em_lote(ponto_base, ags_encontradas)
                for ag in ags_encontradas:
                    render_card_agendamento(ag, mapa_empresas, nomes_empresas, prefixo="os_busca", ponto_base=ponto_base, dist_info=dists_busca.get(ag["id"]), mostrar_data=True)
            if os_encontradas:
                st.markdown(f"#### ✅ Concluídas ({len(os_encontradas)})")
                for v in os_encontradas:
                    _render_card_os_concluida(v, mapa_empresas, nomes_empresas, prefixo="os_busca_conc", mapa_wa_id=mapa_wa_id, mapa_wa_placa=mapa_wa_placa)
        return

    qtd_af = len(atrasadas_frust)
    lbl_af = f"Atrasadas ({qtd_af})" if qtd_af else "Atrasadas"

    s1, s2, s3, s4 = st.columns(4)
    for idx, (col, chave_sub, rotulo_sub) in enumerate([(s1, "OS do Dia", "OS do Dia"), (s2, "Próximas OS", "Próximas"), (s3, "Atrasadas / Frustradas", lbl_af), (s4, "Histórico de OS", "Histórico")]):
        with col:
            if idx == 0:
                render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
            if st.button(rotulo_sub, key=f"sub_os_{chave_sub}", type="primary" if st.session_state.os_subaba == chave_sub else "secondary", use_container_width=True):
                st.session_state.os_subaba = chave_sub
                st.session_state.os_card_aberto_id = None
                st.session_state.ag_edit_aberto_id = None
                st.session_state.os_concl_aberto_id = None
                st.rerun()

    if st.session_state.os_subaba == "OS do Dia":
        vistorias = carregar_vistorias()
        ags_hoje = [a for a in todos_ags if str(a.get("data_agendamento", ""))[:10] == hoje.isoformat() and a.get("status") in ("Agendada", "Pré-agendada", "Frustrada")]
        concl_hoje = [v for v in vistorias if str(v.get("data_vistoria", ""))[:10] == hoje.isoformat()]
        render_html(f'<div class="cv-day-summary-slim">📌 OS de Hoje ({hoje.strftime("%d/%m")}) • {len(ags_hoje)} pendente(s) • {len(concl_hoje)} concluída(s)</div>')

        if not ags_hoje:
            st.info("Nenhuma Ordem de Serviço pendente na agenda de hoje.")
        else:
            dists_hoje = calcular_distancias_em_lote(ponto_base, ags_hoje)
            ordenados_h = sorted([(a["id"], dists_hoje[a["id"]]) for a in ags_hoje if a["id"] in dists_hoje and agendamento_ativo(a)], key=lambda x: x[1]["km"])
            id_prox_h = ordenados_h[0][0] if ordenados_h else None
            for ag in ags_hoje:
                render_card_agendamento(ag, mapa_empresas, nomes_empresas, prefixo="os_hoje", ponto_base=ponto_base, dist_info=dists_hoje.get(ag["id"]), eh_mais_proximo=(ag["id"] == id_prox_h), mostrar_data=False)

        if concl_hoje:
            st.markdown(f"#### ✅ Concluídas Hoje ({len(concl_hoje)})")
            for v in concl_hoje:
                _render_card_os_concluida(v, mapa_empresas, nomes_empresas, prefixo="os_dia_conc", mapa_wa_id=mapa_wa_id, mapa_wa_placa=mapa_wa_placa)

    elif st.session_state.os_subaba == "Próximas OS":
        proximas = [a for a in agendadas if str(a.get("data_agendamento", ""))[:10] > hoje.isoformat()]
        render_html(f'<div class="cv-day-summary-slim">📆 Próximas Ordens de Serviço • {len(proximas)} agendada(s)</div>')
        if not proximas:
            st.info("Nenhuma Ordem de Serviço futura agendada.")
        else:
            dists_prox = calcular_distancias_em_lote(ponto_base, proximas)
            for ag in proximas:
                render_card_agendamento(ag, mapa_empresas, nomes_empresas, prefixo="os_prox", ponto_base=ponto_base, dist_info=dists_prox.get(ag["id"]), mostrar_data=True)

    elif st.session_state.os_subaba == "Atrasadas / Frustradas":
        render_html(f'<div class="cv-day-summary-slim">⚠️ Atrasadas ou Frustradas • {len(atrasadas_frust)} pendência(s)</div>')
        if not atrasadas_frust:
            st.success("Nenhuma Ordem de Serviço atrasada ou frustrada!")
        else:
            dists_af = calcular_distancias_em_lote(ponto_base, atrasadas_frust)
            for ag in atrasadas_frust:
                render_card_agendamento(ag, mapa_empresas, nomes_empresas, prefixo="os_atraso", ponto_base=ponto_base, dist_info=dists_af.get(ag["id"]), mostrar_data=True)

    else:
        vistorias = carregar_vistorias()
        render_html(f'<div class="cv-day-summary-slim">🗂️ Histórico de Ordens de Serviço • {len(vistorias)} registro(s)</div>')
        if not vistorias:
            st.info("Nenhuma Ordem de Serviço concluída ainda.")
        else:
            for v in vistorias:
                _render_card_os_concluida(v, mapa_empresas, nomes_empresas, prefixo="os_hist", mapa_wa_id=mapa_wa_id, mapa_wa_placa=mapa_wa_placa)

    render_html('<div class="cv-card-sep"></div>')
    if not st.session_state.mostrar_nova_os:
        render_html('<span class="marker-lavender marker-hidden"></span>')
    if st.button("▲ Fechar Nova Ordem de Serviço" if st.session_state.mostrar_nova_os else "+ Nova Ordem de Serviço (Avulsa)", key="btn_toggle_nova_os", type="primary" if st.session_state.mostrar_nova_os else "secondary", use_container_width=True):
        st.session_state.mostrar_nova_os = not st.session_state.mostrar_nova_os
        st.rerun()

    if st.session_state.mostrar_nova_os:
        render_formulario_os(mapa_empresas, nomes_empresas, chave_prefixo="avulsa", ag=None)


def _render_card_os_concluida(v: dict, mapa_empresas: dict, nomes_empresas: list, prefixo: str, mapa_wa_id: dict = None, mapa_wa_placa: dict = None):
    st_pg = v.get("status_pagamento", "Pendente")
    badge = "cv-badge-green" if st_pg == "Recebido" else ("cv-badge-amber" if st_pg == "Sem Cobrança" else "cv-badge-purple")
    valor_str = "Sem cobrança" if st_pg == "Sem Cobrança" else fmt_moeda(v.get("valor", 0))
    cli_txt = f"👤 {esc(v['cliente_nome'])} • " if v.get("cliente_nome") else ""
    emp_inline = html_empresa_inline(v["empresa_nome"], mapa_empresas)
    end_txt = f"<div class='cv-card-sub'>📍 {esc(v['endereco'])}</div>" if v.get("endereco") else ""
    uid = f"{prefixo}_{v['id']}"
    aberto = st.session_state.os_concl_aberto_id == uid

    oferta_html = ""
    if eh_servico_vistoria(v, mapa_empresas):
        tel_cli = buscar_whatsapp_os(v, mapa_wa_id or {}, mapa_wa_placa or {})
        msg_oferta = mensagem_oferta_rastreador(v.get("cliente_nome", ""), v.get("veiculo", ""), v.get("placa", ""), v.get("data_vistoria", ""))
        wa_oferta_url = link_whatsapp_com_fallback(tel_cli, msg_oferta)
        oferta_html = f'<div class="cv-card-links-row"><a class="wa-btn-wide" href="{wa_oferta_url}" target="_blank">💬 Oferta Rastreador (R$ 40)</a></div>'

    render_html(
        f"""
        <div class="cv-card">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                <span class="cv-card-title">OS #{v['id']} • {esc(v['veiculo'])} ({esc(v['placa'])})</span>
                <span class="{badge}">{esc(st_pg)}</span>
            </div>
            <div class="cv-card-sub">
                {cli_txt}{emp_inline} • 📅 {fmt_data_br(v['data_vistoria'])} • 🔧 {esc(v.get('tipo_vistoria', 'Cautelar'))} •
                <strong style="color:var(--text);">{valor_str}</strong>
            </div>
            {end_txt}
            {oferta_html}
        </div>
        """
    )

    render_html('<span class="marker-drawer marker-hidden"></span>')
    if st.button("▲ Fechar detalhes" if aberto else "📷 Ver foto / Editar ▾", key=f"btn_open_{uid}", use_container_width=True):
        st.session_state.os_concl_aberto_id = None if aberto else uid
        st.rerun()

    if aberto:
        with st.container(border=True):
            if v.get("cliente_nome"):
                st.write(f"**Cliente:** {v['cliente_nome']}")
            if uid in st.session_state.fotos_abertas:
                foto_b64 = carregar_foto_os(v["id"])
                if foto_b64:
                    st.image(base64_para_bytes(foto_b64), width=260)
                else:
                    st.caption("Sem foto anexada nesta OS.")
            else:
                if st.button("📷 Ver foto anexada", key=f"ver_foto_{uid}"):
                    st.session_state.fotos_abertas.add(uid)
                    st.rerun()
            render_editor_os(v, mapa_empresas, nomes_empresas, prefixo_key=prefixo)


# =========================================================
# TELA 4: EMPRESAS PARCEIRAS (COM UPLOAD DE LOGO / SÍMBOLO)
# =========================================================
def tela_empresas():
    mostrar_aviso_pendente()
    ver = st.session_state.form_emp_ver
    empresas = carregar_empresas()
    mapa_empresas = {e["nome"]: e for e in empresas}
    render_html(f'<div class="cv-day-summary-slim">🤝 Empresas Parceiras • {len(empresas)} cadastrada(s)</div>')

    if not empresas:
        st.info("Nenhuma empresa cadastrada ainda. Adicione a primeira abaixo.")
    else:
        for emp in empresas:
            wa_url = link_whatsapp(emp.get("whatsapp", ""))
            wa_html = f'<a class="wa-btn" href="{wa_url}" target="_blank">💬 WhatsApp</a>' if wa_url else ""
            cat_emp = emp.get("categoria_servico") or "Vistoria"
            sem_fin_emp = bool(emp.get("sem_financeiro"))
            tipos_label = emp.get("tipo_vistoria") or opcoes_por_categoria(cat_emp)[0]
            cat_badge = '<span class="cv-badge-red">📡 Rastreamento</span>' if cat_emp == "Rastreamento" else '<span class="cv-badge-purple">🔍 Vistoria</span>'
            fin_txt = "Somente Agenda (Sem Cobrança)" if sem_fin_emp else f"Paga dia {int(emp.get('dia_pagamento') or 15):02d} • {fmt_moeda(emp.get('valor_padrao', 0))}"
            titulo_emp_html = html_titulo_empresa(emp["nome"], mapa_empresas)
            aberto = st.session_state.emp_edit_aberto_id == emp["id"]

            render_html(
                f"""
                <div class="cv-card">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
                        <div style="flex:1;min-width:180px;">
                            <div>{titulo_emp_html}</div>
                            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:5px;">
                                {cat_badge}
                                <span class="cv-badge-amber">{esc(tipos_label)}</span>
                            </div>
                            <div class="cv-card-sub">Resp.: {esc(emp.get('responsavel') or '-')} • {fin_txt}</div>
                        </div>
                        <div>{wa_html}</div>
                    </div>
                </div>
                """
            )

            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("▲ Fechar edição" if aberto else "⚙️ Editar / Excluir ▾", key=f"toggle_emp_edit_{emp['id']}", use_container_width=True):
                st.session_state.emp_edit_aberto_id = None if aberto else emp["id"]
                st.rerun()

            if aberto:
                with st.container(border=True):
                    e_nome = st.text_input("Nome da Empresa", value=emp["nome"], key=f"ee_nome_{emp['id']}_{ver}")
                    e_cat = st.radio("Serviço que a empresa presta", CATEGORIAS_EMPRESA, index=CATEGORIAS_EMPRESA.index(cat_emp) if cat_emp in CATEGORIAS_EMPRESA else 0, horizontal=True, key=f"ee_cat_{emp['id']}_{ver}")
                    e_opcoes = opcoes_por_categoria(e_cat)
                    e_tipos = st.multiselect("Tipo de Serviço" if e_cat == "Rastreamento" else "Tipo de Vistoria", e_opcoes, default=parse_tipos_empresa(emp.get("tipo_vistoria"), e_cat), key=f"ee_tipos_{emp['id']}_{ver}_{e_cat}")
                    e_sem_fin = st.checkbox("Sem controle financeiro (apenas agenda)", value=sem_fin_emp if e_cat == cat_emp else (e_cat == "Rastreamento"), key=f"ee_semfin_{emp['id']}_{ver}_{e_cat}")

                    st.markdown("**Logo / Símbolo da Empresa (opcional)**")
                    logo_atual = (emp.get("logo_base64") or "").strip()
                    if logo_atual:
                        lc1, lc2 = st.columns([0.9, 3.1])
                        with lc1:
                            try:
                                st.image(base64_para_bytes(logo_atual), width=48)
                            except Exception:
                                pass
                        with lc2:
                            e_remover_logo = st.checkbox("Remover logo atual", value=False, key=f"ee_remlogo_{emp['id']}_{ver}")
                    else:
                        e_remover_logo = False

                    e_logo_up = st.file_uploader(
                        "Anexar ou trocar símbolo (PNG ou JPG)",
                        type=["png", "jpg", "jpeg", "webp"],
                        key=f"ee_logo_{emp['id']}_{ver}",
                    )
                    if e_logo_up is not None:
                        st.image(e_logo_up, width=52)

                    e_resp = st.text_input("Nome do Responsável", value=emp.get("responsavel") or "", key=f"ee_resp_{emp['id']}_{ver}")
                    e_wa = st.text_input("Celular (WhatsApp)", value=emp.get("whatsapp") or "", key=f"ee_wa_{emp['id']}_{ver}")

                    if not e_sem_fin:
                        ec1, ec2 = st.columns(2)
                        with ec1:
                            e_dia = st.number_input("Dia do Pagamento", 1, 31, int(emp.get("dia_pagamento") or 15), key=f"ee_dia_{emp['id']}_{ver}")
                        with ec2:
                            e_val = st.number_input("Valor Padrão (R$)", min_value=0.0, value=float(emp.get("valor_padrao") or 0.0), step=1.0, format="%.2f", key=f"ee_val_{emp['id']}_{ver}")
                    else:
                        e_dia, e_val = 15, 0.0

                    b1, b2 = st.columns([2.0, 1.0])
                    with b1:
                        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                        if st.button("💾 Salvar Alterações", key=f"ee_save_{emp['id']}_{ver}", type="primary", use_container_width=True):
                            nova_logo_b64 = None if e_remover_logo else (logo_atual or None)
                            if e_logo_up is not None:
                                try:
                                    nova_logo_b64 = comprimir_logo_para_base64(e_logo_up)
                                except Exception as err_l:
                                    st.error(f"Erro ao processar a logo: {err_l}")
                                    nova_logo_b64 = logo_atual or None
                            try:
                                supabase.table("vistorias_empresas").update(
                                    {
                                        "nome": e_nome.strip(),
                                        "categoria_servico": e_cat,
                                        "tipo_vistoria": ", ".join(e_tipos) if e_tipos else e_opcoes[0],
                                        "sem_financeiro": bool(e_sem_fin),
                                        "responsavel": e_resp.strip(),
                                        "whatsapp": e_wa.strip(),
                                        "dia_pagamento": int(e_dia),
                                        "valor_padrao": float(e_val),
                                        "logo_base64": nova_logo_b64,
                                    }
                                ).eq("id", emp["id"]).execute()
                                limpar_cache_empresas()
                                st.session_state.emp_edit_aberto_id = None
                                st.session_state.form_emp_ver += 1
                                st.session_state.aviso_sucesso = f"Alterações de '{e_nome.strip()}' salvas!"
                                st.rerun()
                            except Exception as e:
                                if "logo_base64" in str(e):
                                    st.error("Rode o comando SQL no Supabase para criar a coluna `logo_base64` na tabela `vistorias_empresas`.")
                                else:
                                    st.error(f"Erro ao salvar alterações: {e}")
                    with b2:
                        render_html('<span class="marker-red marker-hidden"></span>')
                        if st.button("🗑️ Excluir", key=f"ee_del_{emp['id']}_{ver}", use_container_width=True):
                            supabase.table("vistorias_empresas").delete().eq("id", emp["id"]).execute()
                            limpar_cache_empresas()
                            st.session_state.emp_edit_aberto_id = None
                            st.session_state.form_emp_ver += 1
                            st.session_state.aviso_sucesso = f"Empresa '{emp['nome']}' removida."
                            st.rerun()

            render_html('<div class="cv-card-sep"></div>')

    abrir_novo_emp = st.session_state.mostrar_nova_emp or (not empresas)
    if not abrir_novo_emp:
        render_html('<span class="marker-lavender marker-hidden"></span>')
    if st.button("▲ Fechar Nova Empresa" if abrir_novo_emp else "+ Adicionar Nova Empresa", key="btn_toggle_nova_emp", type="primary" if abrir_novo_emp else "secondary", use_container_width=True):
        st.session_state.mostrar_nova_emp = not abrir_novo_emp
        st.rerun()

    if abrir_novo_emp:
        with st.container(border=True):
            st.markdown("**🤝 Nova Empresa Parceira**")
            nome = st.text_input("Nome da Empresa", key=f"emp_nome_{ver}")
            categoria_sel = st.radio("Serviço que a empresa presta", CATEGORIAS_EMPRESA, horizontal=True, key=f"emp_cat_{ver}")
            if categoria_sel == "Rastreamento":
                tipos_sel = st.multiselect("Tipo de Serviço", TIPOS_RASTREAMENTO_OPCOES, default=TIPOS_RASTREAMENTO_OPCOES, key=f"emp_tipos_ras_{ver}")
                sem_fin = st.checkbox("Sem controle financeiro (apenas agenda de horários, sem cobrança)", value=True, key=f"emp_semfin_ras_{ver}")
            else:
                tipos_sel = st.multiselect("Tipo de Vistoria", TIPOS_VISTORIA_OPCOES, default=["Cautelar"], key=f"emp_tipos_vis_{ver}")
                sem_fin = st.checkbox("Sem controle financeiro (apenas agenda)", value=False, key=f"emp_semfin_vis_{ver}")

            logo_up_nova = st.file_uploader(
                "Logo / Símbolo da Empresa (opcional — PNG ou JPG)",
                type=["png", "jpg", "jpeg", "webp"],
                key=f"emp_logo_{ver}",
            )
            if logo_up_nova is not None:
                st.image(logo_up_nova, width=52)

            responsavel = st.text_input("Nome do Responsável", key=f"emp_resp_{ver}")
            whatsapp = st.text_input("Celular (WhatsApp)", key=f"emp_wa_{ver}")

            if not sem_fin:
                c1, c2 = st.columns(2)
                with c1:
                    dia_pagamento = st.number_input("Dia do Pagamento", 1, 31, 15, step=1, key=f"emp_dia_{ver}")
                with c2:
                    valor_padrao = st.number_input("Valor Padrão (R$)", min_value=0.0, value=0.0, step=1.0, format="%.2f", key=f"emp_val_{ver}")
            else:
                dia_pagamento, valor_padrao = 15, 0.0

            if st.button("+ Salvar Empresa", key=f"btn_salvar_emp_{ver}", type="primary", use_container_width=True):
                if not nome.strip():
                    st.warning("Informe o nome da empresa.")
                else:
                    logo_nova_b64 = None
                    if logo_up_nova is not None:
                        try:
                            logo_nova_b64 = comprimir_logo_para_base64(logo_up_nova)
                        except Exception as err_l:
                            st.error(f"Erro ao processar a logo: {err_l}")
                            return
                    try:
                        supabase.table("vistorias_empresas").insert(
                            {
                                "nome": nome.strip(),
                                "categoria_servico": categoria_sel,
                                "tipo_vistoria": ", ".join(tipos_sel) if tipos_sel else opcoes_por_categoria(categoria_sel)[0],
                                "sem_financeiro": bool(sem_fin),
                                "responsavel": responsavel.strip(),
                                "whatsapp": whatsapp.strip(),
                                "dia_pagamento": int(dia_pagamento),
                                "valor_padrao": float(valor_padrao),
                                "logo_base64": logo_nova_b64,
                            }
                        ).execute()
                        limpar_cache_empresas()
                        st.session_state.mostrar_nova_emp = False
                        st.session_state.form_emp_ver += 1
                        st.session_state.aviso_sucesso = f"Empresa '{nome.strip()}' cadastrada com sucesso!"
                        st.rerun()
                    except Exception as e:
                        if "logo_base64" in str(e):
                            st.error("Rode o comando SQL no Supabase para criar a coluna `logo_base64` na tabela `vistorias_empresas`.")
                        else:
                            st.error(f"Erro ao salvar empresa: {e}")


# =========================================================
# TELA 5: FINANCEIRO (COM LOGOS DAS EMPRESAS)
# =========================================================
def tela_financeiro():
    mostrar_aviso_pendente()

    nav1, nav2, nav3 = st.columns([0.8, 3.4, 0.8])
    with nav1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        if st.button("◀", key="mes_ant", use_container_width=True):
            if st.session_state.fin_mes == 1:
                st.session_state.fin_mes, st.session_state.fin_ano = 12, st.session_state.fin_ano - 1
            else:
                st.session_state.fin_mes -= 1
            st.session_state.fin_edit_aberto_id = None
            st.rerun()
    with nav2:
        titulo_mes = f"{MESES_PT[st.session_state.fin_mes]} {st.session_state.fin_ano}"
        render_html(f'<div class="cv-month-bar">📅 {titulo_mes}</div>')
    with nav3:
        if st.button("▶", key="mes_prox", use_container_width=True):
            if st.session_state.fin_mes == 12:
                st.session_state.fin_mes, st.session_state.fin_ano = 1, st.session_state.fin_ano + 1
            else:
                st.session_state.fin_mes += 1
            st.session_state.fin_edit_aberto_id = None
            st.rerun()

    vistorias = [v for v in carregar_vistorias(st.session_state.fin_ano, st.session_state.fin_mes) if v.get("status_pagamento") != "Sem Cobrança"]
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    dias_pgto = {e["nome"]: int(e.get("dia_pagamento") or 15) for e in empresas}

    pendentes = [v for v in vistorias if v.get("status_pagamento") != "Recebido"]
    recebidas = [v for v in vistorias if v.get("status_pagamento") == "Recebido"]
    total_pendente = sum(float(v.get("valor") or 0) for v in pendentes)
    total_recebido = sum(float(v.get("valor") or 0) for v in recebidas)

    render_html(
        f"""
        <div class="cv-hero-purple">
            <div class="cv-hero-label">💼 Total Líquido a Receber</div>
            <div class="cv-hero-value">{fmt_moeda(total_pendente)}</div>
            <div class="cv-hero-sub">{len(vistorias)} Vistorias Faturáveis • {len(pendentes)} OS Pendentes</div>
            <div class="cv-pill-row">
                <span class="cv-pill-light">Pendente: {fmt_moeda(total_pendente)}</span>
                <span class="cv-pill-green">✓ Já Recebido: {fmt_moeda(total_recebido)}</span>
            </div>
        </div>
        """
    )

    st.markdown("#### A Receber por Empresa")
    grupos_pend = {}
    for v in pendentes:
        grupos_pend.setdefault(v["empresa_nome"], []).append(v)

    if not grupos_pend:
        st.info("Nenhum valor pendente de recebimento neste mês.")
    else:
        for emp_nome, lista_os in sorted(grupos_pend.items()):
            qtd = len(lista_os)
            soma = sum(float(x.get("valor") or 0) for x in lista_os)
            media = soma / qtd if qtd else 0
            dia_p = dias_pgto.get(emp_nome, 15)
            badge_cls = "cv-badge-purple" if dia_p == 15 else "cv-badge-red"
            titulo_emp_html = html_titulo_empresa(emp_nome, mapa_empresas)
            uid_pend = f"pend_{emp_nome}_{st.session_state.fin_ano}_{st.session_state.fin_mes}"
            aberto_p = st.session_state.fin_edit_aberto_id == uid_pend

            render_html(
                f"""
                <div class="cv-card">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                            {titulo_emp_html}
                            <span class="{badge_cls}">Paga dia {dia_p:02d}</span>
                        </div>
                        <span style="font-weight:800;font-size:1.12rem;color:var(--text);">{fmt_moeda(soma)}</span>
                    </div>
                    <div class="cv-card-sub" style="margin-top:6px;">{qtd} vistoria(s) concluída(s) • {fmt_moeda(media)} por OS</div>
                </div>
                """
            )

            col_baixa, col_pdf = st.columns([3.0, 1.0])
            with col_baixa:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                render_html('<span class="marker-green marker-hidden"></span>')
                if st.button("✓ Marcar como Recebido", key=f"baixar_{uid_pend}", use_container_width=True):
                    supabase.table("vistorias").update({"status_pagamento": "Recebido", "data_recebimento": hoje_br().isoformat()}).in_("id", [x["id"] for x in lista_os]).execute()
                    limpar_cache_vistorias()
                    st.session_state.fin_edit_aberto_id = None
                    st.session_state.aviso_sucesso = f"Baixa registrada para {emp_nome}!"
                    st.rerun()
            with col_pdf:
                if PDF_DISPONIVEL:
                    nome_arq = re.sub(r"\W+", "_", emp_nome)
                    st.download_button("📄 PDF", data=gerar_pdf_lote(lista_os, titulo_mes, emp_nome), file_name=f"cobranca_{nome_arq}_{st.session_state.fin_mes:02d}.pdf", mime="application/pdf", key=f"pdf_p_{uid_pend}", use_container_width=True)

            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("▲ Fechar edição de OS" if aberto_p else f"⚙️ Editar / Excluir OS ({qtd}) ▾", key=f"toggle_{uid_pend}", use_container_width=True):
                st.session_state.fin_edit_aberto_id = None if aberto_p else uid_pend
                st.rerun()

            if aberto_p:
                with st.container(border=True):
                    for os_item in lista_os:
                        render_editor_os(os_item, mapa_empresas, nomes_empresas, prefixo_key="fin_pend")

            render_html('<div class="cv-card-sep"></div>')

    st.markdown("#### Pagamentos Recebidos")
    grupos_rec = {}
    for v in recebidas:
        grupos_rec.setdefault(v["empresa_nome"], []).append(v)

    if not grupos_rec:
        st.caption("Nenhuma baixa registrada neste mês ainda.")
    else:
        for emp_nome, lista_os in sorted(grupos_rec.items()):
            qtd = len(lista_os)
            soma = sum(float(x.get("valor") or 0) for x in lista_os)
            media = soma / qtd if qtd else 0
            datas_rec = [x.get("data_recebimento") for x in lista_os if x.get("data_recebimento")]
            dt_label = fmt_data_curta(max(datas_rec)) if datas_rec else "-"
            titulo_rec_html = html_titulo_empresa(emp_nome, mapa_empresas, titulo_cls="cv-card-green-title")
            uid_rec = f"rec_{emp_nome}_{st.session_state.fin_ano}_{st.session_state.fin_mes}"
            aberto_r = st.session_state.fin_edit_aberto_id == uid_rec

            render_html(
                f"""
                <div class="cv-card-green">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                            {titulo_rec_html}
                            <span class="cv-badge-green">✓ Recebido em {dt_label}</span>
                        </div>
                        <span class="cv-card-green-title">{fmt_moeda(soma)}</span>
                    </div>
                    <div class="cv-card-green-sub">{qtd} vistoria(s) • {fmt_moeda(media)} por OS</div>
                </div>
                """
            )

            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("▲ Fechar gerenciamento" if aberto_r else "⚙️ Gerenciar / Desfazer baixa ▾", key=f"toggle_{uid_rec}", use_container_width=True):
                st.session_state.fin_edit_aberto_id = None if aberto_r else uid_rec
                st.rerun()

            if aberto_r:
                with st.container(border=True):
                    render_html('<span class="marker-red marker-hidden"></span>')
                    if st.button(f"↩️ Desfazer baixa de {emp_nome}", key=f"estornar_{uid_rec}", use_container_width=True):
                        supabase.table("vistorias").update({"status_pagamento": "Pendente", "data_recebimento": None}).in_("id", [x["id"] for x in lista_os]).execute()
                        limpar_cache_vistorias()
                        st.session_state.fin_edit_aberto_id = None
                        st.session_state.aviso_sucesso = f"Baixa de {emp_nome} desfeita."
                        st.rerun()
                    st.markdown("---")
                    for os_item in lista_os:
                        render_editor_os(os_item, mapa_empresas, nomes_empresas, prefixo_key="fin_rec")

            render_html('<div class="cv-card-sep"></div>')

    if PDF_DISPONIVEL and vistorias:
        render_html('<div class="cv-card-sep"></div>')
        st.download_button("📄 Baixar Relatório Mensal em PDF", data=gerar_pdf_lote(vistorias, titulo_mes, "Todas (Financeiro)"), file_name=f"financeiro_{st.session_state.fin_ano}_{st.session_state.fin_mes:02d}.pdf", mime="application/pdf", use_container_width=True)


# =========================================================
# TELA 6: PDF (COM BUSCA INTELIGENTE + LOGOS + OFERTA)
# =========================================================
def tela_pdf():
    mostrar_aviso_pendente()

    if not PDF_DISPONIVEL:
        st.warning("Adicione `fpdf2` no seu arquivo `requirements.txt` para habilitar o download de PDFs.")

    todas = carregar_vistorias()
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    mapa_wa_id, mapa_wa_placa = mapear_whatsapps_agendamentos(carregar_agendamentos(apenas_agendadas=False))

    if not todas:
        st.info("Nenhuma vistoria concluída registrada até o momento.")
        return

    termo_pdf = st.text_input(
        "Pesquisar PDF",
        placeholder="🔍 Pesquisar veículo, placa, cliente ou nº da OS...",
        label_visibility="collapsed",
        key="busca_pdf_inteligente",
    ).strip()

    empresas_unicas = ["Todas"] + sorted({v["empresa_nome"] for v in todas})
    f1, f2 = st.columns(2)
    with f1:
        f_emp = st.selectbox("Empresa", empresas_unicas)
    with f2:
        f_status = st.selectbox("Status", ["Todos", "Pendente", "Recebido", "Sem Cobrança"])

    filtradas = [
        v for v in todas
        if (f_emp == "Todas" or v["empresa_nome"] == f_emp)
        and (f_status == "Todos" or v.get("status_pagamento") == f_status)
        and corresponde_busca(v, termo_pdf)
    ]

    if PDF_DISPONIVEL and filtradas:
        st.download_button(f"📥 Baixar PDF em Lote ({len(filtradas)} OS)", data=gerar_pdf_lote(filtradas, "Relatório Filtrado", f_emp), file_name="relatorio_vistorias_lote.pdf", mime="application/pdf", type="primary", use_container_width=True)

    render_html(f'<div class="cv-day-summary-slim">📄 Relatórios em PDF • {len(filtradas)} registro(s)</div>')

    if not filtradas:
        st.info("Nenhuma OS encontrada com os filtros informados.")
        return

    for v in filtradas:
        st_pg = v.get("status_pagamento", "Pendente")
        badge = "cv-badge-green" if st_pg == "Recebido" else ("cv-badge-amber" if st_pg == "Sem Cobrança" else "cv-badge-purple")
        val_str = "Sem cobrança" if st_pg == "Sem Cobrança" else fmt_moeda(v.get("valor", 0))
        cli_txt = f"👤 {esc(v['cliente_nome'])} • " if v.get("cliente_nome") else ""
        emp_inline = html_empresa_inline(v["empresa_nome"], mapa_empresas)
        end_txt = f"<div class='cv-card-sub'>📍 {esc(v['endereco'])}</div>" if v.get("endereco") else ""
        aberto = st.session_state.pdf_card_aberto_id == v["id"]

        oferta_html = ""
        if eh_servico_vistoria(v, mapa_empresas):
            tel_cli = buscar_whatsapp_os(v, mapa_wa_id, mapa_wa_placa)
            msg_oferta = mensagem_oferta_rastreador(v.get("cliente_nome", ""), v.get("veiculo", ""), v.get("placa", ""), v.get("data_vistoria", ""))
            wa_oferta_url = link_whatsapp_com_fallback(tel_cli, msg_oferta)
            oferta_html = f'<div class="cv-card-links-row"><a class="wa-btn-wide" href="{wa_oferta_url}" target="_blank">💬 Oferta Rastreador (R$ 40)</a></div>'

        render_html(
            f"""
            <div class="cv-card">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <span class="cv-card-title">OS #{v['id']} • {esc(v['veiculo'])} ({esc(v['placa'])})</span>
                    <span class="{badge}">{esc(st_pg)}</span>
                </div>
                <div class="cv-card-sub">
                    {cli_txt}{emp_inline} • 📅 {fmt_data_br(v['data_vistoria'])} • 🔧 {esc(v.get('tipo_vistoria', 'Cautelar'))} •
                    <strong style="color:var(--text);">{val_str}</strong>
                </div>
                {end_txt}
                {oferta_html}
            </div>
            """
        )

        render_html('<span class="marker-drawer marker-hidden"></span>')
        if st.button("▲ Fechar detalhes" if aberto else "📄 Ver foto / PDF / Editar ▾", key=f"toggle_pdf_card_{v['id']}", use_container_width=True):
            st.session_state.pdf_card_aberto_id = None if aberto else v["id"]
            st.rerun()

        if aberto:
            with st.container(border=True):
                if v.get("cliente_nome"):
                    st.write(f"**Cliente:** {v['cliente_nome']}")

                p_col1, p_col2 = st.columns(2)
                chave_foto = f"pdf_{v['id']}"
                with p_col1:
                    render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                    if chave_foto in st.session_state.fotos_abertas:
                        foto_b64 = carregar_foto_os(v["id"])
                        if foto_b64:
                            st.image(base64_para_bytes(foto_b64), width=240)
                        else:
                            st.caption("Sem foto anexada.")
                    else:
                        if st.button("📷 Ver foto anexada", key=f"ver_foto_{chave_foto}", use_container_width=True):
                            st.session_state.fotos_abertas.add(chave_foto)
                            st.rerun()

                with p_col2:
                    if PDF_DISPONIVEL:
                        if v["id"] in st.session_state.pdfs_prontos:
                            st.download_button("⬇️ Baixar PDF Individual", data=st.session_state.pdfs_prontos[v["id"]], file_name=f"OS_{v['id']}_{v['placa']}.pdf", mime="application/pdf", key=f"dl_pdf_ind_{v['id']}", type="primary", use_container_width=True)
                        else:
                            if st.button("📄 Gerar PDF Individual", key=f"gen_pdf_ind_{v['id']}", type="primary", use_container_width=True):
                                st.session_state.pdfs_prontos[v["id"]] = gerar_pdf_individual(v, carregar_foto_os(v["id"]))
                                st.rerun()

                st.markdown("---")
                render_editor_os(v, mapa_empresas, nomes_empresas, prefixo_key="pdf_tab")

        render_html('<div class="cv-card-sep"></div>')


# =========================================================
# BARRA SUPERIOR E BARRA INFERIOR FIXA
# =========================================================
def render_barra_inferior():
    abas = [
        ("Agenda", "📅  \nAgenda"),
        ("Ordem de Serviço", "✅  \nOS"),
        ("Empresas", "🤝  \nEmpresas"),
        ("Financeiro", "💰  \nFinanceiro"),
        ("PDF", "📄  \nPDF"),
        ("Perfil", "👤  \nPerfil"),
    ]
    cols_nav = st.columns(len(abas))
    for idx, (col, (chave, rotulo)) in enumerate(zip(cols_nav, abas)):
        with col:
            if idx == 0:
                render_html('<span class="cv-bottom-nav-marker marker-hidden"></span>')
            if st.button(rotulo, key=f"nav_{chave}", type="primary" if st.session_state.pagina == chave else "secondary", use_container_width=True):
                st.session_state.pagina = chave
                fechar_paineis_abertos()
                st.rerun()


def main():
    sincronizar_sessao()

    if not st.session_state.autenticado:
        tela_login()
        return

    top1, top2, top3 = st.columns([3.8, 0.55, 0.95])
    with top1:
        render_html('<div class="brand-bar cv-top-bar-marker">🚗 Controle de Vistorias</div>')
    with top2:
        botao_alternar_tema("app")
    with top3:
        if st.button("🚪 Sair", key="btn_sair_app", use_container_width=True):
            st.session_state.autenticado = False
            fechar_paineis_abertos()
            _limpar_token_url()
            st.rerun()

    if st.session_state.pagina == "Agenda":
        tela_agenda()
    elif st.session_state.pagina == "Ordem de Serviço":
        tela_ordem_servico()
    elif st.session_state.pagina == "Empresas":
        tela_empresas()
    elif st.session_state.pagina == "Financeiro":
        tela_financeiro()
    elif st.session_state.pagina == "PDF":
        tela_pdf()
    elif st.session_state.pagina == "Perfil":
        tela_perfil()

    render_barra_inferior()


if __name__ == "__main__":
    main()
