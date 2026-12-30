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
import secrets as py_secrets
import tempfile
import time as time_mod
import unicodedata
import urllib.request
import zipfile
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

CATEGORIAS_EMPRESA = ["Vistoria", "Rastreamento", "Ambos"]
TIPOS_AMBOS_EXTRAS = ["Instalação + Vistoria"]
TIPOS_VISTORIA_OPCOES = ["Cautelar", "Sinistro", "Seguro", "Outra"]
TIPOS_RASTREAMENTO_OPCOES = ["Instalação", "Manutenção", "Retirada"]
VALORES_PADRAO_RASTREAMENTO = {
    "Instalação": 50.0,
    "Manutenção": 30.0,
    "Retirada": 30.0,
}

PRESTADOR_PADRAO = "AD Rastreamento ADM"
ESPECIALIDADES_PRESTADOR = ["Ambos", "Vistoria", "Rastreamento"]
TIPOS_REPASSE_PRESTADOR = ["Fixo", "Percentual (%)"]

DURACAO_ATENDIMENTO_MIN = 90
HORARIOS_PADRAO = ["07:00", "08:30", "10:00", "13:00", "14:30", "16:00"]
HORARIOS_EXTRAS_POSSIVEIS = ["17:30", "19:00", "20:30", "22:00"]
STATUS_ATIVOS = ("Agendada", "Pré-agendada")

COLUNAS_VISTORIA_LEVE = (
    "id, agendamento_id, empresa_id, empresa_nome, cliente_nome, endereco, "
    "veiculo, placa, data_vistoria, valor, tipo_vistoria, status_pagamento, "
    "data_recebimento, prestador_nome, valor_repasse, status_repasse, "
    "data_pagamento_repasse, rastreador_codigo_id, rastreador_imei, created_at"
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
# HASH DE SENHA (PRESTADORES) E CONTROLE DE SESSÃO (1 HORA)
# =========================================================
def hash_senha(senha: str) -> str:
    salt = py_secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(senha).encode("utf-8"), bytes.fromhex(salt), 120_000)
    return f"pbkdf2${salt}${dk.hex()}"


def verificar_senha(senha_digitada: str, senha_armazenada: str) -> bool:
    if not senha_armazenada or not senha_digitada:
        return False
    arm = str(senha_armazenada).strip()
    if arm.startswith("pbkdf2$"):
        partes = arm.split("$")
        if len(partes) != 3:
            return False
        _, salt_hex, hash_hex = partes
        try:
            dk = hashlib.pbkdf2_hmac("sha256", str(senha_digitada).encode("utf-8"), bytes.fromhex(salt_hex), 120_000)
            return hmac.compare_digest(dk.hex(), hash_hex)
        except Exception:
            return False
    return hmac.compare_digest(str(senha_digitada), arm)


def _chave_assinatura() -> bytes:
    segredo_extra = str(st.secrets.get("SUPABASE_KEY", "ad-vistoria-key"))
    return f"{LOGIN_SENHA}:{segredo_extra}".encode("utf-8")


def _criar_token_sessao(perfil: str = "admin", prest_id=None) -> str:
    exp = int(time_mod.time()) + SESSAO_TIMEOUT_SEGUNDOS
    pid = str(int(prest_id)) if (perfil == "prestador" and prest_id is not None) else "0"
    role_code = "p" if perfil == "prestador" else "a"
    msg = f"{role_code}|{pid}|{exp}".encode("utf-8")
    sig = hmac.new(_chave_assinatura(), msg, hashlib.sha256).hexdigest()[:24]
    return f"{exp}.{role_code}.{pid}.{sig}"


def _validar_token_sessao(token: str):
    """Retorna (valido, exp, perfil_acesso, prest_id_ou_None)."""
    if not token or "." not in str(token):
        return False, 0, "admin", None
    partes = str(token).split(".")
    try:
        if len(partes) == 4:
            exp_str, role_code, pid_str, sig = partes
            exp = int(exp_str)
            if exp <= int(time_mod.time()) or role_code not in ("a", "p"):
                return False, exp, "admin", None
            msg = f"{role_code}|{pid_str}|{exp}".encode("utf-8")
            esperada = hmac.new(_chave_assinatura(), msg, hashlib.sha256).hexdigest()[:24]
            if not hmac.compare_digest(sig, esperada):
                return False, exp, "admin", None
            if role_code == "p":
                return True, exp, "prestador", int(pid_str)
            return True, exp, "admin", None
        elif len(partes) == 2:
            exp_str, sig = partes
            exp = int(exp_str)
            if exp <= int(time_mod.time()):
                return False, exp, "admin", None
            msg = f"{LOGIN_USUARIO}|{exp}".encode("utf-8")
            esperada = hmac.new(_chave_assinatura(), msg, hashlib.sha256).hexdigest()[:24]
            return hmac.compare_digest(sig, esperada), exp, "admin", None
    except Exception:
        return False, 0, "admin", None
    return False, 0, "admin", None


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


# =========================================================
# ESTADO INICIAL DA SESSÃO
# =========================================================
DEFAULTS_SESSAO = {
    "autenticado": False,
    "perfil_acesso": "admin",
    "prestador_logado_id": None,
    "prestador_logado_nome": PRESTADOR_PADRAO,
    "manter_conectado": True,
    "ultimo_acesso": int(time_mod.time()),
    "aviso_expirado": False,
    "tema": "claro",
    "pagina": "Agenda",
    "confirmacao_pendente": None,
    "os_subaba": "OS do Dia",
    "emp_subaba": "Empresas",
    "est_filtro": "Na Central",
    "fin_mes": hoje_br().month,
    "fin_ano": hoje_br().year,
    "fin_filtro_prest": "Todos",
    "agenda_filtro": "Hoje",
    "cal_mes": hoje_br().month,
    "cal_ano": hoje_br().year,
    "cal_data_selecionada": hoje_br(),
    "cal_filtro_emp": None,
    "horarios_extras_dia": {},
    "form_emp_ver": 0,
    "form_prest_ver": 0,
    "form_ag_ver": 0,
    "form_os_ver": 0,
    "form_fer_ver": 0,
    "fin_edit_ver": 0,
    "modal_nonce": 0,
    "aviso_sucesso": None,
    "aviso_alerta": None,
    "aviso_wa_acao": None,
    "fotos_abertas": set(),
    "pdfs_prontos": {},
    "pdfs_lote_prontos": {},
    "pdfs_prest_prontos": {},
    "addr_sugestoes": {},
    "addr_aviso": {},
    "gcal_ultima_sync": 0.0,
}

for _k, _v in DEFAULTS_SESSAO.items():
    if _k not in st.session_state:
        st.session_state[_k] = _v


def eh_modo_prestador() -> bool:
    return st.session_state.get("perfil_acesso") == "prestador"


def fechar_paineis_abertos():
    st.session_state.confirmacao_pendente = None


def proximo_nonce() -> int:
    st.session_state.modal_nonce = int(st.session_state.get("modal_nonce", 0)) + 1
    st.session_state.confirmacao_pendente = None
    return st.session_state.modal_nonce


def encerrar_sessao():
    st.session_state.autenticado = False
    st.session_state.perfil_acesso = "admin"
    st.session_state.prestador_logado_id = None
    st.session_state.prestador_logado_nome = PRESTADOR_PADRAO
    st.session_state.pagina = "Agenda"
    fechar_paineis_abertos()
    _limpar_token_url()


# =========================================================
# TEMA METÁLICO EXECUTIVO (ROXO ANODIZADO, CARMESIM E TITÂNIO)
# =========================================================
@st.cache_data(show_spinner=False)
def _gerar_css_tema(modo: str) -> str:
    if modo == "escuro":
        cores = {
            "bg": "#080B13",
            "bg_grad": "radial-gradient(circle at 12% 0%, #1B1033 0%, #080B13 48%, #0E0914 100%)",
            "surface": "#121724",
            "surface_grad": "linear-gradient(165deg, #181F31 0%, #111623 55%, #0E1320 100%)",
            "surface_soft": "#0E1320",
            "border": "#2C354D",
            "border_shine": "rgba(255, 255, 255, 0.09)",
            "text": "#F4F6FB",
            "muted": "#9AA7C0",
            "input_bg": "#0D111D",
            "purple": "#7E22CE",
            "purple_hover": "#6B19B8",
            "purple_grad": "linear-gradient(135deg, #340A59 0%, #6817AD 38%, #9333EA 64%, #4C0F7E 100%)",
            "purple_grad_hover": "linear-gradient(135deg, #2A084A 0%, #581394 40%, #7E22CE 68%, #3F0B6A 100%)",
            "hero_cta_grad": "linear-gradient(135deg, #320856 0%, #6D148B 36%, #B41246 68%, #DF1B46 100%)",
            "hero_cta_hover": "linear-gradient(135deg, #270645 0%, #5B1076 38%, #9B0F3C 70%, #C4143B 100%)",
            "header_grad": "linear-gradient(135deg, #21053B 0%, #4E0F78 36%, #88114A 70%, #B81236 100%)",
            "purple_soft_bg": "linear-gradient(145deg, #25143B 0%, #1A0F2B 100%)",
            "purple_soft_solid": "#24143A",
            "purple_soft_text": "#E9D5FF",
            "purple_soft_border": "#6D28D9",
            "red": "#E11D48",
            "red_hover": "#BE123C",
            "red_grad": "linear-gradient(135deg, #6E0922 0%, #B91138 38%, #F43F5E 64%, #880B29 100%)",
            "red_grad_hover": "linear-gradient(135deg, #5C071B 0%, #9F0E30 40%, #E11D48 68%, #730922 100%)",
            "red_soft_bg": "#34101D",
            "red_soft_text": "#FDA4AF",
            "late_card_bg": "linear-gradient(160deg, #38111E 0%, #240B14 100%)",
            "late_card_border": "#F43F5E",
            "late_card_text": "#FFE4E6",
            "late_card_sub": "#FDA4AF",
            "green": "#16A34A",
            "green_hover": "#15803D",
            "green_grad": "linear-gradient(135deg, #0D5C2B 0%, #169B47 40%, #2AD167 66%, #117535 100%)",
            "green_grad_hover": "linear-gradient(135deg, #0A4A22 0%, #13823B 42%, #22C55E 68%, #0E612C 100%)",
            "green_card_bg": "linear-gradient(160deg, #0E2E1F 0%, #091E15 100%)",
            "green_card_border": "#22784F",
            "green_card_text": "#A7F3D0",
            "green_badge_bg": "#113B28",
            "green_badge_text": "#6EE7B7",
            "amber_bg": "#36240B",
            "amber_text": "#FDE68A",
            "confirm_bg": "#2B1E0A",
            "confirm_border": "#F59E0B",
            "confirm_text": "#FEF3C7",
            "next_card_bg": "linear-gradient(160deg, #2A1E0E 0%, #1B1309 100%)",
            "next_card_border": "#F59E0B",
            "next_pill_bg": "#452A0C",
            "next_pill_text": "#FCD34D",
            "slate_tile_bg": "#1E293B",
            "slate_tile_text": "#CBD5E1",
            "total_pill_bg": "linear-gradient(135deg, #293449 0%, #475569 55%, #334155 100%)",
            "total_pill_text": "#F8FAFC",
            "sec_btn_bg": "linear-gradient(180deg, #22293D 0%, #181E2E 100%)",
            "sec_btn_text": "#E6ECF5",
            "sec_btn_border": "#384360",
            "nav_active_line": "#C084FC",
            "dot_bg": "#E9D5FF",
            "dot_border": "#FFFFFF",
            "shadow": "0 8px 24px rgba(0, 0, 0, 0.48), inset 0 1px 0 rgba(255, 255, 255, 0.08)",
            "nav_shadow": "0 -8px 28px rgba(0, 0, 0, 0.62)",
        }
    else:
        cores = {
            "bg": "#E7ECF4",
            "bg_grad": "linear-gradient(180deg, #E2E8F2 0%, #EDF1F7 45%, #E5EAF3 100%)",
            "surface": "#FFFFFF",
            "surface_grad": "linear-gradient(165deg, #FFFFFF 0%, #F7F9FC 62%, #EEF2F8 100%)",
            "surface_soft": "#F3F6FB",
            "border": "#CBD4E4",
            "border_shine": "rgba(255, 255, 255, 0.92)",
            "text": "#141A29",
            "muted": "#535F78",
            "input_bg": "#F8FAFD",
            "purple": "#651799",
            "purple_hover": "#4F117A",
            "purple_grad": "linear-gradient(135deg, #320856 0%, #6316A1 38%, #8F2CE0 64%, #4B0F7C 100%)",
            "purple_grad_hover": "linear-gradient(135deg, #270645 0%, #521188 40%, #7A20C4 68%, #3D0B66 100%)",
            "hero_cta_grad": "linear-gradient(135deg, #330858 0%, #701482 36%, #B4103F 68%, #DF173E 100%)",
            "hero_cta_hover": "linear-gradient(135deg, #270645 0%, #5C0F6C 38%, #990C35 70%, #C21134 100%)",
            "header_grad": "linear-gradient(135deg, #260644 0%, #5A1184 38%, #9C1046 72%, #C91034 100%)",
            "purple_soft_bg": "linear-gradient(145deg, #F6EEFF 0%, #EBD9FF 100%)",
            "purple_soft_solid": "#F2E6FF",
            "purple_soft_text": "#4C1075",
            "purple_soft_border": "#C9A1F8",
            "red": "#C81034",
            "red_hover": "#A50B29",
            "red_grad": "linear-gradient(135deg, #7A071E 0%, #BE0E31 38%, #ED254E 64%, #910925 100%)",
            "red_grad_hover": "linear-gradient(135deg, #650518 0%, #A40B2A 40%, #D4133A 68%, #7A071E 100%)",
            "red_soft_bg": "#FFE4EA",
            "red_soft_text": "#A60C2A",
            "late_card_bg": "linear-gradient(160deg, #FFF3F5 0%, #FFE4EA 100%)",
            "late_card_border": "#DF173E",
            "late_card_text": "#820E2D",
            "late_card_sub": "#9C1136",
            "green": "#159947",
            "green_hover": "#107E3A",
            "green_grad": "linear-gradient(135deg, #0D6B31 0%, #17A34A 40%, #2BD068 66%, #11803A 100%)",
            "green_grad_hover": "linear-gradient(135deg, #0A5727 0%, #138A3E 42%, #20B858 68%, #0E6B30 100%)",
            "green_card_bg": "linear-gradient(160deg, #EEFCF3 0%, #DFF8E8 100%)",
            "green_card_border": "#86DFA7",
            "green_card_text": "#065940",
            "green_badge_bg": "#D1FAE5",
            "green_badge_text": "#046C4E",
            "amber_bg": "#FEF3C7",
            "amber_text": "#8A3A0C",
            "confirm_bg": "#FFFBEB",
            "confirm_border": "#F59E0B",
            "confirm_text": "#78350F",
            "next_card_bg": "linear-gradient(160deg, #FFFDF2 0%, #FEF3C7 100%)",
            "next_card_border": "#EA580C",
            "next_pill_bg": "#FDE68A",
            "next_pill_text": "#92400E",
            "slate_tile_bg": "#DDE5F0",
            "slate_tile_text": "#2B394E",
            "total_pill_bg": "linear-gradient(135deg, #273244 0%, #475569 55%, #1E293B 100%)",
            "total_pill_text": "#FFFFFF",
            "sec_btn_bg": "linear-gradient(180deg, #FFFFFF 0%, #EEF2F8 100%)",
            "sec_btn_text": "#232C3F",
            "sec_btn_border": "#C1CCE0",
            "nav_active_line": "#6F1AB5",
            "dot_bg": "rgba(255,255,255,0.22)",
            "dot_border": "#FFFFFF",
            "shadow": "0 6px 18px rgba(24, 16, 52, 0.10), inset 0 1px 0 rgba(255, 255, 255, 0.90)",
            "nav_shadow": "0 -6px 24px rgba(20, 14, 46, 0.14)",
        }

    return f"""
        <style>
        :root {{
            --bg: {cores['bg']};
            --bg-grad: {cores['bg_grad']};
            --surface: {cores['surface']};
            --surface-grad: {cores['surface_grad']};
            --surface-soft: {cores['surface_soft']};
            --border: {cores['border']};
            --border-shine: {cores['border_shine']};
            --text: {cores['text']};
            --muted: {cores['muted']};
            --input-bg: {cores['input_bg']};
            --purple: {cores['purple']};
            --purple-hover: {cores['purple_hover']};
            --purple-grad: {cores['purple_grad']};
            --purple-grad-hover: {cores['purple_grad_hover']};
            --hero-cta-grad: {cores['hero_cta_grad']};
            --hero-cta-hover: {cores['hero_cta_hover']};
            --header-grad: {cores['header_grad']};
            --purple-soft-bg: {cores['purple_soft_bg']};
            --purple-soft-solid: {cores['purple_soft_solid']};
            --purple-soft-text: {cores['purple_soft_text']};
            --purple-soft-border: {cores['purple_soft_border']};
            --red: {cores['red']};
            --red-hover: {cores['red_hover']};
            --red-grad: {cores['red_grad']};
            --red-grad-hover: {cores['red_grad_hover']};
            --red-soft-bg: {cores['red_soft_bg']};
            --red-soft-text: {cores['red_soft_text']};
            --late-card-bg: {cores['late_card_bg']};
            --late-card-border: {cores['late_card_border']};
            --late-card-text: {cores['late_card_text']};
            --late-card-sub: {cores['late_card_sub']};
            --green: {cores['green']};
            --green-hover: {cores['green_hover']};
            --green-grad: {cores['green_grad']};
            --green-grad-hover: {cores['green_grad_hover']};
            --green-card-bg: {cores['green_card_bg']};
            --green-card-border: {cores['green_card_border']};
            --green-card-text: {cores['green_card_text']};
            --green-badge-bg: {cores['green_badge_bg']};
            --green-badge-text: {cores['green_badge_text']};
            --amber-bg: {cores['amber_bg']};
            --amber-text: {cores['amber_text']};
            --confirm-bg: {cores['confirm_bg']};
            --confirm-border: {cores['confirm_border']};
            --confirm-text: {cores['confirm_text']};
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

        @keyframes cvPulseRed {{
            0% {{ box-shadow: 0 0 0 0 rgba(225, 29, 72, 0.55); }}
            70% {{ box-shadow: 0 0 0 8px rgba(225, 29, 72, 0); }}
            100% {{ box-shadow: 0 0 0 0 rgba(225, 29, 72, 0); }}
        }}

        .stApp, [data-testid="stAppViewContainer"] {{
            background: var(--bg-grad) !important;
            color: var(--text) !important;
        }}
        [data-testid="stHeader"] {{
            background-color: transparent !important;
            height: 2.2rem !important;
        }}
        .block-container {{
            max-width: 860px !important;
            padding-top: 2.7rem !important;
            padding-bottom: 6.5rem !important;
        }}

        div[role="dialog"],
        [data-testid="stDialog"] div[role="dialog"] {{
            background: var(--surface-grad) !important;
            color: var(--text) !important;
            border: 1.5px solid var(--border) !important;
            border-radius: 20px !important;
            box-shadow: 0 24px 64px rgba(10, 6, 28, 0.50), inset 0 1px 0 var(--border-shine) !important;
        }}
        div[role="dialog"] h1, div[role="dialog"] h2, div[role="dialog"] h3,
        div[role="dialog"] p, div[role="dialog"] label {{
            color: var(--text) !important;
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
            background: var(--surface-grad) !important;
            border: 1px solid var(--border) !important;
            border-radius: 16px !important;
            padding: 16px !important;
            box-shadow: var(--shadow) !important;
        }}

        [data-testid="stVerticalBlockBorderWrapper"] {{
            background: var(--surface-grad) !important;
            border-color: var(--border) !important;
            border-radius: 16px !important;
            box-shadow: var(--shadow) !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-emp-card-purple) {{
            background: var(--surface-grad) !important;
            border: 1px solid var(--border) !important;
            border-left: 5px solid var(--purple) !important;
            border-radius: 13px !important;
            box-shadow: var(--shadow) !important;
            margin-bottom: 8px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-emp-card-red) {{
            background: var(--surface-grad) !important;
            border: 1px solid var(--border) !important;
            border-left: 5px solid var(--red) !important;
            border-radius: 13px !important;
            box-shadow: var(--shadow) !important;
            margin-bottom: 8px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-fer-card-open) {{
            background: var(--green-card-bg) !important;
            border: 1px solid var(--green-card-border) !important;
            border-left: 5px solid var(--green) !important;
            border-radius: 12px !important;
            box-shadow: none !important;
            margin-bottom: 6px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-fer-card-closed) {{
            background: var(--surface-soft) !important;
            border: 1px solid var(--border) !important;
            border-left: 5px solid var(--red) !important;
            border-radius: 12px !important;
            box-shadow: none !important;
            margin-bottom: 6px !important;
        }}
        [data-testid="stVerticalBlockBorderWrapper"]:has(.cv-confirm-marker) {{
            background-color: var(--confirm-bg) !important;
            border: 1.5px solid var(--confirm-border) !important;
            border-left: 5px solid var(--confirm-border) !important;
            border-radius: 14px !important;
            box-shadow: var(--shadow) !important;
            margin: 6px 0 !important;
        }}

        [data-baseweb="input"],
        [data-baseweb="base-input"],
        [data-baseweb="select"] > div,
        [data-testid="stFileUploader"] section,
        textarea {{
            background-color: var(--input-bg) !important;
            border-color: var(--border) !important;
            border-radius: 11px !important;
            color: var(--text) !important;
        }}
        input, textarea, [data-baseweb="select"] span {{
            color: var(--text) !important;
            -webkit-text-fill-color: var(--text) !important;
        }}

        [data-testid="stExpander"] {{
            background: var(--surface-grad) !important;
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

        /* TOPO METÁLICO EXECUTIVO EM LINHA ÚNICA */
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            justify-content: space-between !important;
            gap: 8px !important;
            background: var(--header-grad) !important;
            border: 1px solid rgba(255, 255, 255, 0.22) !important;
            border-radius: 16px !important;
            padding: 10px 14px !important;
            margin-bottom: 10px !important;
            box-shadow: 0 10px 26px rgba(68, 12, 108, 0.36), inset 0 1px 0 rgba(255, 255, 255, 0.34), inset 0 -1px 0 rgba(0, 0, 0, 0.25) !important;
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
            flex: 0 0 36px !important;
            justify-content: center !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="stColumn"]:nth-child(3),
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div[data-testid="column"]:nth-child(3) {{
            flex: 0 0 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div:nth-child(3) button {{
            background: linear-gradient(180deg, rgba(255, 255, 255, 0.20) 0%, rgba(255, 255, 255, 0.08) 100%) !important;
            border: 1.5px solid rgba(255, 255, 255, 0.65) !important;
            color: #FFFFFF !important;
            border-radius: 10px !important;
            min-height: 34px !important;
            padding: 3px 12px !important;
            box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.35) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-top-bar-marker) > div:nth-child(3) button p {{
            color: #FFFFFF !important;
            font-weight: 700 !important;
            font-size: 0.82rem !important;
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
        div[data-testid="stHorizontalBlock"]:has(.cv-login-top-marker) button {{
            border-color: var(--purple) !important;
        }}

        /* BOLINHA TEMA CLARO / ESCURO */
        div[data-testid="stElementContainer"]:has(.marker-theme-dot) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-theme-dot) + div.element-container button {{
            width: 26px !important;
            height: 26px !important;
            min-width: 26px !important;
            min-height: 26px !important;
            padding: 0 !important;
            margin: 0 auto !important;
            border-radius: 50% !important;
            background-color: var(--dot-bg) !important;
            border: 2.5px solid var(--dot-border) !important;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.28) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-theme-dot) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-theme-dot) + div.element-container button p {{
            font-size: 1px !important;
            color: transparent !important;
            margin: 0 !important;
        }}

        /* LINHA ENDEREÇO + CEP + LUPA 🔍 */
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: flex-end !important;
            gap: 6px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) > div:nth-child(1) {{
            flex: 2.5 1 0% !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) > div:nth-child(2) {{
            flex: 1.25 1 0% !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) > div:nth-child(3) {{
            flex: 0 0 46px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-addr-row-marker) > div:nth-child(3) button {{
            min-height: 41px !important;
            height: 41px !important;
            padding: 0 !important;
        }}

        /* LINHA HORÁRIO DISPONÍVEL + BOTÃO ➕ (+1h30) */
        div[data-testid="stHorizontalBlock"]:has(.cv-hora-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: flex-end !important;
            gap: 6px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-hora-row-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-hora-row-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-hora-row-marker) > div:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-hora-row-marker) > div:nth-child(2) {{
            flex: 0 0 44px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-hora-row-marker) > div:nth-child(2) button {{
            min-height: 41px !important;
            height: 41px !important;
            padding: 0 !important;
            font-size: 1.05rem !important;
        }}

        /* BARRA DE HORÁRIOS LIVRES + BOTÃO ➕ EXTRA NA AGENDA */
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            justify-content: space-between !important;
            gap: 8px !important;
            margin: 0 0 8px 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) > div[data-testid="column"] {{
            min-width: 0 !important;
            width: auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) > div:nth-child(1) {{
            flex: 1 1 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) > div:nth-child(2) {{
            flex: 0 0 auto !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) button {{
            min-height: 30px !important;
            height: 30px !important;
            padding: 2px 10px !important;
            border-radius: 999px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-slots-extra-marker) button p {{
            font-size: 0.74rem !important;
            font-weight: 800 !important;
        }}

        /* PÍLULAS DE FILTRO COMPACTAS EM 1 LINHA */
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) {{
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: center !important;
            gap: 6px !important;
            margin-bottom: 6px !important;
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
            min-height: 36px !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button p {{
            font-size: 0.78rem !important;
        }}

        /* PÍLULA VERMELHA PULSANTE DE ATRASADAS */
        div[data-testid="stElementContainer"]:has(.marker-pill-pulse) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-pill-pulse) + div.element-container button {{
            background: var(--red-grad) !important;
            border: 1.5px solid #FF8FA3 !important;
            color: #FFFFFF !important;
            animation: cvPulseRed 1.8s infinite !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-pill-pulse) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-pill-pulse) + div.element-container button p {{
            color: #FFFFFF !important;
            font-weight: 800 !important;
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

        /* CAIXA DE PERGUNTA DE SEGURANÇA */
        .cv-confirm-title {{
            font-weight: 800;
            font-size: 0.92rem;
            color: var(--confirm-text);
            margin-bottom: 2px;
        }}
        .cv-confirm-sub {{
            font-size: 0.80rem;
            color: var(--confirm-text);
            opacity: 0.9;
            margin-bottom: 8px;
        }}

        /* RESUMO POR EMPRESA */
        .cv-emp-summary-pills {{
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            margin-bottom: 10px;
        }}
        .cv-emp-pill-todo {{
            background: var(--purple-soft-bg);
            color: var(--purple-soft-text);
            border: 1px solid var(--purple-soft-border);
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
            border: 1px solid var(--green-card-border);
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
            margin-bottom: 4px;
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
            margin-bottom: 8px;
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
            border: 1px solid rgba(128, 128, 128, 0.16) !important;
            box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.22) !important;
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
            background: var(--purple-soft-bg) !important;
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
            background: var(--purple-soft-bg) !important;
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
            background: var(--surface-grad) !important;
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

        /* CALENDÁRIO VISUAL MENSAL */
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
            background: var(--purple-soft-bg) !important;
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
            background: var(--green-card-bg) !important;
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
            background: var(--red-grad) !important;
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
            margin: 0;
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
            background: var(--purple-soft-bg) !important;
            border: 1.5px solid var(--purple-soft-border) !important;
            color: var(--purple-soft-text) !important;
            border-radius: 12px !important;
            font-weight: 800 !important;
            min-height: 40px !important;
            box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.32) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-lavender) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-lavender) + div.element-container button p {{
            color: var(--purple-soft-text) !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-drawer) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-drawer) + div.element-container button {{
            background: var(--sec-btn-bg) !important;
            border: 1px solid var(--sec-btn-border) !important;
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
            border-left: 4px solid var(--purple);
            border-radius: 12px;
            padding: 8px 14px;
            margin: 4px 0 8px 0;
            color: var(--purple-soft-text);
            font-size: 0.87rem;
            font-weight: 800;
            box-shadow: inset 0 1px 0 var(--border-shine);
        }}
        .cv-prest-summary-box {{
            background: var(--purple-soft-bg);
            border: 1px solid var(--purple-soft-border);
            border-left: 5px solid var(--purple);
            border-radius: 14px;
            padding: 12px 14px;
            margin: 8px 0 10px 0;
            box-shadow: var(--shadow);
        }}
        .cv-prest-summary-val {{
            font-size: 1.55rem;
            font-weight: 800;
            color: var(--purple-soft-text);
            margin: 2px 0;
        }}

        /* LOGOS PEQUENAS DAS EMPRESAS */
        .cv-badge-emp {{
            display: inline-flex !important;
            align-items: center !important;
            gap: 5px !important;
            padding: 3px 10px 3px 5px !important;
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

        /* BARRA DE NAVEGAÇÃO INFERIOR ESTILO APP METÁLICO */
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) {{
            position: fixed !important;
            bottom: 0 !important;
            left: 50% !important;
            transform: translateX(-50%) !important;
            width: 100% !important;
            max-width: 780px !important;
            z-index: 9999 !important;
            background: var(--surface-grad) !important;
            border-top: 1.5px solid var(--border) !important;
            border-left: 1px solid var(--border) !important;
            border-right: 1px solid var(--border) !important;
            border-radius: 18px 18px 0 0 !important;
            box-shadow: var(--nav-shadow) !important;
            padding: 6px 5px calc(8px + env(safe-area-inset-bottom)) 5px !important;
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
            padding: 5px 1px !important;
            min-height: 52px !important;
            height: 100% !important;
            box-shadow: none !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="secondary"],
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-secondary"] {{
            background: transparent !important;
            border: none !important;
            border-top: 3px solid transparent !important;
            color: var(--muted) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="secondary"] p,
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-secondary"] p {{
            color: var(--muted) !important;
            font-size: 0.68rem !important;
            font-weight: 600 !important;
            line-height: 1.15 !important;
            white-space: nowrap !important;
            text-align: center !important;
            margin: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="primary"],
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-primary"] {{
            background: var(--purple-soft-bg) !important;
            border: none !important;
            border-top: 3px solid var(--nav-active-line) !important;
            color: var(--purple-soft-text) !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="primary"] p,
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-primary"] p {{
            color: var(--purple-soft-text) !important;
            font-size: 0.68rem !important;
            font-weight: 800 !important;
            line-height: 1.15 !important;
            white-space: nowrap !important;
            text-align: center !important;
            margin: 0 !important;
        }}
        div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button p::first-line {{
            font-size: 1.18rem !important;
            line-height: 1.32 !important;
        }}

        @media (max-width: 640px) {{
            .block-container {{
                padding-top: 2.4rem !important;
                padding-left: 0.75rem !important;
                padding-right: 0.75rem !important;
                padding-bottom: 6.5rem !important;
            }}
            .brand-bar {{
                font-size: 1.02rem !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) {{
                gap: 4px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button {{
                padding: 3px 3px !important;
                min-height: 33px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-filter-row-marker) button p {{
                font-size: 0.67rem !important;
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
                padding: 5px 2px calc(8px + env(safe-area-inset-bottom)) 2px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button {{
                min-height: 50px !important;
                padding: 4px 0px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="secondary"] p,
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-secondary"] p,
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[kind="primary"] p,
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button[data-testid="stBaseButton-primary"] p {{
                font-size: 0.56rem !important;
                letter-spacing: -0.2px !important;
            }}
            div[data-testid="stHorizontalBlock"]:has(.cv-bottom-nav-marker) button p::first-line {{
                font-size: 1.08rem !important;
            }}
            .wa-btn-wide, .caminho-btn-wide, .maps-btn-wide {{
                font-size: 0.74rem !important;
                padding: 8px 4px !important;
            }}
        }}

        /* CARDS, BADGES E BOTÕES METÁLICOS EXECUTIVOS */
        .cv-card {{
            background: var(--surface-grad);
            border: 1px solid var(--border);
            border-radius: 16px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-booked {{
            background: var(--surface-grad);
            border: 1px solid var(--purple-soft-border);
            border-left: 5px solid var(--purple);
            border-radius: 16px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-booked-red {{
            background: var(--surface-grad);
            border: 1px solid var(--border);
            border-left: 5px solid var(--red);
            border-radius: 16px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-pre {{
            background: var(--next-card-bg);
            border: 1.5px solid var(--next-card-border);
            border-left: 6px solid var(--next-card-border);
            border-radius: 16px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-closest {{
            background: var(--surface-grad);
            border: 1.5px solid var(--green);
            border-left: 6px solid var(--green);
            border-radius: 16px;
            padding: 14px 16px;
            margin-bottom: 6px;
            box-shadow: var(--shadow);
        }}
        .cv-card-late {{
            background: var(--late-card-bg);
            border: 1.5px solid var(--late-card-border);
            border-left: 6px solid var(--red);
            border-radius: 16px;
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
            background: var(--red-grad);
            color: #FFFFFF;
            font-weight: 800;
            font-size: 0.74rem;
            padding: 3px 10px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: 0 2px 8px rgba(190, 14, 49, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.30);
        }}
        .cv-badge-site {{
            background: var(--purple-grad);
            color: #FFFFFF;
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 10px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.30);
        }}
        .cv-badge-combo {{
            background: var(--hero-cta-grad);
            color: #FFFFFF;
            font-weight: 800;
            font-size: 0.74rem;
            padding: 3px 10px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: 0 2px 8px rgba(176, 16, 68, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.30);
        }}
        .cv-badge-prest {{
            background: var(--surface-soft);
            color: var(--text);
            border: 1px solid var(--border);
            font-weight: 700;
            font-size: 0.73rem;
            padding: 2px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-badge-transf {{
            background: var(--green-badge-bg);
            color: var(--green-badge-text);
            border: 1px solid var(--green-card-border);
            font-weight: 800;
            font-size: 0.73rem;
            padding: 2px 9px;
            border-radius: 999px;
            display: inline-block;
        }}
        .cv-slot-pill-free {{
            background: var(--green-badge-bg);
            color: var(--green-badge-text);
            border: 1px solid var(--green-card-border);
            font-weight: 700;
            font-size: 0.76rem;
            padding: 3px 9px;
            border-radius: 8px;
            display: inline-block;
        }}
        .cv-slot-pill-extra {{
            background: var(--purple-soft-bg);
            color: var(--purple-soft-text);
            border: 1px solid var(--purple-soft-border);
            font-weight: 800;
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
            font-size: 1.03rem;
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
            border-radius: 16px;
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
            opacity: 0.92;
            font-size: 0.85rem;
            margin-top: 3px;
        }}
        .cv-card-links-row {{
            display: flex;
            gap: 6px;
            margin-top: 10px;
        }}
        .wa-btn-wide {{
            flex: 1;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 5px;
            background: var(--green-grad);
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.81rem;
            padding: 9px 6px;
            border-radius: 11px;
            white-space: nowrap;
            border: 1px solid rgba(255, 255, 255, 0.22);
            box-shadow: 0 4px 12px rgba(22, 163, 74, 0.30), inset 0 1px 0 rgba(255,255,255,0.34);
        }}
        .wa-btn-wide:hover {{
            background: var(--green-grad-hover);
            color: #FFFFFF !important;
        }}
        .caminho-btn-wide {{
            flex: 1;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 5px;
            background: linear-gradient(135deg, #B45309 0%, #D97706 42%, #F59E0B 68%, #92400E 100%);
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.81rem;
            padding: 9px 6px;
            border-radius: 11px;
            white-space: nowrap;
            border: 1px solid rgba(255, 255, 255, 0.22);
            box-shadow: 0 4px 12px rgba(217, 119, 6, 0.30), inset 0 1px 0 rgba(255,255,255,0.34);
        }}
        .caminho-btn-wide:hover {{
            background: linear-gradient(135deg, #92400E 0%, #B45309 42%, #D97706 68%, #78350F 100%);
            color: #FFFFFF !important;
        }}
        .maps-btn-wide {{
            flex: 1;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 5px;
            background: var(--purple-grad);
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.81rem;
            padding: 9px 6px;
            border-radius: 11px;
            white-space: nowrap;
            border: 1px solid rgba(255, 255, 255, 0.22);
            box-shadow: 0 4px 12px rgba(99, 22, 161, 0.32), inset 0 1px 0 rgba(255,255,255,0.34);
        }}
        .maps-btn-wide:hover {{
            background: var(--purple-grad-hover);
            color: #FFFFFF !important;
        }}
        .wa-btn {{
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 4px;
            background: var(--green-grad);
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 700;
            font-size: 0.78rem;
            padding: 6px 12px;
            border-radius: 999px;
            white-space: nowrap;
            box-shadow: 0 3px 10px rgba(22, 163, 74, 0.28), inset 0 1px 0 rgba(255,255,255,0.30);
        }}
        .wa-btn:hover {{
            background: var(--green-grad-hover);
            color: #FFFFFF !important;
        }}
        .cv-hero-purple {{
            background: var(--header-grad);
            color: #FFFFFF;
            border: 1px solid rgba(255, 255, 255, 0.24);
            border-radius: 18px;
            padding: 18px 20px;
            margin: 10px 0 12px 0;
            box-shadow: 0 12px 30px rgba(72, 12, 114, 0.38), inset 0 1px 0 rgba(255, 255, 255, 0.34), inset 0 -1px 0 rgba(0, 0, 0, 0.26);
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
            text-shadow: 0 2px 8px rgba(0, 0, 0, 0.25);
        }}
        .cv-hero-sub {{
            font-size: 0.84rem;
            color: rgba(255, 255, 255, 0.88);
            margin-bottom: 12px;
        }}
        .cv-pill-row {{
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .cv-pill-light {{
            background: linear-gradient(180deg, #FFFFFF 0%, #EFE2FF 100%);
            color: #4A0E7A;
            font-weight: 800;
            font-size: 0.8rem;
            padding: 4px 12px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: 0 2px 6px rgba(0, 0, 0, 0.16);
        }}
        .cv-pill-green {{
            background: var(--green-grad);
            color: #FFFFFF;
            font-weight: 700;
            font-size: 0.8rem;
            padding: 4px 12px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: 0 2px 8px rgba(16, 126, 58, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.30);
        }}
        .cv-badge-purple {{
            background: var(--purple-grad);
            color: #FFFFFF;
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 10px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: 0 2px 8px rgba(99, 22, 161, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.30);
        }}
        .cv-badge-red {{
            background: var(--red-grad);
            color: #FFFFFF;
            font-weight: 700;
            font-size: 0.74rem;
            padding: 3px 10px;
            border-radius: 999px;
            display: inline-block;
            box-shadow: 0 2px 8px rgba(190, 14, 49, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.30);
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
        .cv-month-bar {{
            text-align: center;
            font-weight: 800;
            font-size: 1.05rem;
            padding: 7px 10px;
            background: var(--surface-grad);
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
            width: 72px;
            height: 72px;
            background: var(--header-grad);
            border: 2px solid rgba(255, 255, 255, 0.38);
            border-radius: 20px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-size: 34px;
            margin-bottom: 10px;
            box-shadow: 0 10px 26px rgba(90, 17, 132, 0.38), inset 0 1px 0 rgba(255, 255, 255, 0.38);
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
            background: var(--purple-grad) !important;
            border: 1px solid rgba(255, 255, 255, 0.26) !important;
            color: #FFFFFF !important;
            border-radius: 12px !important;
            font-weight: 700 !important;
            padding-left: 0.5rem !important;
            padding-right: 0.5rem !important;
            box-shadow: 0 5px 15px rgba(99, 22, 161, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.34), inset 0 -1px 0 rgba(0, 0, 0, 0.22) !important;
        }}
        div.stButton > button[kind="primary"] p,
        div.stFormSubmitButton > button[kind="primary"] p,
        div.stDownloadButton > button[kind="primary"] p {{
            color: #FFFFFF !important;
            white-space: nowrap !important;
        }}
        div.stButton > button[kind="primary"]:hover,
        div.stFormSubmitButton > button[kind="primary"]:hover {{
            background: var(--purple-grad-hover) !important;
        }}
        div.stButton > button[kind="secondary"],
        div.stFormSubmitButton > button[kind="secondary"],
        div.stDownloadButton > button[kind="secondary"] {{
            background: var(--sec-btn-bg) !important;
            border: 1px solid var(--sec-btn-border) !important;
            color: var(--sec-btn-text) !important;
            border-radius: 12px !important;
            font-weight: 600 !important;
            padding-left: 0.5rem !important;
            padding-right: 0.5rem !important;
            box-shadow: inset 0 1px 0 var(--border-shine) !important;
        }}
        div.stButton > button[kind="secondary"] p,
        div.stFormSubmitButton > button[kind="secondary"] p,
        div.stDownloadButton > button[kind="secondary"] p {{
            color: var(--sec-btn-text) !important;
            white-space: nowrap !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-hero-cta) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-hero-cta) + div.element-container button {{
            background: var(--hero-cta-grad) !important;
            border: 1px solid rgba(255, 255, 255, 0.30) !important;
            color: #FFFFFF !important;
            border-radius: 12px !important;
            font-weight: 800 !important;
            box-shadow: 0 6px 18px rgba(176, 16, 68, 0.38), inset 0 1px 0 rgba(255, 255, 255, 0.36), inset 0 -1px 0 rgba(0, 0, 0, 0.24) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-hero-cta) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-hero-cta) + div.element-container button p {{
            color: #FFFFFF !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-hero-cta) + div[data-testid="stElementContainer"] button:hover,
        div.element-container:has(.marker-hero-cta) + div.element-container button:hover {{
            background: var(--hero-cta-hover) !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-red) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-red) + div.element-container button {{
            background: var(--red-grad) !important;
            border: 1px solid rgba(255, 255, 255, 0.26) !important;
            color: #FFFFFF !important;
            border-radius: 12px !important;
            font-weight: 700 !important;
            box-shadow: 0 5px 14px rgba(190, 14, 49, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.32), inset 0 -1px 0 rgba(0, 0, 0, 0.22) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-red) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-red) + div.element-container button p {{
            color: #FFFFFF !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-red) + div[data-testid="stElementContainer"] button:hover,
        div.element-container:has(.marker-red) + div.element-container button:hover {{
            background: var(--red-grad-hover) !important;
        }}

        div[data-testid="stElementContainer"]:has(.marker-green) + div[data-testid="stElementContainer"] button,
        div.element-container:has(.marker-green) + div.element-container button {{
            background: var(--green-grad) !important;
            border: 1px solid rgba(255, 255, 255, 0.26) !important;
            color: #FFFFFF !important;
            border-radius: 12px !important;
            font-weight: 700 !important;
            box-shadow: 0 5px 14px rgba(21, 153, 71, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.34), inset 0 -1px 0 rgba(0, 0, 0, 0.20) !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-green) + div[data-testid="stElementContainer"] button p,
        div.element-container:has(.marker-green) + div.element-container button p {{
            color: #FFFFFF !important;
        }}
        div[data-testid="stElementContainer"]:has(.marker-green) + div[data-testid="stElementContainer"] button:hover,
        div.element-container:has(.marker-green) + div.element-container button:hover {{
            background: var(--green-grad-hover) !important;
        }}

        .brand-bar {{
            font-weight: 800;
            font-size: 1.12rem;
            color: #FFFFFF !important;
            letter-spacing: -0.2px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            text-shadow: 0 2px 5px rgba(0, 0, 0, 0.32);
        }}
        .cv-card-sep {{
            height: 8px;
        }}
        </style>
        """


def aplicar_tema(modo: str):
    st.markdown(_gerar_css_tema(modo), unsafe_allow_html=True)


aplicar_tema(st.session_state.tema)


# =========================================================
# CONEXÃO SUPABASE, SESSÃO E FUNÇÕES AUXILIARES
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


def sincronizar_sessao():
    """Mantém o login ativo (ADM ou Prestador) por até 1 hora de inatividade."""
    agora = int(time_mod.time())
    token_url = _ler_token_url()

    if st.session_state.autenticado:
        ultimo = st.session_state.get("ultimo_acesso", agora)
        if agora - ultimo > SESSAO_TIMEOUT_SEGUNDOS:
            encerrar_sessao()
            st.session_state.aviso_expirado = True
            return

        st.session_state.ultimo_acesso = agora
        if st.session_state.get("manter_conectado", True):
            valido, exp_atual, perfil_tok, pid_tok = _validar_token_sessao(token_url)
            perfil_atual = st.session_state.get("perfil_acesso", "admin")
            pid_atual = st.session_state.get("prestador_logado_id")
            if (
                (not valido)
                or (perfil_tok != perfil_atual)
                or (perfil_atual == "prestador" and pid_tok != pid_atual)
                or (exp_atual - agora < SESSAO_TIMEOUT_SEGUNDOS - 300)
            ):
                _definir_token_url(_criar_token_sessao(perfil_atual, pid_atual))
    else:
        if token_url:
            valido, exp_atual, perfil_tok, pid_tok = _validar_token_sessao(token_url)
            if valido:
                if perfil_tok == "prestador" and pid_tok:
                    try:
                        res_p = (
                            supabase.table("vistorias_prestadores")
                            .select("id, nome, ativo")
                            .eq("id", pid_tok)
                            .limit(1)
                            .execute()
                        )
                        if res_p.data and res_p.data[0].get("ativo") is not False:
                            st.session_state.autenticado = True
                            st.session_state.perfil_acesso = "prestador"
                            st.session_state.prestador_logado_id = res_p.data[0]["id"]
                            st.session_state.prestador_logado_nome = (res_p.data[0].get("nome") or "").strip()
                            st.session_state.manter_conectado = True
                            st.session_state.ultimo_acesso = agora
                            st.session_state.aviso_expirado = False
                            if st.session_state.pagina not in ("Agenda", "Ordem de Serviço", "Estoque", "Perfil"):
                                st.session_state.pagina = "Agenda"
                            if exp_atual - agora < SESSAO_TIMEOUT_SEGUNDOS - 300:
                                _definir_token_url(_criar_token_sessao("prestador", pid_tok))
                            return
                    except Exception:
                        pass
                    _limpar_token_url()
                    st.session_state.aviso_expirado = True
                else:
                    st.session_state.autenticado = True
                    st.session_state.perfil_acesso = "admin"
                    st.session_state.prestador_logado_id = None
                    st.session_state.prestador_logado_nome = PRESTADOR_PADRAO
                    st.session_state.manter_conectado = True
                    st.session_state.ultimo_acesso = agora
                    st.session_state.aviso_expirado = False
                    if exp_atual - agora < SESSAO_TIMEOUT_SEGUNDOS - 300:
                        _definir_token_url(_criar_token_sessao("admin", None))
            else:
                _limpar_token_url()
                st.session_state.aviso_expirado = True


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
    ini_a = hora_para_minutos(hora_a)
    ini_b = hora_para_minutos(hora_b)
    return ini_a < (ini_b + duracao_min) and ini_b < (ini_a + duracao_min)


def agendamento_ativo(ag: dict) -> bool:
    return ag.get("status") in STATUS_ATIVOS


def eh_servico_combinado(tipo_serv: str) -> bool:
    t = str(tipo_serv or "").lower()
    return ("instala" in t) and ("vistoria" in t)


def eh_vistoria_com_modalidade(tipo_serv: str) -> bool:
    t = str(tipo_serv or "").strip()
    return (t in TIPOS_VISTORIA_OPCOES) or ("vistoria" in t.lower())


def normalizar_busca(texto: str) -> str:
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", t).strip().lower()


def fmt_identificacao_rastreador(codigo_id: str = "", imei: str = "", modelo: str = "") -> str:
    partes = []
    cid = str(codigo_id or "").strip()
    im = str(imei or "").strip()
    mod = str(modelo or "").strip()
    if cid:
        partes.append(f"ID: {cid}")
    if im:
        partes.append(f"IMEI: {im}")
    if mod:
        partes.append(mod)
    return " • ".join(partes) if partes else "Sem identificação"


def empresas_rastreador_compativeis(origem_rast: str, empresa_os: str) -> bool:
    o = normalizar_busca(origem_rast)
    e = normalizar_busca(empresa_os)
    if not o or not e:
        return False
    if o == e or (o in e) or (e in o):
        return True
    if ("sat" in o) and ("sat" in e):
        return True
    if ("ad rastreamento" in o) and ("ad rastreamento" in e):
        return True
    return False


def valor_padrao_servico(emp_obj: dict, categoria_emp: str, tipo_serv: str) -> float:
    """Retorna 0,00 se a empresa for sem controle financeiro; R$ 50/30/30 para Rastreamento; ou valor padrão da empresa."""
    if (emp_obj or {}).get("sem_financeiro"):
        return 0.0
    emp_nome = str((emp_obj or {}).get("nome") or "").lower()
    if eh_servico_combinado(tipo_serv):
        val_emp = float((emp_obj or {}).get("valor_padrao") or 0.0)
        return val_emp if val_emp > 0 else 50.0
    if categoria_emp == "Rastreamento" or "ad rastreamento" in emp_nome or tipo_serv in VALORES_PADRAO_RASTREAMENTO:
        for k, v in VALORES_PADRAO_RASTREAMENTO.items():
            if k.lower() in str(tipo_serv or "").lower():
                return float(v)
        return 50.0
    return float((emp_obj or {}).get("valor_padrao") or 0.0)


def sugerir_repasse_servico(
    emp_nome: str,
    categoria_emp: str,
    tipo_serv: str,
    prest_obj: dict,
    valor_os: float = 0.0,
) -> float:
    """Sugere o repasse editável por empresa/serviço (funciona inclusive em empresas sem cobrança no app)."""
    if not prest_obj:
        return 0.0
    nome_p = (prest_obj.get("nome") or "").strip()
    if not nome_p or nome_p.lower() == PRESTADOR_PADRAO.lower():
        return 0.0

    emp_low = normalizar_busca(emp_nome)
    serv_low = normalizar_busca(tipo_serv)

    if "abg" in emp_low:
        return 19.50
    if "stylus" in emp_low or "estilo" in emp_low:
        return 19.00
    if ("instala" in serv_low) and ("vistoria" in serv_low):
        return 50.00
    if "instala" in serv_low:
        return 50.00
    if "manuten" in serv_low or "retirad" in serv_low:
        return 30.00

    val_rep = float(prest_obj.get("valor_repasse") or 0.0)
    if val_rep <= 0:
        return 0.0
    if "percent" in str(prest_obj.get("tipo_repasse") or "").lower():
        return round(float(valor_os or 0.0) * (val_rep / 100.0), 2)
    return round(val_rep, 2)


def obter_repasse_os(v: dict, prest_obj: dict = None) -> float:
    """Retorna o valor de repasse salvo na OS (ou calcula fallback para OS antigas)."""
    nome_p = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    if nome_p.lower() == PRESTADOR_PADRAO.lower():
        return 0.0
    if v.get("valor_repasse") is not None:
        try:
            return round(float(v.get("valor_repasse") or 0.0), 2)
        except (TypeError, ValueError):
            pass
    val_os = 0.0 if v.get("status_pagamento") == "Sem Cobrança" else float(v.get("valor") or 0.0)
    return sugerir_repasse_servico(
        v.get("empresa_nome") or "",
        "",
        v.get("tipo_vistoria") or "",
        prest_obj or {"nome": nome_p, "tipo_repasse": "Fixo", "valor_repasse": 0.0},
        valor_os=val_os,
    )


def status_repasse_os(v: dict, repasse_val: float) -> str:
    nome_p = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    if nome_p.lower() == PRESTADOR_PADRAO.lower() or repasse_val <= 0:
        return "Sem Repasse"
    return "Pago" if str(v.get("status_repasse") or "").strip() == "Pago" else "Pendente"


# =========================================================
# HORÁRIOS EXTRAS (+1h30 POR DIA), BLOQUEIO DE PASSADO E FERIADOS
# =========================================================
def obter_qtd_extras_dia(todos_agendamentos: list, data_iso: str) -> int:
    extras_manual = int((st.session_state.get("horarios_extras_dia") or {}).get(data_iso, 0))
    extras_existentes = 0
    for a in todos_agendamentos:
        if str(a.get("data_agendamento", ""))[:10] == data_iso and a.get("status") != "Frustrada":
            h_min = hora_para_minutos(normalizar_hora(a.get("hora_agendamento")))
            for idx_ex, h_ex in enumerate(HORARIOS_EXTRAS_POSSIVEIS, start=1):
                if h_min >= hora_para_minutos(h_ex):
                    extras_existentes = max(extras_existentes, idx_ex)
    return min(len(HORARIOS_EXTRAS_POSSIVEIS), max(extras_manual, extras_existentes))


def obter_grade_horarios_dia(todos_agendamentos: list, data_iso: str) -> list:
    qtd = obter_qtd_extras_dia(todos_agendamentos, data_iso)
    return list(HORARIOS_PADRAO) + HORARIOS_EXTRAS_POSSIVEIS[:qtd]


def proximo_horario_extra_dia(todos_agendamentos: list, data_iso: str):
    dt_obj = parse_data(data_iso)
    agora = agora_br()
    if dt_obj < agora.date():
        return None
    qtd = obter_qtd_extras_dia(todos_agendamentos, data_iso)
    agora_min = agora.hour * 60 + agora.minute
    for h_ex in HORARIOS_EXTRAS_POSSIVEIS[qtd:]:
        if dt_obj > agora.date() or hora_para_minutos(h_ex) > agora_min:
            return h_ex
    return None


def _cb_adicionar_horario_extra(data_iso: str, qtd_atual: int, select_key: str = None, novo_horario: str = None):
    mapa = dict(st.session_state.get("horarios_extras_dia") or {})
    if novo_horario and novo_horario in HORARIOS_EXTRAS_POSSIVEIS:
        nova_qtd = HORARIOS_EXTRAS_POSSIVEIS.index(novo_horario) + 1
    else:
        nova_qtd = qtd_atual + 1
    mapa[data_iso] = min(len(HORARIOS_EXTRAS_POSSIVEIS), max(qtd_atual + 1, nova_qtd))
    st.session_state["horarios_extras_dia"] = mapa
    if select_key and novo_horario:
        st.session_state[select_key] = novo_horario


@st.cache_data(ttl=600, show_spinner=False)
def carregar_feriados():
    try:
        return supabase.table("vistorias_feriados").select("*").execute().data or []
    except Exception:
        return []


def limpar_cache_feriados():
    carregar_feriados.clear()


def obter_feriado_data(data_obj: date, feriados: list = None):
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
    fer = obter_feriado_data(data_obj, feriados)
    if fer and not bool(fer.get("trabalhar")):
        return True, fer
    return False, fer


def validar_horario_atendimento(
    data_obj: date,
    hora_hhmm: str,
    feriados: list = None,
    bloquear_passado: bool = False,
):
    if data_obj.weekday() == 6:
        return False, "⛔ Domingos bloqueados: os atendimentos funcionam de segunda a sábado."
    bloq_fer, fer = feriado_bloqueia_data(data_obj, feriados)
    if bloq_fer:
        return (
            False,
            f"⛔ Feriado sem atendimento ({fer.get('descricao', 'Feriado')}). "
            "Se quiser trabalhar nesta data, ative 'Trabalhar neste feriado' na data correspondente.",
        )
    h = parse_hora(hora_hhmm)
    if time(11, 30) <= h < time(13, 0):
        return False, "⛔ Intervalo de almoço (11:30 às 13:00): agende pela manhã (07:00, 08:30 ou 10:00) ou a partir das 13:00."
    if h < time(7, 0) or h > time(22, 0):
        return False, "⛔ Horário fora do limite permitido: agende entre 07:00 e 22:00 (com encaixes extras após 16:00)."
    if bloquear_passado:
        agora = agora_br()
        dt_ag = datetime(data_obj.year, data_obj.month, data_obj.day, h.hour, h.minute, tzinfo=FUSO_BR)
        if dt_ag <= agora:
            return (
                False,
                f"⛔ Horário já encerrado: {hora_hhmm} em {data_obj.strftime('%d/%m/%Y')} já passou "
                f"(agora são {agora.strftime('%H:%M')}). Escolha um horário futuro.",
            )
    return True, ""


def proximo_dia_util_atendimento(data_obj: date, feriados: list = None) -> date:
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
    agora = agora_br()
    if dt_obj < agora.date():
        return ocupados, []
    agora_min = agora.hour * 60 + agora.minute
    grade_dia = obter_grade_horarios_dia(todos_agendamentos, data_iso)
    disponiveis = [
        h for h in grade_dia
        if not any(horarios_colidem(h, h_oc) for h_oc in ocupados)
        and (dt_obj > agora.date() or hora_para_minutos(h) > agora_min)
    ]
    return ocupados, disponiveis


def agendamento_esta_atrasado(ag: dict) -> bool:
    if not agendamento_ativo(ag):
        return False
    dt_d = parse_data(ag.get("data_agendamento"))
    dt_h = parse_hora(ag.get("hora_agendamento"))
    return agora_br() > datetime(dt_d.year, dt_d.month, dt_d.day, dt_h.hour, dt_h.minute, tzinfo=FUSO_BR)


def opcoes_por_categoria(categoria: str) -> list:
    if categoria == "Ambos":
        return TIPOS_AMBOS_EXTRAS + TIPOS_RASTREAMENTO_OPCOES + TIPOS_VISTORIA_OPCOES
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
    if eh_servico_combinado(t):
        return "Instalação + Vistoria"
    for op in validas:
        if op.lower() in t.lower():
            return op
    return validas[0]


def corresponde_busca(reg: dict, termo: str) -> bool:
    t_norm = normalizar_busca(termo)
    if not t_norm:
        return True
    placa_raw = str(reg.get("placa") or reg.get("placa_veiculo") or "")
    placa_limpa = re.sub(r"[^a-z0-9]", "", placa_raw.lower())
    campos = [
        str(reg.get("id") or ""),
        f"#{reg.get('id') or ''}",
        str(reg.get("veiculo") or ""),
        placa_raw,
        placa_limpa,
        str(reg.get("cliente_nome") or ""),
        str(reg.get("cliente_whatsapp") or ""),
        str(reg.get("empresa_nome") or reg.get("empresa_origem") or ""),
        str(reg.get("prestador_nome") or ""),
        str(reg.get("tipo_vistoria") or ""),
        str(reg.get("tipo_servico") or ""),
        str(reg.get("endereco") or ""),
        str(reg.get("observacao") or ""),
        str(reg.get("codigo_id") or reg.get("rastreador_codigo_id") or ""),
        str(reg.get("rastreador_imei") or reg.get("imei") or ""),
        str(reg.get("modelo") or ""),
        fmt_data_br(reg.get("data_vistoria") or reg.get("data_agendamento") or reg.get("data_cadastro") or ""),
    ]
    base = normalizar_busca(" ".join(campos))
    return all(parte in base for parte in t_norm.split())


def descrever_servico_whatsapp(categoria_emp: str, tipo_serv_ag: str) -> str:
    t = str(tipo_serv_ag or "").strip().lower()
    if ("instala" in t) and ("vistoria" in t):
        return "de instalação e vistoria"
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


def mensagem_transferencia_prestador(nome_prest: str, ag: dict) -> str:
    saud = f"Olá {nome_prest}, tudo bem?" if nome_prest else "Olá, tudo bem?"
    veic = (ag.get("veiculo") or "Veículo").strip()
    placa = (ag.get("placa") or "").strip().upper()
    vp = f"{veic} ({placa})" if placa else veic
    linhas = [
        f"{saud} Transferi uma nova OS para você no aplicativo:",
        f"• Data/Hora: {fmt_data_br(ag.get('data_agendamento'))} às {normalizar_hora(ag.get('hora_agendamento'))}",
        f"• Empresa: {ag.get('empresa_nome') or '-'}",
        f"• Serviço: {ag.get('tipo_servico') or '-'}",
        f"• Veículo: {vp}",
        f"• Cliente: {ag.get('cliente_nome') or '-'} ({ag.get('cliente_whatsapp') or '-'})",
    ]
    if (ag.get("endereco") or "").strip():
        linhas.append(f"• Endereço: {ag.get('endereco').strip()}")
    if (ag.get("observacao") or "").strip():
        linhas.append(f"• Obs.: {ag.get('observacao').strip()}")
    linhas.append("\nJá está disponível na sua Agenda do app para contato, rota e finalização.")
    return "\n".join(linhas)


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


def link_ver_maps(endereco: str) -> str:
    end = str(endereco or "").strip()
    if not end:
        return ""
    return f"https://www.google.com/maps/search/?api=1&query={quote(end)}"


def comprimir_imagem_para_base64(arquivo_upload) -> str:
    img = Image.open(arquivo_upload)
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    img.thumbnail((900, 900))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def comprimir_logo_para_base64(arquivo_upload) -> str:
    img = Image.open(arquivo_upload).convert("RGBA")
    resample = getattr(Image, "Resampling", Image).LANCZOS
    img.thumbnail((96, 96), resample)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def html_badge_empresa(emp_nome: str, mapa_empresas: dict, badge_cls: str) -> str:
    logo_b64 = ((mapa_empresas.get(emp_nome) or {}).get("logo_base64") or "").strip()
    if logo_b64:
        return (
            f'<span class="{badge_cls} cv-badge-emp">'
            f'<img class="cv-logo-pill" src="data:image/png;base64,{logo_b64}" alt="" />'
            f'{esc(emp_nome)}</span>'
        )
    return f'<span class="{badge_cls}">{esc(emp_nome)}</span>'


def html_titulo_empresa(emp_nome: str, mapa_empresas: dict, titulo_cls: str = "cv-card-title") -> str:
    logo_b64 = ((mapa_empresas.get(emp_nome) or {}).get("logo_base64") or "").strip()
    if logo_b64:
        return (
            f'<span class="cv-logo-title-wrap {titulo_cls}">'
            f'<img class="cv-logo-title" src="data:image/png;base64,{logo_b64}" alt="" />'
            f'{esc(emp_nome)}</span>'
        )
    return f'<span class="{titulo_cls}">🏢 {esc(emp_nome)}</span>'


def html_empresa_inline(emp_nome: str, mapa_empresas: dict) -> str:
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
                <div class="{title_cls}">{esc(acao_wa.get('titulo', 'Enviar aviso no WhatsApp'))}</div>
                <div class="{sub_cls}">{esc(acao_wa.get('subtitulo', ''))}</div>
                <div class="cv-card-links-row">
                    <a class="wa-btn-wide" href="{acao_wa.get('url', '')}" target="_blank">{esc(acao_wa.get('rotulo', '💬 Enviar no WhatsApp'))}</a>
                </div>
            </div>
            """
        )
        st.session_state.aviso_wa_acao = None

# ===== FIM DA PARTE 1 DE 5 — COLE A PARTE 2 LOGO ABAIXO =====
# =========================================================
# INTEGRAÇÃO GOOGLE AGENDA (ALARMES 12H, 2H E 30M ANTES)
# =========================================================
def get_gcal_calendar_id() -> str:
    return str(st.secrets.get("CALENDAR_ID", "ad.rastreamentos@gmail.com")).strip()


@st.cache_resource
def get_gcal_service():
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
    prest = (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip()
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
        f"Prestador: {prest}",
        f"Cliente: {cli or '-'}",
        f"WhatsApp: {wa or '-'}",
        f"Veículo: {veic or '-'} | Placa: {placa or '-'}",
    ]
    if obs:
        linhas_desc.append(f"Observação: {obs}")
    linhas_desc.append("Sincronizado via App Controle de Vistorias")

    cat_emp = ((mapa_empresas or {}).get(emp) or {}).get("categoria_servico") or "Vistoria"
    if concluida:
        cor_id = "10"
    elif cat_emp == "Rastreamento" or any(p in serv.lower() for p in ("instala", "manuten", "retirad")):
        cor_id = "11"
    else:
        cor_id = "3"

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
        r"(?=\s*\||\r?\n|\s+(?:Servi[çc]o|Tipo(?:\s+de\s+Servi[çc]o)?|Empresa|Prestador|Cliente|Nome|"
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
    if ("instala" in base_deteccao) and ("vistoria" in base_deteccao):
        serv_final = "Instalação + Vistoria"
    if not serv_final:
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


def sincronizar_google_agenda(mapa_empresas: dict = None, todos_ags_cache: list = None):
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

    if todos_ags_cache is not None:
        todos_ags = todos_ags_cache
    else:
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

                if dt_ini > agora:
                    rem_atual = (ev.get("reminders") or {}).get("overrides") or []
                    mins_atuais = {int(r.get("minutes", -1)) for r in rem_atual if r.get("method") == "popup"}
                    if not set(GCAL_ALARMES_MINUTOS).issubset(mins_atuais):
                        gcal_aplicar_lembretes(ev_id)
        else:
            if any(horarios_colidem(hora_hhmm, h_oc) for h_oc in ocupados_por_dia.get(data_iso, [])):
                continue
            dados_ev = _parse_evento_google(ev, mapa_empresas=mapa_empresas)
            emp_obj_ev = (mapa_empresas or {}).get(dados_ev["empresa_nome"], {})
            cat_ev = emp_obj_ev.get("categoria_servico") or (
                "Rastreamento" if dados_ev["tipo_servico"] in TIPOS_RASTREAMENTO_OPCOES else "Vistoria"
            )
            val_prev_ev = valor_padrao_servico(emp_obj_ev, cat_ev, dados_ev["tipo_servico"])
            try:
                supabase.table("agendamentos").insert(
                    {
                        "empresa_id": None,
                        "empresa_nome": dados_ev["empresa_nome"],
                        "tipo_servico": dados_ev["tipo_servico"],
                        "prestador_nome": PRESTADOR_PADRAO,
                        "valor_previsto": val_prev_ev,
                        "valor_repasse_previsto": 0.0,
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
# GEOLOCALIZAÇÃO, BUSCA GRATUITA (CEP + RUA) E ROTAS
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
    return ", ".join(partes[-2:]) if len(partes) >= 2 else "Natal, RN"


def _resolver_cep_viacep(texto: str) -> str:
    m = re.search(r"\b(\d{5})-?(\d{3})\b", str(texto or ""))
    if not m:
        return ""
    cep = m.group(1) + m.group(2)
    try:
        req = urllib.request.Request(
            f"https://viacep.com.br/ws/{cep}/json/",
            headers={"User-Agent": "ControleDeVistoriasAD/7.0"},
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            d = json.loads(resp.read().decode("utf-8"))
            if not d.get("erro"):
                partes = [
                    d.get("logradouro"),
                    d.get("bairro"),
                    f"{d.get('localidade')} - {d.get('uf')}" if d.get("localidade") and d.get("uf") else (d.get("localidade") or d.get("uf")),
                    f"CEP {d.get('cep')}" if d.get("cep") else "",
                ]
                return ", ".join(p for p in partes if p)
    except Exception:
        return ""
    return ""


def _buscar_photon_lista(query: str, bias_coord=None, limit: int = 5) -> list:
    params = {"q": query, "limit": limit}
    if bias_coord:
        params["lat"] = f"{bias_coord[0]:.5f}"
        params["lon"] = f"{bias_coord[1]:.5f}"
    url = f"https://photon.komoot.io/api/?{urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "ControleDeVistoriasAD/7.0"})
    achados = []
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            dados = json.loads(resp.read().decode("utf-8"))
            for feat in dados.get("features") or []:
                props = feat.get("properties") or {}
                pais = str(props.get("countrycode") or "").upper()
                if pais and pais != "BR":
                    continue
                rua = props.get("street") or props.get("name") or ""
                num = props.get("housenumber") or ""
                bairro = props.get("district") or props.get("suburb") or ""
                cidade = props.get("city") or props.get("county") or ""
                estado = props.get("state") or ""
                cep_p = props.get("postcode") or ""
                partes = []
                if rua:
                    partes.append(f"{rua}, {num}" if num else rua)
                if bairro and bairro.lower() not in rua.lower():
                    partes.append(bairro)
                if cidade:
                    partes.append(f"{cidade} - {estado}" if estado else cidade)
                if cep_p:
                    partes.append(f"CEP {cep_p}")
                texto_end = ", ".join(p for p in partes if p).strip()
                if texto_end and texto_end not in achados:
                    achados.append(texto_end)
    except Exception:
        return []
    return achados


def _buscar_nominatim_lista(query: str, limit: int = 5) -> list:
    params = urlencode(
        {
            "q": query,
            "format": "json",
            "addressdetails": 1,
            "limit": limit,
            "countrycodes": "br",
        }
    )
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "ControleDeVistoriasAD/7.0 (adrastreamentos@gmail.com)"}
    )
    achados = []
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            dados = json.loads(resp.read().decode("utf-8"))
            for item in dados or []:
                addr = item.get("address") or {}
                rua = addr.get("road") or addr.get("pedestrian") or addr.get("suburb") or ""
                num = addr.get("house_number") or ""
                bairro = addr.get("suburb") or addr.get("neighbourhood") or addr.get("quarter") or ""
                cidade = addr.get("city") or addr.get("town") or addr.get("municipality") or ""
                estado = addr.get("state") or ""
                cep_n = addr.get("postcode") or ""
                partes = []
                if rua:
                    partes.append(f"{rua}, {num}" if num else rua)
                if bairro and bairro.lower() != rua.lower():
                    partes.append(bairro)
                if cidade:
                    partes.append(f"{cidade} - {estado}" if estado else cidade)
                if cep_n:
                    partes.append(f"CEP {cep_n}")
                texto_end = ", ".join(p for p in partes if p).strip() or str(item.get("display_name") or "").strip()
                if texto_end and texto_end not in achados:
                    achados.append(texto_end)
    except Exception:
        return []
    return achados


def _buscar_google_places_se_configurado(query: str) -> list:
    api_key = str(st.secrets.get("GOOGLE_MAPS_API_KEY", "") or "").strip()
    if not api_key or len(query.strip()) < 3:
        return []
    try:
        body = json.dumps({"textQuery": query, "languageCode": "pt-BR", "regionCode": "BR", "maxResultCount": 5}).encode("utf-8")
        req = urllib.request.Request(
            "https://places.googleapis.com/v1/places:searchText",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": api_key,
                "X-Goog-FieldMask": "places.formattedAddress,places.displayName",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            dados = json.loads(resp.read().decode("utf-8"))
            achados = []
            for p in dados.get("places") or []:
                fa = str(p.get("formattedAddress") or "").strip()
                if fa and fa not in achados:
                    achados.append(fa)
            return achados
    except Exception:
        return []


def buscar_sugestoes_endereco(texto_end: str, cep_str: str = "", ponto_base: str = "") -> tuple:
    cep_limpo = re.sub(r"\D", "", str(cep_str or ""))
    if not cep_limpo:
        m_cep = re.search(r"\b(\d{5})-?(\d{3})\b", str(texto_end or ""))
        if m_cep:
            cep_limpo = m_cep.group(1) + m_cep.group(2)

    if len(cep_limpo) == 8:
        res_cep = _resolver_cep_viacep(cep_limpo)
        if res_cep:
            return [res_cep], True

    consulta = _normalizar_endereco_br(texto_end)
    if len(consulta) < 3:
        return [], False

    google_res = _buscar_google_places_se_configurado(consulta)
    if google_res:
        return google_res, False

    bias_coord = geocodificar_endereco(ponto_base) if ponto_base else (-5.7945, -35.2110)
    ctx_cid = _extrair_contexto_cidade(ponto_base) if ponto_base else "RN"
    q_com_ctx = consulta if any(k in consulta.lower() for k in ("rn", "natal", "parnamirim", "sao goncalo", "são gonçalo", "macaiba", "macaíba")) else f"{consulta}, {ctx_cid}"

    resultados = _buscar_photon_lista(q_com_ctx, bias_coord=bias_coord, limit=5)
    if not resultados:
        resultados = _buscar_nominatim_lista(q_com_ctx, limit=5)
    if not resultados and q_com_ctx != consulta:
        resultados = _buscar_photon_lista(consulta, bias_coord=bias_coord, limit=5) or _buscar_nominatim_lista(consulta, limit=5)

    return resultados[:5], False


def _buscar_photon(query: str, bias_coord=None):
    params = {"q": query, "limit": 1}
    if bias_coord:
        params["lat"] = f"{bias_coord[0]:.5f}"
        params["lon"] = f"{bias_coord[1]:.5f}"
    url = f"https://photon.komoot.io/api/?{urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "ControleDeVistoriasAD/7.0"})
    try:
        with urllib.request.urlopen(req, timeout=1.4) as resp:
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
        url, headers={"User-Agent": "ControleDeVistoriasAD/7.0 (adrastreamentos@gmail.com)"}
    )
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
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
    req = urllib.request.Request(url, headers={"User-Agent": "ControleDeVistoriasAD/7.0"})
    try:
        with urllib.request.urlopen(req, timeout=1.4) as resp:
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


def calcular_distancias_em_lote(ponto_base: str, lista_ags: list, max_espera: float = 2.2) -> dict:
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
    pendentes = []
    agora = time_mod.time()
    base_low = ponto_base.lower()

    for end in enderecos_unicos:
        entrada = GEO_STORE["rota"].get(f"{base_low}=>{end.lower()}")
        if entrada is not None and agora < entrada[1]:
            por_endereco[end] = entrada[0]
        else:
            pendentes.append(end)

    if pendentes:
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(pendentes)))
        try:
            futuros = {ex.submit(calcular_distancia_rota, ponto_base, end, c_orig): end for end in pendentes}
            concluidos, _ = concurrent.futures.wait(futuros.keys(), timeout=max_espera)
            for fut in concluidos:
                end = futuros[fut]
                try:
                    por_endereco[end] = fut.result()
                except Exception:
                    por_endereco[end] = None
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    return {
        ag["id"]: por_endereco[(ag.get("endereco") or "").strip()]
        for ag in lista_ags
        if (ag.get("endereco") or "").strip() and por_endereco.get((ag.get("endereco") or "").strip())
    }


# =========================================================
# COMPONENTE REUTILIZÁVEL: ENDEREÇO + CEP + BOTÃO 🔍
# =========================================================
def _cb_set_state(chave: str, valor):
    st.session_state[chave] = valor


def _cb_add_set(chave: str, item):
    conj = set(st.session_state.get(chave, set()))
    conj.add(item)
    st.session_state[chave] = conj


def _cb_buscar_endereco(chave_uid: str, addr_key: str, cep_key: str, ponto_base: str):
    end_txt = str(st.session_state.get(addr_key, "") or "").strip()
    cep_txt = str(st.session_state.get(cep_key, "") or "").strip()
    resultados, via_cep = buscar_sugestoes_endereco(end_txt, cep_txt, ponto_base=ponto_base)

    if not resultados:
        st.session_state.addr_sugestoes[chave_uid] = []
        st.session_state.addr_aviso[chave_uid] = (
            "warn",
            "Não encontrei esse endereço. Digite o CEP (8 números) ou informe Rua, Bairro, Cidade.",
        )
    elif len(resultados) == 1 or via_cep:
        st.session_state[addr_key] = resultados[0]
        st.session_state.addr_sugestoes[chave_uid] = []
        st.session_state.addr_aviso[chave_uid] = (
            "ok",
            "✅ Endereço preenchido! Acrescente o número da casa/prédio se precisar.",
        )
    else:
        st.session_state.addr_sugestoes[chave_uid] = resultados
        st.session_state.addr_aviso[chave_uid] = (
            "info",
            f"Encontrei {len(resultados)} opção(ões) — toque no endereço correto abaixo:",
        )


def _cb_selecionar_endereco(chave_uid: str, addr_key: str, end_escolhido: str):
    st.session_state[addr_key] = end_escolhido
    st.session_state.addr_sugestoes[chave_uid] = []
    st.session_state.addr_aviso[chave_uid] = (
        "ok",
        "✅ Endereço selecionado! Acrescente o número se precisar.",
    )


def render_campo_endereco_com_busca(
    chave_uid: str,
    valor_inicial: str = "",
    rotulo: str = "Endereço",
    ponto_base: str = "",
) -> str:
    """Campo de Endereço + CEP lado a lado + lupa 🔍 que funciona dentro de @st.dialog sem fechar o modal."""
    addr_key = f"addr_txt_{chave_uid}"
    cep_key = f"addr_cep_{chave_uid}"

    if addr_key not in st.session_state:
        st.session_state[addr_key] = str(valor_inicial or "")
    if cep_key not in st.session_state:
        m_cep = re.search(r"\b(\d{5})-?(\d{3})\b", str(valor_inicial or ""))
        st.session_state[cep_key] = m_cep.group(1) if m_cep else ""

    c_end, c_cep, c_lupa = st.columns([2.5, 1.25, 0.55])
    with c_end:
        render_html('<span class="cv-addr-row-marker marker-hidden"></span>')
        endereco_val = st.text_input(
            rotulo,
            key=addr_key,
        )
    with c_cep:
        st.text_input(
            "CEP",
            key=cep_key,
        )
    with c_lupa:
        st.button(
            "🔍",
            key=f"btn_lupa_{chave_uid}",
            type="primary",
            help="Buscar endereço pelo CEP ou nome da rua",
            on_click=_cb_buscar_endereco,
            args=(chave_uid, addr_key, cep_key, ponto_base),
            use_container_width=True,
        )

    aviso = st.session_state.addr_aviso.get(chave_uid)
    if aviso:
        tipo_av, msg_av = aviso
        if tipo_av == "ok":
            st.caption(msg_av)
        elif tipo_av == "info":
            st.caption(f"🔎 {msg_av}")
        else:
            st.warning(msg_av)

    sugestoes = st.session_state.addr_sugestoes.get(chave_uid) or []
    for idx_s, sug in enumerate(sugestoes):
        st.button(
            f"📍 {sug}",
            key=f"sug_{chave_uid}_{idx_s}",
            on_click=_cb_selecionar_endereco,
            args=(chave_uid, addr_key, sug),
            use_container_width=True,
        )

    if endereco_val.strip():
        url_mapa = link_ver_maps(endereco_val.strip())
        render_html(
            f'<div style="margin:-4px 0 8px 0;font-size:0.76rem;">'
            f'<a href="{url_mapa}" target="_blank" style="color:var(--purple);font-weight:700;text-decoration:none;">'
            f'🗺️ Conferir localização no Google Maps ↗</a></div>'
        )

    return endereco_val.strip()


# =========================================================
# CONSULTAS AO BANCO COM CACHE SEGMENTADO E RÁPIDO
# =========================================================
@st.cache_data(ttl=600, show_spinner=False)
def carregar_perfil():
    try:
        res = supabase.table("vistorias_perfil").select("*").order("id").limit(1).execute()
        return res.data[0] if res.data else {"id": None, "nome": "", "telefone": "", "ponto_base": ""}
    except Exception:
        return {"id": None, "nome": "", "telefone": "", "ponto_base": "", "_erro_tabela": True}


@st.cache_data(ttl=600, show_spinner=False)
def carregar_empresas():
    try:
        return supabase.table("vistorias_empresas").select("*").order("nome").execute().data or []
    except Exception as e:
        st.error(f"Erro ao carregar empresas: {e}")
        return []


def listar_empresas_instaladoras(empresas: list = None) -> list:
    """Retorna apenas empresas que realizam instalação/rastreamento (ex.: AD Rastreamento, SAT Company)."""
    lista = empresas if empresas is not None else carregar_empresas()
    nomes = []
    for e in lista:
        nome = (e.get("nome") or "").strip()
        if not nome:
            continue
        cat = str(e.get("categoria_servico") or "")
        tipos = str(e.get("tipo_vistoria") or "").lower()
        n_low = nome.lower()
        if (
            cat in ("Rastreamento", "Ambos")
            or "instala" in tipos
            or "ad rastreamento" in n_low
            or "sat" in n_low
        ):
            if nome not in nomes:
                nomes.append(nome)
    if not nomes:
        nomes = ["AD Rastreamento Veicular", "SAT Company"]
    return sorted(nomes, key=lambda s: (0 if "ad rastreamento" in s.lower() else 1, s.lower()))


@st.cache_data(ttl=600, show_spinner=False)
def carregar_prestadores():
    try:
        dados = supabase.table("vistorias_prestadores").select("*").order("nome").execute().data or []
    except Exception:
        dados = []

    tem_padrao = any((p.get("nome") or "").strip().lower() == PRESTADOR_PADRAO.lower() for p in dados)
    if not tem_padrao:
        dados.insert(
            0,
            {
                "id": None,
                "nome": PRESTADOR_PADRAO,
                "whatsapp": "",
                "especialidade": "Ambos",
                "tipo_repasse": "Fixo",
                "valor_repasse": 0.0,
                "ativo": True,
                "usuario": "",
                "senha_hash": "",
                "ponto_base": "",
            },
        )
    else:
        dados.sort(key=lambda p: (0 if (p.get("nome") or "").strip().lower() == PRESTADOR_PADRAO.lower() else 1, (p.get("nome") or "").lower()))
    return dados


def listar_nomes_prestadores(prestadores: list = None, incluir_inativos: bool = False) -> list:
    lista = prestadores if prestadores is not None else carregar_prestadores()
    nomes = []
    for p in lista:
        if (not incluir_inativos) and (p.get("ativo") is False):
            continue
        n = (p.get("nome") or "").strip()
        if n and n not in nomes:
            nomes.append(n)
    if PRESTADOR_PADRAO not in nomes:
        nomes.insert(0, PRESTADOR_PADRAO)
    return nomes


def listar_prestadores_externos_ativos(prestadores: list = None) -> list:
    lista = prestadores if prestadores is not None else carregar_prestadores()
    return [
        p for p in lista
        if (p.get("ativo") is not False)
        and (p.get("nome") or "").strip()
        and (p.get("nome") or "").strip().lower() != PRESTADOR_PADRAO.lower()
    ]


def obter_prestador_por_id(prest_id, prestadores: list = None):
    if prest_id is None:
        return None
    lista = prestadores if prestadores is not None else carregar_prestadores()
    for p in lista:
        if p.get("id") == prest_id:
            return p
    return None


def obter_prestador_por_nome(nome: str, prestadores: list = None):
    alvo = str(nome or "").strip().lower()
    if not alvo:
        return None
    lista = prestadores if prestadores is not None else carregar_prestadores()
    for p in lista:
        if (p.get("nome") or "").strip().lower() == alvo:
            return p
    return None


def obter_ponto_base_ativo(prestadores: list = None) -> str:
    if eh_modo_prestador():
        p = obter_prestador_por_id(st.session_state.get("prestador_logado_id"), prestadores)
        if p and (p.get("ponto_base") or "").strip():
            return (p.get("ponto_base") or "").strip()
        return ""
    return (carregar_perfil().get("ponto_base") or "").strip()


def calcular_repasse_os(valor_os: float, prest_obj: dict) -> float:
    """Fallback genérico de repasse para uma OS (AD Rastreamento ADM retorna 0)."""
    if not prest_obj:
        return 0.0
    nome_p = (prest_obj.get("nome") or "").strip()
    if nome_p.lower() == PRESTADOR_PADRAO.lower():
        return 0.0
    val_rep = float(prest_obj.get("valor_repasse") or 0.0)
    if val_rep <= 0:
        return 0.0
    if "percent" in str(prest_obj.get("tipo_repasse") or "").lower():
        return round(float(valor_os or 0.0) * (val_rep / 100.0), 2)
    return round(val_rep, 2)


@st.cache_data(ttl=180, show_spinner=False)
def carregar_agendamentos(apenas_agendadas=True):
    try:
        q = supabase.table("agendamentos").select("*")
        if apenas_agendadas:
            q = q.in_("status", list(STATUS_ATIVOS))
        return q.order("data_agendamento").order("hora_agendamento").execute().data or []
    except Exception as e:
        st.error(f"Erro ao carregar agendamentos: {e}")
        return []


@st.cache_data(ttl=180, show_spinner=False)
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


@st.cache_data(ttl=900, show_spinner=False)
def carregar_foto_os(os_id: int):
    try:
        res = supabase.table("vistorias").select("foto_base64").eq("id", os_id).limit(1).execute()
        return res.data[0].get("foto_base64") if res.data else None
    except Exception:
        return None


@st.cache_data(ttl=180, show_spinner=False)
def carregar_rastreadores():
    try:
        return (
            supabase.table("vistorias_rastreadores")
            .select("*")
            .order("data_cadastro", desc=True)
            .order("id", desc=True)
            .execute()
            .data
            or []
        )
    except Exception:
        return []


def limpar_cache_rastreadores():
    carregar_rastreadores.clear()


def estornar_rastreador_os(os_id: int, codigo_id_os: str = None, imei_os: str = None):
    """Ao reabrir ou excluir uma OS, devolve o rastreador vinculado ao estoque (Central ou Prestador)."""
    if not os_id and not codigo_id_os and not imei_os:
        return
    try:
        rows = []
        if os_id:
            rows = (
                supabase.table("vistorias_rastreadores")
                .select("id, prestador_nome")
                .eq("vistoria_id", os_id)
                .execute()
                .data
                or []
            )
        if not rows and codigo_id_os and str(codigo_id_os).strip():
            rows = (
                supabase.table("vistorias_rastreadores")
                .select("id, prestador_nome")
                .eq("codigo_id", str(codigo_id_os).strip())
                .eq("status", "Instalado")
                .execute()
                .data
                or []
            )
        if not rows and imei_os and str(imei_os).strip():
            rows = (
                supabase.table("vistorias_rastreadores")
                .select("id, prestador_nome")
                .eq("imei", str(imei_os).strip())
                .eq("status", "Instalado")
                .execute()
                .data
                or []
            )
        for r in rows:
            p_nom = (r.get("prestador_nome") or "").strip()
            novo_st = (
                "Com Prestador"
                if (p_nom and p_nom.lower() != PRESTADOR_PADRAO.lower())
                else "Na Central"
            )
            supabase.table("vistorias_rastreadores").update(
                {
                    "status": novo_st,
                    "vistoria_id": None,
                    "placa_veiculo": None,
                    "cliente_nome": None,
                    "data_instalacao": None,
                }
            ).eq("id", r["id"]).execute()
        if rows:
            limpar_cache_rastreadores()
    except Exception:
        pass


def limpar_cache_perfil():
    carregar_perfil.clear()


def limpar_cache_empresas():
    carregar_empresas.clear()


def limpar_cache_prestadores():
    carregar_prestadores.clear()


def limpar_cache_agendamentos():
    carregar_agendamentos.clear()


def limpar_cache_vistorias():
    carregar_vistorias.clear()
    gerar_pdf_lote_cached.clear()
    gerar_pdf_prestador_cached.clear()
    st.session_state.pdfs_lote_prontos = {}
    st.session_state.pdfs_prest_prontos = {}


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


# =========================================================
# PERGUNTA DE SEGURANÇA (2 CLIQUES: COMPATÍVEL COM MODAIS)
# =========================================================
def render_caixa_confirmacao(
    conf_id: str,
    titulo: str,
    subtitulo: str = "",
    rotulo_sim: str = "✅ Sim, confirmar",
    cor_sim: str = "green",
) -> bool:
    if st.session_state.get("confirmacao_pendente") != conf_id:
        return False

    with st.container(border=True):
        sub_html = f'<div class="cv-confirm-sub">{esc(subtitulo)}</div>' if subtitulo else ""
        render_html(
            f"""
            <span class="cv-confirm-marker" style="display:none;"></span>
            <div class="cv-confirm-title">{esc(titulo)}</div>
            {sub_html}
            """
        )
        c_sim, c_nao = st.columns(2)
        with c_sim:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            if cor_sim == "red":
                render_html('<span class="marker-red marker-hidden"></span>')
            elif cor_sim == "green":
                render_html('<span class="marker-green marker-hidden"></span>')
            clicou_sim = st.button(
                rotulo_sim,
                key=f"conf_sim_{conf_id}",
                type="primary" if cor_sim == "purple" else "secondary",
                use_container_width=True,
            )
        with c_nao:
            st.button(
                "✖ Cancelar",
                key=f"conf_nao_{conf_id}",
                type="secondary",
                on_click=_cb_set_state,
                args=("confirmacao_pendente", None),
                use_container_width=True,
            )

        if clicou_sim:
            st.session_state.confirmacao_pendente = None
            return True

    return False


# =========================================================
# GERADORES DE PDF (INDIVIDUAL, LOTE E PRESTADOR)
# =========================================================
def gerar_pdf_individual(vistoria: dict, foto_base64: str = None) -> bytes:
    pdf = FPDF()
    pdf.set_margins(12, 12, 12)
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=22)

    pdf.set_fill_color(101, 23, 153)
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

    rep_val = obter_repasse_os(vistoria)
    st_rep = status_repasse_os(vistoria, rep_val)

    campos = [
        ("Empresa Parceira", vistoria.get("empresa_nome", "-")),
        ("Prestador", vistoria.get("prestador_nome") or PRESTADOR_PADRAO),
        ("Cliente / Segurado", vistoria.get("cliente_nome") or "-"),
        ("Endereço", vistoria.get("endereco") or "-"),
        ("Veículo", vistoria.get("veiculo", "-")),
        ("Placa", vistoria.get("placa", "-")),
        ("Data", fmt_data_br(vistoria.get("data_vistoria"))),
        ("Tipo de Serviço", vistoria.get("tipo_vistoria", "Cautelar")),
    ]
    cid_r = (vistoria.get("rastreador_codigo_id") or "").strip()
    imei_r = (vistoria.get("rastreador_imei") or "").strip()
    if cid_r:
        campos.append(("Rastreador (ID)", cid_r))
    if imei_r:
        campos.append(("Rastreador (IMEI)", imei_r))
    campos.extend(
        [
            ("Valor do Serviço", "Sem Cobrança" if vistoria.get("status_pagamento") == "Sem Cobrança" else fmt_moeda(vistoria.get("valor", 0))),
            ("Status Financeiro", vistoria.get("status_pagamento", "Pendente")),
        ]
    )
    if vistoria.get("data_recebimento"):
        campos.append(("Data do Recebimento", fmt_data_br(vistoria.get("data_recebimento"))))
    if rep_val > 0:
        campos.append(("Repasse ao Prestador", f"{fmt_moeda(rep_val)} ({st_rep})"))
        if st_rep == "Pago" and vistoria.get("data_pagamento_repasse"):
            campos.append(("Data Pagto Repasse", fmt_data_br(vistoria.get("data_pagamento_repasse"))))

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


@st.cache_data(ttl=600, show_spinner=False)
def gerar_pdf_lote_cached(vistorias_json: str, titulo_periodo: str, empresa_filtro: str = "Todas") -> bytes:
    vistorias = json.loads(vistorias_json)
    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    pdf.set_fill_color(101, 23, 153)
    pdf.rect(0, 0, 210, 28, "F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 15)
    pdf.set_xy(12, 8)
    pdf.cell(0, 8, limpar_latin1("CONTROLE DE VISTORIAS - RELATÓRIO EM LOTE"), ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_x(12)
    pdf.cell(0, 6, limpar_latin1(f"Período: {titulo_periodo} | Filtro: {empresa_filtro}"), ln=True)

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

    pdf.set_fill_color(243, 232, 255)
    pdf.set_text_color(88, 20, 130)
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


@st.cache_data(ttl=600, show_spinner=False)
def gerar_pdf_prestador_cached(vistorias_json: str, prest_json: str, titulo_periodo: str) -> bytes:
    vistorias = json.loads(vistorias_json)
    prest = json.loads(prest_json)
    nome_p = prest.get("nome") or PRESTADOR_PADRAO
    eh_interno = nome_p.lower() == PRESTADOR_PADRAO.lower()

    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    pdf.set_fill_color(101, 23, 153)
    pdf.rect(0, 0, 210, 28, "F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 15)
    pdf.set_xy(12, 7)
    pdf.cell(0, 8, limpar_latin1("LAUDO DE PRODUÇÃO E REPASSE - PRESTADOR"), ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_x(12)
    pdf.cell(0, 6, limpar_latin1(f"Prestador: {nome_p}   |   Período: {titulo_periodo}"), ln=True)

    pdf.set_text_color(31, 41, 55)
    pdf.ln(12)

    total_producao = sum(float(v.get("valor") or 0.0) for v in vistorias if v.get("status_pagamento") != "Sem Cobrança")
    total_repasse = 0.0
    repasse_pago = 0.0
    repasse_pend = 0.0
    for v in vistorias:
        rv = obter_repasse_os(v, prest)
        sr = status_repasse_os(v, rv)
        total_repasse += rv
        if sr == "Pago":
            repasse_pago += rv
        elif sr == "Pendente":
            repasse_pend += rv

    pdf.set_font("Helvetica", "B", 9.5)
    if eh_interno:
        resumo_linha = f"Total de OS: {len(vistorias)}   |   Produção Total: {fmt_moeda(total_producao)}   |   Equipe Interna (ADM)"
    else:
        resumo_linha = (
            f"OS: {len(vistorias)}   |   Total Repasse: {fmt_moeda(total_repasse)}   |   "
            f"A Pagar: {fmt_moeda(repasse_pend)}   |   Pago: {fmt_moeda(repasse_pago)}"
        )
    pdf.cell(0, 7, limpar_latin1(resumo_linha), ln=True)
    pdf.ln(4)

    pdf.set_fill_color(243, 232, 255)
    pdf.set_text_color(88, 20, 130)
    pdf.set_font("Helvetica", "B", 8)
    colunas = [
        ("Data", 19),
        ("Empresa", 34),
        ("Veículo", 34),
        ("Placa", 19),
        ("Serviço", 27),
        ("Valor OS", 19),
        ("Repasse", 19),
        ("Acerto", 19),
    ]
    for nome_col, largura in colunas:
        pdf.cell(largura, 8, limpar_latin1(nome_col), border=1, fill=True, align="C")
    pdf.ln()

    pdf.set_text_color(31, 41, 55)
    pdf.set_font("Helvetica", "", 7.8)
    for v in vistorias:
        val_os = 0.0 if v.get("status_pagamento") == "Sem Cobrança" else float(v.get("valor") or 0.0)
        rep_os = obter_repasse_os(v, prest)
        st_rep = status_repasse_os(v, rep_os)
        acerto_txt = "-" if eh_interno or rep_os <= 0 else st_rep
        pdf.cell(19, 7, limpar_latin1(fmt_data_br(v.get("data_vistoria"))), border=1, align="C")
        pdf.cell(34, 7, limpar_latin1(str(v.get("empresa_nome", ""))[:18]), border=1)
        pdf.cell(34, 7, limpar_latin1(str(v.get("veiculo", ""))[:18]), border=1)
        pdf.cell(19, 7, limpar_latin1(str(v.get("placa", "")).upper()[:9]), border=1, align="C")
        pdf.cell(27, 7, limpar_latin1(str(v.get("tipo_vistoria", ""))[:15]), border=1, align="C")
        pdf.cell(19, 7, limpar_latin1("-" if val_os == 0 else fmt_moeda(val_os)), border=1, align="R")
        pdf.cell(19, 7, limpar_latin1("-" if eh_interno else fmt_moeda(rep_os)), border=1, align="R")
        pdf.cell(19, 7, limpar_latin1(acerto_txt), border=1, align="C")
        pdf.ln()

    pdf.ln(5)
    pdf.set_font("Helvetica", "B", 10)
    if eh_interno:
        pdf.cell(0, 7, limpar_latin1(f"Total Produzido ({nome_p}): {fmt_moeda(total_producao)}"), align="R")
    else:
        pdf.cell(
            0,
            7,
            limpar_latin1(
                f"Total Repasse: {fmt_moeda(total_repasse)}   |   Já Pago: {fmt_moeda(repasse_pago)}   |   Saldo a Pagar: {fmt_moeda(repasse_pend)}"
            ),
            align="R",
        )

    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(107, 114, 128)
    pdf.cell(0, 6, limpar_latin1(f"Emitido em {agora_br().strftime('%d/%m/%Y %H:%M')} - Controle de Vistorias"), align="C")
    return bytes(pdf.output())


def gerar_pdf_prestador(vistorias: list, prest_obj: dict, titulo_periodo: str) -> bytes:
    return gerar_pdf_prestador_cached(
        json.dumps(vistorias, sort_keys=True, default=str),
        json.dumps(prest_obj or {"nome": PRESTADOR_PADRAO}, sort_keys=True, default=str),
        titulo_periodo,
    )

# ===== FIM DA PARTE 2 DE 5 — COLE A PARTE 3 LOGO ABAIXO =====
# =========================================================
# JANELAS FLUTUANTES (@st.dialog) — AGENDAMENTO, TRANSFERÊNCIA E OS
# =========================================================
def _cb_add_veic_ag(ids_key: str, seq_key: str):
    lista = list(st.session_state.get(ids_key) or [0])
    nxt = int(st.session_state.get(seq_key, len(lista)))
    lista.append(nxt)
    st.session_state[ids_key] = lista
    st.session_state[seq_key] = nxt + 1


def _cb_rem_veic_ag(ids_key: str, vid: int):
    lista = [x for x in (st.session_state.get(ids_key) or [0]) if x != vid]
    st.session_state[ids_key] = lista if lista else [0]


def _gerar_horarios_sequenciais(hora_inicio: str, qtd: int, disponiveis_data: list, custom: bool = False) -> list:
    if qtd <= 1:
        return [hora_inicio]
    if not custom:
        ini_min = hora_para_minutos(hora_inicio)
        return [h for h in disponiveis_data if hora_para_minutos(h) >= ini_min][:qtd]
    res = []
    cur_min = hora_para_minutos(hora_inicio)
    for _ in range(qtd):
        if 11 * 60 + 30 <= cur_min < 13 * 60:
            cur_min = 13 * 60
        if cur_min > 22 * 60:
            break
        res.append(f"{cur_min // 60:02d}:{cur_min % 60:02d}")
        cur_min += DURACAO_ATENDIMENTO_MIN
    return res


@st.dialog("📅 Novo Agendamento")
def modal_novo_agendamento(
    data_default: date,
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    todos_agendamentos: list,
    feriados: list,
    ponto_base: str,
    nonce: int,
):
    st.caption("Seg a Sáb • blocos de 1h30 • toque em ➕ para liberar horários extras após 16:00")
    if nomes_empresas:
        empresa_sel = st.selectbox("Empresa", nomes_empresas, key=f"m_ag_emp_{nonce}")
        emp_obj = mapa_empresas.get(empresa_sel, {})
        cat_emp = emp_obj.get("categoria_servico") or "Vistoria"
        opcoes_serv = parse_tipos_empresa(emp_obj.get("tipo_vistoria"), cat_emp)
        if cat_emp == "Ambos" and "Instalação + Vistoria" not in opcoes_serv:
            opcoes_serv = ["Instalação + Vistoria"] + opcoes_serv
        elif len(opcoes_serv) == 1:
            opcoes_serv = opcoes_por_categoria(cat_emp)
    else:
        empresa_sel = st.text_input("Empresa", key=f"m_ag_emp_txt_{nonce}")
        emp_obj = {}
        cat_emp, opcoes_serv = "Vistoria", TIPOS_VISTORIA_OPCOES

    rotulo_serv = "Tipo de Serviço" if cat_emp in ("Rastreamento", "Ambos") else "Tipo de Vistoria"
    c_serv, c_prest = st.columns(2)
    with c_serv:
        tipo_serv_sel = st.selectbox(rotulo_serv, opcoes_serv, key=f"m_ag_serv_{nonce}_{empresa_sel}_{cat_emp}")
    with c_prest:
        prest_sel = st.selectbox("👷 Prestador", nomes_prestadores, index=0, key=f"m_ag_prest_{nonce}")

    c1, c2 = st.columns(2)
    with c1:
        cliente_nome = st.text_input("Cliente", key=f"m_ag_cli_{nonce}")
    with c2:
        cliente_wa = st.text_input("WhatsApp", key=f"m_ag_wa_{nonce}")

    endereco_cli = render_campo_endereco_com_busca(
        chave_uid=f"novo_ag_{nonce}",
        valor_inicial="",
        rotulo="Endereço",
        ponto_base=ponto_base,
    )

    veic_ids_key = f"m_ag_vids_{nonce}"
    veic_seq_key = f"m_ag_vseq_{nonce}"
    if veic_ids_key not in st.session_state:
        st.session_state[veic_ids_key] = [0]
    if veic_seq_key not in st.session_state:
        st.session_state[veic_seq_key] = 1

    veic_ids = list(st.session_state[veic_ids_key])
    qtd_veic = len(veic_ids)

    for idx_v, vid in enumerate(veic_ids, start=1):
        if qtd_veic == 1:
            v1, v2 = st.columns([2, 1])
            with v1:
                st.text_input("Veículo", key=f"m_ag_veic_{nonce}_{vid}")
            with v2:
                st.text_input("Placa", key=f"m_ag_placa_{nonce}_{vid}")
        else:
            v1, v2, v3 = st.columns([2.5, 1.25, 0.55])
            with v1:
                render_html('<span class="cv-addr-row-marker marker-hidden"></span>')
                st.text_input(f"Veículo {idx_v}", key=f"m_ag_veic_{nonce}_{vid}")
            with v2:
                st.text_input(f"Placa {idx_v}", key=f"m_ag_placa_{nonce}_{vid}")
            with v3:
                st.button(
                    "✖",
                    key=f"m_ag_remv_{nonce}_{vid}",
                    help=f"Remover Veículo {idx_v}",
                    on_click=_cb_rem_veic_ag,
                    args=(veic_ids_key, vid),
                    use_container_width=True,
                )

    render_html('<span class="marker-lavender marker-hidden"></span>')
    st.button(
        "➕ Adicionar outro veículo",
        key=f"m_ag_addv_{nonce}",
        on_click=_cb_add_veic_ag,
        args=(veic_ids_key, veic_seq_key),
        use_container_width=True,
    )

    data_ag = st.date_input("Data", value=data_default, format="DD/MM/YYYY", key=f"m_ag_data_{nonce}")
    data_iso_n = data_ag.isoformat()
    ocupados_data, disponiveis_data = obter_horarios_status(todos_agendamentos, data_iso_n, feriados=feriados)
    qtd_ex_n = obter_qtd_extras_dia(todos_agendamentos, data_iso_n)
    prox_ex_n = proximo_horario_extra_dia(todos_agendamentos, data_iso_n)
    bloq_fer_n, fer_n = feriado_bloqueia_data(data_ag, feriados)

    hsel_key_n = f"m_ag_hsel_{nonce}_{data_iso_n}"
    opcoes_hora_n = disponiveis_data + ["Outro horário..."]
    if hsel_key_n in st.session_state and st.session_state[hsel_key_n] not in opcoes_hora_n:
        st.session_state[hsel_key_n] = opcoes_hora_n[0]

    lbl_hora_n = f"Horário Inicial ({qtd_veic} blocos de 1h30)" if qtd_veic > 1 else "Horário Disponível"
    alvo_sel_extra = hsel_key_n if (qtd_veic == 1 or not disponiveis_data) else None

    ch_sel, ch_add = st.columns([4.0, 0.7])
    with ch_sel:
        render_html('<span class="cv-hora-row-marker marker-hidden"></span>')
        hora_sel_op = st.selectbox(lbl_hora_n, opcoes_hora_n, key=hsel_key_n)
    with ch_add:
        st.button(
            "➕",
            key=f"m_ag_addh_{nonce}_{data_iso_n}",
            type="primary",
            disabled=(prox_ex_n is None or data_ag.weekday() == 6 or bloq_fer_n),
            help=f"Adicionar horário extra às {prox_ex_n} (+1h30)" if prox_ex_n else "Limite máximo de horários extras (22:00) atingido",
            on_click=_cb_adicionar_horario_extra,
            args=(data_iso_n, qtd_ex_n, alvo_sel_extra, prox_ex_n),
            use_container_width=True,
        )

    eh_custom_h = hora_sel_op == "Outro horário..."
    if eh_custom_h:
        hora_escolhida_fmt = st.time_input(
            "Informe o horário inicial" if qtd_veic > 1 else "Informe o horário",
            value=time(8, 30),
            key=f"m_ag_hcustom_{nonce}_{data_iso_n}",
        ).strftime("%H:%M")
    else:
        hora_escolhida_fmt = hora_sel_op

    horarios_lote = _gerar_horarios_sequenciais(
        hora_escolhida_fmt,
        qtd_veic,
        disponiveis_data,
        custom=eh_custom_h,
    )

    if qtd_veic > 1:
        if len(horarios_lote) == qtd_veic:
            linhas_prev = []
            for idx_p, (vid_p, h_p) in enumerate(zip(veic_ids, horarios_lote), start=1):
                v_p = (st.session_state.get(f"m_ag_veic_{nonce}_{vid_p}") or "").strip() or f"Veículo {idx_p}"
                pl_p = (st.session_state.get(f"m_ag_placa_{nonce}_{vid_p}") or "").strip().upper()
                vp_lbl = f"{v_p} ({pl_p})" if pl_p else v_p
                linhas_prev.append(
                    f'<div class="cv-route-item"><div>🚗 <strong>{esc(vp_lbl)}</strong></div>'
                    f'<span class="cv-slot-pill-free">⏰ {h_p}</span></div>'
                )
            render_html(
                f"""
                <div class="cv-prest-summary-box">
                    <div style="font-size:0.80rem;font-weight:800;color:var(--purple-soft-text);margin-bottom:4px;">
                        📅 Horários reservados em sequência ({qtd_veic} OS individuais)
                    </div>
                    {''.join(linhas_prev)}
                </div>
                """
            )
        else:
            st.warning(
                f"⚠️ Faltam horários livres em {data_ag.strftime('%d/%m')} a partir das {hora_escolhida_fmt} "
                f"para os {qtd_veic} veículos (há {len(horarios_lote)} disponível(is)). "
                + (
                    "Toque em ➕ acima para liberar horários extras ou escolha um horário inicial mais cedo."
                    if prox_ex_n
                    else "Escolha um horário inicial mais cedo ou outra data."
                )
            )

    val_key = f"m_ag_val_{nonce}"
    combo_key = f"m_ag_val_combo_{nonce}"
    combo_atual = f"{empresa_sel}|{tipo_serv_sel}"
    if st.session_state.get(combo_key) != combo_atual:
        st.session_state[val_key] = float(valor_padrao_servico(emp_obj, cat_emp, tipo_serv_sel))
        st.session_state[combo_key] = combo_atual

    eh_ext_novo = prest_sel.strip().lower() != PRESTADOR_PADRAO.lower()
    prest_obj_novo = obter_prestador_por_nome(prest_sel)
    lbl_val_os = "💰 Valor por OS (R$)" if qtd_veic > 1 else "💰 Valor da OS (R$)"
    lbl_rep_os = "💸 Repasse por OS (R$)" if qtd_veic > 1 else "💸 Repasse Prestador (R$)"

    if eh_ext_novo:
        rep_key = f"m_ag_rep_{nonce}"
        rep_combo_key = f"m_ag_rep_combo_{nonce}"
        rep_combo_atual = f"{empresa_sel}|{tipo_serv_sel}|{prest_sel}"
        if st.session_state.get(rep_combo_key) != rep_combo_atual:
            st.session_state[rep_key] = float(
                sugerir_repasse_servico(
                    empresa_sel,
                    cat_emp,
                    tipo_serv_sel,
                    prest_obj_novo,
                    valor_os=float(st.session_state.get(val_key, 0.0)),
                )
            )
            st.session_state[rep_combo_key] = rep_combo_atual
        cv1, cv2 = st.columns(2)
        with cv1:
            valor_prev = st.number_input(lbl_val_os, min_value=0.0, step=1.0, format="%.2f", key=val_key)
        with cv2:
            repasse_prev = st.number_input(lbl_rep_os, min_value=0.0, step=0.5, format="%.2f", key=rep_key)
    else:
        valor_prev = st.number_input(lbl_val_os, min_value=0.0, step=1.0, format="%.2f", key=val_key)
        repasse_prev = 0.0

    if qtd_veic > 1:
        total_os_prev = float(valor_prev) * qtd_veic
        extra_rep_tot = (
            f" • Repasse total: {fmt_moeda(float(repasse_prev) * qtd_veic)}"
            if (eh_ext_novo and float(repasse_prev) > 0)
            else ""
        )
        st.caption(
            f"💡 Serão criadas **{qtd_veic} OS individuais** — total previsto: **{fmt_moeda(total_os_prev)}**{extra_rep_tot}."
        )
    elif (emp_obj or {}).get("sem_financeiro"):
        st.caption(
            "Empresa sem cobrança no Financeiro — o repasse ao prestador continua sendo controlado normalmente."
            if eh_ext_novo
            else "Somente agenda (sem cobrança no Financeiro)."
        )

    obs_novo = st.text_area("📝 Observação", height=72, key=f"m_ag_obs_{nonce}")

    if data_ag.weekday() == 6:
        st.error("⛔ Domingos bloqueados: atendimentos de segunda a sábado.")
    elif bloq_fer_n:
        st.error(f"🚫 Feriado sem atendimento: {fer_n.get('descricao', 'Feriado')}.")
    else:
        if fer_n:
            st.info(f"✅ Feriado com atendimento liberado: {fer_n.get('descricao', 'Feriado')}.")
        if disponiveis_data:
            st.caption(f"🟢 Livres em {data_ag.strftime('%d/%m')}: {', '.join(disponiveis_data)}")
        else:
            st.warning(
                f"Não há mais horários livres em {data_ag.strftime('%d/%m')} — toque em ➕ acima para liberar um horário extra ou escolha outra data."
                if prox_ex_n
                else f"Não há mais horários livres em {data_ag.strftime('%d/%m')} — escolha outra data."
            )

    conflitos_prev = [h for h in horarios_lote if any(horarios_colidem(h, h_oc) for h_oc in ocupados_data)]
    if conflitos_prev:
        st.error(f"⛔ O(s) horário(s) {', '.join(conflitos_prev)} conflita(m) com outro atendimento (faixa de 1h30)!")

    lbl_btn_save = f"📅 Salvar {qtd_veic} Agendamentos na Agenda" if qtd_veic > 1 else "📅 Salvar na Agenda"
    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button(lbl_btn_save, key=f"m_ag_save_{nonce}", use_container_width=True):
        if not empresa_sel or not cliente_nome.strip():
            st.warning("Preencha Empresa e Cliente.")
            return

        veiculos_lote = []
        for idx_v, vid in enumerate(veic_ids, start=1):
            v_txt = (st.session_state.get(f"m_ag_veic_{nonce}_{vid}") or "").strip()
            p_txt = (st.session_state.get(f"m_ag_placa_{nonce}_{vid}") or "").strip().upper()
            if not v_txt or not p_txt:
                suf_rem = " (ou toque em ✖ para remover a linha)." if qtd_veic > 1 else "."
                st.warning(f"Preencha Veículo e Placa do Veículo {idx_v}{suf_rem}")
                return
            veiculos_lote.append((v_txt, p_txt))

        if len(horarios_lote) < len(veiculos_lote):
            st.error(
                f"⛔ Não há horários livres suficientes em {data_ag.strftime('%d/%m/%Y')} a partir das {hora_escolhida_fmt} "
                f"para os {len(veiculos_lote)} veículos. Libere horários extras no ➕ ou escolha outro horário."
            )
            return

        for idx_h, h_slot in enumerate(horarios_lote, start=1):
            valido_h, msg_h = validar_horario_atendimento(
                data_ag,
                h_slot,
                feriados=feriados,
                bloquear_passado=True,
            )
            if not valido_h:
                prefixo_v = f"Veículo {idx_h} ({h_slot}): " if qtd_veic > 1 else ""
                st.error(f"{prefixo_v}{msg_h}")
                return
            conflito = verificar_conflito_horario(data_iso_n, h_slot)
            if conflito:
                st.error(
                    f"⛔ Conflito de horário (faixa de 1h30) em {data_ag.strftime('%d/%m/%Y')} às "
                    f"{conflito.get('hora_agendamento', '')} ({conflito.get('empresa_nome', '')} — {conflito.get('veiculo', '')})."
                )
                return

        erros_gcal = []
        agora_iso = datetime.now(timezone.utc).isoformat() if eh_ext_novo else None
        try:
            for (v_txt, p_txt), h_slot in zip(veiculos_lote, horarios_lote):
                payload_novo = {
                    "empresa_id": None,
                    "empresa_nome": empresa_sel.strip(),
                    "tipo_servico": tipo_serv_sel,
                    "prestador_nome": prest_sel,
                    "transferida_em": agora_iso,
                    "valor_previsto": float(valor_prev),
                    "valor_repasse_previsto": float(repasse_prev) if eh_ext_novo else 0.0,
                    "cliente_nome": cliente_nome.strip(),
                    "cliente_whatsapp": cliente_wa.strip(),
                    "endereco": endereco_cli,
                    "veiculo": v_txt,
                    "placa": p_txt,
                    "data_agendamento": data_iso_n,
                    "hora_agendamento": h_slot,
                    "observacao": obs_novo.strip(),
                    "status": "Agendada",
                    "origem": "App",
                }
                ev_id_novo, err_g = gcal_criar_evento(payload_novo, mapa_empresas=mapa_empresas)
                if err_g:
                    erros_gcal.append(f"{h_slot}: {err_g}")
                payload_novo["google_event_id"] = ev_id_novo
                supabase.table("agendamentos").insert(payload_novo).execute()

            limpar_cache_agendamentos()
            st.session_state.form_ag_ver += 1
            st.session_state.cal_filtro_emp = None
            st.session_state.cal_data_selecionada = data_ag
            st.session_state.cal_mes = data_ag.month
            st.session_state.cal_ano = data_ag.year
            hoje = hoje_br()
            amanha = hoje + timedelta(days=1)
            if data_ag == hoje:
                st.session_state.agenda_filtro = "Hoje"
            elif data_ag == amanha:
                st.session_state.agenda_filtro = "Amanhã"
            else:
                st.session_state.agenda_filtro = "Calendário"

            if len(veiculos_lote) == 1:
                st.session_state.aviso_sucesso = (
                    f"Agendamento salvo para {data_ag.strftime('%d/%m/%Y')} às {horarios_lote[0]} "
                    f"({prest_sel}) com alarmes no Google Agenda!"
                )
            else:
                st.session_state.aviso_sucesso = (
                    f"{len(veiculos_lote)} agendamentos salvos para {data_ag.strftime('%d/%m/%Y')} "
                    f"({', '.join(horarios_lote)}) ({prest_sel}) com alarmes no Google Agenda!"
                )
            if erros_gcal:
                st.session_state.aviso_alerta = f"Salvo no app, mas aviso no Google Agenda: {' | '.join(erros_gcal)}"
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao salvar agendamento: {e}")


@st.dialog("⇄ Transferir OS para Prestador")
def modal_transferir_prestador(ag: dict, prestadores: list, mapa_empresas: dict, nonce: int):
    prest_atual = (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    ja_transferida = prest_atual.lower() != PRESTADOR_PADRAO.lower()
    externos = listar_prestadores_externos_ativos(prestadores)

    veic_txt = (ag.get("veiculo") or "Veículo").strip()
    placa_txt = (ag.get("placa") or "").strip().upper()
    vp = f"{veic_txt} • {placa_txt}" if placa_txt else veic_txt

    render_html(
        f"""
        <div class="cv-prest-summary-box">
            <div style="font-size:0.86rem;font-weight:800;color:var(--purple-soft-text);">
                📅 {fmt_data_br(ag.get('data_agendamento'))} às {normalizar_hora(ag.get('hora_agendamento'))}
            </div>
            <div style="font-size:0.95rem;font-weight:800;color:var(--text);margin-top:3px;">{esc(vp)}</div>
            <div style="font-size:0.80rem;color:var(--muted);margin-top:2px;">
                {esc(ag.get('empresa_nome') or '')} • {esc(ag.get('tipo_servico') or '')} • Responsável atual: <strong>{esc(prest_atual)}</strong>
            </div>
        </div>
        """
    )

    if not externos and not ja_transferida:
        st.warning("Nenhum prestador externo ativo cadastrado ainda. Cadastre um técnico em **Empresas → 👷 Prestadores** (com usuário e senha) para poder transferir.")
        return

    if not ja_transferida and len(externos) == 1:
        destino_nome = (externos[0].get("nome") or "").strip()
        st.info(f"Transferência direta para o prestador cadastrado: **{destino_nome}**")
    else:
        opcoes_dest = [p["nome"].strip() for p in externos if (p.get("nome") or "").strip()]
        if ja_transferida:
            opcoes_dest.append(PRESTADOR_PADRAO)
        idx_def = opcoes_dest.index(prest_atual) if prest_atual in opcoes_dest else 0
        destino_nome = st.selectbox("Selecione o responsável pela OS", opcoes_dest, index=idx_def, key=f"m_tr_dest_{ag['id']}_{nonce}")

    voltando_adm = destino_nome.lower() == PRESTADOR_PADRAO.lower()

    if not voltando_adm:
        emp_ag = ag.get("empresa_nome") or ""
        emp_obj_tr = mapa_empresas.get(emp_ag, {})
        cat_tr = emp_obj_tr.get("categoria_servico") or ("Rastreamento" if "ad rastreamento" in emp_ag.lower() else "Vistoria")
        serv_tr = ag.get("tipo_servico") or ""
        p_dest_obj = obter_prestador_por_nome(destino_nome, prestadores)

        tr_rep_key = f"m_tr_rep_{ag['id']}_{nonce}"
        tr_rep_combo = f"m_tr_rep_c_{ag['id']}_{nonce}"
        if st.session_state.get(tr_rep_combo) != destino_nome:
            rep_salvo = ag.get("valor_repasse_previsto")
            if rep_salvo is not None and float(rep_salvo) > 0 and destino_nome == prest_atual:
                sug_tr = float(rep_salvo)
            else:
                sug_tr = sugerir_repasse_servico(
                    emp_ag,
                    cat_tr,
                    serv_tr,
                    p_dest_obj,
                    valor_os=float(ag.get("valor_previsto") or 0.0),
                )
            st.session_state[tr_rep_key] = float(sug_tr)
            st.session_state[tr_rep_combo] = destino_nome

        repasse_tr = st.number_input(
            "💸 Valor de Repasse ao Prestador (R$)",
            min_value=0.0,
            step=0.5,
            format="%.2f",
            key=tr_rep_key,
        )
        st.caption("Editável só para o ADM — este valor não aparece na tela do prestador.")
    else:
        repasse_tr = 0.0

    rotulo_btn = "↩️ Retornar para AD Rastreamento ADM" if voltando_adm else f"⇄ Confirmar Transferência para {destino_nome}"

    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button(rotulo_btn, key=f"m_tr_conf_{ag['id']}_{nonce}", use_container_width=True):
        try:
            agora_iso = None if voltando_adm else datetime.now(timezone.utc).isoformat()
            upd = {
                "prestador_nome": destino_nome,
                "transferida_em": agora_iso,
                "valor_repasse_previsto": 0.0 if voltando_adm else float(repasse_tr),
            }
            supabase.table("agendamentos").update(upd).eq("id", ag["id"]).execute()
            ag_atualizado = {**ag, **upd}
            if ag.get("google_event_id"):
                gcal_atualizar_evento(ag.get("google_event_id"), ag_atualizado, mapa_empresas=mapa_empresas, concluida=False)
            limpar_cache_agendamentos()
            if voltando_adm:
                st.session_state.aviso_sucesso = f"OS de {veic_txt} retornada para {PRESTADOR_PADRAO}."
            else:
                st.session_state.aviso_sucesso = (
                    f"OS de {veic_txt} atribuída para {destino_nome} (Repasse: {fmt_moeda(repasse_tr)})! Já aparece na Agenda dele."
                )
                p_obj = obter_prestador_por_nome(destino_nome, prestadores)
                tel_p = (p_obj.get("whatsapp") or "").strip() if p_obj else ""
                msg_p = mensagem_transferencia_prestador(destino_nome, ag_atualizado)
                st.session_state.aviso_wa_acao = {
                    "tipo": "reagendamento",
                    "titulo": f"⇄ OS transferida para {destino_nome}",
                    "subtitulo": f"{vp} • {fmt_data_br(ag.get('data_agendamento'))} às {normalizar_hora(ag.get('hora_agendamento'))} — toque abaixo para avisar no WhatsApp:",
                    "url": link_whatsapp_com_fallback(tel_p, msg_p),
                    "rotulo": f"💬 Avisar {destino_nome} no WhatsApp",
                }
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao transferir OS: {e}")


@st.dialog("✅ Finalizar Ordem de Serviço")
def modal_finalizar_os(
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    ponto_base: str,
    nonce: int,
    ag: dict = None,
):
    modo_prest = eh_modo_prestador()
    hoje = hoje_br()
    mod_key = f"m_os_mod_{nonce}"
    if mod_key not in st.session_state:
        st.session_state[mod_key] = "Nova"

    imp = None
    if ag is not None:
        emp_nome_ag = ag.get("empresa_nome", "")
        emp_info_ag = mapa_empresas.get(emp_nome_ag, {})
        cat_ag = emp_info_ag.get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in emp_nome_ag.lower() else "Vistoria"
        )
        tipos_ag = parse_tipos_empresa(emp_info_ag.get("tipo_vistoria"), cat_ag)
        tipo_ag_val = ag.get("tipo_servico") or tipos_ag[0]
        val_ag = float(ag.get("valor_previsto") or 0.0)
        if val_ag <= 0 and not emp_info_ag.get("sem_financeiro"):
            val_ag = valor_padrao_servico(emp_info_ag, cat_ag, tipo_ag_val)
        imp = {
            "agendamento_id": ag["id"],
            "empresa_nome": emp_nome_ag,
            "prestador_nome": (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip(),
            "cliente_nome": ag.get("cliente_nome", ""),
            "endereco": ag.get("endereco", ""),
            "veiculo": ag.get("veiculo", ""),
            "placa": ag.get("placa", ""),
            "data_vistoria": ag.get("data_agendamento", hoje.isoformat()),
            "valor_padrao": val_ag,
            "valor_repasse_previsto": ag.get("valor_repasse_previsto"),
            "tipo_padrao": tipo_ag_val,
        }

    emp_padrao = imp["empresa_nome"] if imp else (nomes_empresas[0] if nomes_empresas else "")
    if modo_prest and imp:
        empresa_sel = imp["empresa_nome"]
        emp_atual_obj = mapa_empresas.get(empresa_sel, {})
        categoria_emp = emp_atual_obj.get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in empresa_sel.lower() else "Vistoria"
        )
        opcoes_serv = opcoes_por_categoria(categoria_emp)
        if imp.get("tipo_padrao") and imp["tipo_padrao"] not in opcoes_serv:
            opcoes_serv = [imp["tipo_padrao"]] + opcoes_serv
        tipo_sugerido = imp.get("tipo_padrao") or opcoes_serv[0]
        st.markdown(f"**Empresa:** {empresa_sel}")
    elif nomes_empresas:
        idx_emp = nomes_empresas.index(emp_padrao) if emp_padrao in nomes_empresas else 0
        empresa_sel = st.selectbox("Empresa", nomes_empresas, index=idx_emp, key=f"m_os_emp_{nonce}")
        emp_atual_obj = mapa_empresas[empresa_sel]
        categoria_emp = emp_atual_obj.get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in empresa_sel.lower() else "Vistoria"
        )
        opcoes_serv = opcoes_por_categoria(categoria_emp)
        tipo_sugerido = parse_tipos_empresa(emp_atual_obj.get("tipo_vistoria"), categoria_emp)[0]
        if imp and empresa_sel == imp.get("empresa_nome") and imp.get("tipo_padrao") in opcoes_serv:
            tipo_sugerido = imp["tipo_padrao"]
    else:
        empresa_sel = st.text_input("Empresa", value=emp_padrao, key=f"m_os_emp_txt_{nonce}")
        emp_atual_obj = {}
        categoria_emp = "Vistoria"
        opcoes_serv = TIPOS_VISTORIA_OPCOES
        tipo_sugerido = imp.get("tipo_padrao", "Cautelar") if imp else "Cautelar"

    rotulo_serv = "Tipo de Serviço" if categoria_emp in ("Rastreamento", "Ambos") else "Tipo de Vistoria"
    idx_tipo = opcoes_serv.index(tipo_sugerido) if tipo_sugerido in opcoes_serv else 0

    if modo_prest:
        prestador_sel = st.session_state.get("prestador_logado_nome") or (imp["prestador_nome"] if imp else PRESTADOR_PADRAO)
        servico_escolhido = st.selectbox(
            rotulo_serv,
            opcoes_serv,
            index=idx_tipo,
            key=f"m_os_serv_{nonce}_{empresa_sel}_{categoria_emp}",
        )
    else:
        prest_padrao = imp["prestador_nome"] if imp else PRESTADOR_PADRAO
        opcoes_prest = list(nomes_prestadores)
        if prest_padrao and prest_padrao not in opcoes_prest:
            opcoes_prest.append(prest_padrao)
        idx_prest = opcoes_prest.index(prest_padrao) if prest_padrao in opcoes_prest else 0
        cs1, cs2 = st.columns(2)
        with cs1:
            servico_escolhido = st.selectbox(
                rotulo_serv,
                opcoes_serv,
                index=idx_tipo,
                key=f"m_os_serv_{nonce}_{empresa_sel}_{categoria_emp}",
            )
        with cs2:
            prestador_sel = st.selectbox("👷 Prestador", opcoes_prest, index=idx_prest, key=f"m_os_prest_{nonce}")

    cliente_val = st.text_input(
        "Cliente / Segurado",
        value=imp.get("cliente_nome", "") if imp else "",
        key=f"m_os_cli_{nonce}",
    )

    endereco_val = render_campo_endereco_com_busca(
        chave_uid=f"os_{nonce}",
        valor_inicial=imp.get("endereco", "") if imp else "",
        rotulo="Endereço",
        ponto_base=ponto_base,
    )

    v1, v2 = st.columns([2, 1])
    with v1:
        veiculo_val = st.text_input("Veículo", value=imp.get("veiculo", "") if imp else "", key=f"m_os_veic_{nonce}")
    with v2:
        placa_val = st.text_input("Placa", value=imp.get("placa", "") if imp else "", key=f"m_os_placa_{nonce}")

    val_key = f"m_os_val_{nonce}"
    combo_key = f"m_os_val_combo_{nonce}"
    combo_atual = f"{empresa_sel}|{servico_escolhido}"
    if st.session_state.get(combo_key) != combo_atual:
        if imp and empresa_sel == imp.get("empresa_nome") and servico_escolhido == imp.get("tipo_padrao"):
            sug_val = float(imp.get("valor_padrao") or 0.0)
        else:
            sug_val = valor_padrao_servico(emp_atual_obj, categoria_emp, servico_escolhido)
        st.session_state[val_key] = float(sug_val)
        st.session_state[combo_key] = combo_atual

    eh_prest_ext = prestador_sel.strip().lower() != PRESTADOR_PADRAO.lower()
    prest_obj_os = obter_prestador_por_nome(prestador_sel)

    rep_key_os = f"m_os_rep_{nonce}"
    rep_combo_os = f"m_os_rep_combo_{nonce}"
    rep_combo_atual = f"{empresa_sel}|{servico_escolhido}|{prestador_sel}"
    if st.session_state.get(rep_combo_os) != rep_combo_atual:
        if not eh_prest_ext:
            sug_rep_os = 0.0
        elif (
            imp
            and imp.get("valor_repasse_previsto") is not None
            and float(imp.get("valor_repasse_previsto") or 0.0) > 0
            and empresa_sel == imp.get("empresa_nome")
            and servico_escolhido == imp.get("tipo_padrao")
            and prestador_sel == imp.get("prestador_nome")
        ):
            sug_rep_os = float(imp.get("valor_repasse_previsto"))
        else:
            sug_rep_os = sugerir_repasse_servico(
                empresa_sel,
                categoria_emp,
                servico_escolhido,
                prest_obj_os,
                valor_os=float(st.session_state.get(val_key, 0.0)),
            )
        st.session_state[rep_key_os] = float(sug_rep_os)
        st.session_state[rep_combo_os] = rep_combo_atual

    data_ini = parse_data(imp["data_vistoria"]) if (imp and imp.get("data_vistoria")) else hoje
    if modo_prest:
        data_val = st.date_input("Data", value=data_ini, format="DD/MM/YYYY", key=f"m_os_data_{nonce}")
        valor_val = float(st.session_state.get(val_key, 0.0))
        repasse_val = float(st.session_state.get(rep_key_os, 0.0))
    else:
        if eh_prest_ext:
            c1, c2, c3 = st.columns(3)
            with c1:
                data_val = st.date_input("Data", value=data_ini, format="DD/MM/YYYY", key=f"m_os_data_{nonce}")
            with c2:
                valor_val = st.number_input("💰 Valor OS (R$)", min_value=0.0, step=1.0, format="%.2f", key=val_key)
            with c3:
                repasse_val = st.number_input("💸 Repasse (R$)", min_value=0.0, step=0.5, format="%.2f", key=rep_key_os)
        else:
            c1, c2 = st.columns(2)
            with c1:
                data_val = st.date_input("Data", value=data_ini, format="DD/MM/YYYY", key=f"m_os_data_{nonce}")
            with c2:
                valor_val = st.number_input("💰 Valor OS (R$)", min_value=0.0, step=1.0, format="%.2f", key=val_key)
            repasse_val = 0.0
        if float(valor_val) == 0.0:
            st.caption(
                "Valor OS R$ 0,00 (Sem Cobrança da empresa) — o repasse ao prestador será registrado normalmente no Financeiro."
                if (eh_prest_ext and float(repasse_val) > 0)
                else "Valor R$ 0,00: será salvo como Sem Cobrança (não entra como pendente no Financeiro)."
            )

    # Vínculo travado por empresa com o Estoque de Rastreadores (carrega o banco SOMENTE em serviços de Instalação)
    r_sel_obj = None
    eh_instalacao_rast = "instala" in str(servico_escolhido or "").lower()
    if eh_instalacao_rast:
        todos_r = carregar_rastreadores()
        p_alvo = prestador_sel.strip().lower()

        if modo_prest:
            disponiveis_r = [
                r for r in todos_r
                if r.get("status") == "Com Prestador"
                and (r.get("prestador_nome") or "").strip().lower() == p_alvo
                and empresas_rastreador_compativeis(r.get("empresa_origem"), empresa_sel)
            ]
        else:
            disponiveis_r = [
                r for r in todos_r
                if empresas_rastreador_compativeis(r.get("empresa_origem"), empresa_sel)
                and (
                    r.get("status") == "Na Central"
                    or (
                        r.get("status") == "Com Prestador"
                        and ((not eh_prest_ext) or (r.get("prestador_nome") or "").strip().lower() == p_alvo)
                    )
                )
            ]

        def _ord_rast(r: dict):
            st_r = str(r.get("status") or "")
            p_r = (r.get("prestador_nome") or "").strip().lower()
            pos_holder = (
                (0 if (st_r == "Com Prestador" and p_r == p_alvo) else 1)
                if eh_prest_ext
                else (0 if st_r == "Na Central" else 1)
            )
            return (pos_holder, str(r.get("codigo_id") or ""), str(r.get("imei") or ""))

        disponiveis_r.sort(key=_ord_rast)

        if disponiveis_r:
            opcoes_r_lbl = ["Sem equipamento / Não vincular"]
            mapa_r_opt = {}
            for r in disponiveis_r:
                ident_r = fmt_identificacao_rastreador(r.get("codigo_id"), r.get("imei"), r.get("modelo"))
                if modo_prest:
                    lbl_r = f"📡 {ident_r}"
                else:
                    loc_r = f"Com {r.get('prestador_nome')}" if r.get("status") == "Com Prestador" else "Na Central"
                    lbl_r = f"📡 {ident_r} ({loc_r})"
                opcoes_r_lbl.append(lbl_r)
                mapa_r_opt[lbl_r] = r
            r_escolhido_lbl = st.selectbox(
                f"📡 Rastreador utilizado ({empresa_sel})",
                opcoes_r_lbl,
                key=f"m_os_rast_{nonce}_{prestador_sel}_{empresa_sel}",
            )
            r_sel_obj = mapa_r_opt.get(r_escolhido_lbl)
        else:
            st.caption(
                f"📡 Nenhum rastreador da {empresa_sel} disponível no seu estoque no momento."
                if modo_prest
                else f"📡 Nenhum rastreador da {empresa_sel} disponível em estoque."
            )

    eh_vistoria_escolhida = eh_vistoria_com_modalidade(servico_escolhido)
    if eh_vistoria_escolhida:
        st.markdown("**Modalidade**")
        mod_atual = st.session_state[mod_key]
        tv1, tv2 = st.columns(2)
        with tv1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            st.button(
                "Nova",
                key=f"m_os_mod_nova_{nonce}",
                type="primary" if mod_atual == "Nova" else "secondary",
                on_click=_cb_set_state,
                args=(mod_key, "Nova"),
                use_container_width=True,
            )
        with tv2:
            st.button(
                "Renovação",
                key=f"m_os_mod_renov_{nonce}",
                type="primary" if mod_atual == "Renovação" else "secondary",
                on_click=_cb_set_state,
                args=(mod_key, "Renovação"),
                use_container_width=True,
            )

    st.markdown("**Foto do Veículo**")
    modo_foto = st.radio(
        "Origem da foto",
        ["Galeria / Arquivo", "Câmera"],
        horizontal=True,
        label_visibility="collapsed",
        key=f"m_os_mfoto_{nonce}",
    )
    foto_arquivo = (
        st.file_uploader(
            "Anexar foto do veículo",
            type=["jpg", "jpeg", "png", "webp"],
            label_visibility="collapsed",
            key=f"m_os_up_{nonce}",
        )
        if modo_foto == "Galeria / Arquivo"
        else st.camera_input("Capturar foto do veículo", key=f"m_os_cam_{nonce}")
    )

    if foto_arquivo is not None:
        p1, p2 = st.columns([1, 2])
        with p1:
            st.image(foto_arquivo, width=120)
        with p2:
            render_html('<span class="cv-badge-purple">✔ 1 foto anexada</span>')

    conf_id_os = f"m_fin_os_{nonce}"
    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button("✅ Finalizar OS", key=f"m_os_btn_fin_{nonce}", use_container_width=True):
        if not empresa_sel.strip() or not veiculo_val.strip() or not placa_val.strip():
            st.warning("Preencha Empresa, Veículo e Placa antes de finalizar.")
        else:
            st.session_state.confirmacao_pendente = conf_id_os

    ident_sel = (
        fmt_identificacao_rastreador(r_sel_obj.get("codigo_id"), r_sel_obj.get("imei"))
        if r_sel_obj
        else ""
    )
    extra_rast_conf = f" • Rastreador {ident_sel}" if ident_sel else ""
    if modo_prest:
        detalhe_conf = f"{veiculo_val.strip()} ({placa_val.strip().upper()}) • {empresa_sel.strip()}{extra_rast_conf}"
    elif eh_prest_ext and float(repasse_val) > 0:
        detalhe_conf = (
            f"{veiculo_val.strip()} ({placa_val.strip().upper()}) • {empresa_sel.strip()} • "
            f"OS {fmt_moeda(valor_val)} • Repasse {fmt_moeda(repasse_val)}{extra_rast_conf}"
        )
    else:
        detalhe_conf = f"{veiculo_val.strip()} ({placa_val.strip().upper()}) • {empresa_sel.strip()} • {fmt_moeda(valor_val)}{extra_rast_conf}"

    if render_caixa_confirmacao(
        conf_id_os,
        "⚠️ Deseja realmente finalizar esta OS?",
        f"{detalhe_conf} — só confirme se o serviço já foi realizado.",
        rotulo_sim="✅ Sim, finalizar OS",
        cor_sim="green",
    ):
        foto_b64 = None
        if foto_arquivo is not None:
            try:
                if hasattr(foto_arquivo, "seek"):
                    foto_arquivo.seek(0)
                foto_b64 = comprimir_imagem_para_base64(foto_arquivo)
            except Exception as e:
                st.error(f"Erro ao processar foto: {e}")
                return

        mod_escolhida = st.session_state.get(mod_key, "Nova")
        tipo_final = f"{servico_escolhido} ({mod_escolhida})" if eh_vistoria_escolhida else servico_escolhido
        sem_fin_emp = bool((emp_atual_obj or {}).get("sem_financeiro"))
        valor_gravar = 0.0 if sem_fin_emp else float(valor_val)
        status_final = "Sem Cobrança" if valor_gravar <= 0.0 else "Pendente"
        repasse_gravar = float(repasse_val) if eh_prest_ext else 0.0
        status_rep_final = "Pendente" if repasse_gravar > 0 else "Sem Repasse"

        payload = {
            "agendamento_id": imp["agendamento_id"] if imp else None,
            "empresa_id": None,
            "empresa_nome": empresa_sel.strip(),
            "prestador_nome": prestador_sel,
            "cliente_nome": cliente_val.strip(),
            "endereco": endereco_val,
            "veiculo": veiculo_val.strip(),
            "placa": placa_val.strip().upper(),
            "data_vistoria": data_val.isoformat(),
            "valor": valor_gravar,
            "valor_repasse": repasse_gravar,
            "status_repasse": status_rep_final,
            "data_pagamento_repasse": None,
            "tipo_vistoria": tipo_final,
            "foto_base64": foto_b64,
            "status_pagamento": status_final,
            "data_recebimento": None,
            "rastreador_codigo_id": (r_sel_obj.get("codigo_id") or None) if r_sel_obj else None,
            "rastreador_imei": (r_sel_obj.get("imei") or None) if r_sel_obj else None,
        }
        try:
            res_ins = supabase.table("vistorias").insert(payload).execute()
            os_criada_id = res_ins.data[0]["id"] if (res_ins.data and isinstance(res_ins.data, list)) else None

            if r_sel_obj:
                try:
                    supabase.table("vistorias_rastreadores").update(
                        {
                            "status": "Instalado",
                            "vistoria_id": os_criada_id,
                            "placa_veiculo": placa_val.strip().upper(),
                            "cliente_nome": cliente_val.strip(),
                            "data_instalacao": datetime.now(timezone.utc).isoformat(),
                        }
                    ).eq("id", r_sel_obj["id"]).execute()
                    limpar_cache_rastreadores()
                except Exception as err_r:
                    st.session_state.aviso_alerta = f"OS salva, mas não foi possível baixar o rastreador do estoque: {err_r}"

            if imp and imp.get("agendamento_id"):
                supabase.table("agendamentos").update({"status": "Concluida"}).eq("id", imp["agendamento_id"]).execute()
                if ag and ag.get("google_event_id"):
                    gcal_atualizar_evento(ag.get("google_event_id"), ag, mapa_empresas=mapa_empresas, concluida=True)
                limpar_cache_agendamentos()
            limpar_cache_vistorias()
            st.session_state.form_os_ver += 1
            msg_rast = f" • Rastreador {ident_sel} baixado do estoque" if ident_sel else ""
            if modo_prest:
                st.session_state.aviso_sucesso = f"Ordem de Serviço finalizada com sucesso{msg_rast}!"
            else:
                extra_rep = f" • Repasse: {fmt_moeda(repasse_gravar)}" if repasse_gravar > 0 else ""
                st.session_state.aviso_sucesso = (
                    f"OS finalizada ({prestador_sel}{extra_rep}{msg_rast}) — salva sem cobrança da empresa!"
                    if status_final == "Sem Cobrança"
                    else f"OS finalizada ({prestador_sel} • {fmt_moeda(valor_gravar)}{extra_rep}{msg_rast}) e enviada para o Financeiro!"
                )
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao finalizar Ordem de Serviço: {e}")


@st.dialog("⚙️ Editar / Reagendar Atendimento")
def modal_editar_agendamento(
    ag: dict,
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    feriados: list,
    ponto_base: str,
    modo_inicial: str,
    nonce: int,
):
    modo_key = f"m_edit_modo_{nonce}"
    if modo_key not in st.session_state:
        st.session_state[modo_key] = modo_inicial if modo_inicial in ("Corrigir", "Reagendar", "Frustrada") else "Corrigir"
    modo_atual = st.session_state[modo_key]

    emp_nome = ag.get("empresa_nome", "")
    emp_info_ag = mapa_empresas.get(emp_nome, {})
    cat_emp_ag = emp_info_ag.get("categoria_servico") or (
        "Rastreamento" if "ad rastreamento" in emp_nome.lower() else "Vistoria"
    )
    endereco_cli = (ag.get("endereco") or "").strip()
    tipo_serv_ag = (ag.get("tipo_servico") or "").strip()
    obs_txt = (ag.get("observacao") or "").strip()
    eh_pre_ag = ag.get("status") == "Pré-agendada"

    def _trocar_modo(novo_m: str):
        st.session_state[modo_key] = novo_m
        st.session_state.confirmacao_pendente = None

    m1, m2, m3 = st.columns(3)
    for idx, (col, chave_m, rotulo_m) in enumerate(
        [(m1, "Corrigir", "✏️ Corrigir"), (m2, "Reagendar", "🔄 Reagendar"), (m3, "Frustrada", "❌ Frustrada")]
    ):
        with col:
            if idx == 0:
                render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
            st.button(
                rotulo_m,
                key=f"m_ed_tab_{chave_m}_{nonce}",
                type="primary" if modo_atual == chave_m else "secondary",
                on_click=_trocar_modo,
                args=(chave_m,),
                use_container_width=True,
            )

    if modo_atual == "Corrigir":
        opcoes_ag_emp = sorted({e for e in (nomes_empresas + [emp_nome]) if e})
        if opcoes_ag_emp:
            idx_ae = opcoes_ag_emp.index(emp_nome) if emp_nome in opcoes_ag_emp else 0
            ea_emp = st.selectbox("Empresa", opcoes_ag_emp, index=idx_ae, key=f"m_ea_emp_{nonce}")
        else:
            ea_emp = st.text_input("Empresa", value=emp_nome, key=f"m_ea_emp_t_{nonce}")

        ea_emp_obj = mapa_empresas.get(ea_emp, {})
        ea_cat = ea_emp_obj.get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in str(ea_emp).lower() else "Vistoria"
        )
        ea_opcoes_serv = opcoes_por_categoria(ea_cat)
        if tipo_serv_ag and tipo_serv_ag not in ea_opcoes_serv:
            ea_opcoes_serv = [tipo_serv_ag] + ea_opcoes_serv
        rotulo_serv = "Tipo de Serviço" if ea_cat in ("Rastreamento", "Ambos") else "Tipo de Vistoria"
        idx_ts = ea_opcoes_serv.index(tipo_serv_ag) if tipo_serv_ag in ea_opcoes_serv else 0

        prest_atual = (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip()
        opcoes_prest = list(nomes_prestadores)
        if prest_atual and prest_atual not in opcoes_prest:
            opcoes_prest.append(prest_atual)
        idx_pr = opcoes_prest.index(prest_atual) if prest_atual in opcoes_prest else 0

        cs1, cs2 = st.columns(2)
        with cs1:
            ea_serv = st.selectbox(rotulo_serv, ea_opcoes_serv, index=idx_ts, key=f"m_ea_serv_{nonce}_{ea_cat}")
        with cs2:
            ea_prest = st.selectbox("👷 Prestador", opcoes_prest, index=idx_pr, key=f"m_ea_prest_{nonce}")

        ac1, ac2 = st.columns(2)
        with ac1:
            ea_cli = st.text_input("Cliente", value=ag.get("cliente_nome") or "", key=f"m_ea_cli_{nonce}")
        with ac2:
            ea_wa = st.text_input("WhatsApp", value=ag.get("cliente_whatsapp") or "", key=f"m_ea_wa_{nonce}")

        ea_end = render_campo_endereco_com_busca(
            chave_uid=f"ed_ag_{ag['id']}_{nonce}",
            valor_inicial=endereco_cli,
            rotulo="Endereço",
            ponto_base=ponto_base,
        )

        av1, av2 = st.columns([2, 1])
        with av1:
            ea_veic = st.text_input("Veículo", value=ag.get("veiculo") or "", key=f"m_ea_veic_{nonce}")
        with av2:
            ea_placa = st.text_input("Placa", value=ag.get("placa") or "", key=f"m_ea_placa_{nonce}")

        ad1, ad2 = st.columns(2)
        with ad1:
            ea_data = st.date_input("Data", value=parse_data(ag.get("data_agendamento")), format="DD/MM/YYYY", key=f"m_ea_data_{nonce}")
        with ad2:
            ea_hora = st.time_input("Horário", value=parse_hora(ag.get("hora_agendamento")), key=f"m_ea_hora_{nonce}")

        val_ini = float(ag.get("valor_previsto") or 0.0)
        if val_ini <= 0 and not (ea_emp_obj or {}).get("sem_financeiro"):
            val_ini = valor_padrao_servico(ea_emp_obj, ea_cat, ea_serv)

        ea_eh_ext = ea_prest.strip().lower() != PRESTADOR_PADRAO.lower()
        if ea_eh_ext:
            ea_rep_key = f"m_ea_rep_{nonce}"
            ea_rep_combo = f"m_ea_rep_c_{nonce}"
            ea_combo_now = f"{ea_emp}|{ea_serv}|{ea_prest}"
            if st.session_state.get(ea_rep_combo) != ea_combo_now:
                if (
                    ag.get("valor_repasse_previsto") is not None
                    and float(ag.get("valor_repasse_previsto") or 0.0) > 0
                    and ea_emp == emp_nome
                    and ea_serv == tipo_serv_ag
                    and ea_prest == prest_atual
                ):
                    sug_ea_rep = float(ag.get("valor_repasse_previsto"))
                else:
                    sug_ea_rep = sugerir_repasse_servico(
                        ea_emp,
                        ea_cat,
                        ea_serv,
                        obter_prestador_por_nome(ea_prest),
                        valor_os=val_ini,
                    )
                st.session_state[ea_rep_key] = float(sug_ea_rep)
                st.session_state[ea_rep_combo] = ea_combo_now
            av_c1, av_c2 = st.columns(2)
            with av_c1:
                ea_val = st.number_input("💰 Valor OS (R$)", min_value=0.0, value=val_ini, step=1.0, format="%.2f", key=f"m_ea_val_{nonce}")
            with av_c2:
                ea_repasse = st.number_input("💸 Repasse Prestador (R$)", min_value=0.0, step=0.5, format="%.2f", key=ea_rep_key)
        else:
            ea_val = st.number_input("💰 Valor OS (R$)", min_value=0.0, value=val_ini, step=1.0, format="%.2f", key=f"m_ea_val_{nonce}")
            ea_repasse = 0.0

        ea_obs = st.text_area("📝 Observação", value=obs_txt, height=68, key=f"m_ea_obs_{nonce}")

        conf_id_del_ag = f"m_del_ag_{ag['id']}_{nonce}"
        b1, b2 = st.columns([2.2, 1.0])
        with b1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            if st.button("💾 Salvar Alterações", key=f"m_ea_save_{nonce}", type="primary", use_container_width=True):
                hora_fmt = ea_hora.strftime("%H:%M")
                mudou_data_hora = (
                    str(ag.get("data_agendamento", ""))[:10] != ea_data.isoformat()
                    or normalizar_hora(ag.get("hora_agendamento")) != hora_fmt
                )
                valido_h, msg_h = validar_horario_atendimento(
                    ea_data,
                    hora_fmt,
                    feriados=feriados,
                    bloquear_passado=mudou_data_hora,
                )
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
                        transf_em = ag.get("transferida_em")
                        if not ea_eh_ext:
                            transf_em = None
                        elif ea_prest.strip() != prest_atual:
                            transf_em = datetime.now(timezone.utc).isoformat()

                        payload_upd = {
                            "empresa_nome": ea_emp.strip(),
                            "tipo_servico": ea_serv,
                            "prestador_nome": ea_prest,
                            "transferida_em": transf_em,
                            "valor_previsto": float(ea_val),
                            "valor_repasse_previsto": float(ea_repasse) if ea_eh_ext else 0.0,
                            "cliente_nome": ea_cli.strip(),
                            "cliente_whatsapp": ea_wa.strip(),
                            "endereco": ea_end,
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
                            st.session_state.confirmacao_pendente = None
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
                                    "subtitulo": f"{ea_cli.strip() or 'Cliente'} • {ea_veic.strip()} — toque abaixo para avisar no WhatsApp:",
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
            st.button(
                "🗑️ Excluir",
                key=f"m_ea_del_{nonce}",
                on_click=_cb_set_state,
                args=("confirmacao_pendente", conf_id_del_ag),
                use_container_width=True,
            )

        if render_caixa_confirmacao(
            conf_id_del_ag,
            "⚠️ Deseja realmente excluir este agendamento?",
            f"{ag.get('veiculo') or 'Veículo'} ({ag.get('placa') or '-'}) • {fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')} será removido da agenda.",
            rotulo_sim="🗑️ Sim, excluir",
            cor_sim="red",
        ):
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
            st.session_state.aviso_sucesso = "Agendamento excluído do app e do Google Agenda."
            st.session_state.aviso_wa_acao = {
                "tipo": "cancelamento",
                "titulo": "❌ Agendamento cancelado / excluído",
                "subtitulo": f"{ag.get('cliente_nome') or 'Cliente'} • {ag.get('veiculo') or ''} — toque abaixo para avisar no WhatsApp:",
                "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_canc_del),
                "rotulo": "💬 Avisar Cancelamento no WhatsApp",
            }
            st.rerun()

    elif modo_atual == "Reagendar":
        todos_ags_cache = carregar_agendamentos(apenas_agendadas=False)
        st.caption(f"Agendamento atual: **{fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}**")
        data_base_r = hoje_br() + timedelta(days=1) if parse_data(ag.get("data_agendamento")) <= hoje_br() else parse_data(ag.get("data_agendamento"))
        data_padrao_reag = proximo_dia_util_atendimento(data_base_r, feriados=feriados)

        nova_data_r = st.date_input("Nova Data", value=data_padrao_reag, format="DD/MM/YYYY", key=f"m_reag_data_{nonce}")
        data_iso_r = nova_data_r.isoformat()
        _, disp_reag = obter_horarios_status(todos_ags_cache, data_iso_r, ignorar_id=ag["id"], feriados=feriados)
        qtd_ex_r = obter_qtd_extras_dia(todos_ags_cache, data_iso_r)
        prox_ex_r = proximo_horario_extra_dia(todos_ags_cache, data_iso_r)
        bloq_fer_r, fer_r = feriado_bloqueia_data(nova_data_r, feriados)

        hsel_key_r = f"m_reag_hsel_{nonce}_{data_iso_r}"
        opcoes_hora_r = disp_reag + ["Outro horário..."]
        if hsel_key_r in st.session_state and st.session_state[hsel_key_r] not in opcoes_hora_r:
            st.session_state[hsel_key_r] = opcoes_hora_r[0]

        rh_sel, rh_add = st.columns([4.0, 0.7])
        with rh_sel:
            render_html('<span class="cv-hora-row-marker marker-hidden"></span>')
            hora_r_sel = st.selectbox("Novo Horário Disponível", opcoes_hora_r, key=hsel_key_r)
        with rh_add:
            st.button(
                "➕",
                key=f"m_reag_addh_{nonce}_{data_iso_r}",
                type="primary",
                disabled=(prox_ex_r is None or nova_data_r.weekday() == 6 or bloq_fer_r),
                help=f"Adicionar horário extra às {prox_ex_r} (+1h30)" if prox_ex_r else "Limite máximo de horários extras (22:00) atingido",
                on_click=_cb_adicionar_horario_extra,
                args=(data_iso_r, qtd_ex_r, hsel_key_r, prox_ex_r),
                use_container_width=True,
            )

        if hora_r_sel == "Outro horário...":
            nova_hora_fmt = st.time_input(
                "Informe o novo horário",
                value=parse_hora(ag.get("hora_agendamento")),
                key=f"m_reag_hcust_{nonce}_{data_iso_r}",
            ).strftime("%H:%M")
        else:
            nova_hora_fmt = hora_r_sel

        if nova_data_r.weekday() == 6:
            st.error("⛔ Domingos bloqueados: escolha uma data de segunda a sábado.")
        elif bloq_fer_r:
            st.error(f"🚫 Feriado sem atendimento: {fer_r.get('descricao', 'Feriado')}.")
        elif fer_r:
            st.info(f"✅ Feriado com atendimento liberado: {fer_r.get('descricao', 'Feriado')}.")

        motivo_reag = st.text_area("📝 Observação", height=72, key=f"m_reag_obs_{nonce}")

        conf_id_reag = f"m_reag_ag_{ag['id']}_{nonce}"
        if st.button("🔄 Reagendar Atendimento", key=f"m_reag_btn_{nonce}", type="primary", use_container_width=True):
            valido_r, msg_r = validar_horario_atendimento(
                nova_data_r,
                nova_hora_fmt,
                feriados=feriados,
                bloquear_passado=True,
            )
            if not valido_r:
                st.error(msg_r)
            else:
                conflito_r = verificar_conflito_horario(data_iso_r, nova_hora_fmt, ignorar_id=ag["id"])
                if conflito_r:
                    st.error(
                        f"⛔ Horário indisponível (faixa de 1h30)! Conflito em {nova_data_r.strftime('%d/%m/%Y')} às "
                        f"{conflito_r.get('hora_agendamento', '')} ({conflito_r.get('empresa_nome', '')} — {conflito_r.get('veiculo', '')})."
                    )
                else:
                    st.session_state.confirmacao_pendente = conf_id_reag

        if render_caixa_confirmacao(
            conf_id_reag,
            f"⚠️ Reagendar para {nova_data_r.strftime('%d/%m/%Y')} às {nova_hora_fmt}?",
            f"{ag.get('veiculo') or 'Veículo'} ({ag.get('placa') or '-'}) sairá de {fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}.",
            rotulo_sim="✅ Sim, reagendar",
            cor_sim="purple",
        ):
            data_ant = fmt_data_br(ag.get("data_agendamento"))
            hora_ant = ag.get("hora_agendamento", "")
            obs_final = f"Reagendado de {data_ant} {hora_ant}: {motivo_reag.strip()}" if motivo_reag.strip() else f"Reagendado de {data_ant} {hora_ant}"
            novo_status_r = "Pré-agendada" if eh_pre_ag else "Agendada"
            ag_reag = {
                **ag,
                "data_agendamento": data_iso_r,
                "hora_agendamento": nova_hora_fmt,
                "status": novo_status_r,
                "observacao": obs_final,
            }
            try:
                err_g = None
                upd_reag = {
                    "data_agendamento": data_iso_r,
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
                st.session_state.form_ag_ver += 1
                st.session_state.cal_data_selecionada = nova_data_r
                st.session_state.cal_mes = nova_data_r.month
                st.session_state.cal_ano = nova_data_r.year
                st.session_state.aviso_sucesso = f"Atendimento reagendado para {nova_data_r.strftime('%d/%m/%Y')} às {nova_hora_fmt}!"
                msg_reag_wa = mensagem_reagendamento_whatsapp(
                    ag.get("cliente_nome", ""),
                    cat_emp_ag,
                    tipo_serv_ag,
                    ag.get("veiculo", ""),
                    ag.get("placa", ""),
                    data_iso_r,
                    nova_hora_fmt,
                )
                st.session_state.aviso_wa_acao = {
                    "tipo": "reagendamento",
                    "titulo": f"🔄 Reagendado para {nova_data_r.strftime('%d/%m/%Y')} às {nova_hora_fmt}",
                    "subtitulo": f"{ag.get('cliente_nome') or 'Cliente'} • {ag.get('veiculo') or ''} — toque abaixo para avisar no WhatsApp:",
                    "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_reag_wa),
                    "rotulo": "💬 Avisar Reagendamento no WhatsApp",
                }
                if err_g:
                    st.session_state.aviso_alerta = f"Reagendado no app, mas aviso no Google Agenda: {err_g}"
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao reagendar: {e}")

    else:
        st.caption("Marca o atendimento em vermelho e libera o horário na agenda.")
        motivo_frust = st.text_area("📝 Observação", value=obs_txt, height=72, key=f"m_frust_obs_{nonce}")
        conf_id_frust = f"m_frust_ag_{ag['id']}_{nonce}"
        render_html('<span class="marker-red marker-hidden"></span>')
        st.button(
            "❌ Marcar como Frustrada",
            key=f"m_frust_btn_{nonce}",
            on_click=_cb_set_state,
            args=("confirmacao_pendente", conf_id_frust),
            use_container_width=True,
        )

        if render_caixa_confirmacao(
            conf_id_frust,
            "⚠️ Marcar este atendimento como Frustrada?",
            "O horário será liberado na agenda e removido do Google Agenda.",
            rotulo_sim="❌ Sim, marcar frustrada",
            cor_sim="red",
        ):
            obs_f = motivo_frust.strip() or "Atendimento frustrado — aguardando reagendamento"
            try:
                gcal_excluir_evento(ag.get("google_event_id"))
                supabase.table("agendamentos").update(
                    {"status": "Frustrada", "observacao": obs_f, "google_event_id": None}
                ).eq("id", ag["id"]).execute()
                limpar_cache_agendamentos()
                st.session_state.form_ag_ver += 1
                st.session_state.aviso_sucesso = "Atendimento marcado como Frustrada e horário liberado."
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
                    "subtitulo": f"{ag.get('cliente_nome') or 'Cliente'} • {ag.get('veiculo') or ''} — toque abaixo para avisar no WhatsApp:",
                    "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_frust_wa),
                    "rotulo": "💬 Avisar Cancelamento no WhatsApp",
                }
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao marcar como frustrada: {e}")


def _cb_gerar_pdf_ind(os_item: dict):
    st.session_state.pdfs_prontos[os_item["id"]] = gerar_pdf_individual(os_item, carregar_foto_os(os_item["id"]))


@st.dialog("📋 Detalhes da Ordem de Serviço")
def modal_detalhes_os(
    vistoria: dict,
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    ponto_base: str,
    nonce: int,
):
    os_id = vistoria["id"]
    st.markdown(f"**OS #{os_id} — {vistoria.get('veiculo', '')} ({vistoria.get('placa', '')})**")

    chave_foto = f"os_foto_{os_id}"
    cid_v = (vistoria.get("rastreador_codigo_id") or "").strip()
    imei_v = (vistoria.get("rastreador_imei") or "").strip()
    ident_v = fmt_identificacao_rastreador(cid_v, imei_v) if (cid_v or imei_v) else ""

    # Visão simplificada do prestador: apenas dados operacionais e foto (sem valores nem financeiro)
    if eh_modo_prestador():
        st.write(f"**Empresa:** {vistoria.get('empresa_nome') or '-'}")
        st.write(f"**Serviço:** {vistoria.get('tipo_vistoria') or '-'}")
        st.write(f"**Data:** {fmt_data_br(vistoria.get('data_vistoria'))}")
        if ident_v:
            st.write(f"**📡 Rastreador:** {ident_v}")
        if vistoria.get("cliente_nome"):
            st.write(f"**Cliente:** {vistoria.get('cliente_nome')}")
        if vistoria.get("endereco"):
            st.write(f"**Endereço:** {vistoria.get('endereco')}")

        st.markdown("---")
        if chave_foto in st.session_state.fotos_abertas:
            foto_b64 = carregar_foto_os(os_id)
            if foto_b64:
                st.image(base64_para_bytes(foto_b64), width=260)
            else:
                st.caption("Sem foto anexada.")
        else:
            st.button(
                "📷 Ver foto anexada",
                key=f"m_ver_foto_p_{os_id}_{nonce}",
                type="primary",
                on_click=_cb_add_set,
                args=("fotos_abertas", chave_foto),
                use_container_width=True,
            )
        return

    if ident_v:
        st.info(f"📡 **Rastreador vinculado:** {ident_v}")

    p_col1, p_col2 = st.columns(2)
    with p_col1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        if chave_foto in st.session_state.fotos_abertas:
            foto_b64 = carregar_foto_os(os_id)
            if foto_b64:
                st.image(base64_para_bytes(foto_b64), width=200)
            else:
                st.caption("Sem foto anexada.")
        else:
            st.button(
                "📷 Ver foto",
                key=f"m_ver_foto_{os_id}_{nonce}",
                on_click=_cb_add_set,
                args=("fotos_abertas", chave_foto),
                use_container_width=True,
            )
    with p_col2:
        if PDF_DISPONIVEL:
            if os_id in st.session_state.pdfs_prontos:
                st.download_button(
                    "⬇️ Baixar PDF",
                    data=st.session_state.pdfs_prontos[os_id],
                    file_name=f"OS_{os_id}_{vistoria.get('placa', '')}.pdf",
                    mime="application/pdf",
                    key=f"m_dl_pdf_{os_id}_{nonce}",
                    type="primary",
                    use_container_width=True,
                )
            else:
                st.button(
                    "📄 Gerar PDF",
                    key=f"m_gen_pdf_{os_id}_{nonce}",
                    type="primary",
                    on_click=_cb_gerar_pdf_ind,
                    args=(vistoria,),
                    use_container_width=True,
                )

    if vistoria.get("agendamento_id"):
        conf_reabrir = f"m_reabrir_{os_id}_{nonce}"
        render_html('<span class="marker-red marker-hidden"></span>')
        st.button(
            "↩️ Encerrou sem querer? Reabrir na Agenda",
            key=f"m_btn_reabrir_{os_id}_{nonce}",
            on_click=_cb_set_state,
            args=("confirmacao_pendente", conf_reabrir),
            use_container_width=True,
        )
        msg_reabrir_extra = " O rastreador vinculado voltará ao estoque." if ident_v else ""
        if render_caixa_confirmacao(
            conf_reabrir,
            f"⚠️ Reabrir OS #{os_id} na Agenda?",
            f"A OS concluída será desfeita e o atendimento voltará como 'Agendada'.{msg_reabrir_extra}",
            rotulo_sim="↩️ Sim, reabrir na Agenda",
            cor_sim="red",
        ):
            try:
                ag_res = (
                    supabase.table("agendamentos")
                    .select("*")
                    .eq("id", vistoria["agendamento_id"])
                    .limit(1)
                    .execute()
                )
                supabase.table("agendamentos").update({"status": "Agendada"}).eq("id", vistoria["agendamento_id"]).execute()
                if ag_res.data and ag_res.data[0].get("google_event_id"):
                    gcal_atualizar_evento(
                        ag_res.data[0]["google_event_id"],
                        ag_res.data[0],
                        mapa_empresas=mapa_empresas,
                        concluida=False,
                    )
                estornar_rastreador_os(os_id, cid_v, imei_v)
                supabase.table("vistorias").delete().eq("id", os_id).execute()
                limpar_cache_agendamentos()
                limpar_cache_vistorias()
                st.session_state.aviso_sucesso = f"OS #{os_id} desfeita! O atendimento voltou para a Agenda."
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao reabrir atendimento: {e}")

    st.markdown("---")
    emp_atual = vistoria.get("empresa_nome") or ""
    opcoes_emp = sorted({e for e in (nomes_empresas + [emp_atual]) if e})
    cat_emp = (mapa_empresas.get(emp_atual, {})).get("categoria_servico") or "Vistoria"
    opcoes_serv = opcoes_por_categoria(cat_emp)

    prest_atual = (vistoria.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    opcoes_prest = list(nomes_prestadores)
    if prest_atual and prest_atual not in opcoes_prest:
        opcoes_prest.append(prest_atual)

    e_col1, e_col2 = st.columns(2)
    with e_col1:
        if opcoes_emp:
            e_emp = st.selectbox("Empresa", opcoes_emp, index=opcoes_emp.index(emp_atual) if emp_atual in opcoes_emp else 0, key=f"m_edos_emp_{os_id}_{nonce}")
        else:
            e_emp = st.text_input("Empresa", value=emp_atual, key=f"m_edos_empt_{os_id}_{nonce}")
    with e_col2:
        e_prest = st.selectbox("👷 Prestador", opcoes_prest, index=opcoes_prest.index(prest_atual) if prest_atual in opcoes_prest else 0, key=f"m_edos_prest_{os_id}_{nonce}")

    c1, c2 = st.columns(2)
    with c1:
        e_cli = st.text_input("Cliente / Segurado", value=vistoria.get("cliente_nome") or "", key=f"m_edos_cli_{os_id}_{nonce}")
    with c2:
        e_veic = st.text_input("Veículo", value=vistoria.get("veiculo") or "", key=f"m_edos_veic_{os_id}_{nonce}")

    e_end = render_campo_endereco_com_busca(
        chave_uid=f"edos_{os_id}_{nonce}",
        valor_inicial=vistoria.get("endereco") or "",
        rotulo="Endereço",
        ponto_base=ponto_base,
    )

    c3, c4 = st.columns(2)
    with c3:
        e_placa = st.text_input("Placa", value=vistoria.get("placa") or "", key=f"m_edos_placa_{os_id}_{nonce}")
    with c4:
        e_data = st.date_input("Data", value=parse_data(vistoria.get("data_vistoria")), format="DD/MM/YYYY", key=f"m_edos_data_{os_id}_{nonce}")

    c5, c6, c7 = st.columns(3)
    with c5:
        e_valor = st.number_input("💰 Valor OS (R$)", min_value=0.0, value=float(vistoria.get("valor") or 0.0), step=1.0, format="%.2f", key=f"m_edos_val_{os_id}_{nonce}")
    with c6:
        todas_op_serv = opcoes_serv + [o for o in (TIPOS_AMBOS_EXTRAS + TIPOS_VISTORIA_OPCOES + TIPOS_RASTREAMENTO_OPCOES) if o not in opcoes_serv]
        serv_atual = extrair_servico_os(vistoria.get("tipo_vistoria"), cat_emp)
        e_serv = st.selectbox("Serviço", todas_op_serv, index=todas_op_serv.index(serv_atual) if serv_atual in todas_op_serv else 0, key=f"m_edos_serv_{os_id}_{nonce}")
    with c7:
        statuses = ["Pendente", "Recebido", "Sem Cobrança"]
        s_atual = vistoria.get("status_pagamento") or "Pendente"
        e_status = st.selectbox("Status OS", statuses, index=statuses.index(s_atual) if s_atual in statuses else 0, key=f"m_edos_st_{os_id}_{nonce}")

    e_eh_ext = e_prest.strip().lower() != PRESTADOR_PADRAO.lower()
    if e_eh_ext:
        ed_rep_key = f"m_edos_rep_{os_id}_{nonce}"
        ed_rep_combo = f"m_edos_repc_{os_id}_{nonce}"
        ed_combo_now = f"{e_emp}|{e_serv}|{e_prest}"
        if st.session_state.get(ed_rep_combo) != ed_combo_now:
            if e_prest == prest_atual and e_emp == emp_atual and e_serv == serv_atual:
                sug_ed_rep = obter_repasse_os(vistoria, obter_prestador_por_nome(e_prest))
            else:
                sug_ed_rep = sugerir_repasse_servico(
                    e_emp,
                    (mapa_empresas.get(e_emp, {})).get("categoria_servico") or "Vistoria",
                    e_serv,
                    obter_prestador_por_nome(e_prest),
                    valor_os=float(e_valor),
                )
            st.session_state[ed_rep_key] = float(sug_ed_rep)
            st.session_state[ed_rep_combo] = ed_combo_now

        cr1, cr2 = st.columns(2)
        with cr1:
            e_repasse = st.number_input("💸 Repasse Prestador (R$)", min_value=0.0, step=0.5, format="%.2f", key=ed_rep_key)
        with cr2:
            op_st_rep = ["Pendente", "Pago"]
            st_rep_ini = "Pago" if str(vistoria.get("status_repasse") or "") == "Pago" else "Pendente"
            e_st_rep = st.selectbox("Acerto Repasse", op_st_rep, index=op_st_rep.index(st_rep_ini), key=f"m_edos_strep_{os_id}_{nonce}")
    else:
        e_repasse = 0.0
        e_st_rep = "Sem Repasse"

    conf_del_os = f"m_del_os_{os_id}_{nonce}"
    b1, b2 = st.columns([2.2, 1.0])
    with b1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        if st.button("💾 Salvar Correção", key=f"m_edos_save_{os_id}_{nonce}", type="primary", use_container_width=True):
            if not e_emp.strip() or not e_veic.strip() or not e_placa.strip():
                st.warning("Preencha Empresa, Veículo e Placa.")
            else:
                nova_data_rec = vistoria.get("data_recebimento")
                if e_status == "Recebido" and not nova_data_rec:
                    nova_data_rec = hoje_br().isoformat()
                elif e_status != "Recebido":
                    nova_data_rec = None

                rep_grav = float(e_repasse) if e_eh_ext else 0.0
                if (not e_eh_ext) or rep_grav <= 0:
                    st_rep_grav = "Sem Repasse"
                    dt_rep_grav = None
                elif e_st_rep == "Pago":
                    st_rep_grav = "Pago"
                    dt_rep_grav = vistoria.get("data_pagamento_repasse") or hoje_br().isoformat()
                else:
                    st_rep_grav = "Pendente"
                    dt_rep_grav = None

                try:
                    supabase.table("vistorias").update(
                        {
                            "empresa_nome": e_emp.strip(),
                            "prestador_nome": e_prest,
                            "cliente_nome": e_cli.strip(),
                            "endereco": e_end,
                            "veiculo": e_veic.strip(),
                            "placa": e_placa.strip().upper(),
                            "data_vistoria": e_data.isoformat(),
                            "valor": 0.0 if e_status == "Sem Cobrança" else float(e_valor),
                            "valor_repasse": rep_grav,
                            "status_repasse": st_rep_grav,
                            "data_pagamento_repasse": dt_rep_grav,
                            "tipo_vistoria": e_serv,
                            "status_pagamento": e_status,
                            "data_recebimento": nova_data_rec,
                        }
                    ).eq("id", os_id).execute()
                    if vistoria.get("agendamento_id") and e_prest != prest_atual:
                        try:
                            supabase.table("agendamentos").update(
                                {"prestador_nome": e_prest, "valor_repasse_previsto": rep_grav}
                            ).eq("id", vistoria["agendamento_id"]).execute()
                            limpar_cache_agendamentos()
                        except Exception:
                            pass
                    limpar_cache_vistorias()
                    st.session_state.pdfs_prontos.pop(os_id, None)
                    st.session_state.fin_edit_ver += 1
                    st.session_state.aviso_sucesso = f"OS #{os_id} atualizada com sucesso!"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao atualizar OS: {e}")
    with b2:
        render_html('<span class="marker-red marker-hidden"></span>')
        st.button(
            "🗑️ Excluir",
            key=f"m_edos_del_{os_id}_{nonce}",
            on_click=_cb_set_state,
            args=("confirmacao_pendente", conf_del_os),
            use_container_width=True,
        )

    if render_caixa_confirmacao(
        conf_del_os,
        f"⚠️ Excluir OS #{os_id}?",
        f"{vistoria.get('veiculo', '')} ({vistoria.get('placa', '')}) será apagada do Histórico e do Financeiro.",
        rotulo_sim="🗑️ Sim, excluir OS",
        cor_sim="red",
    ):
        try:
            estornar_rastreador_os(os_id, cid_v, imei_v)
            supabase.table("vistorias").delete().eq("id", os_id).execute()
            limpar_cache_vistorias()
            st.session_state.pdfs_prontos.pop(os_id, None)
            st.session_state.fin_edit_ver += 1
            st.session_state.aviso_sucesso = f"OS #{os_id} excluída com sucesso!"
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao excluir OS: {e}")


# =========================================================
# CARD DE AGENDAMENTO (COM BOTÃO "🚗 A CAMINHO" E TRANSFERÊNCIA)
# =========================================================
def render_card_agendamento(
    ag: dict,
    mapa_empresas: dict,
    nomes_empresas: list,
    prestadores: list,
    feriados: list,
    prefixo: str,
    ponto_base: str = "",
    dist_info: dict = None,
    eh_mais_proximo: bool = False,
    mostrar_data: bool = False,
):
    modo_prest = eh_modo_prestador()
    nomes_prestadores = listar_nomes_prestadores(prestadores)

    emp_nome = ag.get("empresa_nome", "")
    emp_info = mapa_empresas.get(emp_nome, {})
    categoria_emp = emp_info.get("categoria_servico") or (
        "Rastreamento" if "ad rastreamento" in emp_nome.lower() else "Vistoria"
    )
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
    prest_ag = (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    eh_transferida = prest_ag.lower() != PRESTADOR_PADRAO.lower()
    val_prev_ag = float(ag.get("valor_previsto") or 0.0)
    val_rep_ag = float(ag.get("valor_repasse_previsto") or 0.0) if eh_transferida else 0.0
    obs_txt = (ag.get("observacao") or "").strip()
    reagendada = (not concluida) and (not frustrada) and ("reagendado de" in obs_txt.lower())

    card_uid = f"{prefixo}_{ag['id']}"
    nome_cli = (ag.get("cliente_nome") or "").strip()
    saudacao = f"Olá {nome_cli}, tudo bem?" if nome_cli else "Olá, tudo bem?"
    desc_servico = descrever_servico_whatsapp(categoria_emp, tipo_serv_ag)

    caminho_html = ""
    if concluida and (not modo_prest) and eh_servico_vistoria(ag, mapa_empresas):
        msg_wa = mensagem_oferta_rastreador(nome_cli, ag.get("veiculo", ""), ag.get("placa", ""), ag.get("data_agendamento", ""))
        wa_url = link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_wa)
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">💬 Oferta Rastreador (R$ 40)</a>'
    elif pre_agendada and (not modo_prest):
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
    elif frustrada and (not modo_prest):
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
    elif reagendada and (not atrasada) and (not modo_prest):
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
        wa_html = f'<a class="wa-btn-wide" href="{wa_url}" target="_blank">🔄 Reagend.</a>'
    elif not concluida:
        placa_msg = f" (Placa {ag.get('placa', '')})" if (ag.get("placa") or "").strip() else ""
        if alerta_vermelho and (not modo_prest):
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
    else:
        wa_html = ""

    # Botão rápido "🚗 A caminho" (disponível para ADM e Prestador em atendimentos ativos)
    if (not concluida) and (not frustrada) and (not pre_agendada):
        msg_cam = mensagem_a_caminho_whatsapp(
            nome_cli,
            categoria_emp,
            tipo_serv_ag,
            ag.get("veiculo", ""),
            ag.get("placa", ""),
        )
        cam_url = link_whatsapp(ag.get("cliente_whatsapp", ""), msg_cam)
        if cam_url:
            caminho_html = f'<a class="caminho-btn-wide" href="{cam_url}" target="_blank">🚗 A caminho</a>'

    maps_url = link_rota_maps(endereco_cli)
    maps_html = f'<a class="maps-btn-wide" href="{maps_url}" target="_blank">🗺️ Rota</a>' if (maps_url and not concluida) else ""

    status_badge = ""
    if concluida:
        status_badge = '<span class="cv-badge-green">✅ Concluída</span>'
    elif frustrada:
        status_badge = '<span class="cv-badge-danger">❌ Frustrada</span>'
    elif pre_agendada:
        status_badge = '<span class="cv-badge-amber">⏳ Pré-agendado</span>'
        if atrasada:
            status_badge += ' <span class="cv-badge-danger">⚠️ Atrasada</span>'
    elif atrasada:
        status_badge = '<span class="cv-badge-danger">⚠️ Atrasada</span>'
    elif reagendada:
        status_badge = '<span class="cv-badge-amber">🔄 Reagendado</span>'

    serv_badge_html = ""
    if eh_servico_combinado(tipo_serv_ag):
        serv_badge_html = f'<span class="cv-badge-combo">🔧 {esc(tipo_serv_ag)}</span>'
    elif tipo_serv_ag and modo_prest:
        serv_badge_html = f'<span class="cv-badge-amber">🔧 {esc(tipo_serv_ag)}</span>'

    origem_badge = ""
    if not modo_prest:
        if ag.get("origem") == "Site":
            origem_badge = '<span class="cv-badge-site">🌐 Site</span>'
        elif ag.get("origem") == "Google Agenda":
            origem_badge = '<span class="cv-badge-amber">📆 Google</span>'

    prest_badge = ""
    if not modo_prest:
        if eh_transferida:
            prest_badge = f'<span class="cv-badge-transf">✓ Transferida • {esc(prest_ag)}</span>'
        elif prest_ag:
            prest_badge = f'<span class="cv-badge-prest">👷 {esc(prest_ag)}</span>'

    dist_badge_html = ""
    if dist_info and not concluida:
        aprox = "~" if dist_info.get("estimada") else ""
        pill_cls = "cv-dist-pill-closest" if eh_mais_proximo else "cv-dist-pill"
        star_txt = "⭐ Mais próximo • " if eh_mais_proximo else ""
        dist_badge_html = f'<span class="{pill_cls}">{star_txt}{aprox}{fmt_km(dist_info["km"])} • ~{fmt_tempo(dist_info["minutos"])}</span>'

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
    if tipo_serv_ag and (not serv_badge_html):
        partes_info.append(f"🔧 {esc(tipo_serv_ag)}")
    if (not modo_prest) and val_prev_ag > 0:
        partes_info.append(f"💰 {esc(fmt_moeda(val_prev_ag))}")
    if (not modo_prest) and val_rep_ag > 0:
        partes_info.append(f"💸 Repasse {esc(fmt_moeda(val_rep_ag))}")
    if ag.get("cliente_whatsapp"):
        partes_info.append(f"📞 {esc(ag.get('cliente_whatsapp'))}")
    linha_info = " • ".join(partes_info)

    end_html = f'<div class="{sub_cls}">📍 {esc(endereco_cli)}</div>' if endereco_cli else ""
    obs_html = f'<div class="{sub_cls}">📝 <strong>Obs.:</strong> {esc(obs_txt)}</div>' if obs_txt else ""
    links_row_html = (
        f'<div class="cv-card-links-row">{wa_html}{caminho_html}{maps_html}</div>'
        if (wa_html or caminho_html or maps_html)
        else ""
    )

    render_html(
        f"""
        <div class="{card_cls}">
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px;">
                <span style="font-size:1.0rem;font-weight:800;">{topo_tempo}</span>
                {status_badge}
                {emp_badge_html}
                {serv_badge_html}
                {prest_badge}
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
        if modo_prest:
            render_html('<span class="marker-hero-cta marker-hidden"></span>')
            if st.button("✅ Finalizar OS", key=f"{card_uid}_iniciar_prest", use_container_width=True):
                modal_finalizar_os(
                    mapa_empresas,
                    nomes_empresas,
                    nomes_prestadores,
                    ponto_base=ponto_base,
                    nonce=proximo_nonce(),
                    ag=ag,
                )
        elif pre_agendada:
            conf_id_pre = f"conf_pre_{card_uid}"
            c_p1, c_p2 = st.columns([2.1, 1.1])
            with c_p1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                render_html('<span class="marker-green marker-hidden"></span>')
                if st.button("✅ Confirmar Contrato", key=f"{card_uid}_conf_pre", use_container_width=True):
                    st.session_state.confirmacao_pendente = conf_id_pre
                    st.rerun()
            with c_p2:
                if st.button("⚙️ Editar", key=f"{card_uid}_edit_pre", use_container_width=True):
                    modal_editar_agendamento(
                        ag,
                        mapa_empresas,
                        nomes_empresas,
                        nomes_prestadores,
                        feriados,
                        ponto_base,
                        modo_inicial="Corrigir",
                        nonce=proximo_nonce(),
                    )

            if render_caixa_confirmacao(
                conf_id_pre,
                "⚠️ Confirmar contrato e efetivar este agendamento?",
                f"{nome_cli or 'Cliente'} • {veic_txt} em {fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}.",
                rotulo_sim="✅ Sim, confirmar",
                cor_sim="green",
            ):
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
                        f"{fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}."
                    )
                    msg_conf_wa = (
                        f"{saudacao} Contrato confirmado com sucesso! Sua instalação do veículo {veic_txt}"
                        f"{f' (Placa {placa_txt})' if placa_txt else ''} está confirmada para o dia "
                        f"{fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}."
                    )
                    st.session_state.aviso_wa_acao = {
                        "tipo": "reagendamento",
                        "titulo": f"✅ Instalação confirmada para {fmt_data_br(ag.get('data_agendamento'))} às {ag.get('hora_agendamento', '')}",
                        "subtitulo": f"{nome_cli or 'Cliente'} • {veic_txt} — toque abaixo para enviar no WhatsApp:",
                        "url": link_whatsapp_com_fallback(ag.get("cliente_whatsapp", ""), msg_conf_wa),
                        "rotulo": "💬 Enviar Confirmação no WhatsApp",
                    }
                    if err_g:
                        st.session_state.aviso_alerta = f"Confirmado no app, mas aviso no Google Agenda: {err_g}"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao confirmar contrato: {e}")
        else:
            b1, b2 = st.columns([2.0, 1.3])
            with b1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                if st.button("✅ Finalizar OS", key=f"{card_uid}_iniciar", type="primary", use_container_width=True):
                    modal_finalizar_os(
                        mapa_empresas,
                        nomes_empresas,
                        nomes_prestadores,
                        ponto_base=ponto_base,
                        nonce=proximo_nonce(),
                        ag=ag,
                    )
            with b2:
                lbl_ed = "🔄 Reagendar" if alerta_vermelho else "⚙️ Editar"
                if st.button(lbl_ed, key=f"{card_uid}_edit", use_container_width=True):
                    modal_editar_agendamento(
                        ag,
                        mapa_empresas,
                        nomes_empresas,
                        nomes_prestadores,
                        feriados,
                        ponto_base,
                        modo_inicial="Reagendar" if alerta_vermelho else "Corrigir",
                        nonce=proximo_nonce(),
                    )

            if not frustrada:
                if eh_transferida:
                    render_html('<span class="marker-drawer marker-hidden"></span>')
                    if st.button("⇄ Trocar Prestador / Repasse", key=f"{card_uid}_transf", use_container_width=True):
                        modal_transferir_prestador(ag, prestadores, mapa_empresas, nonce=proximo_nonce())
                else:
                    render_html('<span class="marker-hero-cta marker-hidden"></span>')
                    if st.button("⇄ Transferir para Prestador", key=f"{card_uid}_transf", use_container_width=True):
                        modal_transferir_prestador(ag, prestadores, mapa_empresas, nonce=proximo_nonce())

    render_html('<div class="cv-card-sep"></div>')

# ===== FIM DA PARTE 3 DE 5 — COLE A PARTE 4 LOGO ABAIXO =====
# =========================================================
# BOTÃO BOLINHA CLARO / ESCURO E TELA 1: LOGIN UNIFICADO
# =========================================================
def botao_alternar_tema(key_suffix: str = "topo"):
    eh_escuro = st.session_state.tema == "escuro"
    dica = "Modo Escuro (toque para mudar para Claro)" if eh_escuro else "Modo Claro (toque para mudar para Escuro)"
    render_html('<span class="marker-theme-dot marker-hidden"></span>')
    if st.button("\u00A0", key=f"toggle_tema_{key_suffix}", help=dica):
        st.session_state.tema = "claro" if eh_escuro else "escuro"
        st.rerun()


def _autenticar_prestador(usuario_dig: str, senha_dig: str):
    u_alvo = str(usuario_dig or "").strip().lower()
    if not u_alvo or not senha_dig:
        return None, "Usuário ou senha inválidos."
    try:
        rows = (
            supabase.table("vistorias_prestadores")
            .select("id, nome, usuario, senha_hash, ativo")
            .execute()
            .data
            or []
        )
    except Exception as e:
        return None, f"Erro ao consultar acesso do prestador: {e}"

    for r in rows:
        u_db = str(r.get("usuario") or "").strip().lower()
        if u_db and u_db == u_alvo:
            if r.get("ativo") is False:
                return None, "Este acesso de prestador está desativado. Fale com o administrador."
            if verificar_senha(senha_dig, r.get("senha_hash") or ""):
                return r, None
            return None, "Usuário ou senha inválidos. Verifique e tente novamente."
    return None, "Usuário ou senha inválidos. Verifique e tente novamente."


@st.cache_data(show_spinner=False)
def _carregar_logo_ad_login() -> str:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    for nome_arq in ("logo_ad.png", "logo_ad.webp", "logo_ad.jpg", "logo_ad.jpeg"):
        caminho = os.path.join(base_dir, nome_arq)
        if os.path.exists(caminho):
            try:
                with open(caminho, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode("utf-8")
                mime = (
                    "image/png"
                    if nome_arq.endswith(".png")
                    else ("image/webp" if nome_arq.endswith(".webp") else "image/jpeg")
                )
                return f"data:{mime};base64,{b64}"
            except Exception:
                return ""
    return ""


def tela_login():
    t1, t2 = st.columns([5, 0.7])
    with t1:
        render_html('<span class="cv-login-top-marker marker-hidden"></span>')
    with t2:
        botao_alternar_tema("login")

    logo_src = _carregar_logo_ad_login()
    if logo_src:
        icone_html = (
            f'<div style="margin-bottom:6px;">'
            f'<img src="{logo_src}" alt="AD Rastreamento Veicular" '
            f'style="width:132px;max-width:55%;height:auto;display:inline-block;'
            f'filter:drop-shadow(0 6px 14px rgba(72, 12, 114, 0.28));" />'
            f'</div>'
        )
    else:
        icone_html = '<div class="login-icon">🚗</div>'

    render_html(
        f"""
        <div class="login-box">
            {icone_html}
            <h1 class="login-title" style="font-size:1.45rem;margin:4px 0 2px 0;">AD Rastreamento Veicular</h1>
            <div style="font-size:0.95rem;font-weight:700;color:var(--muted);margin-bottom:8px;">Controle de Vistorias</div>
            <div class="login-sub-title">Acesso / Login</div>
            <div class="login-sub">Entre com seu usuário de Administrador ou Prestador</div>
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
                u_limpo = usuario.strip()
                s_limpa = senha.strip()
                if u_limpo.lower() == LOGIN_USUARIO.lower() and s_limpa == LOGIN_SENHA:
                    st.session_state.autenticado = True
                    st.session_state.perfil_acesso = "admin"
                    st.session_state.prestador_logado_id = None
                    st.session_state.prestador_logado_nome = PRESTADOR_PADRAO
                    st.session_state.manter_conectado = lembrar
                    st.session_state.ultimo_acesso = int(time_mod.time())
                    st.session_state.pagina = "Agenda"
                    if lembrar:
                        _definir_token_url(_criar_token_sessao("admin", None))
                    else:
                        _limpar_token_url()
                    st.rerun()
                else:
                    prest_ok, erro_p = _autenticar_prestador(u_limpo, s_limpa)
                    if prest_ok:
                        st.session_state.autenticado = True
                        st.session_state.perfil_acesso = "prestador"
                        st.session_state.prestador_logado_id = prest_ok["id"]
                        st.session_state.prestador_logado_nome = (prest_ok.get("nome") or "").strip()
                        st.session_state.manter_conectado = lembrar
                        st.session_state.ultimo_acesso = int(time_mod.time())
                        st.session_state.pagina = "Agenda"
                        st.session_state.cal_filtro_emp = None
                        if lembrar:
                            _definir_token_url(_criar_token_sessao("prestador", prest_ok["id"]))
                        else:
                            _limpar_token_url()
                        st.rerun()
                    else:
                        st.error(erro_p)

        render_html("<p style='text-align:center;color:var(--muted);font-size:0.8rem;margin-top:16px;'>Vistorias Pro • AD Rastreamento Veicular</p>")

# =========================================================
# MONITORAMENTO DE MEMÓRIA (SUPABASE) + BACKUP E LIMPEZA (ADM)
# =========================================================
LIMITE_ALERTA_MEMORIA_PCT = 90.0


@st.cache_data(ttl=600, show_spinner=False)
def carregar_uso_armazenamento():
    try:
        res = supabase.rpc("consultar_uso_armazenamento_vistorias").execute()
        dados = res.data[0] if isinstance(res.data, list) and res.data else res.data
        return dados if isinstance(dados, dict) else None
    except Exception:
        return None


def limpar_cache_armazenamento():
    carregar_uso_armazenamento.clear()


def _marcar_backup_baixado(chave_pacote: str):
    st.session_state["backup_baixado_chave"] = chave_pacote


def render_alerta_armazenamento_90():
    if eh_modo_prestador():
        return
    uso = carregar_uso_armazenamento()
    if not uso:
        return
    pct = float(uso.get("percentual") or 0.0)
    if pct < LIMITE_ALERTA_MEMORIA_PCT:
        return

    db_mb = float(uso.get("db_mb") or 0.0)
    lim_mb = float(uso.get("limite_mb") or 500.0)
    fotos_mb = float(uso.get("fotos_mb") or 0.0)
    qtd_fotos = int(uso.get("os_com_foto") or 0)

    render_html(
        f"""
        <div class="cv-card-late">
            <div class="cv-card-late-title">🚨 Memória do Banco em {pct:.1f}% ({db_mb:.1f} MB de {lim_mb:.0f} MB)</div>
            <div class="cv-card-late-sub">
                O armazenamento gratuito está quase cheio ({qtd_fotos} OS com foto usando {fotos_mb:.1f} MB).
                Faça o backup (PDF geral + fotos) e limpe as fotos antigas para evitar travamentos.
            </div>
        </div>
        """
    )
    if st.session_state.pagina != "Perfil":
        render_html('<span class="marker-red marker-hidden"></span>')
        if st.button("📦 Ir para Backup e Limpeza de Memória", key="btn_alerta_mem_perfil", use_container_width=True):
            st.session_state.pagina = "Perfil"
            fechar_paineis_abertos()
            st.rerun()


def gerar_pacote_backup_vistorias(periodo_label: str, data_corte: date = None):
    q_os = supabase.table("vistorias").select(COLUNAS_VISTORIA_LEVE)
    if data_corte is not None:
        q_os = q_os.lte("data_vistoria", data_corte.isoformat())
    os_lista = q_os.order("data_vistoria", desc=True).order("id", desc=True).execute().data or []

    q_fotos = (
        supabase.table("vistorias")
        .select("id, placa, data_vistoria")
        .not_.is_("foto_base64", "null")
        .neq("foto_base64", "")
    )
    if data_corte is not None:
        q_fotos = q_fotos.lte("data_vistoria", data_corte.isoformat())
    fotos_meta = q_fotos.order("id").execute().data or []
    ids_fotos = [item["id"] for item in fotos_meta]

    pdf_bytes = None
    if PDF_DISPONIVEL and os_lista:
        pdf_bytes = gerar_pdf_lote(os_lista, f"Backup Geral ({periodo_label})", "Todas")

    zip_buf = io.BytesIO()
    fotos_salvas = 0
    tag_hoje = hoje_br().strftime("%Y-%m-%d")

    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if pdf_bytes:
            zf.writestr(f"Relatorio_Geral_Vistorias_{tag_hoje}.pdf", pdf_bytes)

        for i in range(0, len(ids_fotos), 25):
            lote_ids = ids_fotos[i : i + 25]
            rows = (
                supabase.table("vistorias")
                .select("id, placa, data_vistoria, foto_base64")
                .in_("id", lote_ids)
                .execute()
                .data
                or []
            )
            for r in rows:
                b64 = (r.get("foto_base64") or "").strip()
                if not b64:
                    continue
                try:
                    placa_limpa = re.sub(r"[^A-Z0-9]", "", str(r.get("placa") or "SEMPLACA").upper()) or "SEMPLACA"
                    dt_limpa = str(r.get("data_vistoria") or "semdata")[:10]
                    zf.writestr(f"fotos/OS_{r['id']}_{placa_limpa}_{dt_limpa}.jpg", base64_para_bytes(b64))
                    fotos_salvas += 1
                except Exception:
                    pass

    return {
        "chave": f"{periodo_label}|{len(os_lista)}|{fotos_salvas}|{int(time_mod.time())}",
        "periodo": periodo_label,
        "qtd_os": len(os_lista),
        "qtd_fotos": fotos_salvas,
        "ids_fotos": ids_fotos,
        "pdf_bytes": pdf_bytes,
        "zip_bytes": zip_buf.getvalue(),
        "tag_data": tag_hoje,
    }


def render_painel_armazenamento():
    render_html('<div class="cv-card-sep"></div>')
    render_html('<div class="cv-day-summary-slim">💾 Memória do Banco de Dados & Backup (Vistorias)</div>')

    uso = carregar_uso_armazenamento()
    if not uso:
        st.info("Medidor de memória ainda não encontrado no Supabase.")
        return

    db_mb = float(uso.get("db_mb") or 0.0)
    lim_mb = float(uso.get("limite_mb") or 500.0)
    pct = float(uso.get("percentual") or 0.0)
    vistorias_mb = float(uso.get("vistorias_mb") or 0.0)
    fotos_mb = float(uso.get("fotos_mb") or 0.0)
    total_os = int(uso.get("total_os") or 0)
    os_com_foto = int(uso.get("os_com_foto") or 0)

    if pct >= LIMITE_ALERTA_MEMORIA_PCT:
        card_cls, title_cls, sub_cls = "cv-card-late", "cv-card-late-title", "cv-card-late-sub"
        status_txt = f"🚨 Atenção: {pct:.1f}% usado (acima de 90%)"
        cor_barra = "#E11D48"
    elif pct >= 70.0:
        card_cls, title_cls, sub_cls = "cv-card-pre", "cv-card-title", "cv-card-sub"
        status_txt = f"⚠️ Uso moderado: {pct:.1f}% usado"
        cor_barra = "#F59E0B"
    else:
        card_cls, title_cls, sub_cls = "cv-card-green", "cv-card-green-title", "cv-card-green-sub"
        status_txt = f"✅ Memória saudável: {pct:.1f}% usado"
        cor_barra = "#22C55E"

    largura_barra = min(100.0, max(2.0, pct))
    render_html(
        f"""
        <div class="{card_cls}">
            <div class="{title_cls}">{status_txt}</div>
            <div class="{sub_cls}">
                Banco total: <strong>{db_mb:.2f} MB</strong> de <strong>{lim_mb:.0f} MB</strong> • Alerta automático em <strong>90%</strong><br>
                App de Vistorias: <strong>{vistorias_mb:.2f} MB</strong> ({total_os} OS • <strong>{os_com_foto}</strong> com foto ocupando <strong>{fotos_mb:.2f} MB</strong>)
            </div>
            <div style="width:100%;height:10px;background:rgba(128,128,128,0.22);border-radius:999px;margin-top:10px;overflow:hidden;">
                <div style="width:{largura_barra:.1f}%;height:100%;background:{cor_barra};border-radius:999px;"></div>
            </div>
        </div>
        """
    )

    if st.button("🔄 Atualizar medição de memória", key="btn_refresh_mem", use_container_width=True):
        limpar_cache_armazenamento()
        st.rerun()

    with st.expander("📦 Backup Geral (PDF + Fotos) e Limpeza de Memória", expanded=(pct >= LIMITE_ALERTA_MEMORIA_PCT)):
        st.caption(
            "Gere e baixe o backup antes de liberar espaço. A limpeza apaga **somente as fotos** das OS "
            "deste aplicativo de vistorias — mantém intactos todos os clientes, placas, datas, valores do Financeiro "
            "e não altera nenhum outro sistema."
        )

        opcoes_periodo = {
            "Mais de 6 meses": hoje_br() - timedelta(days=180),
            "Mais de 3 meses": hoje_br() - timedelta(days=90),
            "Mais de 1 ano": hoje_br() - timedelta(days=365),
            "Todas as OS cadastradas": None,
        }
        periodo_sel = st.selectbox(
            "Período para gerar backup e liberar fotos",
            list(opcoes_periodo.keys()),
            key="mem_periodo_sel",
        )

        if st.button("⚙️ Preparar Backup (PDF Geral + Fotos)", key="btn_gerar_backup_mem", type="primary", use_container_width=True):
            with st.spinner("Gerando PDF geral e organizando fotos das vistorias..."):
                try:
                    pacote = gerar_pacote_backup_vistorias(periodo_sel, opcoes_periodo[periodo_sel])
                    st.session_state["backup_pacote"] = pacote
                    st.session_state["backup_baixado_chave"] = None
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao preparar backup: {e}")

        pacote = st.session_state.get("backup_pacote")
        if pacote:
            if pacote["qtd_os"] == 0 and pacote["qtd_fotos"] == 0:
                st.info(f"Nenhuma OS encontrada para o período '{pacote['periodo']}'.")
            else:
                st.success(
                    f"Backup pronto ({pacote['periodo']}): **{pacote['qtd_os']} OS** no relatório geral "
                    f"e **{pacote['qtd_fotos']} foto(s)**."
                )

                c_dl1, c_dl2 = st.columns(2)
                with c_dl1:
                    st.download_button(
                        f"📦 Baixar Tudo (PDF + {pacote['qtd_fotos']} Fotos .ZIP)",
                        data=pacote["zip_bytes"],
                        file_name=f"backup_vistorias_{pacote['tag_data']}.zip",
                        mime="application/zip",
                        type="primary",
                        key=f"dl_zip_{pacote['chave']}",
                        on_click=_marcar_backup_baixado,
                        args=(pacote["chave"],),
                        use_container_width=True,
                    )
                with c_dl2:
                    if pacote.get("pdf_bytes"):
                        st.download_button(
                            "📄 Baixar Somente PDF Geral",
                            data=pacote["pdf_bytes"],
                            file_name=f"relatorio_geral_vistorias_{pacote['tag_data']}.pdf",
                            mime="application/pdf",
                            key=f"dl_pdf_{pacote['chave']}",
                            on_click=_marcar_backup_baixado,
                            args=(pacote["chave"],),
                            use_container_width=True,
                        )

                if pacote["qtd_fotos"] == 0:
                    st.info("Não há fotos anexadas nesse período para limpar.")
                elif st.session_state.get("backup_baixado_chave") != pacote["chave"]:
                    st.info("⬇️ Baixe o backup acima primeiro para destravar o botão de limpeza das fotos.")
                else:
                    st.markdown("---")
                    conf_limpar = st.checkbox(
                        f"Confirmo que já salvei o backup e quero apagar somente as {pacote['qtd_fotos']} foto(s) "
                        f"do período '{pacote['periodo']}' (mantendo todo o Histórico e Financeiro)",
                        value=False,
                        key=f"chk_limpar_{pacote['chave']}",
                    )
                    render_html('<span class="marker-red marker-hidden"></span>')
                    if st.button(
                        f"🧹 Limpar {pacote['qtd_fotos']} Foto(s) e Liberar Memória",
                        key=f"btn_exec_limpeza_{pacote['chave']}",
                        disabled=(not conf_limpar),
                        use_container_width=True,
                    ):
                        try:
                            ids_alvo = pacote["ids_fotos"]
                            for i in range(0, len(ids_alvo), 100):
                                lote = ids_alvo[i : i + 100]
                                supabase.table("vistorias").update({"foto_base64": None}).in_("id", lote).execute()
                            limpar_cache_vistorias()
                            carregar_foto_os.clear()
                            limpar_cache_armazenamento()
                            st.session_state["backup_pacote"] = None
                            st.session_state["backup_baixado_chave"] = None
                            st.session_state.fotos_abertas = set()
                            st.session_state.pdfs_prontos = {}
                            st.session_state.aviso_sucesso = (
                                f"Limpeza concluída! {len(ids_alvo)} foto(s) removidas das OS antigas. "
                                "Todo o Histórico e o Financeiro foram preservados."
                            )
                            st.rerun()
                        except Exception as e:
                            st.error(f"Erro ao limpar fotos: {e}")


# =========================================================
# MODAIS FLUTUANTES: EMPRESAS, PRESTADORES E FINANCEIRO
# =========================================================
@st.dialog("🤝 Empresa Parceira")
def modal_empresa(emp: dict, nonce: int):
    editando = emp is not None
    st.markdown(f"**{'Editar Empresa' if editando else 'Nova Empresa Parceira'}**")

    cat_ini = (emp.get("categoria_servico") if editando else "Vistoria") or "Vistoria"
    sem_fin_ini = bool(emp.get("sem_financeiro")) if editando else False

    e_nome = st.text_input("Nome da Empresa", value=(emp.get("nome") or "") if editando else "", key=f"m_emp_nome_{nonce}")
    e_cat = st.radio(
        "Serviço que a empresa presta",
        CATEGORIAS_EMPRESA,
        index=CATEGORIAS_EMPRESA.index(cat_ini) if cat_ini in CATEGORIAS_EMPRESA else 0,
        horizontal=True,
        key=f"m_emp_cat_{nonce}",
    )
    e_opcoes = opcoes_por_categoria(e_cat)
    default_tipos = (
        parse_tipos_empresa(emp.get("tipo_vistoria"), e_cat)
        if editando
        else (
            ["Instalação + Vistoria", "Instalação", "Manutenção", "Retirada", "Seguro"]
            if e_cat == "Ambos"
            else (TIPOS_RASTREAMENTO_OPCOES if e_cat == "Rastreamento" else ["Cautelar"])
        )
    )
    rotulo_tipos_emp = "Tipos de Serviço" if e_cat == "Ambos" else ("Tipo de Serviço" if e_cat == "Rastreamento" else "Tipo de Vistoria")
    e_tipos = st.multiselect(
        rotulo_tipos_emp,
        e_opcoes,
        default=default_tipos,
        key=f"m_emp_tipos_{nonce}_{e_cat}",
    )
    e_sem_fin = st.checkbox(
        "Sem controle financeiro (apenas agenda)",
        value=sem_fin_ini if (editando and e_cat == cat_ini) else False,
        key=f"m_emp_semfin_{nonce}_{e_cat}",
    )

    st.markdown("**Logo / Símbolo da Empresa**")
    logo_atual = ((emp.get("logo_base64") or "").strip()) if editando else ""
    e_remover_logo = False
    if logo_atual:
        lc1, lc2 = st.columns([0.9, 3.1])
        with lc1:
            try:
                st.image(base64_para_bytes(logo_atual), width=48)
            except Exception:
                pass
        with lc2:
            e_remover_logo = st.checkbox("Remover logo atual", value=False, key=f"m_emp_remlogo_{nonce}")

    e_logo_up = st.file_uploader(
        "Anexar ou trocar símbolo (PNG ou JPG)",
        type=["png", "jpg", "jpeg", "webp"],
        key=f"m_emp_logo_{nonce}",
    )
    if e_logo_up is not None:
        st.image(e_logo_up, width=52)

    rc1, rc2 = st.columns(2)
    with rc1:
        e_resp = st.text_input("Responsável", value=(emp.get("responsavel") or "") if editando else "", key=f"m_emp_resp_{nonce}")
    with rc2:
        e_wa = st.text_input("Celular (WhatsApp)", value=(emp.get("whatsapp") or "") if editando else "", key=f"m_emp_wa_{nonce}")

    if not e_sem_fin:
        ec1, ec2 = st.columns(2)
        with ec1:
            e_dia = st.number_input("Dia do Pagamento", 1, 31, int(emp.get("dia_pagamento") or 15) if editando else 15, key=f"m_emp_dia_{nonce}")
        with ec2:
            e_val = st.number_input("Valor Padrão (R$)", min_value=0.0, value=float(emp.get("valor_padrao") or 0.0) if editando else 0.0, step=1.0, format="%.2f", key=f"m_emp_val_{nonce}")
    else:
        e_dia, e_val = 15, 0.0

    if editando:
        conf_id_del = f"m_del_emp_{emp['id']}_{nonce}"
        b1, b2 = st.columns([2.1, 1.0])
        with b1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            clicou_salvar = st.button("💾 Salvar Alterações", key=f"m_emp_save_{nonce}", type="primary", use_container_width=True)
        with b2:
            render_html('<span class="marker-red marker-hidden"></span>')
            st.button(
                "🗑️ Excluir",
                key=f"m_emp_del_{nonce}",
                on_click=_cb_set_state,
                args=("confirmacao_pendente", conf_id_del),
                use_container_width=True,
            )

        if render_caixa_confirmacao(
            conf_id_del,
            f"⚠️ Excluir a empresa '{emp['nome']}'?",
            "Ela deixará de aparecer nos novos agendamentos (o histórico antigo permanece salvo).",
            rotulo_sim="🗑️ Sim, excluir",
            cor_sim="red",
        ):
            supabase.table("vistorias_empresas").delete().eq("id", emp["id"]).execute()
            limpar_cache_empresas()
            st.session_state.form_emp_ver += 1
            st.session_state.aviso_sucesso = f"Empresa '{emp['nome']}' removida."
            st.rerun()
    else:
        clicou_salvar = st.button("+ Salvar Empresa", key=f"m_emp_save_{nonce}", type="primary", use_container_width=True)

    if clicou_salvar:
        if not e_nome.strip():
            st.warning("Informe o nome da empresa.")
            return
        nova_logo_b64 = None if e_remover_logo else (logo_atual or None)
        if e_logo_up is not None:
            try:
                nova_logo_b64 = comprimir_logo_para_base64(e_logo_up)
            except Exception as err_l:
                st.error(f"Erro ao processar a logo: {err_l}")
                return
        payload = {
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
        try:
            if editando:
                supabase.table("vistorias_empresas").update(payload).eq("id", emp["id"]).execute()
                st.session_state.aviso_sucesso = f"Alterações de '{e_nome.strip()}' salvas!"
            else:
                supabase.table("vistorias_empresas").insert(payload).execute()
                st.session_state.aviso_sucesso = f"Empresa '{e_nome.strip()}' cadastrada com sucesso!"
            limpar_cache_empresas()
            st.session_state.form_emp_ver += 1
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao salvar empresa: {e}")


@st.dialog("👷 Prestador de Serviço")
def modal_prestador(prest: dict, nonce: int):
    editando = prest is not None and prest.get("id") is not None
    eh_adm = bool(prest and (prest.get("nome") or "").strip().lower() == PRESTADOR_PADRAO.lower())
    nome_anterior = (prest.get("nome") or "").strip() if editando else ""

    st.markdown(f"**{'Editar Prestador' if editando else 'Novo Prestador de Serviço'}**")
    if eh_adm:
        st.info(f"🛡️ **{PRESTADOR_PADRAO}** é o perfil interno padrão da equipe (sem repasse externo).")

    p_nome = st.text_input(
        "Nome do Prestador",
        value=(prest.get("nome") or "") if prest else "",
        disabled=eh_adm,
        key=f"m_pr_nome_{nonce}",
    )
    pc1, pc2 = st.columns(2)
    with pc1:
        p_wa = st.text_input("WhatsApp", value=(prest.get("whatsapp") or "") if prest else "", key=f"m_pr_wa_{nonce}")
    with pc2:
        esp_ini = (prest.get("especialidade") if prest else "Ambos") or "Ambos"
        p_esp = st.selectbox(
            "Especialidade",
            ESPECIALIDADES_PRESTADOR,
            index=ESPECIALIDADES_PRESTADOR.index(esp_ini) if esp_ini in ESPECIALIDADES_PRESTADOR else 0,
            key=f"m_pr_esp_{nonce}",
        )

    if not eh_adm:
        st.caption(
            "💡 Sugestão automática por OS: Stylus R$ 19,00 • ABG R$ 19,50 • Instalação R$ 50,00 • Manutenção/Retirada R$ 30,00 (sempre editável). "
            "O campo abaixo serve como padrão para outras empresas."
        )
        rc1, rc2 = st.columns(2)
        with rc1:
            tr_ini = (prest.get("tipo_repasse") if prest else "Fixo") or "Fixo"
            p_tipo_rep = st.selectbox(
                "Repasse Padrão (outras)",
                TIPOS_REPASSE_PRESTADOR,
                index=TIPOS_REPASSE_PRESTADOR.index(tr_ini) if tr_ini in TIPOS_REPASSE_PRESTADOR else 0,
                key=f"m_pr_trep_{nonce}",
            )
        with rc2:
            lbl_rep = "Valor Padrão (R$)" if p_tipo_rep == "Fixo" else "Percentual (%)"
            p_val_rep = st.number_input(
                lbl_rep,
                min_value=0.0,
                value=float(prest.get("valor_repasse") or 0.0) if prest else 0.0,
                step=1.0,
                format="%.2f",
                key=f"m_pr_vrep_{nonce}",
            )

        st.markdown("---")
        st.markdown("**🔑 Acesso ao App (Área do Prestador)**")
        st.caption("O técnico entra no mesmo link do aplicativo, visualizando Agenda, OS transferidas, Estoque sob sua posse e o próprio Perfil (sem Financeiro).")
        ac1, ac2 = st.columns(2)
        with ac1:
            p_usuario = st.text_input(
                "Usuário de Login",
                value=(prest.get("usuario") or "") if prest else "",
                key=f"m_pr_user_{nonce}",
            )
        with ac2:
            tem_senha_salva = bool((prest.get("senha_hash") or "").strip()) if prest else False
            lbl_senha = "Nova Senha (deixe vazio p/ manter)" if (editando and tem_senha_salva) else "Senha Inicial"
            p_senha = st.text_input(
                lbl_senha,
                type="password",
                key=f"m_pr_pass_{nonce}",
            )

        p_ativo = st.checkbox("Prestador ativo nos agendamentos e login", value=bool(prest.get("ativo", True)) if prest else True, key=f"m_pr_ativo_{nonce}")
    else:
        p_tipo_rep, p_val_rep, p_ativo = "Fixo", 0.0, True
        p_usuario, p_senha = "", ""

    if editando and not eh_adm:
        conf_id_del = f"m_del_prest_{prest['id']}_{nonce}"
        b1, b2 = st.columns([2.1, 1.0])
        with b1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            clicou_salvar = st.button("💾 Salvar Prestador", key=f"m_pr_save_{nonce}", type="primary", use_container_width=True)
        with b2:
            render_html('<span class="marker-red marker-hidden"></span>')
            st.button(
                "🗑️ Excluir",
                key=f"m_pr_del_{nonce}",
                on_click=_cb_set_state,
                args=("confirmacao_pendente", conf_id_del),
                use_container_width=True,
            )

        if render_caixa_confirmacao(
            conf_id_del,
            f"⚠️ Excluir o prestador '{prest['nome']}'?",
            "O acesso dele será removido (os serviços antigos permanecem no histórico).",
            rotulo_sim="🗑️ Sim, excluir",
            cor_sim="red",
        ):
            supabase.table("vistorias_prestadores").delete().eq("id", prest["id"]).execute()
            limpar_cache_prestadores()
            st.session_state.form_prest_ver += 1
            st.session_state.aviso_sucesso = f"Prestador '{prest['nome']}' removido."
            st.rerun()
    else:
        clicou_salvar = st.button("💾 Salvar Prestador", key=f"m_pr_save_{nonce}", type="primary", use_container_width=True)

    if clicou_salvar:
        nome_final = PRESTADOR_PADRAO if eh_adm else p_nome.strip()
        if not nome_final:
            st.warning("Informe o nome do prestador.")
            return

        u_final = p_usuario.strip()
        s_final = p_senha.strip()

        if u_final and u_final.lower() == LOGIN_USUARIO.lower():
            st.error("Esse usuário é reservado ao Administrador. Escolha outro nome de usuário para o prestador.")
            return
        if s_final and len(s_final) < 4:
            st.warning("A senha do prestador deve ter pelo menos 4 caracteres.")
            return
        if (not editando) and u_final and (not s_final):
            st.warning("Defina uma senha inicial para o usuário de login informado.")
            return

        payload = {
            "nome": nome_final,
            "whatsapp": p_wa.strip(),
            "especialidade": p_esp,
            "tipo_repasse": p_tipo_rep,
            "valor_repasse": float(p_val_rep),
            "ativo": bool(p_ativo),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if not eh_adm:
            payload["usuario"] = u_final or None
            if s_final:
                payload["senha_hash"] = hash_senha(s_final)
            elif editando:
                payload["senha_hash"] = (prest.get("senha_hash") or "") or None
            else:
                payload["senha_hash"] = None

        try:
            if editando:
                supabase.table("vistorias_prestadores").update(payload).eq("id", prest["id"]).execute()
                if nome_anterior and nome_anterior != nome_final:
                    try:
                        supabase.table("agendamentos").update({"prestador_nome": nome_final}).eq("prestador_nome", nome_anterior).execute()
                        supabase.table("vistorias").update({"prestador_nome": nome_final}).eq("prestador_nome", nome_anterior).execute()
                        supabase.table("vistorias_rastreadores").update({"prestador_nome": nome_final}).eq("prestador_nome", nome_anterior).execute()
                        limpar_cache_agendamentos()
                        limpar_cache_vistorias()
                        limpar_cache_rastreadores()
                    except Exception:
                        pass
                st.session_state.aviso_sucesso = f"Prestador '{nome_final}' atualizado!"
            else:
                supabase.table("vistorias_prestadores").insert(payload).execute()
                st.session_state.aviso_sucesso = f"Prestador '{nome_final}' cadastrado!"
            limpar_cache_prestadores()
            st.session_state.form_prest_ver += 1
            st.rerun()
        except Exception as e:
            if "idx_vistorias_prestadores_usuario_unico" in str(e) or "duplicate key" in str(e).lower():
                st.error(f"O usuário '{u_final}' já está em uso por outro prestador. Escolha outro.")
            else:
                st.error(f"Erro ao salvar prestador: {e}")


@st.dialog("⚙️ Gerenciar OS da Empresa")
def modal_gerenciar_os_empresa(
    emp_nome: str,
    lista_os: list,
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    ponto_base: str,
    recebida: bool,
    nonce: int,
):
    soma = sum(float(x.get("valor") or 0.0) for x in lista_os)
    st.markdown(f"**{emp_nome}** • {len(lista_os)} OS • **{fmt_moeda(soma)}**")

    if recebida:
        conf_id_est = f"m_est_{emp_nome}_{nonce}"
        render_html('<span class="marker-red marker-hidden"></span>')
        st.button(
            f"↩️ Desfazer baixa de {emp_nome}",
            key=f"m_btn_est_{nonce}",
            on_click=_cb_set_state,
            args=("confirmacao_pendente", conf_id_est),
            use_container_width=True,
        )
        if render_caixa_confirmacao(
            conf_id_est,
            f"⚠️ Desfazer a baixa de {emp_nome}?",
            f"{len(lista_os)} OS ({fmt_moeda(soma)}) voltarão para o status Pendente.",
            rotulo_sim="↩️ Sim, desfazer baixa",
            cor_sim="red",
        ):
            supabase.table("vistorias").update({"status_pagamento": "Pendente", "data_recebimento": None}).in_("id", [x["id"] for x in lista_os]).execute()
            limpar_cache_vistorias()
            st.session_state.aviso_sucesso = f"Baixa de {emp_nome} desfeita."
            st.rerun()
        st.markdown("---")

    if not lista_os:
        st.info("Nenhuma OS nesta lista.")
        return

    mapa_os = {}
    for x in lista_os:
        rep_x = obter_repasse_os(x)
        tag_rep = f" | Repasse {fmt_moeda(rep_x)}" if rep_x > 0 else ""
        rot_x = f"OS #{x['id']} • {fmt_data_curta(x.get('data_vistoria'))} • {x.get('veiculo', '')} ({x.get('placa', '')}) — {fmt_moeda(x.get('valor', 0))}{tag_rep}"
        mapa_os[rot_x] = x

    chave_sel = st.selectbox("Selecione a OS para editar ou excluir", list(mapa_os.keys()), key=f"m_fin_sel_os_{nonce}")
    os_sel = mapa_os[chave_sel]
    os_id = os_sel["id"]

    cid_sel = (os_sel.get("rastreador_codigo_id") or "").strip()
    imei_sel = (os_sel.get("rastreador_imei") or "").strip()
    if cid_sel or imei_sel:
        st.caption(f"📡 Rastreador vinculado: {fmt_identificacao_rastreador(cid_sel, imei_sel)}")

    cat_emp = (mapa_empresas.get(emp_nome, {})).get("categoria_servico") or "Vistoria"
    opcoes_serv = opcoes_por_categoria(cat_emp)
    opcoes_emp = sorted({e for e in (nomes_empresas + [emp_nome]) if e})

    prest_atual = (os_sel.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    opcoes_prest = list(nomes_prestadores)
    if prest_atual and prest_atual not in opcoes_prest:
        opcoes_prest.append(prest_atual)

    c_ep1, c_ep2 = st.columns(2)
    with c_ep1:
        e_emp = st.selectbox("Empresa", opcoes_emp, index=opcoes_emp.index(emp_nome) if emp_nome in opcoes_emp else 0, key=f"mf_emp_{os_id}_{nonce}")
    with c_ep2:
        e_prest = st.selectbox("👷 Prestador", opcoes_prest, index=opcoes_prest.index(prest_atual) if prest_atual in opcoes_prest else 0, key=f"mf_prest_{os_id}_{nonce}")

    c1, c2 = st.columns(2)
    with c1:
        e_cli = st.text_input("Cliente", value=os_sel.get("cliente_nome") or "", key=f"mf_cli_{os_id}_{nonce}")
    with c2:
        e_veic = st.text_input("Veículo", value=os_sel.get("veiculo") or "", key=f"mf_veic_{os_id}_{nonce}")

    e_end = render_campo_endereco_com_busca(
        chave_uid=f"mfin_{os_id}_{nonce}",
        valor_inicial=os_sel.get("endereco") or "",
        rotulo="Endereço",
        ponto_base=ponto_base,
    )

    c3, c4 = st.columns(2)
    with c3:
        e_placa = st.text_input("Placa", value=os_sel.get("placa") or "", key=f"mf_pl_{os_id}_{nonce}")
    with c4:
        e_data = st.date_input("Data", value=parse_data(os_sel.get("data_vistoria")), format="DD/MM/YYYY", key=f"mf_dt_{os_id}_{nonce}")

    c5, c6, c7 = st.columns(3)
    with c5:
        e_valor = st.number_input("💰 Valor OS (R$)", min_value=0.0, value=float(os_sel.get("valor") or 0.0), step=1.0, format="%.2f", key=f"mf_val_{os_id}_{nonce}")
    with c6:
        todas_op_serv = opcoes_serv + [o for o in (TIPOS_AMBOS_EXTRAS + TIPOS_VISTORIA_OPCOES + TIPOS_RASTREAMENTO_OPCOES) if o not in opcoes_serv]
        serv_atual = extrair_servico_os(os_sel.get("tipo_vistoria"), cat_emp)
        e_serv = st.selectbox("Serviço", todas_op_serv, index=todas_op_serv.index(serv_atual) if serv_atual in todas_op_serv else 0, key=f"mf_serv_{os_id}_{nonce}")
    with c7:
        statuses = ["Pendente", "Recebido", "Sem Cobrança"]
        s_atual = os_sel.get("status_pagamento") or "Pendente"
        e_status = st.selectbox("Status OS", statuses, index=statuses.index(s_atual) if s_atual in statuses else 0, key=f"mf_st_{os_id}_{nonce}")

    e_eh_ext = e_prest.strip().lower() != PRESTADOR_PADRAO.lower()
    if e_eh_ext:
        mf_rep_key = f"mf_rep_{os_id}_{nonce}"
        mf_rep_combo = f"mf_repc_{os_id}_{nonce}"
        mf_combo_now = f"{e_emp}|{e_serv}|{e_prest}"
        if st.session_state.get(mf_rep_combo) != mf_combo_now:
            if e_prest == prest_atual and e_emp == emp_nome and e_serv == serv_atual:
                sug_mf_rep = obter_repasse_os(os_sel, obter_prestador_por_nome(e_prest))
            else:
                sug_mf_rep = sugerir_repasse_servico(
                    e_emp,
                    (mapa_empresas.get(e_emp, {})).get("categoria_servico") or "Vistoria",
                    e_serv,
                    obter_prestador_por_nome(e_prest),
                    valor_os=float(e_valor),
                )
            st.session_state[mf_rep_key] = float(sug_mf_rep)
            st.session_state[mf_rep_combo] = mf_combo_now
        cr1, cr2 = st.columns(2)
        with cr1:
            e_repasse = st.number_input("💸 Repasse Prestador (R$)", min_value=0.0, step=0.5, format="%.2f", key=mf_rep_key)
        with cr2:
            op_st_rep = ["Pendente", "Pago"]
            st_rep_ini = "Pago" if str(os_sel.get("status_repasse") or "") == "Pago" else "Pendente"
            e_st_rep = st.selectbox("Acerto Repasse", op_st_rep, index=op_st_rep.index(st_rep_ini), key=f"mf_strep_{os_id}_{nonce}")
    else:
        e_repasse = 0.0
        e_st_rep = "Sem Repasse"

    conf_del_os = f"mf_del_os_{os_id}_{nonce}"
    b1, b2 = st.columns([2.1, 1.0])
    with b1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        if st.button("💾 Salvar Correção", key=f"mf_save_{os_id}_{nonce}", type="primary", use_container_width=True):
            nova_data_rec = os_sel.get("data_recebimento")
            if e_status == "Recebido" and not nova_data_rec:
                nova_data_rec = hoje_br().isoformat()
            elif e_status != "Recebido":
                nova_data_rec = None

            rep_grav = float(e_repasse) if e_eh_ext else 0.0
            if (not e_eh_ext) or rep_grav <= 0:
                st_rep_grav = "Sem Repasse"
                dt_rep_grav = None
            elif e_st_rep == "Pago":
                st_rep_grav = "Pago"
                dt_rep_grav = os_sel.get("data_pagamento_repasse") or hoje_br().isoformat()
            else:
                st_rep_grav = "Pendente"
                dt_rep_grav = None

            try:
                supabase.table("vistorias").update(
                    {
                        "empresa_nome": e_emp.strip(),
                        "prestador_nome": e_prest,
                        "cliente_nome": e_cli.strip(),
                        "endereco": e_end,
                        "veiculo": e_veic.strip(),
                        "placa": e_placa.strip().upper(),
                        "data_vistoria": e_data.isoformat(),
                        "valor": 0.0 if e_status == "Sem Cobrança" else float(e_valor),
                        "valor_repasse": rep_grav,
                        "status_repasse": st_rep_grav,
                        "data_pagamento_repasse": dt_rep_grav,
                        "tipo_vistoria": e_serv,
                        "status_pagamento": e_status,
                        "data_recebimento": nova_data_rec,
                    }
                ).eq("id", os_id).execute()
                if os_sel.get("agendamento_id") and e_prest != prest_atual:
                    try:
                        supabase.table("agendamentos").update(
                            {"prestador_nome": e_prest, "valor_repasse_previsto": rep_grav}
                        ).eq("id", os_sel["agendamento_id"]).execute()
                        limpar_cache_agendamentos()
                    except Exception:
                        pass
                limpar_cache_vistorias()
                st.session_state.pdfs_prontos.pop(os_id, None)
                st.session_state.aviso_sucesso = f"OS #{os_id} atualizada com sucesso!"
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao atualizar OS: {e}")
    with b2:
        render_html('<span class="marker-red marker-hidden"></span>')
        st.button(
            "🗑️ Excluir",
            key=f"mf_del_{os_id}_{nonce}",
            on_click=_cb_set_state,
            args=("confirmacao_pendente", conf_del_os),
            use_container_width=True,
        )

    if render_caixa_confirmacao(
        conf_del_os,
        f"⚠️ Excluir OS #{os_id}?",
        f"{os_sel.get('veiculo', '')} ({os_sel.get('placa', '')}) será apagada do Histórico e do Financeiro.",
        rotulo_sim="🗑️ Sim, excluir OS",
        cor_sim="red",
    ):
        estornar_rastreador_os(os_id, cid_sel, imei_sel)
        supabase.table("vistorias").delete().eq("id", os_id).execute()
        limpar_cache_vistorias()
        st.session_state.pdfs_prontos.pop(os_id, None)
        st.session_state.aviso_sucesso = f"OS #{os_id} excluída com sucesso!"
        st.rerun()


# =========================================================
# TELA PERFIL (ADM COMPLETO | PRESTADOR COM ALTERAR SENHA)
# =========================================================
def tela_perfil_prestador():
    mostrar_aviso_pendente()
    render_html('<div class="cv-day-summary-slim">👤 Meu Perfil & Alterar Senha</div>')

    prest_id = st.session_state.get("prestador_logado_id")
    prest = obter_prestador_por_id(prest_id, carregar_prestadores())
    if not prest:
        st.error("Cadastro do prestador não encontrado. Entre novamente.")
        return

    nome_ant = (prest.get("nome") or "").strip()

    with st.container(border=True):
        st.markdown("**Meus Dados**")
        if (prest.get("usuario") or "").strip():
            st.caption(f"Usuário de acesso: **{prest.get('usuario')}**")
        pp_nome = st.text_input("Nome", value=nome_ant, key=f"pp_nome_{prest_id}")
        pp_tel = st.text_input("Telefone / WhatsApp", value=prest.get("whatsapp") or "", key=f"pp_tel_{prest_id}")
        pp_base = render_campo_endereco_com_busca(
            chave_uid=f"prest_base_{prest_id}",
            valor_inicial=prest.get("ponto_base") or "",
            rotulo="Ponto Base",
            ponto_base=prest.get("ponto_base") or "",
        )
        if st.button("💾 Salvar Dados do Perfil", key=f"btn_save_pp_{prest_id}", type="primary", use_container_width=True):
            novo_nome = pp_nome.strip()
            if not novo_nome:
                st.warning("Informe seu nome.")
            else:
                try:
                    supabase.table("vistorias_prestadores").update(
                        {
                            "nome": novo_nome,
                            "whatsapp": pp_tel.strip(),
                            "ponto_base": pp_base,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ).eq("id", prest_id).execute()
                    if nome_ant and nome_ant != novo_nome:
                        try:
                            supabase.table("agendamentos").update({"prestador_nome": novo_nome}).eq("prestador_nome", nome_ant).execute()
                            supabase.table("vistorias").update({"prestador_nome": novo_nome}).eq("prestador_nome", nome_ant).execute()
                            supabase.table("vistorias_rastreadores").update({"prestador_nome": novo_nome}).eq("prestador_nome", nome_ant).execute()
                            limpar_cache_agendamentos()
                            limpar_cache_vistorias()
                            limpar_cache_rastreadores()
                        except Exception:
                            pass
                    st.session_state.prestador_logado_nome = novo_nome
                    GEO_STORE["geo"].clear()
                    GEO_STORE["rota"].clear()
                    limpar_cache_prestadores()
                    st.session_state.aviso_sucesso = "Perfil atualizado com sucesso!"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao salvar perfil: {e}")

    render_html('<div class="cv-card-sep"></div>')

    with st.container(border=True):
        st.markdown("**🔒 Alterar Senha**")
        s_atual = st.text_input("Senha atual", type="password", key=f"pp_sat_{prest_id}")
        s_nova = st.text_input("Nova senha", type="password", key=f"pp_snov_{prest_id}")
        s_conf = st.text_input("Confirmar nova senha", type="password", key=f"pp_sconf_{prest_id}")
        render_html('<span class="marker-hero-cta marker-hidden"></span>')
        if st.button("🔒 Salvar Nova Senha", key=f"btn_save_pass_{prest_id}", use_container_width=True):
            if not s_atual.strip() or not s_nova.strip() or not s_conf.strip():
                st.warning("Preencha os três campos de senha.")
            elif not verificar_senha(s_atual.strip(), prest.get("senha_hash") or ""):
                st.error("A senha atual informada está incorreta.")
            elif len(s_nova.strip()) < 4:
                st.warning("A nova senha deve ter pelo menos 4 caracteres.")
            elif s_nova.strip() != s_conf.strip():
                st.error("A confirmação da nova senha não confere.")
            else:
                try:
                    supabase.table("vistorias_prestadores").update(
                        {
                            "senha_hash": hash_senha(s_nova.strip()),
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ).eq("id", prest_id).execute()
                    limpar_cache_prestadores()
                    st.session_state.aviso_sucesso = "Senha alterada com sucesso!"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao alterar senha: {e}")


def tela_perfil():
    if eh_modo_prestador():
        tela_perfil_prestador()
        return

    mostrar_aviso_pendente()
    render_html('<div class="cv-day-summary-slim">👤 Meu Perfil & Ponto Base</div>')

    perfil = carregar_perfil()
    if perfil.get("_erro_tabela"):
        st.warning("Tabela `vistorias_perfil` ainda não encontrada no Supabase.")
        return

    with st.container(border=True):
        st.markdown("**Dados do Vistoriador / Ponto de Partida**")
        p_nome = st.text_input("Seu Nome", value=perfil.get("nome") or "", key="perf_nome")
        p_tel = st.text_input("Seu Telefone / WhatsApp", value=perfil.get("telefone") or "", key="perf_tel")
        p_base = render_campo_endereco_com_busca(
            chave_uid="perfil_base",
            valor_inicial=perfil.get("ponto_base") or "",
            rotulo="Ponto Base",
            ponto_base=perfil.get("ponto_base") or "",
        )
        if st.button("💾 Salvar Perfil", key="btn_salvar_perfil", type="primary", use_container_width=True):
            payload = {
                "nome": p_nome.strip(),
                "telefone": p_tel.strip(),
                "ponto_base": p_base,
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
            st.warning("Não consegui localizar esse endereço exato no mapa. Tente usar o CEP + lupa 🔍 acima.")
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
                    Horário técnico: Segunda a Sábado, blocos de 1h30 (07:00 às 16:00 + extras até 22:00 • almoço 11:30 às 13:00).
                </div>
            </div>
            """
        )
    else:
        st.warning("Google Agenda ainda não conectado. Verifique `GOOGLE_CREDENTIALS_JSON` nos Secrets e as bibliotecas no `requirements.txt`.")

    render_painel_armazenamento()


# =========================================================
# RESUMO POR EMPRESA E CALENDÁRIO MENSAL
# =========================================================
def render_resumo_por_empresa(todos_agendamentos: list, mapa_empresas: dict):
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

        tipo_lbl = (ag.get("tipo_servico") or "").strip() or ("Rastreamento" if eh_rast else "Vistoria")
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
            f"Toque nos bloquinhos de cada empresa para abrir o Calendário filtrado — "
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
            st.session_state.confirmacao_pendente = None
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
                    <span class="{marker_card}" style="display:none;"></span>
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

                        if st.button(
                            rotulo_dia,
                            key=f"cal_d_{cal_ano}_{cal_mes}_{idx_sem}_{dia_num}",
                            type=btn_tipo,
                            disabled=eh_domingo,
                            use_container_width=True,
                        ):
                            st.session_state.confirmacao_pendente = None
                            st.session_state.cal_data_selecionada = dt_dia
                            if filtro_emp:
                                if dt_iso in datas_filtradas:
                                    novo_foco = None if filtro_emp.get("dia_foco") == dt_iso else dt_iso
                                    st.session_state.cal_filtro_emp["dia_foco"] = novo_foco
                                else:
                                    st.session_state.cal_filtro_emp = None
                            st.rerun()

# ===== FIM DA PARTE 4 DE 5 — COLE A PARTE 5 (FINAL) LOGO ABAIXO =====
# =========================================================
# TELA 2: AGENDA (ADM COMPLETO | PRESTADOR SOMENTE SUAS OS)
# =========================================================
def tela_agenda():
    mostrar_aviso_pendente()

    modo_prest = eh_modo_prestador()
    nome_prest_logado = (st.session_state.get("prestador_logado_nome") or "").strip().lower()
    hoje = hoje_br()
    amanha = hoje + timedelta(days=1)

    prestadores = carregar_prestadores()
    nomes_prestadores = listar_nomes_prestadores(prestadores)
    ponto_base = obter_ponto_base_ativo(prestadores)
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    feriados = carregar_feriados()
    todos_agendamentos_geral = carregar_agendamentos(apenas_agendadas=False)

    if (not modo_prest) and get_gcal_service() and (time_mod.time() - st.session_state.gcal_ultima_sync > 600):
        ok_auto, _ = sincronizar_google_agenda(mapa_empresas=mapa_empresas, todos_ags_cache=todos_agendamentos_geral)
        st.session_state.gcal_ultima_sync = time_mod.time()
        if ok_auto:
            todos_agendamentos_geral = carregar_agendamentos(apenas_agendadas=False)

    if modo_prest:
        todos_agendamentos = [
            ag for ag in todos_agendamentos_geral
            if (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip().lower() == nome_prest_logado
            and ag.get("status") != "Frustrada"
        ]
    else:
        todos_agendamentos = todos_agendamentos_geral

    atrasadas_ou_frustradas = [
        ag for ag in todos_agendamentos
        if ag.get("status") == "Frustrada" or agendamento_esta_atrasado(ag)
    ]
    qtd_alerta = len(atrasadas_ou_frustradas)
    rotulo_alerta = f"⚠️ Atrasadas ({qtd_alerta})" if qtd_alerta else "Atrasadas"

    fc1, fc2, fc3, fc4 = st.columns(4)
    for idx, (col, chave_f, label_f) in enumerate(
        [(fc1, "Hoje", "Hoje"), (fc2, "Amanhã", "Amanhã"), (fc3, "Calendário", "Calendário"), (fc4, "Atrasadas", rotulo_alerta)]
    ):
        with col:
            if idx == 0:
                render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
            if chave_f == "Atrasadas" and qtd_alerta > 0:
                render_html('<span class="marker-pill-pulse marker-hidden"></span>')
            if st.button(
                label_f,
                key=f"flt_{chave_f}",
                type="primary" if st.session_state.agenda_filtro == chave_f else "secondary",
                use_container_width=True,
            ):
                st.session_state.agenda_filtro = chave_f
                st.session_state.cal_filtro_emp = None
                st.session_state.confirmacao_pendente = None
                if chave_f == "Hoje":
                    st.session_state.cal_data_selecionada = hoje
                    st.session_state.cal_mes = hoje.month
                    st.session_state.cal_ano = hoje.year
                elif chave_f == "Amanhã":
                    st.session_state.cal_data_selecionada = amanha
                    st.session_state.cal_mes = amanha.month
                    st.session_state.cal_ano = amanha.year
                st.rerun()

    if not modo_prest:
        u1, u2 = st.columns([4.5, 0.7])
        with u1:
            render_html('<span class="cv-util-row-marker marker-hidden"></span>')
            render_html('<span class="marker-hero-cta marker-hidden"></span>')
            if st.button("+ Novo Agendamento", key="btn_open_modal_novo_ag", use_container_width=True):
                if st.session_state.agenda_filtro == "Amanhã":
                    data_def = proximo_dia_util_atendimento(amanha, feriados=feriados)
                elif st.session_state.agenda_filtro == "Calendário":
                    data_def = proximo_dia_util_atendimento(st.session_state.cal_data_selecionada or hoje, feriados=feriados)
                else:
                    data_def = proximo_dia_util_atendimento(hoje, feriados=feriados)
                modal_novo_agendamento(
                    data_def,
                    mapa_empresas,
                    nomes_empresas,
                    nomes_prestadores,
                    todos_agendamentos_geral,
                    feriados,
                    ponto_base,
                    nonce=proximo_nonce(),
                )
        with u2:
            if st.button("🔄", key="btn_sync_gcal", help="Sincronizar agora com Google Agenda", use_container_width=True):
                ok_sync, msg_sync = sincronizar_google_agenda(mapa_empresas=mapa_empresas, todos_ags_cache=todos_agendamentos_geral)
                st.session_state.gcal_ultima_sync = time_mod.time()
                if ok_sync:
                    st.session_state.aviso_sucesso = msg_sync
                else:
                    st.session_state.aviso_alerta = msg_sync
                st.rerun()

    if st.session_state.agenda_filtro == "Atrasadas":
        render_html(f'<div class="cv-day-summary-slim">⚠️ Atrasadas • {len(atrasadas_ou_frustradas)} atendimento(s)</div>')
        if not atrasadas_ou_frustradas:
            st.success("Nenhum atendimento atrasado no momento!")
            return
        dists_atraso = calcular_distancias_em_lote(ponto_base, atrasadas_ou_frustradas)
        for ag in atrasadas_ou_frustradas:
            render_card_agendamento(
                ag,
                mapa_empresas,
                nomes_empresas,
                prestadores,
                feriados,
                prefixo="ag_atraso",
                ponto_base=ponto_base,
                dist_info=dists_atraso.get(ag["id"]),
                mostrar_data=True,
            )
        return

    if st.session_state.agenda_filtro == "Calendário":
        filtro_emp = None if modo_prest else st.session_state.get("cal_filtro_emp")
        render_calendario_mensal(todos_agendamentos, mapa_empresas, filtro_emp=filtro_emp, feriados=feriados)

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
                render_html(f'<div class="cv-day-summary-slim">✅ {esc(f_emp)} • {len(vists_f)} concluída(s) ({esc(f_rot)}){sufixo_foco}</div>')
                if not vists_f:
                    st.info("Nenhum serviço concluído encontrado para este filtro.")
                else:
                    mapa_wa_id, mapa_wa_placa = mapear_whatsapps_agendamentos(todos_agendamentos_geral)
                    for v in vists_f:
                        _render_card_os_concluida(
                            v,
                            mapa_empresas,
                            nomes_empresas,
                            nomes_prestadores,
                            ponto_base,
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
                render_html(f'<div class="cv-day-summary-slim">📋 {esc(f_emp)} • {len(ags_f)} agendamento(s) ({esc(f_rot)}){sufixo_foco}</div>')
                if not ags_f:
                    st.info("Nenhum agendamento encontrado para este filtro.")
                else:
                    dists_f = calcular_distancias_em_lote(ponto_base, ags_f)
                    for ag in ags_f:
                        render_card_agendamento(
                            ag,
                            mapa_empresas,
                            nomes_empresas,
                            prestadores,
                            feriados,
                            prefixo="cal_emp_flt",
                            ponto_base=ponto_base,
                            dist_info=dists_f.get(ag["id"]),
                            mostrar_data=True,
                        )
            return

        data_ref = st.session_state.cal_data_selecionada or hoje
    elif st.session_state.agenda_filtro == "Hoje":
        data_ref = hoje
    else:
        data_ref = amanha

    data_ref_iso = data_ref.isoformat()
    ags_do_dia = sorted(
        [ag for ag in todos_agendamentos if str(ag.get("data_agendamento", ""))[:10] == data_ref_iso],
        key=lambda x: normalizar_hora(x.get("hora_agendamento")),
    )

    distancias_dia = calcular_distancias_em_lote(ponto_base, ags_do_dia)
    todos_com_dist = sorted([(ag, distancias_dia[ag["id"]]) for ag in ags_do_dia if ag["id"] in distancias_dia], key=lambda par: par[1]["km"])
    pendentes_com_dist = [(ag, d) for ag, d in todos_com_dist if agendamento_ativo(ag)]
    id_mais_proximo = pendentes_com_dist[0][0]["id"] if pendentes_com_dist else None
    dist_mais_proximo = pendentes_com_dist[0][1] if pendentes_com_dist else None
    horarios_preenchidos, horarios_disponiveis = obter_horarios_status(todos_agendamentos_geral, data_ref_iso, feriados=feriados)
    fer_ref = obter_feriado_data(data_ref, feriados)
    fer_ref_fechado = bool(fer_ref and not fer_ref.get("trabalhar"))

    if modo_prest:
        render_html(
            f'<div class="cv-day-summary-slim">📅 {DIAS_SEMANA_COMPLETO[data_ref.weekday()]}, {data_ref.strftime("%d/%m")} • '
            f'{len(ags_do_dia)} atendimento(s)</div>'
        )
    else:
        render_html(
            f'<div class="cv-day-summary-slim">📅 {DIAS_SEMANA_COMPLETO[data_ref.weekday()]}, {data_ref.strftime("%d/%m")} • '
            f'{len(ags_do_dia)} agendado(s) • {len(horarios_disponiveis)} livre(s)</div>'
        )

    if (not modo_prest) and fer_ref:
        trab_ref = bool(fer_ref.get("trabalhar"))
        eh_rec_ref = bool(fer_ref.get("recorrente"))
        ver_f_ref = st.session_state.form_fer_ver
        dt_lbl_ref = (
            f"{int(fer_ref.get('dia') or data_ref.day):02d}/{int(fer_ref.get('mes') or data_ref.month):02d}"
            if eh_rec_ref
            else data_ref.strftime("%d/%m/%Y")
        )
        marker_ref = "cv-fer-card-open" if trab_ref else "cv-fer-card-closed"
        st_badge_ref = '<span class="cv-badge-green">✅ Feriado com Atendimento</span>' if trab_ref else '<span class="cv-badge-red">🚫 Fechado (Feriado)</span>'
        rec_badge_ref = '<span class="cv-badge-purple">Todo ano</span>' if eh_rec_ref else '<span class="cv-badge-amber">Data fixa</span>'

        with st.container(border=True):
            render_html(
                f"""
                <span class="{marker_ref}" style="display:none;"></span>
                <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px;">
                    <span style="font-weight:800;font-size:0.95rem;color:var(--text);">📅 {esc(dt_lbl_ref)} — {esc(fer_ref.get('descricao', 'Feriado'))}</span>
                    <div style="display:flex;gap:5px;flex-wrap:wrap;">{rec_badge_ref}{st_badge_ref}</div>
                </div>
                """
            )
            conf_id_fer = f"del_fer_{data_ref_iso}_{fer_ref['id']}_{ver_f_ref}"
            cf_tog, cf_del = st.columns([4.2, 0.8])
            with cf_tog:
                render_html('<span class="cv-fer-ctrl-marker marker-hidden"></span>')
                novo_trab_ref = st.toggle(
                    "Trabalhar neste feriado",
                    value=trab_ref,
                    key=f"dia_fer_tog_{data_ref_iso}_{fer_ref['id']}_{ver_f_ref}",
                )
                if novo_trab_ref != trab_ref:
                    try:
                        supabase.table("vistorias_feriados").update({"trabalhar": novo_trab_ref}).eq("id", fer_ref["id"]).execute()
                        limpar_cache_feriados()
                        st.session_state.form_fer_ver += 1
                        st.session_state.aviso_sucesso = (
                            f"Agenda liberada para {data_ref.strftime('%d/%m/%Y')}!"
                            if novo_trab_ref
                            else f"Feriado {data_ref.strftime('%d/%m/%Y')} fechado novamente."
                        )
                        st.rerun()
                    except Exception as e:
                        st.error(f"Erro ao atualizar feriado: {e}")
            with cf_del:
                if st.button("🗑️", key=f"dia_fer_del_{data_ref_iso}_{fer_ref['id']}_{ver_f_ref}", help="Remover feriado", use_container_width=True):
                    st.session_state.confirmacao_pendente = conf_id_fer
                    st.rerun()

            if render_caixa_confirmacao(
                conf_id_fer,
                f"⚠️ Excluir o feriado '{fer_ref.get('descricao', '')}'?",
                "A data voltará a ser um dia normal de atendimento.",
                rotulo_sim="🗑️ Sim, excluir",
                cor_sim="red",
            ):
                supabase.table("vistorias_feriados").delete().eq("id", fer_ref["id"]).execute()
                limpar_cache_feriados()
                st.session_state.form_fer_ver += 1
                st.session_state.aviso_sucesso = f"Feriado '{fer_ref.get('descricao', '')}' removido."
                st.rerun()

    if (not modo_prest) and data_ref.weekday() != 6 and (not fer_ref_fechado):
        qtd_ex_dia = obter_qtd_extras_dia(todos_agendamentos_geral, data_ref_iso)
        prox_ex_dia = proximo_horario_extra_dia(todos_agendamentos_geral, data_ref_iso)
        c_sl, c_ex = st.columns([3.7, 1.3])
        with c_sl:
            render_html('<span class="cv-slots-extra-marker marker-hidden"></span>')
            if horarios_disponiveis:
                pills_livres = "".join(
                    f'<span class="{"cv-slot-pill-extra" if h in HORARIOS_EXTRAS_POSSIVEIS else "cv-slot-pill-free"}">{h}</span>'
                    for h in horarios_disponiveis
                )
                render_html(f'<div class="cv-slots-bar">{pills_livres}</div>')
            else:
                render_html('<div class="cv-slots-bar"><span class="cv-badge-amber">Sem horários livres</span></div>')
        with c_ex:
            if prox_ex_dia:
                st.button(
                    f"➕ {prox_ex_dia}",
                    key=f"btn_add_extra_dia_{data_ref_iso}",
                    type="primary",
                    help=f"Adicionar horário extra às {prox_ex_dia} (+1h30)",
                    on_click=_cb_adicionar_horario_extra,
                    args=(data_ref_iso, qtd_ex_dia, None, prox_ex_dia),
                    use_container_width=True,
                )

    if not ags_do_dia:
        if modo_prest:
            st.info("Nenhum atendimento transferido para você neste dia.")
        elif data_ref.weekday() == 6:
            st.info("Domingo sem atendimentos técnicos (expediente: segunda a sábado).")
        elif fer_ref_fechado:
            st.info("Dia bloqueado como feriado. Ative a chave acima se desejar liberar o atendimento nesta data.")
        elif not horarios_disponiveis:
            st.info("Nenhum agendamento para este dia — não há mais horários disponíveis.")
        else:
            st.info("Nenhum agendamento para este dia — todos os horários acima estão livres.")
    else:
        for ag in ags_do_dia:
            render_card_agendamento(
                ag,
                mapa_empresas,
                nomes_empresas,
                prestadores,
                feriados,
                prefixo=f"dia_{data_ref_iso}",
                ponto_base=ponto_base,
                dist_info=distancias_dia.get(ag["id"]),
                eh_mais_proximo=(ag["id"] == id_mais_proximo),
                mostrar_data=False,
            )

    if ponto_base and ags_do_dia:
        render_html('<div class="cv-card-sep"></div>')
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
            if (not modo_prest) and horarios_preenchidos:
                st.caption(f"Horários preenchidos: {', '.join(horarios_preenchidos)}")

    if not modo_prest:
        render_resumo_por_empresa(todos_agendamentos_geral, mapa_empresas)
        if (not fer_ref) and data_ref.weekday() != 6:
            ver_f_ref = st.session_state.form_fer_ver
            with st.expander(f"🚫 Marcar {data_ref.strftime('%d/%m')} como folga ou feriado", expanded=False):
                render_html('<span class="cv-fer-expander-marker marker-hidden"></span>')
                nf_desc_d = st.text_input(
                    "Motivo (feriado, ponto facultativo ou folga)",
                    key=f"nf_dia_desc_{data_ref_iso}_{ver_f_ref}",
                )
                nf_rec_d = st.checkbox(
                    "Repetir todo ano nesta data",
                    value=False,
                    key=f"nf_dia_rec_{data_ref_iso}_{ver_f_ref}",
                )
                if st.button(
                    f"🚫 Bloquear {data_ref.strftime('%d/%m/%Y')}",
                    key=f"nf_dia_btn_{data_ref_iso}_{ver_f_ref}",
                    type="primary",
                    use_container_width=True,
                ):
                    if not nf_desc_d.strip():
                        st.warning("Informe o motivo da folga ou feriado.")
                    else:
                        payload_fd = {
                            "descricao": nf_desc_d.strip(),
                            "recorrente": bool(nf_rec_d),
                            "dia": data_ref.day if nf_rec_d else None,
                            "mes": data_ref.month if nf_rec_d else None,
                            "data_especifica": None if nf_rec_d else data_ref_iso,
                            "trabalhar": False,
                        }
                        try:
                            supabase.table("vistorias_feriados").insert(payload_fd).execute()
                            limpar_cache_feriados()
                            st.session_state.form_fer_ver += 1
                            st.session_state.aviso_sucesso = f"Dia {data_ref.strftime('%d/%m/%Y')} bloqueado ({nf_desc_d.strip()})!"
                            st.rerun()
                        except Exception as e:
                            st.error(f"Erro ao bloquear data: {e}")


# =========================================================
# TELA 3: OS (ADM COMPLETO | PRESTADOR SEM VALORES/FINANCEIRO)
# =========================================================
def _render_card_os_concluida(
    v: dict,
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    ponto_base: str,
    prefixo: str,
    mapa_wa_id: dict = None,
    mapa_wa_placa: dict = None,
):
    modo_prest = eh_modo_prestador()
    st_pg = v.get("status_pagamento", "Pendente")
    badge = "cv-badge-green" if st_pg == "Recebido" else ("cv-badge-amber" if st_pg == "Sem Cobrança" else "cv-badge-purple")
    valor_str = "Sem cobrança" if st_pg == "Sem Cobrança" else fmt_moeda(v.get("valor", 0))
    cli_txt = f"👤 {esc(v['cliente_nome'])} • " if v.get("cliente_nome") else ""
    prest_v = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
    emp_inline = html_empresa_inline(v["empresa_nome"], mapa_empresas)
    end_txt = f"<div class='cv-card-sub'>📍 {esc(v['endereco'])}</div>" if v.get("endereco") else ""
    cid_v = (v.get("rastreador_codigo_id") or "").strip()
    imei_v = (v.get("rastreador_imei") or "").strip()
    ident_v = fmt_identificacao_rastreador(cid_v, imei_v) if (cid_v or imei_v) else ""
    rast_sub_txt = f" • 📡 <strong>{esc(ident_v)}</strong>" if ident_v else ""
    uid = f"{prefixo}_{v['id']}"

    oferta_html = ""
    if (not modo_prest) and eh_servico_vistoria(v, mapa_empresas):
        tel_cli = buscar_whatsapp_os(v, mapa_wa_id or {}, mapa_wa_placa or {})
        msg_oferta = mensagem_oferta_rastreador(v.get("cliente_nome", ""), v.get("veiculo", ""), v.get("placa", ""), v.get("data_vistoria", ""))
        wa_oferta_url = link_whatsapp_com_fallback(tel_cli, msg_oferta)
        oferta_html = f'<div class="cv-card-links-row"><a class="wa-btn-wide" href="{wa_oferta_url}" target="_blank">💬 Oferta Rastreador (R$ 40)</a></div>'

    if modo_prest:
        badges_dir = '<span class="cv-badge-green">✅ Concluída</span>'
        linha_sub = f"{cli_txt}{emp_inline} • 📅 {fmt_data_br(v['data_vistoria'])} • 🔧 {esc(v.get('tipo_vistoria', 'Cautelar'))}{rast_sub_txt}"
        lbl_btn_det = "📷 Ver detalhes / foto"
    else:
        rep_v = obter_repasse_os(v)
        st_rep_v = status_repasse_os(v, rep_v)
        rep_badge_html = ""
        rep_sub_txt = ""
        if rep_v > 0:
            rep_cls = "cv-badge-green" if st_rep_v == "Pago" else "cv-badge-amber"
            rep_lbl = "✓ Repasse Pago" if st_rep_v == "Pago" else "💸 Repasse Pendente"
            rep_badge_html = f'<span class="{rep_cls}">{rep_lbl}</span>'
            rep_sub_txt = f" • 💸 Repasse: <strong style='color:var(--text);'>{fmt_moeda(rep_v)}</strong>"

        badges_dir = f'<span class="cv-badge-prest">👷 {esc(prest_v)}</span><span class="{badge}">{esc(st_pg)}</span>{rep_badge_html}'
        linha_sub = (
            f"{cli_txt}{emp_inline} • 📅 {fmt_data_br(v['data_vistoria'])} • 🔧 {esc(v.get('tipo_vistoria', 'Cautelar'))}{rast_sub_txt} • "
            f"<strong style='color:var(--text);'>{valor_str}</strong>{rep_sub_txt}"
        )
        lbl_btn_det = "📋 Ver foto / PDF / Editar"

    render_html(
        f"""
        <div class="cv-card">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                <span class="cv-card-title">OS #{v['id']} • {esc(v['veiculo'])} ({esc(v['placa'])})</span>
                <div style="display:flex;gap:5px;flex-wrap:wrap;">{badges_dir}</div>
            </div>
            <div class="cv-card-sub">{linha_sub}</div>
            {end_txt}
            {oferta_html}
        </div>
        """
    )

    render_html('<span class="marker-drawer marker-hidden"></span>')
    if st.button(lbl_btn_det, key=f"btn_open_modal_{uid}", use_container_width=True):
        modal_detalhes_os(
            v,
            mapa_empresas,
            nomes_empresas,
            nomes_prestadores,
            ponto_base=ponto_base,
            nonce=proximo_nonce(),
        )

    render_html('<div class="cv-card-sep"></div>')


def tela_ordem_servico():
    mostrar_aviso_pendente()

    modo_prest = eh_modo_prestador()
    nome_prest_logado = (st.session_state.get("prestador_logado_nome") or "").strip().lower()
    prestadores = carregar_prestadores()
    nomes_prestadores = listar_nomes_prestadores(prestadores)
    ponto_base = obter_ponto_base_ativo(prestadores)
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    feriados = carregar_feriados()
    hoje = hoje_br()

    todos_ags_geral = carregar_agendamentos(apenas_agendadas=False)
    mapa_wa_id, mapa_wa_placa = mapear_whatsapps_agendamentos(todos_ags_geral)

    if modo_prest:
        todos_ags = [
            a for a in todos_ags_geral
            if (a.get("prestador_nome") or PRESTADOR_PADRAO).strip().lower() == nome_prest_logado
            and a.get("status") != "Frustrada"
        ]
    else:
        todos_ags = todos_ags_geral

    agendadas = [a for a in todos_ags if agendamento_ativo(a)]
    atrasadas_frust = [a for a in todos_ags if a.get("status") == "Frustrada" or agendamento_esta_atrasado(a)]

    if not modo_prest:
        at1, at2 = st.columns(2)
        with at1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            render_html('<span class="marker-hero-cta marker-hidden"></span>')
            if st.button("+ Novo Agendamento", key="atalho_os_novo_ag", use_container_width=True):
                modal_novo_agendamento(
                    proximo_dia_util_atendimento(hoje, feriados=feriados),
                    mapa_empresas,
                    nomes_empresas,
                    nomes_prestadores,
                    todos_ags_geral,
                    feriados,
                    ponto_base,
                    nonce=proximo_nonce(),
                )
        with at2:
            render_html('<span class="marker-lavender marker-hidden"></span>')
            if st.button("+ Lançar OS Avulsa", key="btn_open_os_avulsa", use_container_width=True):
                modal_finalizar_os(
                    mapa_empresas,
                    nomes_empresas,
                    nomes_prestadores,
                    ponto_base=ponto_base,
                    nonce=proximo_nonce(),
                    ag=None,
                )

    termo_os = st.text_input(
        "Pesquisar OS",
        placeholder="🔍 Pesquisar veículo, placa, cliente, rastreador ou nº da OS...",
        label_visibility="collapsed",
        key="busca_os_inteligente",
    ).strip()

    def _filtrar_vists_perfil(lista_v: list) -> list:
        if not modo_prest:
            return lista_v
        return [
            v for v in lista_v
            if (v.get("prestador_nome") or PRESTADOR_PADRAO).strip().lower() == nome_prest_logado
        ]

    if termo_os:
        vistorias = _filtrar_vists_perfil(carregar_vistorias())
        ags_encontradas = [a for a in todos_ags if a.get("status") in ("Agendada", "Pré-agendada", "Frustrada") and corresponde_busca(a, termo_os)]
        os_encontradas = [v for v in vistorias if corresponde_busca(v, termo_os)]
        total_achados = len(ags_encontradas) + len(os_encontradas)

        render_html(
            f'<div class="cv-day-summary-slim">🔍 Busca por "{esc(termo_os)}" • '
            f'{total_achados} resultado(s) ({len(ags_encontradas)} pendente(s), {len(os_encontradas)} concluída(s))</div>'
        )

        if total_achados == 0:
            st.info(f"Nenhuma OS encontrada com '{termo_os}'.")
        else:
            if ags_encontradas:
                st.markdown(f"#### 📌 Agendadas / Pendentes ({len(ags_encontradas)})")
                dists_busca = calcular_distancias_em_lote(ponto_base, ags_encontradas)
                for ag in ags_encontradas:
                    render_card_agendamento(ag, mapa_empresas, nomes_empresas, prestadores, feriados, prefixo="os_busca", ponto_base=ponto_base, dist_info=dists_busca.get(ag["id"]), mostrar_data=True)
            if os_encontradas:
                st.markdown(f"#### ✅ Concluídas ({len(os_encontradas)})")
                for v in os_encontradas:
                    _render_card_os_concluida(v, mapa_empresas, nomes_empresas, nomes_prestadores, ponto_base, prefixo="os_busca_conc", mapa_wa_id=mapa_wa_id, mapa_wa_placa=mapa_wa_placa)
        return

    qtd_af = len(atrasadas_frust)
    lbl_af = f"⚠️ Atrasadas ({qtd_af})" if qtd_af else "Atrasadas"

    s1, s2, s3, s4 = st.columns(4)
    for idx, (col, chave_sub, rotulo_sub) in enumerate(
        [(s1, "OS do Dia", "OS do Dia"), (s2, "Próximas OS", "Próximas"), (s3, "Atrasadas / Frustradas", lbl_af), (s4, "Histórico de OS", "Histórico")]
    ):
        with col:
            if idx == 0:
                render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
            if chave_sub == "Atrasadas / Frustradas" and qtd_af > 0:
                render_html('<span class="marker-pill-pulse marker-hidden"></span>')
            if st.button(
                rotulo_sub,
                key=f"sub_os_{chave_sub}",
                type="primary" if st.session_state.os_subaba == chave_sub else "secondary",
                use_container_width=True,
            ):
                st.session_state.os_subaba = chave_sub
                st.session_state.confirmacao_pendente = None
                st.rerun()

    if st.session_state.os_subaba == "OS do Dia":
        vistorias = _filtrar_vists_perfil(carregar_vistorias(hoje.year, hoje.month))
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
                render_card_agendamento(ag, mapa_empresas, nomes_empresas, prestadores, feriados, prefixo="os_hoje", ponto_base=ponto_base, dist_info=dists_hoje.get(ag["id"]), eh_mais_proximo=(ag["id"] == id_prox_h), mostrar_data=False)

        if concl_hoje:
            st.markdown(f"#### ✅ Concluídas Hoje ({len(concl_hoje)})")
            for v in concl_hoje:
                _render_card_os_concluida(v, mapa_empresas, nomes_empresas, nomes_prestadores, ponto_base, prefixo="os_dia_conc", mapa_wa_id=mapa_wa_id, mapa_wa_placa=mapa_wa_placa)

    elif st.session_state.os_subaba == "Próximas OS":
        proximas = [a for a in agendadas if str(a.get("data_agendamento", ""))[:10] > hoje.isoformat()]
        render_html(f'<div class="cv-day-summary-slim">📆 Próximas Ordens de Serviço • {len(proximas)} agendada(s)</div>')
        if not proximas:
            st.info("Nenhuma Ordem de Serviço futura agendada.")
        else:
            dists_prox = calcular_distancias_em_lote(ponto_base, proximas)
            for ag in proximas:
                render_card_agendamento(ag, mapa_empresas, nomes_empresas, prestadores, feriados, prefixo="os_prox", ponto_base=ponto_base, dist_info=dists_prox.get(ag["id"]), mostrar_data=True)

    elif st.session_state.os_subaba == "Atrasadas / Frustradas":
        render_html(f'<div class="cv-day-summary-slim">⚠️ Atrasadas • {len(atrasadas_frust)} pendência(s)</div>')
        if not atrasadas_frust:
            st.success("Nenhuma Ordem de Serviço atrasada!")
        else:
            dists_af = calcular_distancias_em_lote(ponto_base, atrasadas_frust)
            for ag in atrasadas_frust:
                render_card_agendamento(ag, mapa_empresas, nomes_empresas, prestadores, feriados, prefixo="os_atraso", ponto_base=ponto_base, dist_info=dists_af.get(ag["id"]), mostrar_data=True)

    else:
        vistorias = _filtrar_vists_perfil(carregar_vistorias())
        render_html(f'<div class="cv-day-summary-slim">🗂️ Histórico de Ordens de Serviço • {len(vistorias)} registro(s)</div>')
        if not vistorias:
            st.info("Nenhuma Ordem de Serviço concluída ainda.")
        else:
            for v in vistorias:
                _render_card_os_concluida(v, mapa_empresas, nomes_empresas, nomes_prestadores, ponto_base, prefixo="os_hist", mapa_wa_id=mapa_wa_id, mapa_wa_placa=mapa_wa_placa)


# =========================================================
# TELA ESTOQUE DE RASTREADORES (ADM COMPLETO | PRESTADOR SOMENTE OS SEUS)
# =========================================================
def _cb_add_rast(ids_key: str, seq_key: str):
    lista = list(st.session_state.get(ids_key) or [0])
    nxt = int(st.session_state.get(seq_key, len(lista)))
    lista.append(nxt)
    st.session_state[ids_key] = lista
    st.session_state[seq_key] = nxt + 1


def _cb_rem_rast(ids_key: str, rid_item: int):
    lista = [x for x in (st.session_state.get(ids_key) or [0]) if x != rid_item]
    st.session_state[ids_key] = lista if lista else [0]


@st.dialog("📡 Cadastrar Rastreador(es)")
def modal_cadastrar_rastreador(empresas_instaladoras: list, existentes: list, nonce: int):
    st.caption("Somente empresas de instalação/rastreamento aparecem como origem.")
    emp_origem = st.selectbox(
        "Empresa Proprietária / Origem",
        empresas_instaladoras,
        key=f"m_rast_orig_{nonce}",
    )

    r_ids_key = f"m_rast_rids_{nonce}"
    r_seq_key = f"m_rast_rseq_{nonce}"
    if r_ids_key not in st.session_state:
        st.session_state[r_ids_key] = [0]
    if r_seq_key not in st.session_state:
        st.session_state[r_seq_key] = 1

    r_ids = list(st.session_state[r_ids_key])
    qtd_r = len(r_ids)

    if qtd_r == 1:
        rid_u = r_ids[0]
        st.text_input("ID", key=f"m_rast_cid_{nonce}_{rid_u}")
        st.text_input("IMEI", key=f"m_rast_imei_{nonce}_{rid_u}")
        st.text_input("Modelo", key=f"m_rast_mod_{nonce}_{rid_u}")
    else:
        for idx_r, rid_u in enumerate(r_ids, start=1):
            with st.container(border=True):
                h_tit, h_rem = st.columns([4.2, 0.8])
                with h_tit:
                    render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                    st.markdown(f"**Rastreador {idx_r}**")
                with h_rem:
                    st.button(
                        "✖",
                        key=f"m_rast_rem_{nonce}_{rid_u}",
                        help=f"Remover Rastreador {idx_r}",
                        on_click=_cb_rem_rast,
                        args=(r_ids_key, rid_u),
                        use_container_width=True,
                    )
                c_id, c_im, c_md = st.columns(3)
                with c_id:
                    st.text_input("ID", key=f"m_rast_cid_{nonce}_{rid_u}")
                with c_im:
                    st.text_input("IMEI", key=f"m_rast_imei_{nonce}_{rid_u}")
                with c_md:
                    st.text_input("Modelo", key=f"m_rast_mod_{nonce}_{rid_u}")

    render_html('<span class="marker-lavender marker-hidden"></span>')
    st.button(
        "➕ Adicionar outro rastreador",
        key=f"m_rast_add_{nonce}",
        on_click=_cb_add_rast,
        args=(r_ids_key, r_seq_key),
        use_container_width=True,
    )

    lbl_btn_save = (
        f"💾 Salvar {qtd_r} Rastreadores no Estoque Central (AD)"
        if qtd_r > 1
        else "💾 Salvar no Estoque Central (AD)"
    )
    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button(lbl_btn_save, key=f"m_rast_save_{nonce}", use_container_width=True):
        existentes_cids = {str(r.get("codigo_id") or "").strip().lower() for r in existentes if (r.get("codigo_id") or "").strip()}
        existentes_imeis = {str(r.get("imei") or "").strip().lower() for r in existentes if (r.get("imei") or "").strip()}
        vistos_cids = set()
        vistos_imeis = set()

        agora_iso = datetime.now(timezone.utc).isoformat()
        payload_lista = []

        for idx_r, rid_u in enumerate(r_ids, start=1):
            cid_txt = (st.session_state.get(f"m_rast_cid_{nonce}_{rid_u}") or "").strip()
            imei_txt = (st.session_state.get(f"m_rast_imei_{nonce}_{rid_u}") or "").strip()
            mod_txt = (st.session_state.get(f"m_rast_mod_{nonce}_{rid_u}") or "").strip()
            pref_err = f"Rastreador {idx_r}: " if qtd_r > 1 else ""

            if not cid_txt and not imei_txt:
                st.warning(f"{pref_err}Informe pelo menos o ID ou o IMEI.")
                return
            if cid_txt:
                cid_low = cid_txt.lower()
                if cid_low in existentes_cids or cid_low in vistos_cids:
                    st.error(f"{pref_err}O ID '{cid_txt}' já está cadastrado ou duplicado.")
                    return
                vistos_cids.add(cid_low)
            if imei_txt:
                imei_low = imei_txt.lower()
                if imei_low in existentes_imeis or imei_low in vistos_imeis:
                    st.error(f"{pref_err}O IMEI '{imei_txt}' já está cadastrado ou duplicado.")
                    return
                vistos_imeis.add(imei_low)

            payload_lista.append(
                {
                    "codigo_id": cid_txt or None,
                    "imei": imei_txt or None,
                    "modelo": mod_txt or None,
                    "empresa_origem": emp_origem,
                    "status": "Na Central",
                    "prestador_nome": None,
                    "data_cadastro": agora_iso,
                    "observacao": None,
                }
            )

        try:
            supabase.table("vistorias_rastreadores").insert(payload_lista).execute()
            limpar_cache_rastreadores()
            st.session_state.est_filtro = "Na Central"
            if len(payload_lista) == 1:
                ident_u = fmt_identificacao_rastreador(payload_lista[0]["codigo_id"], payload_lista[0]["imei"])
                st.session_state.aviso_sucesso = f"Rastreador ({ident_u}) — {emp_origem} cadastrado no Estoque Central!"
            else:
                st.session_state.aviso_sucesso = f"{len(payload_lista)} rastreadores ({emp_origem}) cadastrados no Estoque Central!"
            st.rerun()
        except Exception as e:
            if "duplicate key" in str(e).lower():
                st.error("Um dos IDs/IMEIs informados já está cadastrado no banco.")
            else:
                st.error(f"Erro ao cadastrar rastreador(es): {e}")


@st.dialog("⇄ Transferir Rastreador para Prestador")
def modal_transferir_rastreador(rast: dict, prestadores: list, nonce: int):
    externos = listar_prestadores_externos_ativos(prestadores)
    if not externos:
        st.warning("Nenhum prestador externo ativo cadastrado. Cadastre um técnico em **Empresas → 👷 Prestadores** primeiro.")
        return

    ident_r = fmt_identificacao_rastreador(rast.get("codigo_id"), rast.get("imei"))
    mod_txt = f" • Modelo: {esc(rast.get('modelo'))}" if (rast.get("modelo") or "").strip() else ""
    render_html(
        f"""
        <div class="cv-prest-summary-box">
            <div style="font-size:0.95rem;font-weight:800;color:var(--text);">📡 {esc(ident_r)}</div>
            <div style="font-size:0.80rem;color:var(--muted);margin-top:2px;">
                Origem: <strong>{esc(rast.get('empresa_origem'))}</strong>{mod_txt}
            </div>
        </div>
        """
    )

    opcoes_p = [p["nome"].strip() for p in externos if (p.get("nome") or "").strip()]
    prest_sel = st.selectbox("Selecione o Prestador", opcoes_p, key=f"m_tr_r_prest_{rast['id']}_{nonce}")

    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button(f"⇄ Confirmar Entrega para {prest_sel}", key=f"m_tr_r_ok_{rast['id']}_{nonce}", use_container_width=True):
        try:
            supabase.table("vistorias_rastreadores").update(
                {
                    "status": "Com Prestador",
                    "prestador_nome": prest_sel,
                    "data_transferencia": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", rast["id"]).execute()
            limpar_cache_rastreadores()
            st.session_state.est_filtro = "Com Prestador"
            st.session_state.aviso_sucesso = f"Rastreador ({ident_r}) entregue para {prest_sel}!"
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao transferir rastreador: {e}")


@st.dialog("⇄ Transferir Vários Rastreadores")
def modal_transferir_lote_rastreadores(rasts_central: list, prestadores: list, nonce: int):
    externos = listar_prestadores_externos_ativos(prestadores)
    if not externos:
        st.warning("Nenhum prestador externo ativo cadastrado.")
        return
    if not rasts_central:
        st.info("Não há rastreadores disponíveis na Central para transferir.")
        return

    opcoes_p = [p["nome"].strip() for p in externos if (p.get("nome") or "").strip()]
    prest_sel = st.selectbox("Selecione o Prestador", opcoes_p, key=f"m_trl_prest_{nonce}")

    mapa_op = {
        f"{fmt_identificacao_rastreador(r.get('codigo_id'), r.get('imei'), r.get('modelo'))} — {r.get('empresa_origem')}": r["id"]
        for r in rasts_central
    }
    escolhidos = st.multiselect(
        "Selecione os Rastreadores na Central",
        list(mapa_op.keys()),
        key=f"m_trl_sel_{nonce}",
    )

    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button(
        f"⇄ Entregar {len(escolhidos)} aparelho(s) para {prest_sel}" if escolhidos else "⇄ Confirmar Entrega",
        key=f"m_trl_ok_{nonce}",
        disabled=(not escolhidos),
        use_container_width=True,
    ):
        ids_sel = [mapa_op[k] for k in escolhidos]
        try:
            supabase.table("vistorias_rastreadores").update(
                {
                    "status": "Com Prestador",
                    "prestador_nome": prest_sel,
                    "data_transferencia": datetime.now(timezone.utc).isoformat(),
                }
            ).in_("id", ids_sel).execute()
            limpar_cache_rastreadores()
            st.session_state.est_filtro = "Com Prestador"
            st.session_state.aviso_sucesso = f"{len(ids_sel)} rastreador(es) entregue(s) para {prest_sel}!"
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao transferir em lote: {e}")


@st.dialog("⚙️ Editar Rastreador")
def modal_editar_rastreador(rast: dict, empresas_instaladoras: list, prestadores: list, nonce: int):
    rid = rast["id"]
    st_atual = rast.get("status") or "Na Central"
    orig_atual = rast.get("empresa_origem") or empresas_instaladoras[0]
    op_orig = list(empresas_instaladoras)
    if orig_atual and orig_atual not in op_orig:
        op_orig.append(orig_atual)

    ident_r = fmt_identificacao_rastreador(rast.get("codigo_id"), rast.get("imei"))
    st.markdown(f"**📡 {ident_r}**")
    if st_atual == "Instalado":
        st.info(
            f"✅ Instalado na **OS #{rast.get('vistoria_id') or '-'}** • "
            f"Placa **{rast.get('placa_veiculo') or '-'}** ({rast.get('cliente_nome') or '-'}) em {fmt_data_br(rast.get('data_instalacao'))}."
        )

    c_id, c_im = st.columns(2)
    with c_id:
        e_cid = st.text_input("ID", value=rast.get("codigo_id") or "", key=f"m_er_cid_{rid}_{nonce}").strip()
    with c_im:
        e_imei = st.text_input("IMEI", value=rast.get("imei") or "", key=f"m_er_imei_{rid}_{nonce}").strip()

    c1, c2 = st.columns(2)
    with c1:
        e_orig = st.selectbox("Empresa Origem", op_orig, index=op_orig.index(orig_atual), key=f"m_er_orig_{rid}_{nonce}")
    with c2:
        e_mod = st.text_input("Modelo", value=rast.get("modelo") or "", key=f"m_er_mod_{rid}_{nonce}").strip()

    if st_atual == "Instalado":
        op_st = ["Instalado", "Na Central", "Defeito"]
    else:
        op_st = ["Na Central", "Com Prestador", "Defeito"]
    e_st = st.selectbox("Status", op_st, index=op_st.index(st_atual) if st_atual in op_st else 0, key=f"m_er_st_{rid}_{nonce}")

    e_prest = rast.get("prestador_nome")
    if e_st == "Com Prestador":
        externos = listar_prestadores_externos_ativos(prestadores)
        op_pr = [p["nome"].strip() for p in externos if (p.get("nome") or "").strip()]
        if e_prest and e_prest not in op_pr:
            op_pr.append(e_prest)
        if op_pr:
            idx_p = op_pr.index(e_prest) if e_prest in op_pr else 0
            e_prest = st.selectbox("👷 Com o Prestador", op_pr, index=idx_p, key=f"m_er_pr_{rid}_{nonce}")
        else:
            st.warning("Nenhum prestador externo ativo cadastrado.")
            e_prest = None
    elif e_st == "Na Central":
        e_prest = None

    e_obs = st.text_area("📝 Observação", value=rast.get("observacao") or "", height=68, key=f"m_er_obs_{rid}_{nonce}").strip()

    conf_del_r = f"m_del_rast_{rid}_{nonce}"
    b1, b2 = st.columns([2.2, 1.0])
    with b1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        if st.button("💾 Salvar", key=f"m_er_save_{rid}_{nonce}", type="primary", use_container_width=True):
            if not e_cid and not e_imei:
                st.warning("Informe pelo menos o ID ou o IMEI.")
                return
            if e_st == "Com Prestador" and not e_prest:
                st.warning("Selecione um prestador.")
                return
            upd = {
                "codigo_id": e_cid or None,
                "imei": e_imei or None,
                "empresa_origem": e_orig,
                "modelo": e_mod or None,
                "status": e_st,
                "prestador_nome": e_prest if e_st in ("Com Prestador", "Instalado") else None,
                "observacao": e_obs or None,
            }
            if e_st == "Na Central":
                upd["data_transferencia"] = None
                upd["vistoria_id"] = None
                upd["placa_veiculo"] = None
                upd["cliente_nome"] = None
                upd["data_instalacao"] = None
            elif e_st == "Com Prestador" and (st_atual != "Com Prestador" or e_prest != rast.get("prestador_nome")):
                upd["data_transferencia"] = datetime.now(timezone.utc).isoformat()
            elif e_st == "Defeito":
                upd["vistoria_id"] = None
                upd["placa_veiculo"] = None
                upd["cliente_nome"] = None
                upd["data_instalacao"] = None

            try:
                supabase.table("vistorias_rastreadores").update(upd).eq("id", rid).execute()
                limpar_cache_rastreadores()
                st.session_state.aviso_sucesso = f"Rastreador ({fmt_identificacao_rastreador(e_cid, e_imei)}) atualizado!"
                st.rerun()
            except Exception as e:
                if "duplicate key" in str(e).lower():
                    st.error("Já existe outro equipamento com esse IMEI.")
                else:
                    st.error(f"Erro ao atualizar: {e}")
    with b2:
        render_html('<span class="marker-red marker-hidden"></span>')
        st.button(
            "🗑️ Excluir",
            key=f"m_er_del_{rid}_{nonce}",
            on_click=_cb_set_state,
            args=("confirmacao_pendente", conf_del_r),
            use_container_width=True,
        )

    if render_caixa_confirmacao(
        conf_del_r,
        f"⚠️ Excluir o rastreador ({ident_r})?",
        "Ele será removido permanentemente do estoque.",
        rotulo_sim="🗑️ Sim, excluir",
        cor_sim="red",
    ):
        try:
            supabase.table("vistorias_rastreadores").delete().eq("id", rid).execute()
            limpar_cache_rastreadores()
            st.session_state.aviso_sucesso = f"Rastreador ({ident_r}) removido do estoque."
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao excluir rastreador: {e}")


def tela_estoque():
    mostrar_aviso_pendente()

    modo_prest = eh_modo_prestador()
    nome_prest_logado = (st.session_state.get("prestador_logado_nome") or "").strip()
    nome_prest_low = nome_prest_logado.lower()

    empresas = carregar_empresas()
    mapa_empresas = {e["nome"]: e for e in empresas}
    empresas_instaladoras = listar_empresas_instaladoras(empresas)
    equipamentos_todos = carregar_rastreadores()

    # Visão dedicada do Prestador (somente seus aparelhos em posse ou já instalados por ele)
    if modo_prest:
        meus = [
            r for r in equipamentos_todos
            if (r.get("prestador_nome") or "").strip().lower() == nome_prest_low
        ]
        comigo = [r for r in meus if r.get("status") == "Com Prestador"]
        instalados_p = [r for r in meus if r.get("status") == "Instalado"]

        render_html(
            f"""
            <div class="cv-hero-purple">
                <div class="cv-hero-label">📡 Meu Estoque de Rastreadores</div>
                <div class="cv-hero-value">{len(comigo)} disponível(is)</div>
                <div class="cv-hero-sub">Ao finalizar uma OS de Instalação, escolha o rastreador correspondente à empresa para dar baixa automática.</div>
                <div class="cv-pill-row">
                    <span class="cv-pill-light">Comigo: {len(comigo)}</span>
                    <span class="cv-pill-green">✓ Instalados: {len(instalados_p)}</span>
                </div>
            </div>
            """
        )

        if st.session_state.est_filtro not in ("Comigo", "Instalados"):
            st.session_state.est_filtro = "Comigo"

        p1, p2 = st.columns(2)
        for idx, (col, ch_p, lbl_p) in enumerate(
            [(p1, "Comigo", f"📦 Comigo ({len(comigo)})"), (p2, "Instalados", f"✅ Instalados ({len(instalados_p)})")]
        ):
            with col:
                if idx == 0:
                    render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
                if st.button(
                    lbl_p,
                    key=f"est_p_flt_{ch_p}",
                    type="primary" if st.session_state.est_filtro == ch_p else "secondary",
                    use_container_width=True,
                ):
                    st.session_state.est_filtro = ch_p
                    st.rerun()

        termo_p = st.text_input(
            "Pesquisar estoque prestador",
            placeholder="🔍 Pesquisar ID, IMEI, modelo, empresa ou placa...",
            label_visibility="collapsed",
            key="busca_est_prest",
        ).strip()

        lista_p = comigo if st.session_state.est_filtro == "Comigo" else instalados_p
        if termo_p:
            lista_p = [r for r in lista_p if corresponde_busca(r, termo_p)]

        if not lista_p:
            st.info(
                "Nenhum rastreador sob sua responsabilidade no momento."
                if st.session_state.est_filtro == "Comigo"
                else "Nenhum rastreador instalado encontrado."
            )
            return

        for r in lista_p:
            orig = r.get("empresa_origem") or ""
            b_cls = "cv-badge-red" if "sat" in orig.lower() else "cv-badge-purple"
            badge_orig = html_badge_empresa(orig, mapa_empresas, b_cls)
            ident_r = fmt_identificacao_rastreador(r.get("codigo_id"), r.get("imei"))
            mod_p = f"Modelo: {esc(r.get('modelo'))} • " if (r.get("modelo") or "").strip() else ""
            if r.get("status") == "Instalado":
                st_badge = f'<span class="cv-badge-green">✅ Instalado • OS #{r.get("vistoria_id") or "-"}</span>'
                det = f"{mod_p}🚗 <strong>{esc(r.get('placa_veiculo') or '-')}</strong> ({esc(r.get('cliente_nome') or '-')}) • {fmt_data_br(r.get('data_instalacao'))}"
                card_cls = "cv-card-green"
            else:
                st_badge = '<span class="cv-badge-amber">📦 Disponível p/ Instalação</span>'
                det = f"{mod_p}Entregue em {fmt_data_br(r.get('data_transferencia'))}"
                card_cls = "cv-card-booked-red" if "sat" in orig.lower() else "cv-card-booked"

            render_html(
                f"""
                <div class="{card_cls}">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
                        <span class="cv-card-title">📡 {esc(ident_r)}</span>
                        <div style="display:flex;gap:5px;flex-wrap:wrap;">{badge_orig}{st_badge}</div>
                    </div>
                    <div class="cv-card-sub">{det}</div>
                </div>
                """
            )
            render_html('<div class="cv-card-sep"></div>')
        return

    # Visão completa do ADM
    prestadores = carregar_prestadores()
    externos_ativos = listar_prestadores_externos_ativos(prestadores)

    c_central = [r for r in equipamentos_todos if r.get("status") == "Na Central"]
    c_prest = [r for r in equipamentos_todos if r.get("status") == "Com Prestador"]
    c_inst = [r for r in equipamentos_todos if r.get("status") == "Instalado"]
    c_def = [r for r in equipamentos_todos if r.get("status") == "Defeito"]

    disp_por_orig = {}
    for r in c_central + c_prest:
        orig_k = (r.get("empresa_origem") or "Outros").strip()
        disp_por_orig[orig_k] = disp_por_orig.get(orig_k, 0) + 1
    resumo_orig_txt = " • ".join(f"{k}: {v}" for k, v in sorted(disp_por_orig.items()))
    sub_hero_est = (
        f"Disponíveis p/ instalação ({len(c_central) + len(c_prest)}): {resumo_orig_txt}"
        if resumo_orig_txt
        else "Cadastre os rastreadores da AD Rastreamento ou SAT Company para controlar o estoque."
    )

    pill_def = f'<span class="cv-badge-danger">⚠️ Defeito: {len(c_def)}</span>' if c_def else ""
    render_html(
        f"""
        <div class="cv-hero-purple">
            <div class="cv-hero-label">📡 Estoque de Rastreadores</div>
            <div class="cv-hero-value">{len(equipamentos_todos)} aparelho(s)</div>
            <div class="cv-hero-sub">{esc(sub_hero_est)}</div>
            <div class="cv-pill-row">
                <span class="cv-pill-light">Central (AD): {len(c_central)}</span>
                <span class="cv-pill-light">Prestadores: {len(c_prest)}</span>
                <span class="cv-pill-green">✓ Instalados: {len(c_inst)}</span>
                {pill_def}
            </div>
        </div>
        """
    )

    a1, a2 = st.columns([1.6, 1.4])
    with a1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        render_html('<span class="marker-hero-cta marker-hidden"></span>')
        if st.button("+ Cadastrar Rastreador", key="btn_est_novo", use_container_width=True):
            modal_cadastrar_rastreador(empresas_instaladoras, equipamentos_todos, nonce=proximo_nonce())
    with a2:
        render_html('<span class="marker-lavender marker-hidden"></span>')
        if st.button(
            "⇄ Transferir em Lote",
            key="btn_est_tr_lote",
            disabled=(not c_central or not externos_ativos),
            use_container_width=True,
        ):
            modal_transferir_lote_rastreadores(c_central, prestadores, nonce=proximo_nonce())

    termo_est = st.text_input(
        "Pesquisar estoque",
        placeholder="🔍 Pesquisar ID, IMEI, modelo, empresa, prestador ou placa...",
        label_visibility="collapsed",
        key="busca_est_adm",
    ).strip()

    if st.session_state.est_filtro not in ("Na Central", "Com Prestador", "Instalado", "Defeito"):
        st.session_state.est_filtro = "Na Central"

    if termo_est:
        lista_exibir = [r for r in equipamentos_todos if corresponde_busca(r, termo_est)]
        render_html(f'<div class="cv-day-summary-slim">🔍 Busca por "{esc(termo_est)}" • {len(lista_exibir)} aparelho(s)</div>')
    else:
        ef1, ef2, ef3, ef4 = st.columns(4)
        for idx, (col, ch_e, lbl_e) in enumerate(
            [
                (ef1, "Na Central", f"Central ({len(c_central)})"),
                (ef2, "Com Prestador", f"Técnicos ({len(c_prest)})"),
                (ef3, "Instalado", f"Instalados ({len(c_inst)})"),
                (ef4, "Defeito", f"Defeito ({len(c_def)})"),
            ]
        ):
            with col:
                if idx == 0:
                    render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
                if st.button(
                    lbl_e,
                    key=f"est_flt_{ch_e}",
                    type="primary" if st.session_state.est_filtro == ch_e else "secondary",
                    use_container_width=True,
                ):
                    st.session_state.est_filtro = ch_e
                    st.session_state.confirmacao_pendente = None
                    st.rerun()

        mapa_listas = {
            "Na Central": c_central,
            "Com Prestador": c_prest,
            "Instalado": c_inst,
            "Defeito": c_def,
        }
        lista_exibir = mapa_listas[st.session_state.est_filtro]

        origs_presentes = sorted({(r.get("empresa_origem") or "").strip() for r in lista_exibir if (r.get("empresa_origem") or "").strip()})
        if st.session_state.est_filtro == "Com Prestador":
            prests_presentes = sorted({(r.get("prestador_nome") or "").strip() for r in lista_exibir if (r.get("prestador_nome") or "").strip()})
            if len(prests_presentes) > 1 or len(origs_presentes) > 1:
                cf_e1, cf_e2 = st.columns(2)
                with cf_e1:
                    f_orig_e = st.selectbox("Empresa", ["Todas"] + origs_presentes, key="est_f_orig_p")
                with cf_e2:
                    f_pr_e = st.selectbox("Prestador", ["Todos"] + prests_presentes, key="est_f_pr_p")
                if f_orig_e != "Todas":
                    lista_exibir = [r for r in lista_exibir if (r.get("empresa_origem") or "").strip() == f_orig_e]
                if f_pr_e != "Todos":
                    lista_exibir = [r for r in lista_exibir if (r.get("prestador_nome") or "").strip() == f_pr_e]
        elif len(origs_presentes) > 1:
            f_orig_e = st.selectbox("Filtrar por Empresa Proprietária", ["Todas"] + origs_presentes, key=f"est_f_orig_{st.session_state.est_filtro}")
            if f_orig_e != "Todas":
                lista_exibir = [r for r in lista_exibir if (r.get("empresa_origem") or "").strip() == f_orig_e]

    if not lista_exibir:
        st.info("Nenhum rastreador encontrado nesta lista.")
        return

    for r in lista_exibir:
        rid = r["id"]
        orig = r.get("empresa_origem") or ""
        eh_sat = "sat" in orig.lower()
        badge_orig = html_badge_empresa(orig, mapa_empresas, "cv-badge-red" if eh_sat else "cv-badge-purple")
        st_r = r.get("status") or "Na Central"
        ident_r = fmt_identificacao_rastreador(r.get("codigo_id"), r.get("imei"))
        mod_txt = f"Modelo: {esc(r.get('modelo'))} • " if (r.get("modelo") or "").strip() else ""
        obs_r = (r.get("observacao") or "").strip()
        obs_html = f'<div class="cv-card-sub">📝 {esc(obs_r)}</div>' if obs_r else ""

        if st_r == "Na Central":
            st_badge = '<span class="cv-badge-green">🟢 Na Central (AD)</span>'
            det = f"{mod_txt}Cadastrado em {fmt_data_br(r.get('data_cadastro'))}"
            card_cls = "cv-card-booked-red" if eh_sat else "cv-card-booked"
            title_cls, sub_cls = "cv-card-title", "cv-card-sub"
        elif st_r == "Com Prestador":
            st_badge = f'<span class="cv-badge-amber">👷 Com {esc(r.get("prestador_nome") or "-")}</span>'
            det = f"{mod_txt}Entregue em {fmt_data_br(r.get('data_transferencia'))}"
            card_cls = "cv-card-pre"
            title_cls, sub_cls = "cv-card-title", "cv-card-sub"
        elif st_r == "Instalado":
            prest_i = f" • 👷 {esc(r.get('prestador_nome'))}" if (r.get("prestador_nome") or "").strip() else ""
            st_badge = f'<span class="cv-badge-green">✅ Instalado • OS #{r.get("vistoria_id") or "-"}</span>'
            det = (
                f"{mod_txt}🚗 <strong>{esc(r.get('placa_veiculo') or '-')}</strong> ({esc(r.get('cliente_nome') or '-')})"
                f"{prest_i} • {fmt_data_br(r.get('data_instalacao'))}"
            )
            card_cls = "cv-card-green"
            title_cls, sub_cls = "cv-card-green-title", "cv-card-green-sub"
        else:
            st_badge = '<span class="cv-badge-danger">⚠️ Com Defeito</span>'
            det = f"{mod_txt}Cadastrado em {fmt_data_br(r.get('data_cadastro'))}"
            card_cls = "cv-card-late"
            title_cls, sub_cls = "cv-card-late-title", "cv-card-late-sub"

        render_html(
            f"""
            <div class="{card_cls}">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span class="{title_cls}">📡 {esc(ident_r)}</span>
                    <div style="display:flex;gap:5px;flex-wrap:wrap;">{badge_orig}{st_badge}</div>
                </div>
                <div class="{sub_cls}">{det}</div>
                {obs_html}
            </div>
            """
        )

        if st_r == "Na Central":
            b1, b2 = st.columns([2.2, 1.0])
            with b1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                if st.button("⇄ Transferir p/ Prestador", key=f"est_tr_{rid}", type="primary", use_container_width=True):
                    modal_transferir_rastreador(r, prestadores, nonce=proximo_nonce())
            with b2:
                if st.button("⚙️ Editar", key=f"est_ed_{rid}", use_container_width=True):
                    modal_editar_rastreador(r, empresas_instaladoras, prestadores, nonce=proximo_nonce())
        elif st_r == "Com Prestador":
            b1, b2 = st.columns([2.2, 1.0])
            with b1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                if st.button("↩️ Devolver p/ Central", key=f"est_dev_{rid}", use_container_width=True):
                    try:
                        supabase.table("vistorias_rastreadores").update(
                            {"status": "Na Central", "prestador_nome": None, "data_transferencia": None}
                        ).eq("id", rid).execute()
                        limpar_cache_rastreadores()
                        st.session_state.aviso_sucesso = f"Rastreador ({ident_r}) devolvido para a Central (AD)!"
                        st.rerun()
                    except Exception as e:
                        st.error(f"Erro ao devolver rastreador: {e}")
            with b2:
                if st.button("⚙️ Editar", key=f"est_ed_{rid}", use_container_width=True):
                    modal_editar_rastreador(r, empresas_instaladoras, prestadores, nonce=proximo_nonce())
        elif st_r == "Defeito":
            b1, b2 = st.columns([2.2, 1.0])
            with b1:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                render_html('<span class="marker-green marker-hidden"></span>')
                if st.button("🟢 Voltar p/ Central", key=f"est_fix_{rid}", use_container_width=True):
                    try:
                        supabase.table("vistorias_rastreadores").update(
                            {"status": "Na Central", "prestador_nome": None}
                        ).eq("id", rid).execute()
                        limpar_cache_rastreadores()
                        st.session_state.aviso_sucesso = f"Rastreador ({ident_r}) retornou à Central!"
                        st.rerun()
                    except Exception as e:
                        st.error(f"Erro ao atualizar: {e}")
            with b2:
                if st.button("⚙️ Editar", key=f"est_ed_{rid}", use_container_width=True):
                    modal_editar_rastreador(r, empresas_instaladoras, prestadores, nonce=proximo_nonce())
        else:
            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("⚙️ Detalhes / Editar", key=f"est_ed_{rid}", use_container_width=True):
                modal_editar_rastreador(r, empresas_instaladoras, prestadores, nonce=proximo_nonce())

        render_html('<div class="cv-card-sep"></div>')


# =========================================================
# TELA 4: EMPRESAS PARCEIRAS & PRESTADORES (ADM)
# =========================================================
def tela_empresas():
    mostrar_aviso_pendente()

    t1, t2 = st.columns(2)
    with t1:
        render_html('<span class="cv-filter-row-marker marker-hidden"></span>')
        if st.button(
            "🏢 Empresas Parceiras",
            key="sub_tab_emp",
            type="primary" if st.session_state.emp_subaba == "Empresas" else "secondary",
            use_container_width=True,
        ):
            st.session_state.emp_subaba = "Empresas"
            st.session_state.confirmacao_pendente = None
            st.rerun()
    with t2:
        if st.button(
            "👷 Prestadores",
            key="sub_tab_prest",
            type="primary" if st.session_state.emp_subaba == "Prestadores" else "secondary",
            use_container_width=True,
        ):
            st.session_state.emp_subaba = "Prestadores"
            st.session_state.confirmacao_pendente = None
            st.rerun()

    if st.session_state.emp_subaba == "Prestadores":
        prestadores = carregar_prestadores()
        render_html(f'<div class="cv-day-summary-slim">👷 Prestadores de Serviço • {len(prestadores)} cadastrado(s)</div>')

        render_html('<span class="marker-hero-cta marker-hidden"></span>')
        if st.button("+ Adicionar Novo Prestador", key="btn_open_modal_novo_prest", use_container_width=True):
            modal_prestador(None, nonce=proximo_nonce())

        render_html('<div class="cv-card-sep"></div>')

        for p in prestadores:
            nome_p = (p.get("nome") or "").strip()
            eh_adm = nome_p.lower() == PRESTADOR_PADRAO.lower()
            ativo_p = p.get("ativo", True) is not False
            wa_url = link_whatsapp(p.get("whatsapp", ""))
            wa_html = f'<a class="wa-btn" href="{wa_url}" target="_blank">💬 WhatsApp</a>' if wa_url else ""
            usuario_p = (p.get("usuario") or "").strip()
            tem_senha_p = bool((p.get("senha_hash") or "").strip())

            if eh_adm:
                rep_txt = "Equipe Interna (ADM)"
                badge_p = '<span class="cv-badge-purple">🛡️ Padrão ADM</span>'
                login_badge = ""
            else:
                val_r = float(p.get("valor_repasse") or 0.0)
                if val_r > 0:
                    pad_extra = (
                        f" • Outras: {val_r:.1f}%"
                        if "percent" in str(p.get("tipo_repasse") or "").lower()
                        else f" • Outras: {fmt_moeda(val_r)}"
                    )
                else:
                    pad_extra = ""
                rep_txt = f"Repasse editável por OS (Stylus R$ 19 • ABG R$ 19,50 • Inst. R$ 50 • Manut./Ret. R$ 30{pad_extra})"
                badge_p = '<span class="cv-badge-green">Ativo</span>' if ativo_p else '<span class="cv-badge-amber">Inativo</span>'
                if usuario_p and tem_senha_p:
                    login_badge = f'<span class="cv-badge-prest">🔑 Login: {esc(usuario_p)}</span>'
                else:
                    login_badge = '<span class="cv-badge-amber">⚠️ Sem login</span>'

            render_html(
                f"""
                <div class="cv-card">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
                        <div style="flex:1;min-width:180px;">
                            <div class="cv-card-title">👷 {esc(nome_p)}</div>
                            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:5px;">
                                {badge_p}
                                <span class="cv-badge-amber">{esc(p.get('especialidade') or 'Ambos')}</span>
                                {login_badge}
                            </div>
                            <div class="cv-card-sub">{esc(rep_txt)}</div>
                        </div>
                        <div>{wa_html}</div>
                    </div>
                </div>
                """
            )
            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("⚙️ Editar prestador / acesso", key=f"btn_ed_prest_{p.get('id') or nome_p}", use_container_width=True):
                modal_prestador(p, nonce=proximo_nonce())
            render_html('<div class="cv-card-sep"></div>')
        return

    empresas = carregar_empresas()
    mapa_empresas = {e["nome"]: e for e in empresas}
    render_html(f'<div class="cv-day-summary-slim">🤝 Empresas Parceiras • {len(empresas)} cadastrada(s)</div>')

    render_html('<span class="marker-hero-cta marker-hidden"></span>')
    if st.button("+ Adicionar Nova Empresa", key="btn_open_modal_nova_emp", use_container_width=True):
        modal_empresa(None, nonce=proximo_nonce())

    render_html('<div class="cv-card-sep"></div>')

    if not empresas:
        st.info("Nenhuma empresa cadastrada ainda. Toque no botão acima para adicionar.")
        return

    for emp in empresas:
        wa_url = link_whatsapp(emp.get("whatsapp", ""))
        wa_html = f'<a class="wa-btn" href="{wa_url}" target="_blank">💬 WhatsApp</a>' if wa_url else ""
        cat_emp = emp.get("categoria_servico") or "Vistoria"
        sem_fin_emp = bool(emp.get("sem_financeiro"))
        tipos_label = emp.get("tipo_vistoria") or opcoes_por_categoria(cat_emp)[0]

        if cat_emp == "Ambos":
            cat_badge = '<span class="cv-badge-combo">🔄 Vistoria e Rastreamento</span>'
        elif cat_emp == "Rastreamento":
            cat_badge = '<span class="cv-badge-red">📡 Rastreamento</span>'
        else:
            cat_badge = '<span class="cv-badge-purple">🔍 Vistoria</span>'

        if sem_fin_emp:
            fin_txt = "Somente Agenda (Sem Cobrança • Repasse livre por OS)"
        elif cat_emp == "Rastreamento":
            fin_txt = "Instalação R$ 50 • Manut./Retirada R$ 30 (editável)"
        else:
            fin_txt = f"Paga dia {int(emp.get('dia_pagamento') or 15):02d} • {fmt_moeda(emp.get('valor_padrao', 0))}"

        titulo_emp_html = html_titulo_empresa(emp["nome"], mapa_empresas)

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
        if st.button("⚙️ Editar / Excluir", key=f"btn_ed_emp_{emp['id']}", use_container_width=True):
            modal_empresa(emp, nonce=proximo_nonce())

        render_html('<div class="cv-card-sep"></div>')


# =========================================================
# TELA 5: FINANCEIRO (A RECEBER + ACERTO / BAIXA DE REPASSES)
# =========================================================
def _render_bloco_acerto_repasses(
    vists_escopo_todas: list,
    mapa_prest: dict,
    mapa_empresas: dict,
    nomes_empresas: list,
    nomes_prestadores: list,
    ponto_base: str,
    titulo_mes: str,
    ano_ref: int,
    mes_ref: int,
    filtro_sel: str,
):
    grupos_rep = {}
    for v in vists_escopo_todas:
        rn = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
        if rn.lower() == PRESTADOR_PADRAO.lower():
            continue
        p_obj = mapa_prest.get(rn) or {"nome": rn, "tipo_repasse": "Fixo", "valor_repasse": 0.0}
        rv = obter_repasse_os(v, p_obj)
        if rv <= 0:
            continue
        sr = status_repasse_os(v, rv)
        grp = grupos_rep.setdefault(rn, {"p_obj": p_obj, "pend": [], "pagos": [], "todas": []})
        grp["todas"].append((v, rv, sr))
        if sr == "Pago":
            grp["pagos"].append((v, rv))
        else:
            grp["pend"].append((v, rv))

    if not grupos_rep:
        if filtro_sel != "Todos" and filtro_sel.lower() != PRESTADOR_PADRAO.lower():
            st.caption("Nenhum repasse lançado para este prestador neste mês.")
        return

    st.markdown("#### 💸 Repasses a Pagar / Pagos (Prestadores)")

    for nome_p, grp in sorted(grupos_rep.items(), key=lambda kv: kv[0].lower()):
        p_obj = grp["p_obj"]
        lista_pend = grp["pend"]
        lista_pagos = grp["pagos"]
        total_pend_p = sum(rv for _, rv in lista_pend)
        total_pago_p = sum(rv for _, rv in lista_pagos)
        nome_p_slug = re.sub(r"\W+", "_", nome_p)
        uid_rep_base = f"rep_{nome_p_slug}_{filtro_sel}_{ano_ref}_{mes_ref}"

        # Card de repasse PENDENTE (A Pagar)
        if lista_pend:
            qtd_pp = len(lista_pend)
            render_html(
                f"""
                <div class="cv-card">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                            <span class="cv-card-title">👷 {esc(nome_p)}</span>
                            <span class="cv-badge-amber">A Pagar</span>
                        </div>
                        <span style="font-weight:800;font-size:1.12rem;color:var(--text);">{fmt_moeda(total_pend_p)}</span>
                    </div>
                    <div class="cv-card-sub" style="margin-top:6px;">{qtd_pp} serviço(s) pendente(s) de acerto com o prestador</div>
                </div>
                """
            )

            col_pg, col_pdf_p = st.columns([3.0, 1.0])
            with col_pg:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                render_html('<span class="marker-green marker-hidden"></span>')
                conf_pagar_rep = f"conf_pg_rep_{uid_rep_base}"
                if st.button("✓ Marcar Repasse como Pago", key=f"btn_pg_{uid_rep_base}", use_container_width=True):
                    st.session_state.confirmacao_pendente = conf_pagar_rep
                    st.rerun()
            with col_pdf_p:
                if PDF_DISPONIVEL:
                    chave_pdf_rp = f"pdf_rp_{uid_rep_base}"
                    if chave_pdf_rp in st.session_state.pdfs_prest_prontos:
                        arq_rp = re.sub(r"\W+", "_", nome_p)
                        st.download_button(
                            "⬇️ Baixar",
                            data=st.session_state.pdfs_prest_prontos[chave_pdf_rp],
                            file_name=f"repasse_{arq_rp}_{ano_ref}_{mes_ref:02d}.pdf",
                            mime="application/pdf",
                            key=f"dl_{chave_pdf_rp}",
                            use_container_width=True,
                        )
                    else:
                        if st.button("📄 PDF", key=f"gen_{chave_pdf_rp}", use_container_width=True):
                            st.session_state.pdfs_prest_prontos[chave_pdf_rp] = gerar_pdf_prestador(
                                [v for v, _, _ in grp["todas"]],
                                p_obj,
                                titulo_mes,
                            )
                            st.rerun()

            if render_caixa_confirmacao(
                f"conf_pg_rep_{uid_rep_base}",
                f"⚠️ Confirmar pagamento de {fmt_moeda(total_pend_p)} para {nome_p}?",
                f"{qtd_pp} OS pendente(s) serão marcadas como Repasse Pago na data de hoje ({hoje_br().strftime('%d/%m/%Y')}).",
                rotulo_sim="✓ Sim, marcar pago",
                cor_sim="green",
            ):
                try:
                    hoje_iso = hoje_br().isoformat()
                    for v_item, rv_item in lista_pend:
                        upd_r = {
                            "status_repasse": "Pago",
                            "data_pagamento_repasse": hoje_iso,
                        }
                        if v_item.get("valor_repasse") is None:
                            upd_r["valor_repasse"] = float(rv_item)
                        supabase.table("vistorias").update(upd_r).eq("id", v_item["id"]).execute()
                    limpar_cache_vistorias()
                    st.session_state.aviso_sucesso = f"Repasse de {fmt_moeda(total_pend_p)} marcado como Pago para {nome_p}!"
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao dar baixa no repasse: {e}")

        # Card de repasse JÁ PAGO
        if lista_pagos:
            qtd_pg = len(lista_pagos)
            datas_pg = [v.get("data_pagamento_repasse") for v, _ in lista_pagos if v.get("data_pagamento_repasse")]
            dt_pg_lbl = fmt_data_curta(max(datas_pg)) if datas_pg else "-"
            render_html(
                f"""
                <div class="cv-card-green">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                            <span class="cv-card-green-title">👷 {esc(nome_p)}</span>
                            <span class="cv-badge-green">✓ Repasse pago em {dt_pg_lbl}</span>
                        </div>
                        <span class="cv-card-green-title">{fmt_moeda(total_pago_p)}</span>
                    </div>
                    <div class="cv-card-green-sub">{qtd_pg} serviço(s) já acertado(s)</div>
                </div>
                """
            )
            conf_est_rep = f"conf_est_rep_{uid_rep_base}"
            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button(f"↩️ Desfazer baixa do repasse ({nome_p})", key=f"btn_est_rep_{uid_rep_base}", use_container_width=True):
                st.session_state.confirmacao_pendente = conf_est_rep
                st.rerun()

            if render_caixa_confirmacao(
                conf_est_rep,
                f"⚠️ Desfazer baixa de repasse para {nome_p}?",
                f"{qtd_pg} OS ({fmt_moeda(total_pago_p)}) voltarão como Repasse Pendente (A Pagar).",
                rotulo_sim="↩️ Sim, desfazer baixa",
                cor_sim="red",
            ):
                try:
                    supabase.table("vistorias").update(
                        {"status_repasse": "Pendente", "data_pagamento_repasse": None}
                    ).in_("id", [v["id"] for v, _ in lista_pagos]).execute()
                    limpar_cache_vistorias()
                    st.session_state.aviso_sucesso = f"Baixa de repasse de {nome_p} desfeita."
                    st.rerun()
                except Exception as e:
                    st.error(f"Erro ao desfazer baixa do repasse: {e}")

        # Detalhamento das OS do prestador
        with st.expander(f"📋 Ver / Editar OS de {nome_p} ({len(grp['todas'])})", expanded=False):
            for v_it, rv_it, sr_it in grp["todas"]:
                st_tag = "✓ Pago" if sr_it == "Pago" else "⏳ A pagar"
                c_txt, c_ed = st.columns([3.3, 1.0])
                with c_txt:
                    render_html(
                        f'<div style="font-size:0.83rem;line-height:1.35;padding:3px 0;">'
                        f'<strong>OS #{v_it["id"]}</strong> • {fmt_data_curta(v_it.get("data_vistoria"))} • '
                        f'{esc(v_it.get("empresa_nome"))} • {esc(v_it.get("veiculo"))} ({esc(v_it.get("placa"))})<br>'
                        f'<span style="color:var(--muted);">Repasse: <strong>{fmt_moeda(rv_it)}</strong> ({st_tag})</span></div>'
                    )
                with c_ed:
                    if st.button("✏️ Editar", key=f"ed_rep_os_{uid_rep_base}_{v_it['id']}", use_container_width=True):
                        modal_detalhes_os(
                            v_it,
                            mapa_empresas,
                            nomes_empresas,
                            nomes_prestadores,
                            ponto_base=ponto_base,
                            nonce=proximo_nonce(),
                        )

        render_html('<div class="cv-card-sep"></div>')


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
            st.session_state.confirmacao_pendente = None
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
            st.session_state.confirmacao_pendente = None
            st.rerun()

    ponto_base = (carregar_perfil().get("ponto_base") or "").strip()
    vistorias_mes_todas = carregar_vistorias(st.session_state.fin_ano, st.session_state.fin_mes)

    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    dias_pgto = {e["nome"]: int(e.get("dia_pagamento") or 15) for e in empresas}

    prestadores = carregar_prestadores()
    nomes_prestadores = listar_nomes_prestadores(prestadores)
    mapa_prest = {(p.get("nome") or "").strip(): p for p in prestadores if (p.get("nome") or "").strip()}

    opcoes_filtro_prest = ["Todos", PRESTADOR_PADRAO]
    for p in prestadores:
        np = (p.get("nome") or "").strip()
        if np and np not in opcoes_filtro_prest:
            opcoes_filtro_prest.append(np)
    for v in vistorias_mes_todas:
        np = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
        if np and np not in opcoes_filtro_prest:
            opcoes_filtro_prest.append(np)

    if st.session_state.fin_filtro_prest not in opcoes_filtro_prest:
        st.session_state.fin_filtro_prest = "Todos"

    filtro_sel = st.selectbox(
        "👷 Filtrar Financeiro por Responsável",
        opcoes_filtro_prest,
        index=opcoes_filtro_prest.index(st.session_state.fin_filtro_prest),
        key="fin_sel_responsavel",
    )
    if filtro_sel != st.session_state.fin_filtro_prest:
        st.session_state.fin_filtro_prest = filtro_sel
        st.rerun()

    if filtro_sel == "Todos":
        vists_escopo_todas = vistorias_mes_todas
    else:
        vists_escopo_todas = [
            v for v in vistorias_mes_todas
            if (v.get("prestador_nome") or PRESTADOR_PADRAO).strip() == filtro_sel
        ]

    vistorias = [v for v in vists_escopo_todas if v.get("status_pagamento") != "Sem Cobrança"]
    pendentes = [v for v in vistorias if v.get("status_pagamento") != "Recebido"]
    recebidas = [v for v in vistorias if v.get("status_pagamento") == "Recebido"]
    total_pendente = sum(float(v.get("valor") or 0) for v in pendentes)
    total_recebido = sum(float(v.get("valor") or 0) for v in recebidas)
    total_faturavel = total_pendente + total_recebido

    total_rep_escopo_pend = 0.0
    total_rep_escopo_pago = 0.0
    for v in vists_escopo_todas:
        rn = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
        rv = obter_repasse_os(v, mapa_prest.get(rn))
        sr = status_repasse_os(v, rv)
        if sr == "Pago":
            total_rep_escopo_pago += rv
        elif sr == "Pendente":
            total_rep_escopo_pend += rv

    rotulo_hero = (
        "💼 Total Líquido a Receber (Empresas)"
        if filtro_sel == "Todos"
        else f"💼 A Receber (Empresas) • {filtro_sel}"
    )

    pill_rep_extra = ""
    if (total_rep_escopo_pend + total_rep_escopo_pago) > 0:
        pill_rep_extra = f'<span class="cv-pill-light">💸 Repasses a Pagar: {fmt_moeda(total_rep_escopo_pend)}</span>'

    render_html(
        f"""
        <div class="cv-hero-purple">
            <div class="cv-hero-label">{esc(rotulo_hero)}</div>
            <div class="cv-hero-value">{fmt_moeda(total_pendente)}</div>
            <div class="cv-hero-sub">{len(vistorias)} Serviços Faturáveis • {len(pendentes)} OS Pendentes • Total do Mês: {fmt_moeda(total_faturavel)}</div>
            <div class="cv-pill-row">
                <span class="cv-pill-light">A Receber: {fmt_moeda(total_pendente)}</span>
                <span class="cv-pill-green">✓ Já Recebido: {fmt_moeda(total_recebido)}</span>
                {pill_rep_extra}
            </div>
        </div>
        """
    )

    if filtro_sel == "Todos":
        resumo_resp = {}
        for v in vistorias_mes_todas:
            rn = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
            p_obj = mapa_prest.get(rn) or {"nome": rn, "tipo_repasse": "Fixo", "valor_repasse": 0.0}
            info_r = resumo_resp.setdefault(
                rn,
                {"qtd": 0, "prod": 0.0, "rep_pend": 0.0, "rep_pago": 0.0, "eh_adm": rn.lower() == PRESTADOR_PADRAO.lower()},
            )
            val_os = 0.0 if v.get("status_pagamento") == "Sem Cobrança" else float(v.get("valor") or 0.0)
            rv = obter_repasse_os(v, p_obj)
            sr = status_repasse_os(v, rv)
            info_r["qtd"] += 1
            info_r["prod"] += val_os
            if sr == "Pago":
                info_r["rep_pago"] += rv
            elif sr == "Pendente":
                info_r["rep_pend"] += rv

        if resumo_resp:
            linhas_div = []
            for rn, inf in sorted(resumo_resp.items(), key=lambda kv: (0 if kv[1]["eh_adm"] else 1, kv[0].lower())):
                if inf["eh_adm"]:
                    tag_r = f'<span class="cv-dist-pill">Produção: {fmt_moeda(inf["prod"])}</span>'
                    icone_r = "🛡️"
                else:
                    tag_r = (
                        f'<span class="cv-dist-pill-closest">'
                        f'A Pagar: {fmt_moeda(inf["rep_pend"])} • Pago: {fmt_moeda(inf["rep_pago"])}'
                        f'</span>'
                    )
                    icone_r = "👷"
                linhas_div.append(
                    f'<div class="cv-route-item"><div>{icone_r} <strong>{esc(rn)}</strong> '
                    f'<span style="color:var(--muted);">({inf["qtd"]} OS)</span></div>{tag_r}</div>'
                )
            render_html(
                f"""
                <div class="cv-prest-summary-box">
                    <div style="font-size:0.84rem;font-weight:800;color:var(--purple-soft-text);margin-bottom:4px;">
                        📊 Divisão por Responsável ({esc(titulo_mes)})
                    </div>
                    {''.join(linhas_div)}
                </div>
                """
            )
    else:
        prest_obj_sel = mapa_prest.get(filtro_sel) or {"nome": filtro_sel, "tipo_repasse": "Fixo", "valor_repasse": 0.0}
        eh_adm_sel = filtro_sel.lower() == PRESTADOR_PADRAO.lower()
        qtd_sem_cob = len(vists_escopo_todas) - len(vistorias)
        extra_sem_cob = f" (+ {qtd_sem_cob} sem cobrança)" if qtd_sem_cob > 0 else ""

        if eh_adm_sel:
            titulo_box = f"🛡️ Produção Interna — {filtro_sel}"
            val_box = fmt_moeda(total_faturavel)
            sub_box = f"{len(vists_escopo_todas)} serviço(s) no mês{extra_sem_cob}"
        else:
            total_rep_sel = total_rep_escopo_pend + total_rep_escopo_pago
            titulo_box = f"👷 Repasse ao Prestador — {filtro_sel}"
            val_box = fmt_moeda(total_rep_escopo_pend)
            sub_box = (
                f"Saldo a pagar • Total no mês: {fmt_moeda(total_rep_sel)} • "
                f"Já pago: {fmt_moeda(total_rep_escopo_pago)} • "
                f"{len(vists_escopo_todas)} serviço(s){extra_sem_cob}"
            )

        render_html(
            f"""
            <div class="cv-prest-summary-box">
                <div style="font-size:0.82rem;font-weight:800;color:var(--purple-soft-text);">{esc(titulo_box)}</div>
                <div class="cv-prest-summary-val">{val_box}</div>
                <div style="font-size:0.82rem;color:var(--text);">{esc(sub_box)}</div>
            </div>
            """
        )

        if PDF_DISPONIVEL and vists_escopo_todas:
            pdf_p_bytes = gerar_pdf_prestador(vists_escopo_todas, prest_obj_sel, titulo_mes)
            nome_arq_p = re.sub(r"\W+", "_", filtro_sel)
            render_html('<span class="marker-hero-cta marker-hidden"></span>')
            st.download_button(
                f"📄 Baixar Laudo PDF de {filtro_sel}",
                data=pdf_p_bytes,
                file_name=f"laudo_{nome_arq_p}_{st.session_state.fin_ano}_{st.session_state.fin_mes:02d}.pdf",
                mime="application/pdf",
                key=f"dl_fin_laudo_{nome_arq_p}_{st.session_state.fin_ano}_{st.session_state.fin_mes}",
                type="primary",
                use_container_width=True,
            )

    _render_bloco_acerto_repasses(
        vists_escopo_todas,
        mapa_prest,
        mapa_empresas,
        nomes_empresas,
        nomes_prestadores,
        ponto_base,
        titulo_mes,
        st.session_state.fin_ano,
        st.session_state.fin_mes,
        filtro_sel,
    )

    st.markdown("#### A Receber por Empresa")
    grupos_pend = {}
    for v in pendentes:
        grupos_pend.setdefault(v["empresa_nome"], []).append(v)

    if not grupos_pend:
        st.info("Nenhum valor pendente de recebimento para este filtro neste mês.")
    else:
        for emp_nome, lista_os in sorted(grupos_pend.items()):
            qtd = len(lista_os)
            soma = sum(float(x.get("valor") or 0) for x in lista_os)
            media = soma / qtd if qtd else 0
            dia_p = dias_pgto.get(emp_nome, 15)
            badge_cls = "cv-badge-purple" if dia_p == 15 else "cv-badge-red"
            titulo_emp_html = html_titulo_empresa(emp_nome, mapa_empresas)
            uid_pend = f"pend_{emp_nome}_{filtro_sel}_{st.session_state.fin_ano}_{st.session_state.fin_mes}"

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
                    <div class="cv-card-sub" style="margin-top:6px;">{qtd} serviço(s) concluído(s) • {fmt_moeda(media)} por OS</div>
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
                    st.session_state.aviso_sucesso = f"Baixa registrada para {emp_nome}!"
                    st.rerun()
            with col_pdf:
                if PDF_DISPONIVEL:
                    chave_pdf_p = f"pdf_p_{uid_pend}"
                    if chave_pdf_p in st.session_state.pdfs_lote_prontos:
                        nome_arq = re.sub(r"\W+", "_", emp_nome)
                        st.download_button(
                            "⬇️ Baixar",
                            data=st.session_state.pdfs_lote_prontos[chave_pdf_p],
                            file_name=f"cobranca_{nome_arq}_{st.session_state.fin_mes:02d}.pdf",
                            mime="application/pdf",
                            key=f"dl_{chave_pdf_p}",
                            use_container_width=True,
                        )
                    else:
                        if st.button("📄 PDF", key=f"gen_{chave_pdf_p}", use_container_width=True):
                            rot_p = emp_nome if filtro_sel == "Todos" else f"{emp_nome} ({filtro_sel})"
                            st.session_state.pdfs_lote_prontos[chave_pdf_p] = gerar_pdf_lote(lista_os, titulo_mes, rot_p)
                            st.rerun()

            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button(f"⚙️ Editar / Excluir OS ({qtd})", key=f"modal_pend_{uid_pend}", use_container_width=True):
                modal_gerenciar_os_empresa(
                    emp_nome,
                    lista_os,
                    mapa_empresas,
                    nomes_empresas,
                    nomes_prestadores,
                    ponto_base,
                    recebida=False,
                    nonce=proximo_nonce(),
                )

            render_html('<div class="cv-card-sep"></div>')

    st.markdown("#### Pagamentos Recebidos")
    grupos_rec = {}
    for v in recebidas:
        grupos_rec.setdefault(v["empresa_nome"], []).append(v)

    if not grupos_rec:
        st.caption("Nenhuma baixa registrada neste mês para este filtro.")
    else:
        for emp_nome, lista_os in sorted(grupos_rec.items()):
            qtd = len(lista_os)
            soma = sum(float(x.get("valor") or 0) for x in lista_os)
            media = soma / qtd if qtd else 0
            datas_rec = [x.get("data_recebimento") for x in lista_os if x.get("data_recebimento")]
            dt_label = fmt_data_curta(max(datas_rec)) if datas_rec else "-"
            titulo_rec_html = html_titulo_empresa(emp_nome, mapa_empresas, titulo_cls="cv-card-green-title")
            uid_rec = f"rec_{emp_nome}_{filtro_sel}_{st.session_state.fin_ano}_{st.session_state.fin_mes}"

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
                    <div class="cv-card-green-sub">{qtd} serviço(s) • {fmt_moeda(media)} por OS</div>
                </div>
                """
            )

            render_html('<span class="marker-drawer marker-hidden"></span>')
            if st.button("⚙️ Gerenciar / Desfazer baixa", key=f"modal_rec_{uid_rec}", use_container_width=True):
                modal_gerenciar_os_empresa(
                    emp_nome,
                    lista_os,
                    mapa_empresas,
                    nomes_empresas,
                    nomes_prestadores,
                    ponto_base,
                    recebida=True,
                    nonce=proximo_nonce(),
                )

            render_html('<div class="cv-card-sep"></div>')

    if PDF_DISPONIVEL and vistorias:
        render_html('<div class="cv-card-sep"></div>')
        chave_pdf_mes = f"pdf_fin_{filtro_sel}_{st.session_state.fin_ano}_{st.session_state.fin_mes}"
        if chave_pdf_mes in st.session_state.pdfs_lote_prontos:
            st.download_button(
                "⬇️ Baixar Relatório Mensal em PDF",
                data=st.session_state.pdfs_lote_prontos[chave_pdf_mes],
                file_name=f"financeiro_{st.session_state.fin_ano}_{st.session_state.fin_mes:02d}.pdf",
                mime="application/pdf",
                type="primary",
                use_container_width=True,
            )
        else:
            if st.button("📄 Gerar Relatório Mensal em PDF", key=f"gen_{chave_pdf_mes}", use_container_width=True):
                rot_fin = "Todas (Financeiro)" if filtro_sel == "Todos" else f"Financeiro ({filtro_sel})"
                st.session_state.pdfs_lote_prontos[chave_pdf_mes] = gerar_pdf_lote(vistorias, titulo_mes, rot_fin)
                st.rerun()


# =========================================================
# TELA 6: PDF (ADM — FILTRO POR EMPRESA, PRESTADOR E STATUS)
# =========================================================
def tela_pdf():
    mostrar_aviso_pendente()

    if not PDF_DISPONIVEL:
        st.warning("Adicione `fpdf2` no seu arquivo `requirements.txt` para habilitar o download de PDFs.")

    ponto_base = (carregar_perfil().get("ponto_base") or "").strip()
    todas = carregar_vistorias()
    empresas = carregar_empresas()
    nomes_empresas = [e["nome"] for e in empresas]
    mapa_empresas = {e["nome"]: e for e in empresas}
    prestadores = carregar_prestadores()
    nomes_prestadores = listar_nomes_prestadores(prestadores)
    mapa_wa_id, mapa_wa_placa = mapear_whatsapps_agendamentos(carregar_agendamentos(apenas_agendadas=False))

    if not todas:
        st.info("Nenhuma vistoria concluída registrada até o momento.")
        return

    termo_pdf = st.text_input(
        "Pesquisar PDF",
        placeholder="🔍 Pesquisar veículo, placa, cliente, prestador, rastreador ou nº da OS...",
        label_visibility="collapsed",
        key="busca_pdf_inteligente",
    ).strip()

    empresas_unicas = ["Todas"] + sorted({v["empresa_nome"] for v in todas})
    prest_unicos = ["Todos"] + sorted({(v.get("prestador_nome") or PRESTADOR_PADRAO).strip() for v in todas})
    f1, f2, f3 = st.columns(3)
    with f1:
        f_emp = st.selectbox("Empresa", empresas_unicas)
    with f2:
        f_prest = st.selectbox("Prestador", prest_unicos)
    with f3:
        f_status = st.selectbox("Status", ["Todos", "Pendente", "Recebido", "Sem Cobrança"])

    filtradas = [
        v for v in todas
        if (f_emp == "Todas" or v["empresa_nome"] == f_emp)
        and (f_prest == "Todos" or (v.get("prestador_nome") or PRESTADOR_PADRAO).strip() == f_prest)
        and (f_status == "Todos" or v.get("status_pagamento") == f_status)
        and corresponde_busca(v, termo_pdf)
    ]

    if PDF_DISPONIVEL and filtradas:
        chave_lote_pdf = f"pdf_tab_{f_emp}_{f_prest}_{f_status}_{len(filtradas)}_{termo_pdf}"
        if chave_lote_pdf in st.session_state.pdfs_lote_prontos:
            st.download_button(
                f"⬇️ Baixar PDF em Lote ({len(filtradas)} OS)",
                data=st.session_state.pdfs_lote_prontos[chave_lote_pdf],
                file_name="relatorio_vistorias_lote.pdf",
                mime="application/pdf",
                type="primary",
                use_container_width=True,
            )
        else:
            if st.button(f"📥 Gerar PDF em Lote ({len(filtradas)} OS)", key=f"gen_{chave_lote_pdf}", type="primary", use_container_width=True):
                rot_emp = f"{f_emp} ({f_prest})" if f_prest != "Todos" else f_emp
                st.session_state.pdfs_lote_prontos[chave_lote_pdf] = gerar_pdf_lote(filtradas, "Relatório Filtrado", rot_emp)
                st.rerun()

    render_html(f'<div class="cv-day-summary-slim">📄 Relatórios em PDF • {len(filtradas)} registro(s)</div>')

    if not filtradas:
        st.info("Nenhuma OS encontrada com os filtros informados.")
        return

    for v in filtradas:
        _render_card_os_concluida(
            v,
            mapa_empresas,
            nomes_empresas,
            nomes_prestadores,
            ponto_base,
            prefixo="pdf_tab",
            mapa_wa_id=mapa_wa_id,
            mapa_wa_placa=mapa_wa_placa,
        )


# =========================================================
# BARRA SUPERIOR E BARRA INFERIOR FIXA (ADM: 7 | PRESTADOR: 4)
# =========================================================
# =========================================================
# TELA ASSISTENTE IA (EXCLUSIVA ADM — GEMINI + FUNCTION CALLING)
# =========================================================
def _parse_data_iso_estrita(texto: str):
    t = str(texto or "").strip()[:10]
    try:
        return datetime.strptime(t, "%Y-%m-%d").date()
    except ValueError:
        return None


def _normalizar_hora_estrita(texto: str) -> str:
    t = str(texto or "").strip().lower().replace("h", ":")
    t = re.sub(r"[^0-9:]", "", t)
    if not t:
        return ""
    if re.fullmatch(r"\d{1,2}", t):
        h, m = int(t), 0
    elif re.fullmatch(r"\d{1,2}:\d{0,2}", t):
        p = t.split(":")
        h = int(p[0])
        m = int(p[1]) if p[1] else 0
    else:
        return ""
    if 0 <= h <= 23 and 0 <= m <= 59:
        return f"{h:02d}:{m:02d}"
    return ""


def _hora_para_min(hhmm: str) -> int:
    try:
        h, m = str(hhmm).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return -1


def _limpar_cache_seguro(nome_func: str, loader_func=None):
    fn = globals().get(nome_func)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass
    if loader_func is not None and hasattr(loader_func, "clear"):
        try:
            loader_func.clear()
        except Exception:
            pass


def _resolver_tabela_e_colunas(chave_cache: str, candidatos: tuple) -> tuple:
    cache = st.session_state.setdefault("_ia_schema_cache", {})
    if chave_cache in cache:
        return cache[chave_cache]
    for tab in candidatos:
        try:
            res = supabase.table(tab).select("*").limit(1).execute()
            cols = set(res.data[0].keys()) if res.data else set()
            cache[chave_cache] = (tab, cols)
            return tab, cols
        except Exception:
            continue
    return candidatos[0], set()


def _escolher_coluna(cols: set, opcoes: tuple, padrao: str = "") -> str:
    if cols:
        for c in opcoes:
            if c in cols:
                return c
        return ""
    return padrao


def _preparar_senha_prestador(senha_plana: str, tab_prest: str, cols_prest: set) -> dict:
    s = str(senha_plana or "").strip()
    if not s:
        return {}
    col_hash = _escolher_coluna(cols_prest, ("senha_hash", "password_hash"))
    col_plain = _escolher_coluna(cols_prest, ("senha", "password"))
    for nome_h in ("_hash_senha_prestador", "hash_senha_prestador", "_hash_senha", "hash_senha", "gerar_hash_senha"):
        fn_h = globals().get(nome_h)
        if callable(fn_h):
            try:
                val_h = fn_h(s)
                if col_hash:
                    return {col_hash: val_h}
                if col_plain:
                    return {col_plain: val_h}
            except Exception:
                pass
    if col_hash:
        import hashlib
        return {col_hash: hashlib.sha256(s.encode("utf-8")).hexdigest()}
    if col_plain:
        return {col_plain: s}
    return {}


def _resolver_empresa_ia(nome_informado: str, empresas: list):
    alvo = normalizar_busca(nome_informado)
    if not alvo:
        return None, ""
    for e in empresas:
        en = (e.get("nome") or "").strip()
        if normalizar_busca(en) == alvo:
            return e, en
    for e in empresas:
        en = (e.get("nome") or "").strip()
        en_norm = normalizar_busca(en)
        if alvo in en_norm or en_norm in alvo:
            return e, en
    if "sat" in alvo:
        for e in empresas:
            en = (e.get("nome") or "").strip()
            if "sat" in normalizar_busca(en):
                return e, en
    if "ad" in alvo and "rastre" in alvo:
        for e in empresas:
            en = (e.get("nome") or "").strip()
            if "ad rastreamento" in normalizar_busca(en):
                return e, en
    return None, str(nome_informado or "").strip()


def _resolver_prestador_ia(nome_informado: str, prestadores: list) -> str:
    alvo = normalizar_busca(nome_informado)
    if not alvo or alvo in ("adm", "ad", "central", "interno", "proprio", "eu", "ad rastreamento adm"):
        return PRESTADOR_PADRAO
    for p in prestadores:
        if p.get("ativo") is False:
            continue
        pn = (p.get("nome") or "").strip()
        if normalizar_busca(pn) == alvo:
            return pn
    for p in prestadores:
        if p.get("ativo") is False:
            continue
        pn = (p.get("nome") or "").strip()
        if alvo in normalizar_busca(pn):
            return pn
    return ""


def _resolver_tipo_servico_ia(texto: str, cat_emp: str, emp_obj: dict) -> str:
    alvo = normalizar_busca(texto)
    if ("instala" in alvo) and ("vistoria" in alvo):
        return "Instalação + Vistoria"
    if "instala" in alvo:
        return "Instalação"
    if "manuten" in alvo:
        return "Manutenção"
    if "retirad" in alvo:
        return "Retirada"
    for op in TIPOS_VISTORIA_OPCOES:
        if normalizar_busca(op) in alvo:
            return op
    opcoes = opcoes_por_categoria(cat_emp)
    if emp_obj and emp_obj.get("tipo_vistoria"):
        return parse_tipos_empresa(emp_obj.get("tipo_vistoria"), cat_emp)[0]
    return opcoes[0]


def _buscar_rastreadores_compativeis(empresa_nome: str, prestador_nome: str, todos_r: list) -> list:
    p_low = str(prestador_nome or "").strip().lower()
    eh_ext = p_low != PRESTADOR_PADRAO.lower()
    comp = [
        r for r in todos_r
        if empresas_rastreador_compativeis(r.get("empresa_origem"), empresa_nome)
        and (
            r.get("status") == "Na Central"
            or (
                r.get("status") == "Com Prestador"
                and ((not eh_ext) or (r.get("prestador_nome") or "").strip().lower() == p_low)
            )
        )
    ]
    comp.sort(
        key=lambda r: (
            (0 if (r.get("status") == "Com Prestador" and (r.get("prestador_nome") or "").strip().lower() == p_low) else 1)
            if eh_ext
            else (0 if r.get("status") == "Na Central" else 1),
            str(r.get("codigo_id") or ""),
            str(r.get("imei") or ""),
        )
    )
    return comp


def _enfileirar_acao_ia(acao: dict) -> int:
    fila = st.session_state.setdefault("ia_acoes_pendentes", [])
    # Evita duplicar edição sobre o mesmo registro na mesma fila
    chave_nova = acao.get("chave_unica")
    if chave_nova:
        fila = [x for x in fila if x.get("chave_unica") != chave_nova]
    fila.append(acao)
    st.session_state["ia_acoes_pendentes"] = fila
    return len(fila)


def _conflito_na_fila_ia(data_iso: str, hora_hhmm: str, ignorar_ag_id=None) -> str:
    alvo_min = _hora_para_min(hora_hhmm)
    if alvo_min < 0:
        return ""
    for item in st.session_state.get("ia_acoes_pendentes") or []:
        t = item.get("tipo")
        if t == "agendar":
            p = item.get("payload") or {}
            d_i, h_i = str(p.get("data_agendamento") or "")[:10], normalizar_hora(p.get("hora_agendamento"))
            desc = f"Novo agendamento ({p.get('veiculo') or ''})"
        elif t == "editar_agendamento" and item.get("mudou_dh"):
            ag_i = item.get("ag") or {}
            if ignorar_ag_id is not None and ag_i.get("id") == ignorar_ag_id:
                continue
            u = item.get("upd") or {}
            d_i, h_i = str(u.get("data_agendamento") or "")[:10], normalizar_hora(u.get("hora_agendamento"))
            desc = f"OS #{ag_i.get('id')} ({ag_i.get('veiculo') or ''})"
        else:
            continue
        if d_i == data_iso:
            m_i = _hora_para_min(h_i)
            if m_i >= 0 and abs(alvo_min - m_i) < 90:
                return f"{h_i} ({desc} já na fila de confirmação)"
    return ""


def _horarios_livres_considerando_fila(ags: list, data_iso: str, ignorar_id=None, feriados=None) -> tuple:
    ocupados, livres = obter_horarios_status(ags, data_iso, ignorar_id=ignorar_id, feriados=feriados)
    livres_filtrados = [h for h in livres if not _conflito_na_fila_ia(data_iso, h, ignorar_ag_id=ignorar_id)]
    return ocupados, livres_filtrados


def _construir_ferramentas_ia(ctx: dict) -> tuple:
    empresas = ctx["empresas"]
    mapa_empresas = ctx["mapa_empresas"]
    prestadores = ctx["prestadores"]
    feriados = ctx["feriados"]

    def consultar_horarios_livres(data_iso: str) -> dict:
        """Consulta horários livres e ocupados para uma data no formato YYYY-MM-DD."""
        dt = _parse_data_iso_estrita(data_iso)
        if not dt:
            return {"erro": "Data inválida. Use YYYY-MM-DD."}
        ags = carregar_agendamentos(apenas_agendadas=False)
        ocupados, livres = _horarios_livres_considerando_fila(ags, dt.isoformat(), feriados=feriados)
        bloq_fer, fer = feriado_bloqueia_data(dt, feriados)
        return {
            "data": dt.isoformat(),
            "data_br": dt.strftime("%d/%m/%Y"),
            "dia_semana": DIAS_SEMANA_COMPLETO[dt.weekday()],
            "domingo_bloqueado": dt.weekday() == 6,
            "feriado_fechado": bool(bloq_fer),
            "feriado_descricao": (fer.get("descricao") if fer else ""),
            "horarios_ocupados": ocupados,
            "horarios_livres": livres,
            "horarios_extras_possiveis": HORARIOS_EXTRAS_POSSIVEIS,
            "regra_almoco": "11:30 às 13:00 bloqueado (blocos de 1h30).",
        }

    def buscar_agendamentos(
        termo: str = "",
        data_iso: str = "",
        apenas_ativos: bool = True,
        apenas_atrasados: bool = False,
    ) -> dict:
        """Busca agendamentos por placa, veículo, cliente, empresa, ID, data (YYYY-MM-DD) ou apenas atrasados."""
        ags = carregar_agendamentos(apenas_agendadas=False)
        resultados = []
        termo_s = str(termo or "").strip()
        dt_filtro = _parse_data_iso_estrita(data_iso) if str(data_iso or "").strip() else None
        for a in ags:
            eh_atr = agendamento_esta_atrasado(a)
            if apenas_atrasados and not eh_atr:
                continue
            if apenas_ativos and not agendamento_ativo(a) and a.get("status") != "Frustrada":
                continue
            if dt_filtro and str(a.get("data_agendamento") or "")[:10] != dt_filtro.isoformat():
                continue
            if termo_s and not corresponde_busca(a, termo_s):
                continue
            resultados.append(
                {
                    "id": a.get("id"),
                    "data": str(a.get("data_agendamento") or "")[:10],
                    "hora": normalizar_hora(a.get("hora_agendamento")),
                    "status": a.get("status"),
                    "atrasada": eh_atr,
                    "empresa": a.get("empresa_nome"),
                    "tipo_servico": a.get("tipo_servico"),
                    "prestador": a.get("prestador_nome") or PRESTADOR_PADRAO,
                    "cliente": a.get("cliente_nome"),
                    "whatsapp": a.get("cliente_whatsapp"),
                    "veiculo": a.get("veiculo"),
                    "placa": a.get("placa"),
                    "endereco": a.get("endereco"),
                    "valor_previsto": float(a.get("valor_previsto") or 0.0),
                    "valor_repasse_previsto": float(a.get("valor_repasse_previsto") or 0.0),
                    "observacao": a.get("observacao") or "",
                }
            )
        return {"quantidade": len(resultados), "agendamentos": resultados[:40]}

    def buscar_os_concluidas(
        termo: str = "",
        mes: int = 0,
        ano: int = 0,
        status_pagamento: str = "",
        status_repasse: str = "",
        prestador: str = "",
        empresa: str = "",
    ) -> dict:
        """Busca OS concluídas (tabela vistorias) com filtros opcionais de termo, mês/ano, status, prestador ou empresa."""
        m_int, a_int = int(mes or 0), int(ano or 0)
        vists = carregar_vistorias(a_int, m_int) if (a_int > 0 and 1 <= m_int <= 12) else carregar_vistorias()
        termo_s = str(termo or "").strip()
        sp_s = normalizar_busca(status_pagamento)
        sr_s = normalizar_busca(status_repasse)
        pr_s = normalizar_busca(prestador)
        em_s = normalizar_busca(empresa)
        achadas = []
        for v in vists:
            if termo_s and not corresponde_busca(v, termo_s):
                continue
            if sp_s and sp_s not in normalizar_busca(v.get("status_pagamento") or ""):
                continue
            if sr_s and sr_s not in normalizar_busca(v.get("status_repasse") or ""):
                continue
            if pr_s and pr_s not in normalizar_busca(v.get("prestador_nome") or PRESTADOR_PADRAO):
                continue
            if em_s and em_s not in normalizar_busca(v.get("empresa_nome") or ""):
                continue
            achadas.append(
                {
                    "os_id": v.get("id"),
                    "agendamento_id": v.get("agendamento_id"),
                    "data": str(v.get("data_vistoria") or "")[:10],
                    "empresa": v.get("empresa_nome"),
                    "prestador": v.get("prestador_nome") or PRESTADOR_PADRAO,
                    "cliente": v.get("cliente_nome"),
                    "veiculo": v.get("veiculo"),
                    "placa": v.get("placa"),
                    "servico": v.get("tipo_vistoria"),
                    "valor": float(v.get("valor") or 0.0),
                    "status_pagamento": v.get("status_pagamento"),
                    "valor_repasse": obter_repasse_os(v),
                    "status_repasse": v.get("status_repasse"),
                    "rastreador_codigo_id": v.get("rastreador_codigo_id") or "",
                    "rastreador_imei": v.get("rastreador_imei") or "",
                }
            )
        return {"quantidade": len(achadas), "ordens_servico": achadas[:35]}

    def resumo_financeiro(mes: int = 0, ano: int = 0, prestador: str = "", empresa: str = "") -> dict:
        """Retorna resumo financeiro (faturamento, recebido, pendente e repasses a pagar/pagos por prestador) do mês/ano."""
        hj = hoje_br()
        m_int = int(mes or hj.month)
        a_int = int(ano or hj.year)
        vists = carregar_vistorias(a_int, m_int)
        pr_s = normalizar_busca(prestador)
        em_s = normalizar_busca(empresa)
        tot_fat = tot_rec = tot_pend = rep_pagar = rep_pago = 0.0
        por_prest = {}
        qtd = 0
        for v in vists:
            pn = (v.get("prestador_nome") or PRESTADOR_PADRAO).strip()
            en = (v.get("empresa_nome") or "").strip()
            if pr_s and pr_s not in normalizar_busca(pn):
                continue
            if em_s and em_s not in normalizar_busca(en):
                continue
            qtd += 1
            val = float(v.get("valor") or 0.0)
            sp = (v.get("status_pagamento") or "").strip()
            rep = float(obter_repasse_os(v) or 0.0)
            sr = (v.get("status_repasse") or "").strip()
            tot_fat += val
            if sp == "Recebido":
                tot_rec += val
            elif sp == "Pendente":
                tot_pend += val
            if rep > 0:
                d = por_prest.setdefault(pn, {"a_pagar": 0.0, "pago": 0.0, "qtd_os": 0})
                d["qtd_os"] += 1
                if sr == "Pago":
                    rep_pago += rep
                    d["pago"] += rep
                else:
                    rep_pagar += rep
                    d["a_pagar"] += rep
        return {
            "periodo": f"{m_int:02d}/{a_int}",
            "total_os": qtd,
            "faturamento_total": round(tot_fat, 2),
            "recebido": round(tot_rec, 2),
            "a_receber": round(tot_pend, 2),
            "repasses_a_pagar": round(rep_pagar, 2),
            "repasses_pagos": round(rep_pago, 2),
            "por_prestador": por_prest,
        }

    def consultar_estoque_rastreadores(empresa: str = "", status: str = "", prestador: str = "", termo: str = "") -> dict:
        """Consulta rastreadores cadastrados no estoque filtrando por empresa, status, prestador ou ID/IMEI/modelo."""
        rasts = carregar_rastreadores()
        emp_s, st_s, pr_s, termo_s = str(empresa or "").strip(), str(status or "").strip(), str(prestador or "").strip(), str(termo or "").strip()
        achados = []
        for r in rasts:
            if emp_s and not empresas_rastreador_compativeis(r.get("empresa_origem"), emp_s):
                continue
            if st_s and normalizar_busca(st_s) not in normalizar_busca(r.get("status") or ""):
                continue
            if pr_s and normalizar_busca(pr_s) not in normalizar_busca(r.get("prestador_nome") or ""):
                continue
            if termo_s and not corresponde_busca(r, termo_s):
                continue
            achados.append(
                {
                    "estoque_id": r.get("id"),
                    "codigo_id": r.get("codigo_id") or "",
                    "imei": r.get("imei") or "",
                    "modelo": r.get("modelo") or "",
                    "empresa_origem": r.get("empresa_origem") or "",
                    "status": r.get("status") or "",
                    "prestador_nome": r.get("prestador_nome") or "",
                    "placa_veiculo": r.get("placa_veiculo") or "",
                    "vistoria_id": r.get("vistoria_id"),
                }
            )
        return {"quantidade": len(achados), "rastreadores": achados[:35]}

    def listar_empresas(termo: str = "") -> dict:
        """Lista as empresas parceiras cadastradas com categoria, tipos, valor e contato."""
        t_s = normalizar_busca(termo)
        out = []
        for e in empresas:
            if t_s and t_s not in normalizar_busca(str(e.get("nome") or "")):
                continue
            out.append({k: v for k, v in e.items() if k not in ("logo_base64", "foto_base64")})
        return {"quantidade": len(out), "empresas": out[:40]}

    def listar_prestadores(termo: str = "") -> dict:
        """Lista os prestadores cadastrados (sem expor senhas)."""
        t_s = normalizar_busca(termo)
        out = []
        for p in prestadores:
            if t_s and t_s not in normalizar_busca(str(p.get("nome") or "")):
                continue
            out.append({k: v for k, v in p.items() if "senha" not in k.lower() and "password" not in k.lower()})
        return {"quantidade": len(out), "prestadores": out[:40]}

    def listar_feriados() -> dict:
        """Lista os feriados cadastrados no sistema."""
        return {"quantidade": len(feriados), "feriados": feriados[:40]}

    def propor_agendamento(
        empresa: str,
        tipo_servico: str,
        cliente_nome: str,
        veiculo: str,
        placa: str,
        data_iso: str,
        hora_hhmm: str,
        cliente_whatsapp: str = "",
        endereco: str = "",
        prestador: str = "",
        observacao: str = "",
        valor_os: float = -1.0,
        valor_repasse: float = -1.0,
    ) -> dict:
        """Enfileira (para confirmação) um novo agendamento. Pode ser chamado várias vezes na mesma resposta."""
        dt = _parse_data_iso_estrita(data_iso)
        hr = _normalizar_hora_estrita(hora_hhmm)
        if not dt:
            return {"erro": "Data inválida. Use YYYY-MM-DD."}
        if not hr:
            return {"erro": "Horário inválido. Use HH:MM."}

        valido, msg_val = validar_horario_atendimento(dt, hr, feriados=feriados, bloquear_passado=True)
        if not valido:
            ags = carregar_agendamentos(apenas_agendadas=False)
            _, livres = _horarios_livres_considerando_fila(ags, dt.isoformat(), feriados=feriados)
            return {"erro": msg_val, "horarios_livres_no_dia": livres}

        conflito = verificar_conflito_horario(dt.isoformat(), hr)
        confl_fila = _conflito_na_fila_ia(dt.isoformat(), hr)
        if conflito or confl_fila:
            ags = carregar_agendamentos(apenas_agendadas=False)
            _, livres = _horarios_livres_considerando_fila(ags, dt.isoformat(), feriados=feriados)
            mot = confl_fila if confl_fila else f"{conflito.get('hora_agendamento')} ({conflito.get('empresa_nome')} — {conflito.get('veiculo')})"
            return {"erro": f"Conflito de horário (1h30) com {mot}.", "horarios_livres_no_dia": livres}

        emp_obj, emp_nome_final = _resolver_empresa_ia(empresa, empresas)
        if not emp_nome_final:
            return {"erro": "Informe a empresa parceira."}
        cat_emp = (emp_obj or {}).get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in emp_nome_final.lower() else "Vistoria"
        )
        serv_final = _resolver_tipo_servico_ia(tipo_servico, cat_emp, emp_obj)
        prest_s = str(prestador or "").strip()
        prest_final = _resolver_prestador_ia(prest_s, prestadores) if prest_s else PRESTADOR_PADRAO
        if not prest_final:
            return {"erro": f"Prestador '{prest_s}' não encontrado ou inativo."}

        eh_ext = prest_final.lower() != PRESTADOR_PADRAO.lower()
        val_final = (
            valor_padrao_servico(emp_obj, cat_emp, serv_final)
            if (valor_os is None or float(valor_os) < 0)
            else float(valor_os)
        )
        rep_final = (
            (
                sugerir_repasse_servico(
                    emp_nome_final, cat_emp, serv_final,
                    obter_prestador_por_nome(prest_final, prestadores), valor_os=val_final,
                )
                if (valor_repasse is None or float(valor_repasse) < 0)
                else float(valor_repasse)
            )
            if eh_ext else 0.0
        )

        cli_s, wa_s, end_s = str(cliente_nome or "").strip(), str(cliente_whatsapp or "").strip(), str(endereco or "").strip()
        veic_s, placa_up, obs_s = str(veiculo or "").strip(), str(placa or "").strip().upper(), str(observacao or "").strip()

        payload = {
            "empresa_id": None,
            "empresa_nome": emp_nome_final,
            "tipo_servico": serv_final,
            "prestador_nome": prest_final,
            "transferida_em": datetime.now(timezone.utc).isoformat() if eh_ext else None,
            "valor_previsto": float(val_final),
            "valor_repasse_previsto": float(rep_final),
            "cliente_nome": cli_s,
            "cliente_whatsapp": wa_s,
            "endereco": end_s,
            "veiculo": veic_s,
            "placa": placa_up,
            "data_agendamento": dt.isoformat(),
            "hora_agendamento": hr,
            "observacao": obs_s,
            "status": "Agendada",
            "origem": "Assistente IA",
        }
        linhas = [
            ("Empresa / Serviço", f"{emp_nome_final} • {serv_final}"),
            ("Prestador", prest_final),
            ("Data / Hora", f"{DIAS_SEMANA_COMPLETO[dt.weekday()]}, {dt.strftime('%d/%m/%Y')} às {hr}"),
            ("Veículo / Placa", f"{veic_s} ({placa_up})"),
            ("Cliente", f"{cli_s or '-'}" + (f" • {wa_s}" if wa_s else "")),
        ]
        if end_s:
            linhas.append(("Endereço", end_s))
        linhas.append(("Valor OS", fmt_moeda(val_final) if val_final > 0 else "Sem cobrança"))
        if eh_ext:
            linhas.append(("Repasse Prestador", fmt_moeda(rep_final)))
        if obs_s:
            linhas.append(("Observação", obs_s))

        qtd = _enfileirar_acao_ia({
            "tipo": "agendar",
            "titulo": f"📅 Novo Agendamento — {veic_s} ({placa_up})",
            "cor": "green",
            "rotulo_confirmar": "✅ Confirmar Agendamento",
            "resumo_linhas": linhas,
            "payload": payload,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_editar_ou_reagendar_agendamento(
        agendamento_id: int,
        nova_data_iso: str = "",
        nova_hora_hhmm: str = "",
        nova_empresa: str = "",
        novo_tipo_servico: str = "",
        novo_cliente: str = "",
        novo_whatsapp: str = "",
        novo_endereco: str = "",
        novo_veiculo: str = "",
        nova_placa: str = "",
        novo_prestador: str = "",
        nova_observacao: str = "",
        novo_valor_os: float = -1.0,
        novo_valor_repasse: float = -1.0,
    ) -> dict:
        """Enfileira (para confirmação) edição, reagendamento ou transferência de um agendamento. Chame uma vez para CADA OS quando atualizar várias."""
        ag_id_int = int(agendamento_id)
        res = supabase.table("agendamentos").select("*").eq("id", ag_id_int).limit(1).execute()
        if not res.data:
            return {"erro": f"Agendamento #{ag_id_int} não encontrado."}
        ag = res.data[0]
        upd = {}
        linhas = [("OS", f"#{ag['id']} — {ag.get('veiculo') or ''} ({ag.get('placa') or '-'})")]

        n_data_s = str(nova_data_iso or "").strip()
        n_hora_s = str(nova_hora_hhmm or "").strip()
        n_emp_s = str(nova_empresa or "").strip()
        n_serv_s = str(novo_tipo_servico or "").strip()
        n_cli_s = str(novo_cliente or "").strip()
        n_wa_s = str(novo_whatsapp or "").strip()
        n_end_s = str(novo_endereco or "").strip()
        n_veic_s = str(novo_veiculo or "").strip()
        n_pl_s = str(nova_placa or "").strip()
        n_pr_s = str(novo_prestador or "").strip()
        n_obs_s = str(nova_observacao or "").strip()

        dt_nova = _parse_data_iso_estrita(n_data_s) if n_data_s else parse_data(ag.get("data_agendamento"))
        if n_data_s and not dt_nova:
            return {"erro": "Nova data inválida. Use YYYY-MM-DD."}
        hr_nova = _normalizar_hora_estrita(n_hora_s) if n_hora_s else normalizar_hora(ag.get("hora_agendamento"))
        if n_hora_s and not hr_nova:
            return {"erro": "Novo horário inválido. Use HH:MM."}

        mudou_dh = (
            dt_nova.isoformat() != str(ag.get("data_agendamento") or "")[:10]
            or hr_nova != normalizar_hora(ag.get("hora_agendamento"))
        )
        if mudou_dh:
            valido, msg_val = validar_horario_atendimento(dt_nova, hr_nova, feriados=feriados, bloquear_passado=True)
            if not valido:
                ags = carregar_agendamentos(apenas_agendadas=False)
                _, livres = _horarios_livres_considerando_fila(ags, dt_nova.isoformat(), ignorar_id=ag["id"], feriados=feriados)
                return {"erro": msg_val, "horarios_livres_no_dia": livres}
            conflito = verificar_conflito_horario(dt_nova.isoformat(), hr_nova, ignorar_id=ag["id"])
            confl_fila = _conflito_na_fila_ia(dt_nova.isoformat(), hr_nova, ignorar_ag_id=ag["id"])
            if conflito or confl_fila:
                ags = carregar_agendamentos(apenas_agendadas=False)
                _, livres = _horarios_livres_considerando_fila(ags, dt_nova.isoformat(), ignorar_id=ag["id"], feriados=feriados)
                mot = confl_fila if confl_fila else f"{conflito.get('hora_agendamento')} ({conflito.get('empresa_nome')} — {conflito.get('veiculo')})"
                return {"erro": f"Conflito de horário (1h30) com {mot}.", "horarios_livres_no_dia": livres}
            upd["data_agendamento"] = dt_nova.isoformat()
            upd["hora_agendamento"] = hr_nova
            if ag.get("status") == "Frustrada":
                upd["status"] = "Agendada"
            ant_str = f"{fmt_data_br(ag.get('data_agendamento'))} às {normalizar_hora(ag.get('hora_agendamento'))}"
            nov_str = f"{dt_nova.strftime('%d/%m/%Y')} às {hr_nova}"
            linhas.append(("Data / Hora", f"{ant_str} → {nov_str}"))
            obs_reag = f"Reagendado de {ant_str}" + (f": {n_obs_s}" if n_obs_s else "")
            upd["observacao"] = obs_reag

        emp_final = ag.get("empresa_nome") or ""
        emp_obj = mapa_empresas.get(emp_final, {})
        if n_emp_s:
            emp_obj, emp_final = _resolver_empresa_ia(n_emp_s, empresas)
            upd["empresa_nome"] = emp_final
            linhas.append(("Empresa", emp_final))

        cat_emp = (emp_obj or {}).get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in emp_final.lower() else "Vistoria"
        )
        serv_final = ag.get("tipo_servico") or ""
        if n_serv_s:
            serv_final = _resolver_tipo_servico_ia(n_serv_s, cat_emp, emp_obj)
            upd["tipo_servico"] = serv_final
            linhas.append(("Serviço", serv_final))

        prest_ant = (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip()
        prest_final = prest_ant
        mudou_prest = False
        if n_pr_s:
            prest_final = _resolver_prestador_ia(n_pr_s, prestadores)
            if not prest_final:
                return {"erro": f"Prestador '{n_pr_s}' não encontrado ou inativo."}
            if prest_final != prest_ant:
                upd["prestador_nome"] = prest_final
                mudou_prest = True
                eh_ext_n = prest_final.lower() != PRESTADOR_PADRAO.lower()
                upd["transferida_em"] = datetime.now(timezone.utc).isoformat() if eh_ext_n else None
                linhas.append(("Prestador", f"{prest_ant} → {prest_final}"))

        if n_cli_s:
            upd["cliente_nome"] = n_cli_s
            linhas.append(("Cliente", n_cli_s))
        if n_wa_s:
            upd["cliente_whatsapp"] = n_wa_s
            linhas.append(("WhatsApp", n_wa_s))
        if n_end_s:
            upd["endereco"] = n_end_s
            linhas.append(("Endereço", n_end_s))
        if n_veic_s:
            upd["veiculo"] = n_veic_s
            linhas.append(("Veículo", n_veic_s))
        if n_pl_s:
            upd["placa"] = n_pl_s.upper()
            linhas.append(("Placa", n_pl_s.upper()))
        if n_obs_s and not mudou_dh:
            upd["observacao"] = n_obs_s
            linhas.append(("Observação", n_obs_s))

        val_base = float(ag.get("valor_previsto") or 0.0)
        if novo_valor_os is not None and float(novo_valor_os) >= 0:
            upd["valor_previsto"] = float(novo_valor_os)
            val_base = float(novo_valor_os)
            linhas.append(("Valor OS", fmt_moeda(val_base)))

        eh_ext_f = prest_final.lower() != PRESTADOR_PADRAO.lower()
        if novo_valor_repasse is not None and float(novo_valor_repasse) >= 0:
            upd["valor_repasse_previsto"] = float(novo_valor_repasse) if eh_ext_f else 0.0
            linhas.append(("Repasse Prestador", fmt_moeda(upd["valor_repasse_previsto"])))
        elif mudou_prest:
            sug_r = (
                sugerir_repasse_servico(
                    emp_final, cat_emp, serv_final,
                    obter_prestador_por_nome(prest_final, prestadores), valor_os=val_base,
                )
                if eh_ext_f else 0.0
            )
            upd["valor_repasse_previsto"] = float(sug_r)
            if eh_ext_f:
                linhas.append(("Repasse Prestador", fmt_moeda(sug_r)))

        if not upd:
            return {"erro": "Nenhuma alteração foi informada para este agendamento."}

        qtd = _enfileirar_acao_ia({
            "chave_unica": f"editar_ag_{ag['id']}",
            "tipo": "editar_agendamento",
            "titulo": f"✏️ Alterar Agendamento #{ag['id']} — {ag.get('veiculo') or ''}",
            "cor": "purple",
            "rotulo_confirmar": "✅ Confirmar Alteração",
            "resumo_linhas": linhas,
            "ag": ag,
            "upd": upd,
            "mudou_dh": mudou_dh,
            "mudou_prest": mudou_prest,
            "cat_emp": cat_emp,
        })
        return {"enfileirado": True, "agendamento_id": ag["id"], "total_na_fila": qtd}

    def propor_cancelar_ou_frustrada(agendamento_id: int, acao: str = "frustrada", motivo: str = "") -> dict:
        """Enfileira marcar um agendamento como Frustrada ou excluí-lo. acao: 'frustrada' ou 'excluir'."""
        ag_id_int = int(agendamento_id)
        res = supabase.table("agendamentos").select("*").eq("id", ag_id_int).limit(1).execute()
        if not res.data:
            return {"erro": f"Agendamento #{ag_id_int} não encontrado."}
        ag = res.data[0]
        acao_norm = normalizar_busca(acao)
        eh_excluir = "exclu" in acao_norm or "apag" in acao_norm or "delet" in acao_norm
        obs_f = str(motivo or "").strip() or "Atendimento frustrado — aguardando reagendamento"
        emp_obj = mapa_empresas.get(ag.get("empresa_nome") or "", {})
        cat_emp = emp_obj.get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in str(ag.get("empresa_nome") or "").lower() else "Vistoria"
        )
        linhas = [
            ("OS", f"#{ag['id']} • {ag.get('empresa_nome') or '-'}"),
            ("Veículo / Placa", f"{ag.get('veiculo') or ''} ({ag.get('placa') or '-'})"),
            ("Data / Hora", f"{fmt_data_br(ag.get('data_agendamento'))} às {normalizar_hora(ag.get('hora_agendamento'))}"),
        ]
        if not eh_excluir:
            linhas.append(("Motivo", obs_f))

        qtd = _enfileirar_acao_ia({
            "chave_unica": f"canc_ag_{ag['id']}",
            "tipo": "excluir_agendamento" if eh_excluir else "frustrada",
            "titulo": f"🗑️ Excluir Agendamento #{ag['id']}" if eh_excluir else f"❌ Marcar #{ag['id']} como Frustrada",
            "cor": "red",
            "rotulo_confirmar": "🗑️ Confirmar Exclusão" if eh_excluir else "❌ Marcar Frustrada",
            "resumo_linhas": linhas,
            "ag": ag,
            "motivo": obs_f,
            "cat_emp": cat_emp,
        })
        return {"enfileirado": True, "agendamento_id": ag["id"], "total_na_fila": qtd}

    def propor_finalizar_os(
        agendamento_id: int,
        rastreador_codigo_id: str = "",
        rastreador_imei: str = "",
        modalidade: str = "Nova",
        valor_os: float = -1.0,
        valor_repasse: float = -1.0,
        data_vistoria_iso: str = "",
    ) -> dict:
        """Enfileira a baixa/conclusão de um agendamento como OS concluída, baixando rastreador compatível se informado."""
        ag_id_int = int(agendamento_id)
        res = supabase.table("agendamentos").select("*").eq("id", ag_id_int).limit(1).execute()
        if not res.data:
            return {"erro": f"Agendamento #{ag_id_int} não encontrado."}
        ag = res.data[0]
        if ag.get("status") == "Concluida":
            return {"erro": f"O agendamento #{ag_id_int} já está concluído."}

        emp_nome = ag.get("empresa_nome") or ""
        emp_obj = mapa_empresas.get(emp_nome, {})
        cat_emp = emp_obj.get("categoria_servico") or (
            "Rastreamento" if "ad rastreamento" in emp_nome.lower() else "Vistoria"
        )
        serv = (ag.get("tipo_servico") or opcoes_por_categoria(cat_emp)[0]).strip()
        prest = (ag.get("prestador_nome") or PRESTADOR_PADRAO).strip()
        eh_ext = prest.lower() != PRESTADOR_PADRAO.lower()

        dt_str = str(data_vistoria_iso or "").strip()
        dt_vist = _parse_data_iso_estrita(dt_str) if dt_str else parse_data(ag.get("data_agendamento"))
        if not dt_vist:
            return {"erro": "Data de conclusão inválida. Use YYYY-MM-DD."}

        sem_fin = bool(emp_obj.get("sem_financeiro"))
        val_sug = float(ag.get("valor_previsto") or 0.0)
        if val_sug <= 0 and not sem_fin:
            val_sug = valor_padrao_servico(emp_obj, cat_emp, serv)
        val_final = 0.0 if sem_fin else (val_sug if (valor_os is None or float(valor_os) < 0) else float(valor_os))
        status_pg = "Sem Cobrança" if val_final <= 0 else "Pendente"

        if not eh_ext:
            rep_final = 0.0
        elif valor_repasse is not None and float(valor_repasse) >= 0:
            rep_final = float(valor_repasse)
        elif ag.get("valor_repasse_previsto") is not None and float(ag.get("valor_repasse_previsto") or 0.0) > 0:
            rep_final = float(ag.get("valor_repasse_previsto"))
        else:
            rep_final = sugerir_repasse_servico(
                emp_nome, cat_emp, serv,
                obter_prestador_por_nome(prest, prestadores), valor_os=val_final,
            )
        st_rep = "Pendente" if rep_final > 0 else "Sem Repasse"

        r_sel = None
        cid_s, im_s = str(rastreador_codigo_id or "").strip(), str(rastreador_imei or "").strip()
        if cid_s or im_s:
            todos_r = carregar_rastreadores()
            cid_alvo, im_alvo = cid_s.lower(), im_s.lower()
            for r in todos_r:
                if (cid_alvo and str(r.get("codigo_id") or "").strip().lower() == cid_alvo) or (
                    im_alvo and str(r.get("imei") or "").strip().lower() == im_alvo
                ):
                    if not empresas_rastreador_compativeis(r.get("empresa_origem"), emp_nome):
                        return {"erro": f"Rastreador pertence à empresa '{r.get('empresa_origem')}', diferente da OS ('{emp_nome}')."}
                    if r.get("status") not in ("Na Central", "Com Prestador"):
                        return {"erro": f"Rastreador está com status '{r.get('status')}'."}
                    r_sel = r
                    break
            if not r_sel:
                comp = _buscar_rastreadores_compativeis(emp_nome, prest, todos_r)
                return {
                    "erro": f"Rastreador não encontrado disponível para {emp_nome}.",
                    "disponiveis": [fmt_identificacao_rastreador(x.get("codigo_id"), x.get("imei"), x.get("modelo")) for x in comp[:10]],
                }

        mod_s = str(modalidade or "Nova").strip()
        tipo_final = (
            f"{serv} ({mod_s if mod_s in ('Nova', 'Renovação') else 'Nova'})"
            if (eh_vistoria_com_modalidade(serv) and "(" not in serv)
            else serv
        )
        payload = {
            "agendamento_id": ag["id"],
            "empresa_id": None,
            "empresa_nome": emp_nome,
            "prestador_nome": prest,
            "cliente_nome": (ag.get("cliente_nome") or "").strip(),
            "endereco": (ag.get("endereco") or "").strip(),
            "veiculo": (ag.get("veiculo") or "").strip(),
            "placa": (ag.get("placa") or "").strip().upper(),
            "data_vistoria": dt_vist.isoformat(),
            "valor": float(val_final),
            "valor_repasse": float(rep_final),
            "status_repasse": st_rep,
            "data_pagamento_repasse": None,
            "tipo_vistoria": tipo_final,
            "foto_base64": None,
            "status_pagamento": status_pg,
            "data_recebimento": None,
            "rastreador_codigo_id": (r_sel.get("codigo_id") or None) if r_sel else None,
            "rastreador_imei": (r_sel.get("imei") or None) if r_sel else None,
        }
        linhas = [
            ("Agendamento", f"#{ag['id']} • {emp_nome} ({tipo_final})"),
            ("Veículo / Placa", f"{payload['veiculo']} ({payload['placa']})"),
            ("Data / Valor", f"{dt_vist.strftime('%d/%m/%Y')} • {'Sem cobrança' if status_pg == 'Sem Cobrança' else fmt_moeda(val_final)}"),
        ]
        if eh_ext and rep_final > 0:
            linhas.append(("Repasse", f"{prest}: {fmt_moeda(rep_final)}"))
        if r_sel:
            linhas.append(("Rastreador", fmt_identificacao_rastreador(r_sel.get("codigo_id"), r_sel.get("imei"), r_sel.get("modelo"))))

        qtd = _enfileirar_acao_ia({
            "chave_unica": f"fin_ag_{ag['id']}",
            "tipo": "finalizar_os",
            "titulo": f"✅ Finalizar OS (Agend. #{ag['id']})",
            "cor": "green",
            "rotulo_confirmar": "✅ Finalizar OS",
            "resumo_linhas": linhas,
            "ag": ag,
            "payload": payload,
            "rastreador": r_sel,
        })
        return {"enfileirado": True, "agendamento_id": ag["id"], "total_na_fila": qtd}

    def propor_editar_os_concluida(
        os_id: int,
        novo_cliente: str = "",
        novo_veiculo: str = "",
        nova_placa: str = "",
        novo_endereco: str = "",
        novo_status_pagamento: str = "",
        novo_valor_os: float = -1.0,
        novo_valor_repasse: float = -1.0,
        novo_status_repasse: str = "",
    ) -> dict:
        """Enfileira alteração de dados ou status financeiro (Recebido/Pendente/Pago) de uma OS concluída."""
        os_id_int = int(os_id)
        res = supabase.table("vistorias").select(COLUNAS_VISTORIA_LEVE).eq("id", os_id_int).limit(1).execute()
        if not res.data:
            return {"erro": f"OS #{os_id_int} não encontrada."}
        v = res.data[0]
        upd = {}
        linhas = [("OS Concluída", f"#{v['id']} — {v.get('veiculo') or ''} ({v.get('placa') or '-'})")]
        for campo_in, col_db, rot, upper in (
            (novo_cliente, "cliente_nome", "Cliente", False),
            (novo_veiculo, "veiculo", "Veículo", False),
            (nova_placa, "placa", "Placa", True),
            (novo_endereco, "endereco", "Endereço", False),
        ):
            val_s = str(campo_in or "").strip()
            if val_s:
                val_s = val_s.upper() if upper else val_s
                upd[col_db] = val_s
                linhas.append((rot, val_s))
        if novo_valor_os is not None and float(novo_valor_os) >= 0:
            upd["valor"] = float(novo_valor_os)
            linhas.append(("Valor OS", fmt_moeda(float(novo_valor_os))))
        n_sp = str(novo_status_pagamento or "").strip()
        if n_sp:
            if n_sp not in ("Pendente", "Recebido", "Sem Cobrança"):
                return {"erro": "Status pagamento deve ser: Pendente, Recebido ou Sem Cobrança."}
            upd["status_pagamento"] = n_sp
            upd["data_recebimento"] = (v.get("data_recebimento") or hoje_br().isoformat()) if n_sp == "Recebido" else None
            if n_sp == "Sem Cobrança":
                upd["valor"] = 0.0
            linhas.append(("Pagamento", n_sp))
        if novo_valor_repasse is not None and float(novo_valor_repasse) >= 0:
            upd["valor_repasse"] = float(novo_valor_repasse)
            if float(novo_valor_repasse) <= 0:
                upd["status_repasse"] = "Sem Repasse"
                upd["data_pagamento_repasse"] = None
            linhas.append(("Repasse", fmt_moeda(float(novo_valor_repasse))))
        n_sr = str(novo_status_repasse or "").strip()
        if n_sr:
            if n_sr not in ("Pendente", "Pago"):
                return {"erro": "Status repasse deve ser: Pendente ou Pago."}
            upd["status_repasse"] = n_sr
            upd["data_pagamento_repasse"] = (v.get("data_pagamento_repasse") or hoje_br().isoformat()) if n_sr == "Pago" else None
            linhas.append(("Status Repasse", n_sr))

        if not upd:
            return {"erro": "Nenhuma alteração foi informada."}
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"edit_os_{v['id']}",
            "tipo": "editar_os",
            "titulo": f"✏️ Alterar OS #{v['id']}",
            "cor": "purple",
            "rotulo_confirmar": "✅ Salvar Correção",
            "resumo_linhas": linhas,
            "os_id": v["id"],
            "upd": upd,
        })
        return {"enfileirado": True, "os_id": v["id"], "total_na_fila": qtd}

    def propor_reabrir_os(os_id: int) -> dict:
        """Enfileira a reabertura de uma OS concluída para voltar como Agendada e estornar rastreador."""
        os_id_int = int(os_id)
        res = supabase.table("vistorias").select(COLUNAS_VISTORIA_LEVE).eq("id", os_id_int).limit(1).execute()
        if not res.data:
            return {"erro": f"OS #{os_id_int} não encontrada."}
        v = res.data[0]
        if not v.get("agendamento_id"):
            return {"erro": f"OS #{os_id_int} é avulsa e não tem agendamento para reabrir."}
        linhas = [
            ("OS", f"#{v['id']} • {v.get('empresa_nome') or '-'}"),
            ("Veículo / Placa", f"{v.get('veiculo') or ''} ({v.get('placa') or '-'})"),
        ]
        if v.get("rastreador_codigo_id") or v.get("rastreador_imei"):
            linhas.append(("Estorno Rastreador", fmt_identificacao_rastreador(v.get("rastreador_codigo_id"), v.get("rastreador_imei"))))
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"reabrir_os_{v['id']}",
            "tipo": "reabrir_os",
            "titulo": f"↩️ Reabrir OS #{v['id']}",
            "cor": "red",
            "rotulo_confirmar": "↩️ Reabrir na Agenda",
            "resumo_linhas": linhas,
            "vistoria": v,
        })
        return {"enfileirado": True, "os_id": v["id"], "total_na_fila": qtd}

    def propor_cadastrar_rastreador(
        empresa_origem: str,
        codigo_id: str = "",
        imei: str = "",
        modelo: str = "",
        prestador: str = "",
    ) -> dict:
        """Enfileira o cadastro de um novo rastreador no estoque (Na Central ou já Com Prestador)."""
        cid_s, im_s, mod_s = str(codigo_id or "").strip(), str(imei or "").strip(), str(modelo or "").strip()
        if not cid_s and not im_s:
            return {"erro": "Informe pelo menos o ID ou o IMEI do rastreador."}
        _, emp_final = _resolver_empresa_ia(empresa_origem, empresas)
        if not emp_final:
            return {"erro": "Informe a empresa dona do rastreador."}
        pr_s = str(prestador or "").strip()
        dest = _resolver_prestador_ia(pr_s, prestadores) if pr_s else PRESTADOR_PADRAO
        if not dest:
            return {"erro": f"Prestador '{pr_s}' não encontrado."}
        com_prest = dest.lower() != PRESTADOR_PADRAO.lower()
        payload = {
            "empresa_origem": emp_final,
            "codigo_id": cid_s or None,
            "imei": im_s or None,
            "modelo": mod_s or None,
            "status": "Com Prestador" if com_prest else "Na Central",
            "prestador_nome": dest if com_prest else None,
            "data_transferencia": datetime.now(timezone.utc).isoformat() if com_prest else None,
        }
        linhas = [
            ("Empresa", emp_final),
            ("Rastreador", fmt_identificacao_rastreador(cid_s, im_s, mod_s)),
            ("Local", f"Com {dest}" if com_prest else "Na Central (AD)"),
        ]
        qtd = _enfileirar_acao_ia({
            "tipo": "cadastrar_rastreador",
            "titulo": "📡 Cadastrar Rastreador no Estoque",
            "cor": "green",
            "rotulo_confirmar": "✅ Cadastrar Rastreador",
            "resumo_linhas": linhas,
            "payload": payload,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_transferir_rastreador(codigo_id: str = "", imei: str = "", prestador_destino: str = "") -> dict:
        """Enfileira a transferência de um rastreador para um prestador ou devolução para a Central (AD)."""
        cid_alvo, im_alvo = str(codigo_id or "").strip().lower(), str(imei or "").strip().lower()
        if not cid_alvo and not im_alvo:
            return {"erro": "Informe o ID ou o IMEI do rastreador."}
        r_alvo = None
        for r in carregar_rastreadores():
            if (cid_alvo and str(r.get("codigo_id") or "").strip().lower() == cid_alvo) or (
                im_alvo and str(r.get("imei") or "").strip().lower() == im_alvo
            ):
                r_alvo = r
                break
        if not r_alvo:
            return {"erro": "Rastreador não encontrado no estoque."}
        if r_alvo.get("status") in ("Instalado", "Defeito"):
            return {"erro": f"Rastreador está com status '{r_alvo.get('status')}'."}
        dest_final = _resolver_prestador_ia(prestador_destino, prestadores)
        if not dest_final:
            return {"erro": f"Prestador '{prestador_destino}' não encontrado ou inativo."}
        para_central = dest_final.lower() == PRESTADOR_PADRAO.lower()
        ident = fmt_identificacao_rastreador(r_alvo.get("codigo_id"), r_alvo.get("imei"), r_alvo.get("modelo"))
        linhas = [
            ("Rastreador", f"{ident} ({r_alvo.get('empresa_origem') or '-'})"),
            ("Movimentação", f"{r_alvo.get('prestador_nome') or 'Central (AD)'} → {'Central (AD)' if para_central else dest_final}"),
        ]
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"transf_rast_{r_alvo['id']}",
            "tipo": "transferir_rastreador",
            "titulo": "↩️ Devolver Rastreador à Central" if para_central else f"⇄ Entregar Rastreador p/ {dest_final}",
            "cor": "purple",
            "rotulo_confirmar": "↩️ Devolver" if para_central else "⇄ Confirmar Entrega",
            "resumo_linhas": linhas,
            "rastreador": r_alvo,
            "para_central": para_central,
            "prestador_destino": dest_final,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_editar_ou_excluir_rastreador(
        estoque_id: int,
        acao: str = "editar",
        novo_codigo_id: str = "",
        novo_imei: str = "",
        novo_modelo: str = "",
        nova_empresa: str = "",
        novo_status: str = "",
    ) -> dict:
        """Enfileira edição (ID, IMEI, modelo, empresa, status como Defeito) ou exclusão de um rastreador do estoque."""
        rid = int(estoque_id)
        res = supabase.table("vistorias_rastreadores").select("*").eq("id", rid).limit(1).execute()
        if not res.data:
            return {"erro": f"Rastreador #{rid} não encontrado."}
        r = res.data[0]
        ident = fmt_identificacao_rastreador(r.get("codigo_id"), r.get("imei"), r.get("modelo"))
        if "exclu" in normalizar_busca(acao) or "apag" in normalizar_busca(acao):
            qtd = _enfileirar_acao_ia({
                "chave_unica": f"del_rast_{rid}",
                "tipo": "excluir_rastreador",
                "titulo": f"🗑️ Excluir Rastreador #{rid}",
                "cor": "red",
                "rotulo_confirmar": "🗑️ Excluir",
                "resumo_linhas": [("Rastreador", ident), ("Empresa", r.get("empresa_origem") or "-")],
                "estoque_id": rid,
            })
            return {"enfileirado": True, "total_na_fila": qtd}
        upd = {}
        linhas = [("Rastreador", f"#{rid} ({ident})")]
        if str(novo_codigo_id or "").strip():
            upd["codigo_id"] = str(novo_codigo_id).strip()
            linhas.append(("Novo ID", upd["codigo_id"]))
        if str(novo_imei or "").strip():
            upd["imei"] = str(novo_imei).strip()
            linhas.append(("Novo IMEI", upd["imei"]))
        if str(novo_modelo or "").strip():
            upd["modelo"] = str(novo_modelo).strip()
            linhas.append(("Modelo", upd["modelo"]))
        if str(nova_empresa or "").strip():
            _, emp_f = _resolver_empresa_ia(nova_empresa, empresas)
            upd["empresa_origem"] = emp_f
            linhas.append(("Empresa", emp_f))
        if str(novo_status or "").strip():
            st_f = str(novo_status).strip()
            if st_f not in ("Na Central", "Com Prestador", "Instalado", "Defeito"):
                return {"erro": "Status deve ser: Na Central, Com Prestador, Instalado ou Defeito."}
            upd["status"] = st_f
            if st_f in ("Na Central", "Defeito"):
                upd["prestador_nome"] = None
            linhas.append(("Status", st_f))
        if not upd:
            return {"erro": "Nenhuma alteração informada."}
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"edit_rast_{rid}",
            "tipo": "editar_rastreador",
            "titulo": f"✏️ Editar Rastreador #{rid}",
            "cor": "purple",
            "rotulo_confirmar": "✅ Salvar",
            "resumo_linhas": linhas,
            "estoque_id": rid,
            "upd": upd,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_cadastrar_empresa(
        nome: str,
        categoria_servico: str = "Vistoria",
        valor_padrao: float = 0.0,
        tipo_vistoria: str = "",
        sem_financeiro: bool = False,
        telefone: str = "",
    ) -> dict:
        """Enfileira o cadastro de uma nova empresa parceira no aplicativo."""
        nome_s = str(nome or "").strip()
        if not nome_s:
            return {"erro": "Informe o nome da empresa."}
        tab_emp, cols_emp = _resolver_tabela_e_colunas("empresas", ("empresas", "vistorias_empresas"))
        cat_s = "Rastreamento" if "rastre" in normalizar_busca(categoria_servico) else "Vistoria"
        payload = {"nome": nome_s}
        linhas = [("Empresa", nome_s), ("Categoria", cat_s)]
        col_cat = _escolher_coluna(cols_emp, ("categoria_servico",), "categoria_servico")
        if col_cat:
            payload[col_cat] = cat_s
        col_tv = _escolher_coluna(cols_emp, ("tipo_vistoria",), "tipo_vistoria")
        if col_tv:
            payload[col_tv] = str(tipo_vistoria or "").strip() or opcoes_por_categoria(cat_s)[0]
            linhas.append(("Serviço padrão", payload[col_tv]))
        col_val = _escolher_coluna(cols_emp, ("valor_padrao", "valor", "valor_vistoria"), "valor_padrao")
        if col_val:
            payload[col_val] = 0.0 if sem_financeiro else float(valor_padrao or 0.0)
            linhas.append(("Valor padrão", "Sem cobrança" if sem_financeiro else fmt_moeda(payload[col_val])))
        col_sf = _escolher_coluna(cols_emp, ("sem_financeiro",), "sem_financeiro")
        if col_sf:
            payload[col_sf] = bool(sem_financeiro)
        tel_s = str(telefone or "").strip()
        col_tel = _escolher_coluna(cols_emp, ("whatsapp", "telefone", "contato"))
        if tel_s and col_tel:
            payload[col_tel] = tel_s
            linhas.append(("Telefone", tel_s))
        qtd = _enfileirar_acao_ia({
            "tipo": "cadastrar_empresa",
            "titulo": f"🤝 Cadastrar Empresa: {nome_s}",
            "cor": "green",
            "rotulo_confirmar": "✅ Cadastrar Empresa",
            "resumo_linhas": linhas,
            "tabela": tab_emp,
            "payload": payload,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_editar_ou_excluir_empresa(
        nome_atual: str,
        acao: str = "editar",
        novo_nome: str = "",
        nova_categoria: str = "",
        novo_valor_padrao: float = -1.0,
        novo_tipo_vistoria: str = "",
        novo_telefone: str = "",
        sem_financeiro: str = "",
    ) -> dict:
        """Enfileira edição ou exclusão de uma empresa parceira existente. sem_financeiro: '', 'sim' ou 'nao'."""
        emp_obj, emp_nome = _resolver_empresa_ia(nome_atual, empresas)
        if not emp_obj:
            return {"erro": f"Empresa '{nome_atual}' não encontrada."}
        tab_emp, cols_emp = _resolver_tabela_e_colunas("empresas", ("empresas", "vistorias_empresas"))
        if "exclu" in normalizar_busca(acao) or "apag" in normalizar_busca(acao):
            qtd = _enfileirar_acao_ia({
                "chave_unica": f"del_emp_{emp_obj.get('id') or emp_nome}",
                "tipo": "excluir_empresa",
                "titulo": f"🗑️ Excluir Empresa: {emp_nome}",
                "cor": "red",
                "rotulo_confirmar": "🗑️ Excluir Empresa",
                "resumo_linhas": [("Empresa", emp_nome)],
                "tabela": tab_emp,
                "emp_id": emp_obj.get("id"),
                "emp_nome": emp_nome,
            })
            return {"enfileirado": True, "total_na_fila": qtd}

        upd = {}
        linhas = [("Empresa", emp_nome)]
        if str(novo_nome or "").strip():
            upd["nome"] = str(novo_nome).strip()
            linhas.append(("Novo nome", upd["nome"]))
        if str(nova_categoria or "").strip():
            c_cat = _escolher_coluna(cols_emp, ("categoria_servico",), "categoria_servico")
            if c_cat:
                upd[c_cat] = "Rastreamento" if "rastre" in normalizar_busca(nova_categoria) else "Vistoria"
                linhas.append(("Categoria", upd[c_cat]))
        if novo_valor_padrao is not None and float(novo_valor_padrao) >= 0:
            c_val = _escolher_coluna(cols_emp, ("valor_padrao", "valor", "valor_vistoria"))
            if c_val:
                upd[c_val] = float(novo_valor_padrao)
                linhas.append(("Valor padrão", fmt_moeda(float(novo_valor_padrao))))
        if str(novo_tipo_vistoria or "").strip():
            c_tv = _escolher_coluna(cols_emp, ("tipo_vistoria",))
            if c_tv:
                upd[c_tv] = str(novo_tipo_vistoria).strip()
                linhas.append(("Serviços", upd[c_tv]))
        if str(novo_telefone or "").strip():
            c_tel = _escolher_coluna(cols_emp, ("whatsapp", "telefone", "contato"))
            if not c_tel:
                return {"erro": "A tabela de empresas não possui coluna de telefone cadastrada no banco."}
            upd[c_tel] = str(novo_telefone).strip()
            linhas.append(("Telefone", upd[c_tel]))
        sf_norm = normalizar_busca(sem_financeiro)
        if sf_norm in ("sim", "true", "1", "nao", "false", "0"):
            c_sf = _escolher_coluna(cols_emp, ("sem_financeiro",))
            if c_sf:
                upd[c_sf] = sf_norm in ("sim", "true", "1")
                linhas.append(("Sem financeiro", "Sim" if upd[c_sf] else "Não"))

        if not upd:
            return {"erro": "Nenhuma alteração informada para esta empresa."}
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"edit_emp_{emp_obj.get('id') or emp_nome}",
            "tipo": "editar_empresa",
            "titulo": f"✏️ Editar Empresa: {emp_nome}",
            "cor": "purple",
            "rotulo_confirmar": "✅ Salvar Empresa",
            "resumo_linhas": linhas,
            "tabela": tab_emp,
            "emp_id": emp_obj.get("id"),
            "emp_nome": emp_nome,
            "upd": upd,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_cadastrar_prestador(
        nome: str,
        cpf: str = "",
        whatsapp: str = "",
        senha_inicial: str = "",
        repasse_valor: float = 0.0,
    ) -> dict:
        """Enfileira o cadastro de um novo prestador com acesso ao aplicativo (usuário = CPF, senha padrão = 6 primeiros dígitos)."""
        nome_s = str(nome or "").strip()
        if not nome_s:
            return {"erro": "Informe o nome do prestador."}
        tab_p, cols_p = _resolver_tabela_e_colunas("prestadores", ("prestadores", "vistorias_prestadores"))
        cpf_limpo = re.sub(r"\D", "", str(cpf or ""))
        wa_s = str(whatsapp or "").strip()
        senha_s = str(senha_inicial or "").strip() or (cpf_limpo[:6] if len(cpf_limpo) >= 6 else "")
        payload = {"nome": nome_s}
        linhas = [("Prestador", nome_s)]
        c_at = _escolher_coluna(cols_p, ("ativo",), "ativo")
        if c_at:
            payload[c_at] = True
        c_cpf = _escolher_coluna(cols_p, ("cpf", "usuario", "login"), "cpf")
        if cpf_limpo and c_cpf:
            payload[c_cpf] = cpf_limpo
            linhas.append(("CPF / Login", cpf_limpo))
        c_wa = _escolher_coluna(cols_p, ("whatsapp", "telefone", "contato"), "whatsapp")
        if wa_s and c_wa:
            payload[c_wa] = wa_s
            linhas.append(("WhatsApp", wa_s))
        if senha_s:
            payload.update(_preparar_senha_prestador(senha_s, tab_p, cols_p))
            linhas.append(("Senha inicial", senha_s))
        c_rep = _escolher_coluna(cols_p, ("repasse_valor", "repasse_padrao", "valor_repasse"))
        if repasse_valor and float(repasse_valor) > 0 and c_rep:
            payload[c_rep] = float(repasse_valor)
            linhas.append(("Repasse padrão", fmt_moeda(float(repasse_valor))))
        qtd = _enfileirar_acao_ia({
            "tipo": "cadastrar_prestador",
            "titulo": f"👷 Cadastrar Prestador: {nome_s}",
            "cor": "green",
            "rotulo_confirmar": "✅ Cadastrar Prestador",
            "resumo_linhas": linhas,
            "tabela": tab_p,
            "payload": payload,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_editar_prestador(
        nome_atual: str,
        novo_nome: str = "",
        novo_whatsapp: str = "",
        novo_cpf: str = "",
        nova_senha: str = "",
        novo_repasse_valor: float = -1.0,
        ativo: str = "",
    ) -> dict:
        """Enfileira edição de dados de um prestador (telefone/WhatsApp, nome, CPF, senha, repasse ou ativar/desativar)."""
        alvo_norm = normalizar_busca(nome_atual)
        p_obj = None
        for p in prestadores:
            pn = normalizar_busca(p.get("nome") or "")
            if pn == alvo_norm or (alvo_norm and alvo_norm in pn):
                p_obj = p
                break
        if not p_obj:
            return {"erro": f"Prestador '{nome_atual}' não encontrado."}
        tab_p, cols_p = _resolver_tabela_e_colunas("prestadores", ("prestadores", "vistorias_prestadores"))
        upd = {}
        p_nome = (p_obj.get("nome") or "").strip()
        linhas = [("Prestador", p_nome)]
        if str(novo_nome or "").strip():
            upd["nome"] = str(novo_nome).strip()
            linhas.append(("Novo nome", upd["nome"]))
        if str(novo_whatsapp or "").strip():
            c_wa = _escolher_coluna(cols_p, ("whatsapp", "telefone", "contato"), "whatsapp")
            if c_wa:
                upd[c_wa] = str(novo_whatsapp).strip()
                linhas.append(("WhatsApp / Telefone", upd[c_wa]))
        cpf_l = re.sub(r"\D", "", str(novo_cpf or ""))
        if cpf_l:
            c_cpf = _escolher_coluna(cols_p, ("cpf", "usuario", "login"))
            if c_cpf:
                upd[c_cpf] = cpf_l
                linhas.append(("CPF / Login", cpf_l))
        if str(nova_senha or "").strip():
            upd.update(_preparar_senha_prestador(nova_senha, tab_p, cols_p))
            linhas.append(("Nova senha", str(nova_senha).strip()))
        if novo_repasse_valor is not None and float(novo_repasse_valor) >= 0:
            c_rep = _escolher_coluna(cols_p, ("repasse_valor", "repasse_padrao", "valor_repasse"))
            if c_rep:
                upd[c_rep] = float(novo_repasse_valor)
                linhas.append(("Repasse padrão", fmt_moeda(float(novo_repasse_valor))))
        at_norm = normalizar_busca(ativo)
        if at_norm in ("sim", "true", "1", "ativo", "nao", "false", "0", "inativo"):
            c_at = _escolher_coluna(cols_p, ("ativo",), "ativo")
            if c_at:
                upd[c_at] = at_norm in ("sim", "true", "1", "ativo")
                linhas.append(("Status", "Ativo" if upd[c_at] else "Inativo"))
        if not upd:
            return {"erro": "Nenhuma alteração informada para este prestador."}
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"edit_prest_{p_obj.get('id') or p_nome}",
            "tipo": "editar_prestador",
            "titulo": f"✏️ Editar Prestador: {p_nome}",
            "cor": "purple",
            "rotulo_confirmar": "✅ Salvar Prestador",
            "resumo_linhas": linhas,
            "tabela": tab_p,
            "prest_id": p_obj.get("id"),
            "prest_nome": p_nome,
            "upd": upd,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def propor_gerenciar_feriado(data_iso: str, acao: str = "adicionar", descricao: str = "", fechado: bool = True) -> dict:
        """Enfileira adicionar ou remover um feriado no calendário. acao: 'adicionar' ou 'remover'."""
        dt = _parse_data_iso_estrita(data_iso)
        if not dt:
            return {"erro": "Data inválida. Use YYYY-MM-DD."}
        tab_f, cols_f = _resolver_tabela_e_colunas("feriados", ("feriados", "vistorias_feriados"))
        c_dt = _escolher_coluna(cols_f, ("data", "data_feriado"), "data")
        if "remov" in normalizar_busca(acao) or "exclu" in normalizar_busca(acao):
            qtd = _enfileirar_acao_ia({
                "chave_unica": f"del_fer_{dt.isoformat()}",
                "tipo": "remover_feriado",
                "titulo": f"🗑️ Remover Feriado ({dt.strftime('%d/%m/%Y')})",
                "cor": "red",
                "rotulo_confirmar": "🗑️ Remover Feriado",
                "resumo_linhas": [("Data", dt.strftime("%d/%m/%Y"))],
                "tabela": tab_f,
                "col_data": c_dt,
                "data_iso": dt.isoformat(),
            })
            return {"enfileirado": True, "total_na_fila": qtd}
        payload = {c_dt: dt.isoformat()}
        c_desc = _escolher_coluna(cols_f, ("descricao", "nome"), "descricao")
        desc_s = str(descricao or "").strip() or "Feriado"
        if c_desc:
            payload[c_desc] = desc_s
        c_bl = _escolher_coluna(cols_f, ("fechado", "bloqueado", "sem_atendimento"))
        if c_bl:
            payload[c_bl] = bool(fechado)
        qtd = _enfileirar_acao_ia({
            "chave_unica": f"add_fer_{dt.isoformat()}",
            "tipo": "adicionar_feriado",
            "titulo": f"📅 Cadastrar Feriado ({dt.strftime('%d/%m/%Y')})",
            "cor": "green",
            "rotulo_confirmar": "✅ Cadastrar Feriado",
            "resumo_linhas": [("Data", dt.strftime("%d/%m/%Y")), ("Descrição", desc_s), ("Expediente", "Fechado" if fechado else "Aberto")],
            "tabela": tab_f,
            "payload": payload,
        })
        return {"enfileirado": True, "total_na_fila": qtd}

    def preparar_whatsapp_cliente(
        agendamento_id: int = 0,
        tipo_aviso: str = "personalizado",
        minutos: int = 0,
        mensagem_personalizada: str = "",
        telefone: str = "",
        nome_destinatario: str = "",
    ) -> dict:
        """Prepara botão de 1 toque no WhatsApp para cliente (ou prestador) sem alterar o banco.
        tipo_aviso: 'confirmar', 'chegando', 'atraso' ou 'personalizado'. Pode ser chamado várias vezes em lote."""
        ag_id_int = int(agendamento_id or 0)
        ag = None
        if ag_id_int > 0:
            res = supabase.table("agendamentos").select("*").eq("id", ag_id_int).limit(1).execute()
            if not res.data:
                return {"erro": f"Agendamento #{ag_id_int} não encontrado."}
            ag = res.data[0]

        nome = str(nome_destinatario or "").strip() or (str(ag.get("cliente_nome") or "").strip() if ag else "")
        tel = str(telefone or "").strip() or (str(ag.get("cliente_whatsapp") or "").strip() if ag else "")
        veic = str(ag.get("veiculo") or "").strip() if ag else ""
        placa = str(ag.get("placa") or "").strip().upper() if ag else ""
        serv = str(ag.get("tipo_servico") or "").strip() if ag else ""
        data_br = fmt_data_br(ag.get("data_agendamento")) if ag else ""
        hr = normalizar_hora(ag.get("hora_agendamento")) if ag else ""

        if not ag and not tel and not nome:
            return {"erro": "Informe o agendamento_id ou o nome/telefone do destinatário."}

        prim_nome = nome.split()[0] if nome else ""
        saud = f"Olá, {prim_nome}!" if prim_nome else "Olá!"
        min_int = int(minutos or 0)
        tipo_n = normalizar_busca(tipo_aviso)
        msg_pers = str(mensagem_personalizada or "").strip()

        veic_txt = f" do veículo {veic}" + (f" ({placa})" if placa else "") if veic else ""
        serv_txt = f" ({serv})" if serv else ""

        if msg_pers:
            msg_final = msg_pers
            etiqueta = "💬 Recado no WhatsApp"
        elif "cheg" in tipo_n or "caminh" in tipo_n:
            prev = f" (previsão de chegada em cerca de {min_int} minutos)" if min_int > 0 else ""
            msg_final = (
                f"{saud} Aqui é da AD Rastreamento Veicular. "
                f"Nosso técnico já está a caminho para o atendimento{veic_txt}{prev}. "
                "Qualquer dúvida, estamos à disposição!"
            )
            etiqueta = "🚗 Aviso: Estamos chegando"
        elif "atras" in tipo_n:
            prev = f" de aproximadamente {min_int} minutos" if min_int > 0 else ""
            hr_txt = f" (previsto para {hr})" if hr else ""
            msg_final = (
                f"{saud} Aqui é da AD Rastreamento Veicular. "
                f"Pedimos desculpas, mas teremos um pequeno atraso{prev} no atendimento{veic_txt}{hr_txt}. "
                "Assim que estivermos chegando avisaremos novamente. Obrigado pela compreensão!"
            )
            etiqueta = "⏱️ Aviso: Pequeno atraso"
        elif "confirm" in tipo_n:
            dh_txt = f" agendado para {data_br} às {hr}" if (data_br and hr) else (f" agendado para {data_br}" if data_br else "")
            msg_final = (
                f"{saud} Aqui é da AD Rastreamento Veicular. "
                f"Passando para confirmar seu atendimento{serv_txt}{veic_txt}{dh_txt}. "
                "Podemos manter confirmado?"
            )
            etiqueta = "✅ Confirmação de OS"
        else:
            return {"erro": "Informe tipo_aviso ('confirmar', 'chegando' ou 'atraso') ou escreva o texto em mensagem_personalizada."}

        url_wa = link_whatsapp_com_fallback(tel, msg_final)
        fila_wa = st.session_state.setdefault("ia_whatsapp_prontos", [])
        chave_wa = f"{ag_id_int}_{re.sub(r'\\D', '', tel)}_{tipo_n}"
        fila_wa = [x for x in fila_wa if x.get("chave") != chave_wa]
        fila_wa.append(
            {
                "chave": chave_wa,
                "etiqueta": etiqueta,
                "agendamento_id": ag_id_int,
                "nome": nome or "Cliente",
                "telefone": tel,
                "detalhe": f"{veic} ({placa}) • {data_br} {hr}".strip(" •") if ag else "",
                "mensagem": msg_final,
                "url": url_wa,
            }
        )
        st.session_state["ia_whatsapp_prontos"] = fila_wa
        return {
            "whatsapp_pronto": True,
            "destinatario": nome or "Cliente",
            "telefone_encontrado": bool(tel),
            "total_botoes_whatsapp": len(fila_wa),
        }

   def propor_reorganizar_rota_dia(
        data_iso: str,
        ids_em_ordem: str,
        horarios_em_ordem: str = "",
    ) -> dict:
        """Reorganiza a sequência de OS de um dia trocando os horários REAIS (hora_agendamento) entre elas sem conflito falso.
        ids_em_ordem: IDs separados por vírgula na nova ordem desejada (ex.: '91, 95, 92, 93, 94').
        horarios_em_ordem (opcional): horários HH:MM separados por vírgula; se vazio, reaproveita os próprios horários já existentes dessas OS no dia em ordem crescente."""
        dt = _parse_data_iso_estrita(data_iso)
        if not dt:
            return {"erro": "Data inválida. Use YYYY-MM-DD."}

        ids_raw = [int(x) for x in re.findall(r"\d+", str(ids_em_ordem or ""))]
        ids_lista = []
        for i in ids_raw:
            if i not in ids_lista:
                ids_lista.append(i)
        if len(ids_lista) < 2:
            return {"erro": "Informe pelo menos 2 IDs de agendamentos separados por vírgula para reorganizar a ordem."}

        ags_todos = carregar_agendamentos(apenas_agendadas=False)
        mapa_ags = {int(a["id"]): a for a in ags_todos if a.get("id") is not None}

        ags_alvo = []
        for aid in ids_lista:
            ag = mapa_ags.get(aid)
            if not ag:
                return {"erro": f"Agendamento #{aid} não encontrado."}
            if ag.get("status") == "Concluida":
                return {"erro": f"O agendamento #{aid} já está concluído e não pode entrar na reorganização."}
            ags_alvo.append(ag)

        horarios_finais = []
        hr_str = str(horarios_em_ordem or "").strip()
        if hr_str:
            partes_h = [p.strip() for p in re.split(r"[,;\n]+", hr_str) if p.strip()]
            if len(partes_h) != len(ids_lista):
                return {
                    "erro": f"Foram informados {len(partes_h)} horário(s) para {len(ids_lista)} OS. Informe a mesma quantidade ou deixe horarios_em_ordem vazio para reaproveitar os horários do dia."
                }
            for p in partes_h:
                hn = _normalizar_hora_estrita(p)
                if not hn:
                    return {"erro": f"Horário inválido: '{p}'. Use HH:MM."}
                horarios_finais.append(hn)
        else:
            # Reaproveita os horários existentes dessas OS nesse dia, em ordem cronológica
            slots_existentes = []
            for ag in ags_alvo:
                if str(ag.get("data_agendamento") or "")[:10] == dt.isoformat():
                    hn = normalizar_hora(ag.get("hora_agendamento"))
                    if hn:
                        slots_existentes.append(hn)
            slots_existentes = sorted(set(slots_existentes), key=_hora_para_min)

            if len(slots_existentes) < len(ids_lista):
                _, livres_dia = obter_horarios_status(ags_todos, dt.isoformat(), feriados=feriados)
                for lv in livres_dia:
                    if lv not in slots_existentes and all(abs(_hora_para_min(lv) - _hora_para_min(s)) >= 90 for s in slots_existentes):
                        slots_existentes.append(lv)
                        if len(slots_existentes) >= len(ids_lista):
                            break
                slots_existentes.sort(key=_hora_para_min)

            if len(slots_existentes) < len(ids_lista):
                return {
                    "erro": f"Só há {len(slots_existentes)} horário(s) disponível(is) em {dt.strftime('%d/%m/%Y')} para {len(ids_lista)} OS.",
                    "horarios_encontrados": slots_existentes,
                }
            horarios_finais = slots_existentes[: len(ids_lista)]

        # Valida conflito entre os novos horários escolhidos
        for i in range(len(horarios_finais)):
            for j in range(i + 1, len(horarios_finais)):
                if abs(_hora_para_min(horarios_finais[i]) - _hora_para_min(horarios_finais[j])) < 90:
                    return {
                        "erro": f"Os horários {horarios_finais[i]} e {horarios_finais[j]} têm menos de 1h30 de intervalo entre si."
                    }

        # Valida conflito apenas com OUTRAS OS do mesmo dia que NÃO estão sendo movidas
        ids_set = set(ids_lista)
        outras_do_dia = [
            a for a in ags_todos
            if agendamento_ativo(a)
            and int(a.get("id") or 0) not in ids_set
            and str(a.get("data_agendamento") or "")[:10] == dt.isoformat()
        ]
        for hn in horarios_finais:
            m_n = _hora_para_min(hn)
            for out_a in outras_do_dia:
                h_out = normalizar_hora(out_a.get("hora_agendamento"))
                if h_out and abs(m_n - _hora_para_min(h_out)) < 90:
                    return {
                        "erro": f"Horário {hn} conflita com a OS #{out_a.get('id')} ({out_a.get('veiculo')} às {h_out}), que não foi incluída na reorganização."
                    }

        alteracoes = []
        linhas = [("Data da Rota", f"{DIAS_SEMANA_COMPLETO[dt.weekday()]}, {dt.strftime('%d/%m/%Y')}")]
        qtd_mudancas = 0

        for pos, (ag, hr_novo) in enumerate(zip(ags_alvo, horarios_finais), start=1):
            d_ant = str(ag.get("data_agendamento") or "")[:10]
            h_ant = normalizar_hora(ag.get("hora_agendamento"))
            mudou = (d_ant != dt.isoformat()) or (h_ant != hr_novo)
            if mudou:
                qtd_mudancas += 1
            veic_pl = f"{ag.get('veiculo') or ''} ({ag.get('placa') or '-'})"
            end_curto = (ag.get("endereco") or "").strip()
            end_txt = f" • {end_curto[:45]}" if end_curto else ""
            seta = f"era {h_ant} → agora {hr_novo}" if mudou else f"mantém {hr_novo}"
            linhas.append((f"{pos}º • {hr_novo}", f"OS #{ag['id']} • {veic_pl} ({seta}){end_txt}"))
            alteracoes.append(
                {
                    "ag": ag,
                    "data_nova": dt.isoformat(),
                    "hora_nova": hr_novo,
                    "mudou": mudou,
                }
            )

        if qtd_mudancas == 0:
            return {"erro": "As OS já estão exatamente nessa ordem e nesses horários."}

        qtd = _enfileirar_acao_ia(
            {
                "chave_unica": f"reorg_rota_{dt.isoformat()}",
                "tipo": "reorganizar_rota",
                "titulo": f"🗺️ Confirmar Nova Ordem da Rota ({qtd_mudancas} OS alteradas)",
                "cor": "purple",
                "rotulo_confirmar": "✅ Aplicar Nova Ordem",
                "resumo_linhas": linhas,
                "alteracoes": alteracoes,
            }
        )
        return {
            "enfileirado": True,
            "os_alteradas": qtd_mudancas,
            "total_na_fila": qtd,
            "mensagem": "Card de confirmação exibido com os horários antigos e novos para o usuário clicar em Aplicar Nova Ordem.",
        }

    ferramentas = [
        consultar_horarios_livres,
        buscar_agendamentos,
        buscar_os_concluidas,
        resumo_financeiro,
        consultar_estoque_rastreadores,
        listar_empresas,
        listar_prestadores,
        listar_feriados,
        propor_agendamento,
        propor_editar_ou_reagendar_agendamento,
        propor_reorganizar_rota_dia,
        propor_cancelar_ou_frustrada,
        propor_finalizar_os,
        propor_editar_os_concluida,
        propor_reabrir_os,
        propor_cadastrar_rastreador,
        propor_transferir_rastreador,
        propor_editar_ou_excluir_rastreador,
        propor_cadastrar_empresa,
        propor_editar_ou_excluir_empresa,
        propor_cadastrar_prestador,
        propor_editar_prestador,
        propor_gerenciar_feriado,
    ]
    if "preparar_whatsapp_cliente" in locals():
        ferramentas.append(preparar_whatsapp_cliente)
    return ferramentas, {fn.__name__: fn for fn in ferramentas}


def _executar_acao_ia(acao: dict) -> tuple:
    tipo = acao.get("tipo")
    empresas = carregar_empresas()
    mapa_empresas = {e["nome"]: e for e in empresas}
    prestadores = carregar_prestadores()

    try:
        if tipo == "agendar":
            payload = dict(acao["payload"])
            conflito = verificar_conflito_horario(payload["data_agendamento"], payload["hora_agendamento"])
            if conflito:
                return False, f"Horário {payload['hora_agendamento']} ocupado ({conflito.get('veiculo')})."
            ev_id, err_g = gcal_criar_evento(payload, mapa_empresas=mapa_empresas)
            payload["google_event_id"] = ev_id
            ins = supabase.table("agendamentos").insert(payload).execute()
            if not ins.data:
                return False, "O banco não confirmou a criação do agendamento."
            novo_id = ins.data[0]["id"]
            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            aviso_g = f" (Google Agenda: {err_g})" if err_g else ""
            return True, f"Agendamento #{novo_id} ({payload['veiculo']}) salvo p/ {fmt_data_br(payload['data_agendamento'])} às {payload['hora_agendamento']}.{aviso_g}"

        if tipo == "reorganizar_rota":
            alteracoes = acao.get("alteracoes") or []
            atualizadas = []
            erros_lote = []
            for item in alteracoes:
                if not item.get("mudou"):
                    continue
                ag = item["ag"]
                d_nova = item["data_nova"]
                h_nova = item["hora_nova"]
                ant_str = f"{fmt_data_br(ag.get('data_agendamento'))} às {normalizar_hora(ag.get('hora_agendamento'))}"
                upd = {
                    "data_agendamento": d_nova,
                    "hora_agendamento": h_nova,
                }
                if ag.get("status") == "Frustrada":
                    upd["status"] = "Agendada"
                obs_ant = (ag.get("observacao") or "").strip()
                nota_rota = f"Rota reorganizada (era {ant_str})"
                upd["observacao"] = f"{obs_ant} | {nota_rota}" if obs_ant and nota_rota not in obs_ant else nota_rota

                ag_final = {**ag, **upd}
                if ag.get("google_event_id") or ag_final.get("status") == "Agendada":
                    try:
                        ev_id, _ = gcal_atualizar_evento(ag.get("google_event_id"), ag_final, mapa_empresas=mapa_empresas, concluida=False)
                        if ev_id:
                            upd["google_event_id"] = ev_id
                    except Exception:
                        pass

                res_u = supabase.table("agendamentos").update(upd).eq("id", ag["id"]).execute()
                if not res_u.data:
                    erros_lote.append(f"OS #{ag['id']} não foi gravada pelo banco.")
                else:
                    atualizadas.append(f"OS #{ag['id']} ({ag.get('veiculo') or ''}) → {h_nova}")

            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            if erros_lote and not atualizadas:
                return False, "Falha ao reorganizar rota: " + "; ".join(erros_lote)
            if erros_lote:
                return False, f"Parcial ({len(atualizadas)} OK, {len(erros_lote)} erro): " + "; ".join(erros_lote)
            return True, f"Rota atualizada na Agenda ({len(atualizadas)} OS): " + " • ".join(atualizadas)

        if tipo == "editar_agendamento":
            ag = acao["ag"]
            upd = dict(acao["upd"])
            if acao.get("mudou_dh"):
                conflito = verificar_conflito_horario(upd["data_agendamento"], upd["hora_agendamento"], ignorar_id=ag["id"])
                if conflito:
                    return False, f"OS #{ag['id']}: horário {upd['hora_agendamento']} ocupado ({conflito.get('veiculo')})."
            ag_final = {**ag, **upd}
            if ag.get("google_event_id") or ag_final.get("status") == "Agendada":
                ev_id, _ = gcal_atualizar_evento(ag.get("google_event_id"), ag_final, mapa_empresas=mapa_empresas, concluida=False)
                if ev_id:
                    upd["google_event_id"] = ev_id
            res_u = supabase.table("agendamentos").update(upd).eq("id", ag["id"]).execute()
            if not res_u.data:
                return False, f"OS #{ag['id']}: o banco não confirmou a atualização."
            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            if acao.get("mudou_dh"):
                msg_wa = mensagem_reagendamento_whatsapp(
                    ag_final.get("cliente_nome", ""), acao.get("cat_emp", "Vistoria"),
                    ag_final.get("tipo_servico", ""), ag_final.get("veiculo", ""),
                    ag_final.get("placa", ""), ag_final.get("data_agendamento", ""),
                    normalizar_hora(ag_final.get("hora_agendamento")),
                )
                st.session_state.aviso_wa_acao = {
                    "tipo": "reagendamento",
                    "titulo": f"🔄 OS #{ag['id']} reagendada p/ {fmt_data_br(ag_final.get('data_agendamento'))} às {normalizar_hora(ag_final.get('hora_agendamento'))}",
                    "subtitulo": "Toque abaixo para avisar o cliente no WhatsApp:",
                    "url": link_whatsapp_com_fallback(ag_final.get("cliente_whatsapp", ""), msg_wa),
                    "rotulo": "💬 Avisar Reagendamento no WhatsApp",
                }
            elif acao.get("mudou_prest") and (ag_final.get("prestador_nome") or "").lower() != PRESTADOR_PADRAO.lower():
                p_obj = obter_prestador_por_nome(ag_final.get("prestador_nome"), prestadores)
                tel_p = (p_obj.get("whatsapp") or "").strip() if p_obj else ""
                st.session_state.aviso_wa_acao = {
                    "tipo": "reagendamento",
                    "titulo": f"⇄ OS #{ag['id']} transferida para {ag_final.get('prestador_nome')}",
                    "subtitulo": "Toque abaixo para avisar o prestador no WhatsApp:",
                    "url": link_whatsapp_com_fallback(tel_p, mensagem_transferencia_prestador(ag_final.get("prestador_nome"), ag_final)),
                    "rotulo": f"💬 Avisar {ag_final.get('prestador_nome')} no WhatsApp",
                }
            return True, f"OS #{ag['id']} ({ag_final.get('veiculo') or ''}) atualizada."

        if tipo == "frustrada":
            ag = acao["ag"]
            gcal_excluir_evento(ag.get("google_event_id"))
            res_u = supabase.table("agendamentos").update({"status": "Frustrada", "observacao": acao["motivo"], "google_event_id": None}).eq("id", ag["id"]).execute()
            if not res_u.data:
                return False, f"OS #{ag['id']}: o banco não confirmou a alteração."
            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            return True, f"OS #{ag['id']} marcada como Frustrada."

        if tipo == "excluir_agendamento":
            ag = acao["ag"]
            gcal_excluir_evento(ag.get("google_event_id"))
            supabase.table("agendamentos").delete().eq("id", ag["id"]).execute()
            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            return True, f"OS #{ag['id']} excluída."

        if tipo == "finalizar_os":
            ag = acao["ag"]
            payload = dict(acao["payload"])
            r_sel = acao.get("rastreador")
            res_ins = supabase.table("vistorias").insert(payload).execute()
            os_criada_id = res_ins.data[0]["id"] if res_ins.data else None
            if r_sel:
                supabase.table("vistorias_rastreadores").update({
                    "status": "Instalado",
                    "vistoria_id": os_criada_id,
                    "placa_veiculo": payload["placa"],
                    "cliente_nome": payload["cliente_nome"],
                    "data_instalacao": datetime.now(timezone.utc).isoformat(),
                }).eq("id", r_sel["id"]).execute()
                _limpar_cache_seguro("limpar_cache_rastreadores", carregar_rastreadores)
            supabase.table("agendamentos").update({"status": "Concluida"}).eq("id", ag["id"]).execute()
            if ag.get("google_event_id"):
                gcal_atualizar_evento(ag["google_event_id"], ag, mapa_empresas=mapa_empresas, concluida=True)
            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            _limpar_cache_seguro("limpar_cache_vistorias", carregar_vistorias)
            return True, f"OS #{os_criada_id} finalizada."

        if tipo == "editar_os":
            os_id = acao["os_id"]
            res_u = supabase.table("vistorias").update(acao["upd"]).eq("id", os_id).execute()
            if not res_u.data:
                return False, f"OS #{os_id}: o banco não confirmou a atualização."
            _limpar_cache_seguro("limpar_cache_vistorias", carregar_vistorias)
            st.session_state.pdfs_prontos.pop(os_id, None)
            return True, f"OS #{os_id} atualizada."

        if tipo == "reabrir_os":
            v = acao["vistoria"]
            ag_id = v["agendamento_id"]
            ag_res = supabase.table("agendamentos").select("*").eq("id", ag_id).limit(1).execute()
            supabase.table("agendamentos").update({"status": "Agendada"}).eq("id", ag_id).execute()
            if ag_res.data and ag_res.data[0].get("google_event_id"):
                gcal_atualizar_evento(ag_res.data[0]["google_event_id"], ag_res.data[0], mapa_empresas=mapa_empresas, concluida=False)
            estornar_rastreador_os(v["id"], v.get("rastreador_codigo_id"), v.get("rastreador_imei"))
            supabase.table("vistorias").delete().eq("id", v["id"]).execute()
            _limpar_cache_seguro("limpar_cache_agendamentos", carregar_agendamentos)
            _limpar_cache_seguro("limpar_cache_vistorias", carregar_vistorias)
            return True, f"OS #{v['id']} reaberta na Agenda."

        if tipo == "cadastrar_rastreador":
            supabase.table("vistorias_rastreadores").insert(acao["payload"]).execute()
            _limpar_cache_seguro("limpar_cache_rastreadores", carregar_rastreadores)
            return True, "Rastreador cadastrado no estoque."

        if tipo == "transferir_rastreador":
            r = acao["rastreador"]
            ident = fmt_identificacao_rastreador(r.get("codigo_id"), r.get("imei"))
            if acao.get("para_central"):
                upd = {"status": "Na Central", "prestador_nome": None, "data_transferencia": None}
                msg_ok = f"Rastreador ({ident}) devolvido p/ Central."
            else:
                dest = acao["prestador_destino"]
                upd = {"status": "Com Prestador", "prestador_nome": dest, "data_transferencia": datetime.now(timezone.utc).isoformat()}
                msg_ok = f"Rastreador ({ident}) entregue p/ {dest}."
            supabase.table("vistorias_rastreadores").update(upd).eq("id", r["id"]).execute()
            _limpar_cache_seguro("limpar_cache_rastreadores", carregar_rastreadores)
            return True, msg_ok

        if tipo == "editar_rastreador":
            supabase.table("vistorias_rastreadores").update(acao["upd"]).eq("id", acao["estoque_id"]).execute()
            _limpar_cache_seguro("limpar_cache_rastreadores", carregar_rastreadores)
            return True, f"Rastreador #{acao['estoque_id']} atualizado."

        if tipo == "excluir_rastreador":
            supabase.table("vistorias_rastreadores").delete().eq("id", acao["estoque_id"]).execute()
            _limpar_cache_seguro("limpar_cache_rastreadores", carregar_rastreadores)
            return True, f"Rastreador #{acao['estoque_id']} excluído."

        if tipo == "cadastrar_empresa":
            supabase.table(acao["tabela"]).insert(acao["payload"]).execute()
            _limpar_cache_seguro("limpar_cache_empresas", carregar_empresas)
            return True, f"Empresa '{acao['payload']['nome']}' cadastrada."

        if tipo == "editar_empresa":
            q = supabase.table(acao["tabela"]).update(acao["upd"])
            q = q.eq("id", acao["emp_id"]) if acao.get("emp_id") is not None else q.eq("nome", acao["emp_nome"])
            q.execute()
            _limpar_cache_seguro("limpar_cache_empresas", carregar_empresas)
            return True, f"Empresa '{acao['emp_nome']}' atualizada."

        if tipo == "excluir_empresa":
            q = supabase.table(acao["tabela"]).delete()
            q = q.eq("id", acao["emp_id"]) if acao.get("emp_id") is not None else q.eq("nome", acao["emp_nome"])
            q.execute()
            _limpar_cache_seguro("limpar_cache_empresas", carregar_empresas)
            return True, f"Empresa '{acao['emp_nome']}' excluída."

        if tipo == "cadastrar_prestador":
            supabase.table(acao["tabela"]).insert(acao["payload"]).execute()
            _limpar_cache_seguro("limpar_cache_prestadores", carregar_prestadores)
            return True, f"Prestador '{acao['payload']['nome']}' cadastrado."

        if tipo == "editar_prestador":
            q = supabase.table(acao["tabela"]).update(acao["upd"])
            q = q.eq("id", acao["prest_id"]) if acao.get("prest_id") is not None else q.eq("nome", acao["prest_nome"])
            q.execute()
            _limpar_cache_seguro("limpar_cache_prestadores", carregar_prestadores)
            return True, f"Prestador '{acao['prest_nome']}' atualizado."

        if tipo == "adicionar_feriado":
            supabase.table(acao["tabela"]).insert(acao["payload"]).execute()
            _limpar_cache_seguro("limpar_cache_feriados", carregar_feriados)
            return True, "Feriado cadastrado."

        if tipo == "remover_feriado":
            supabase.table(acao["tabela"]).delete().eq(acao["col_data"], acao["data_iso"]).execute()
            _limpar_cache_seguro("limpar_cache_feriados", carregar_feriados)
            return True, f"Feriado {fmt_data_br(acao['data_iso'])} removido."

        return False, "Ação desconhecida."
    except Exception as e:
        return False, f"Erro ({tipo}): {e}"


@st.cache_resource(show_spinner=False)
def _obter_cliente_gemini(api_key: str):
    from google import genai
    return genai.Client(api_key=api_key)


def _chamar_assistente_gemini(
    prompt_usuario: str,
    historico_msgs: list,
    ctx: dict,
    audio_bytes: bytes = None,
    audio_mime: str = "audio/wav",
) -> str:
    import time as _t_sleep

    api_key = str(st.secrets.get("GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        return "⚠️ Configure `GEMINI_API_KEY` nos Secrets do Streamlit Cloud antes de usar o Assistente IA."

    try:
        from google.genai import types
        client = _obter_cliente_gemini(api_key)
    except ImportError:
        return "⚠️ A biblioteca `google-genai` não está instalada no `requirements.txt`."

    modelo_cfg = str(st.secrets.get("GEMINI_MODEL", "gemini-3.5-flash-lite") or "gemini-3.5-flash-lite").strip()
    modelos_tentar = [modelo_cfg]
    for fb in ("gemini-3.5-flash-lite", "gemini-4-hydrogen"):
        if fb not in modelos_tentar:
            modelos_tentar.append(fb)

    ferramentas, mapa_funcoes = _construir_ferramentas_ia(ctx)
    agora = agora_br()
    lista_emp_txt = ", ".join(f"{e.get('nome')} ({e.get('categoria_servico') or 'Vistoria'})" for e in ctx["empresas"])
    lista_prest_txt = ", ".join(listar_nomes_prestadores(ctx["prestadores"]))

    system_prompt = (
        "Você é o Assistente Completo do aplicativo Controle de Vistorias da AD Rastreamento Veicular. "
        "Responda sempre em português do Brasil, de forma curta, direta e fiel ao que o usuário pedir.\n"
        f"Hoje no Brasil: {DIAS_SEMANA_COMPLETO[agora.weekday()]}, {agora.strftime('%d/%m/%Y %H:%M')} (ISO: {agora.date().isoformat()}).\n"
        f"Empresas: {lista_emp_txt or 'nenhuma'}.\n"
        f"Prestadores ativos: {lista_prest_txt}.\n"
        "REGRAS OBRIGATÓRIAS:\n"
        "1. Expediente seg-sáb, blocos de 1h30 (07:00-16:00 padrão; extras 16:00-22:00). Almoço 11:30-13:00, domingos e feriados fechados são bloqueados.\n"
        "2. Sempre consulte o banco com as ferramentas antes de responder sobre OS, atrasadas, horários, estoque, financeiro, empresas ou prestadores.\n"
        "3. REORGANIZAR ORDEM / AGRUPAR BAIRROS / MELHOR TRAJETO / TROCAR HORÁRIOS ENTRE OS (CRÍTICO): a tela principal da Agenda ordena as OS pelo HORÁRIO (`hora_agendamento`). NUNCA tente mudar a ordem mexendo apenas na observação! Use SEMPRE a ferramenta `propor_reorganizar_rota_dia(data_iso, ids_em_ordem)` passando todos os IDs do dia na nova sequência desejada — ela troca os horários reais entre as OS sem dar conflito.\n"
        "4. OPERAÇÕES EM LOTE: para reagendar para outro dia, cancelar, finalizar, pagar ou mandar WhatsApp para várias OS, chame a ferramenta correspondente UMA VEZ PARA CADA OS na mesma resposta.\n"
        "5. WHATSAPP EM 1 TOQUE: sempre que o usuário pedir para avisar cliente ou prestador no WhatsApp (chegando, atraso, confirmar OS ou recado livre), busque o agendamento primeiro e chame `preparar_whatsapp_cliente`.\n"
        "6. Para alterações no banco, use sempre as ferramentas 'propor_*' e peça para o usuário clicar em Confirmar no card abaixo.\n"
        "7. Se receber áudio, comece com uma linha curta '🎤 Entendi: ...' e em seguida dê a resposta."
    )

    contents = []
    for m in historico_msgs[-6:]:
        role = "model" if m.get("role") == "assistant" else "user"
        txt = str(m.get("text") or "").strip()
        if txt:
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=txt)]))

    if audio_bytes:
        partes_user = [
            types.Part.from_text(text="Ouça o comando de voz em português do Brasil, execute todas as ferramentas necessárias e responda de forma direta."),
            types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime or "audio/wav"),
        ]
    else:
        partes_user = [types.Part.from_text(text=prompt_usuario)]
    contents.append(types.Content(role="user", parts=partes_user))

    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        tools=ferramentas,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.1,
    )

    def _gerar(contents_atuais):
        ultimo_erro = None
        for mod in modelos_tentar:
            for tentativa in range(2):
                try:
                    return client.models.generate_content(model=mod, contents=contents_atuais, config=config)
                except Exception as err:
                    ultimo_erro = err
                    err_low = str(err).lower()
                    eh_indisponivel = any(
                        k in err_low
                        for k in ("503", "unavailable", "high demand", "overloaded", "500", "internal", "429", "resource_exhausted", "deadline", "timeout")
                    )
                    eh_nao_encontrado = any(
                        k in err_low
                        for k in ("not found", "404", "not supported", "no longer available")
                    )
                    if eh_nao_encontrado:
                        break
                    if eh_indisponivel:
                        if tentativa == 0:
                            _t_sleep.sleep(1.5)
                            continue
                        break
                    raise err
        raise ultimo_erro

    try:
        for _ in range(8):
            resp = _gerar(contents)
            chamadas = list(resp.function_calls or [])
            if not chamadas:
                texto_final = ""
                if resp.candidates and resp.candidates[0].content and resp.candidates[0].content.parts:
                    textos = [
                        p.text for p in resp.candidates[0].content.parts
                        if getattr(p, "text", None) and not getattr(p, "thought", False)
                    ]
                    texto_final = "\n".join(textos).strip()
                if not texto_final:
                    texto_final = (resp.text or "").strip()
                if texto_final:
                    return texto_final
                break

            if resp.candidates and resp.candidates[0].content:
                contents.append(resp.candidates[0].content)

            partes_resp = []
            for fc in chamadas:
                fn = mapa_funcoes.get(fc.name)
                args = dict(fc.args or {})
                if not fn:
                    resultado = {"erro": f"Ferramenta desconhecida: {fc.name}"}
                else:
                    try:
                        resultado = fn(**args)
                    except Exception as err_fn:
                        resultado = {"erro": str(err_fn)}
                partes_resp.append(
                    types.Part.from_function_response(
                        name=fc.name,
                        response=resultado if isinstance(resultado, dict) else {"resultado": resultado},
                    )
                )
            contents.append(types.Content(role="user", parts=partes_resp))
    except Exception as e:
        err_str = str(e)
        if "503" in err_str or "UNAVAILABLE" in err_str.upper():
            return "⚠️ Os servidores da IA estão com pico momentâneo de acesso. Aguarde alguns segundos e toque em reenviar."
        return f"⚠️ Não consegui falar com o Assistente IA agora: {e}"

    fila_pend = st.session_state.get("ia_acoes_pendentes") or []
    fila_wa = st.session_state.get("ia_whatsapp_prontos") or []
    if fila_pend:
        return f"Preparei **{len(fila_pend)} ação(ões)** abaixo. Confira e toque em **Confirmar**."
    if fila_wa:
        return f"Preparei **{len(fila_wa)} mensagem(ns) do WhatsApp** abaixo. É só tocar no botão verde para abrir e enviar!"
    return "Concluí a consulta, mas não consegui montar a resposta. Tente novamente."


def tela_assistente_ia():
    mostrar_aviso_pendente()

    st.session_state.setdefault("ia_mensagens", [])
    st.session_state.setdefault("ia_acoes_pendentes", [])
    st.session_state.setdefault("ia_whatsapp_prontos", [])
    st.session_state.setdefault("ia_audio_key", 0)
    st.session_state.setdefault("ia_ultimo_erro_cmd", None)

    c_tit, c_lmp = st.columns([3.2, 1.3])
    with c_tit:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        render_html('<div class="cv-day-summary-slim" style="margin:0;">✨ Assistente Inteligente AD</div>')
    with c_lmp:
        if st.button(
            "🧹 Limpar",
            key="btn_ia_limpar",
            use_container_width=True,
            disabled=(
                not st.session_state.ia_mensagens
                and not st.session_state.ia_acoes_pendentes
                and not st.session_state.ia_whatsapp_prontos
                and not st.session_state.ia_ultimo_erro_cmd
            ),
        ):
            st.session_state.ia_mensagens = []
            st.session_state.ia_acoes_pendentes = []
            st.session_state.ia_whatsapp_prontos = []
            st.session_state.ia_ultimo_erro_cmd = None
            st.session_state.ia_audio_key += 1
            st.rerun()

    render_html(
        """
        <style>
        .ia-wrap-user { display:flex; justify-content:flex-end; margin:8px 0; }
        .ia-bubble-user {
            background: var(--purple-grad);
            color: #FFFFFF !important;
            padding: 10px 14px;
            border-radius: 16px 16px 4px 16px;
            max-width: 84%;
            font-size: 0.90rem;
            line-height: 1.4;
            box-shadow: 0 4px 12px rgba(99, 22, 161, 0.28);
            white-space: pre-wrap;
        }
        .ia-wrap-bot { display:flex; justify-content:flex-start; margin:8px 0; }
        .ia-bubble-bot {
            background: var(--surface-grad);
            color: var(--text) !important;
            border: 1px solid var(--border);
            border-left: 4px solid var(--purple);
            padding: 10px 14px;
            border-radius: 16px 16px 16px 4px;
            max-width: 90%;
            font-size: 0.90rem;
            line-height: 1.42;
            box-shadow: var(--shadow);
            white-space: pre-wrap;
        }
        .ia-voz-label {
            font-size: 0.80rem;
            font-weight: 700;
            color: var(--muted);
            margin: 2px 0 4px 2px;
        }
        .ia-lote-item {
            border-top: 1px dashed var(--border);
            padding-top: 6px;
            margin-top: 6px;
        }
        .ia-lote-item:first-child { border-top: none; padding-top: 0; margin-top: 0; }
        .ia-wa-card {
            background: var(--surface-grad);
            border: 1px solid rgba(37, 211, 102, 0.45);
            border-left: 4px solid #25D366;
            border-radius: 14px;
            padding: 10px 12px;
            margin: 8px 0;
            box-shadow: var(--shadow);
        }
        .ia-wa-head { font-size:0.86rem; font-weight:800; color:var(--text); }
        .ia-wa-sub { font-size:0.78rem; color:var(--muted); margin-top:2px; }
        .ia-wa-msg {
            background: rgba(37, 211, 102, 0.08);
            border: 1px solid rgba(37, 211, 102, 0.22);
            border-radius: 10px;
            padding: 8px 10px;
            margin: 8px 0;
            font-size: 0.84rem;
            color: var(--text);
            white-space: pre-wrap;
            line-height: 1.38;
        }
        a.ia-wa-btn {
            display: block;
            text-align: center;
            background: linear-gradient(135deg, #25D366, #128C7E);
            color: #FFFFFF !important;
            text-decoration: none !important;
            font-weight: 800;
            font-size: 0.86rem;
            padding: 9px 14px;
            border-radius: 10px;
            box-shadow: 0 3px 10px rgba(18, 140, 126, 0.28);
        }
        </style>
        """
    )

    if not st.session_state.ia_mensagens:
        render_html(
            """
            <div class="cv-card">
                <div class="cv-card-title">Controle total do aplicativo + WhatsApp em 1 toque</div>
                <div class="cv-card-sub">
                    Peça para agendar, reagendar OS, conferir estoque/financeiro ou <strong>mandar aviso no WhatsApp</strong>
                    (ex.: <em>"Avisa o cliente das 10h que estou chegando em 15 minutos"</em> ou
                    <em>"Prepara confirmação das OS de amanhã"</em>).
                </div>
            </div>
            """
        )
        qs1, qs2 = st.columns(2)
        with qs1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            if st.button("📅 Horários livres amanhã", key="ia_sug_0", use_container_width=True):
                st.session_state["ia_prompt_rapido"] = "Quais horários estão livres amanhã?"
                st.rerun()
        with qs2:
            if st.button("💬 Confirmar OS de amanhã", key="ia_sug_1", use_container_width=True):
                st.session_state["ia_prompt_rapido"] = "Prepare as mensagens de confirmação no WhatsApp para todos os agendamentos ativos de amanhã."
                st.rerun()

    for m in st.session_state.ia_mensagens:
        txt_html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc(m.get("text") or ""))
        if m.get("role") == "user":
            render_html(f'<div class="ia-wrap-user"><div class="ia-bubble-user">{txt_html}</div></div>')
        else:
            render_html(f'<div class="ia-wrap-bot"><div class="ia-bubble-bot">{txt_html}</div></div>')

    # Botões verdes prontos do WhatsApp (1 toque para abrir direto no cliente)
    wa_prontos = st.session_state.get("ia_whatsapp_prontos") or []
    if wa_prontos:
        for w in wa_prontos:
            tel_txt = w.get("telefone") or "Sem telefone cadastrado (escolha o contato ao abrir)"
            det_txt = f" • {w.get('detalhe')}" if w.get("detalhe") else ""
            rot_btn = f"💬 Abrir WhatsApp — {w.get('nome') or 'Cliente'}"
            render_html(
                f"""
                <div class="ia-wa-card">
                    <div class="ia-wa-head">{esc(w.get('etiqueta') or '💬 WhatsApp')} — {esc(w.get('nome') or 'Cliente')}</div>
                    <div class="ia-wa-sub">📞 {esc(tel_txt)}{esc(det_txt)}</div>
                    <div class="ia-wa-msg">{esc(w.get('mensagem') or '')}</div>
                    <a class="ia-wa-btn" href="{esc(w.get('url') or '#')}" target="_blank" rel="noopener noreferrer">{esc(rot_btn)}</a>
                </div>
                """
            )
        if st.button("✖ Ocultar botões de WhatsApp", key="btn_ia_fechar_wa", use_container_width=True):
            st.session_state.ia_whatsapp_prontos = []
            st.rerun()

    # Botão de 1 toque para reenviar caso a IA tenha sofrido pico momentâneo (503)
    retry_prompt = ""
    retry_audio = None
    retry_mime = "audio/wav"
    if st.session_state.get("ia_ultimo_erro_cmd"):
        if st.button("🔄 Reenviar último comando", key="btn_ia_retry_cmd", use_container_width=True):
            ult = st.session_state.pop("ia_ultimo_erro_cmd", None) or {}
            retry_prompt = ult.get("prompt") or ""
            retry_audio = ult.get("audio")
            retry_mime = ult.get("mime") or "audio/wav"

    acoes_p = st.session_state.get("ia_acoes_pendentes") or []
    if acoes_p:
        qtd_a = len(acoes_p)
        titulo_card = acoes_p[0].get("titulo") if qtd_a == 1 else f"📋 Confirmar {qtd_a} ações em lote"
        rotulo_ok = (acoes_p[0].get("rotulo_confirmar") or "✅ Confirmar") if qtd_a == 1 else f"✅ Confirmar Tudo ({qtd_a})"
        cor_a = acoes_p[0].get("cor", "green") if qtd_a == 1 else "green"

        blocos_html = []
        for idx, ac in enumerate(acoes_p, start=1):
            cab = f'<div style="font-size:0.86rem;font-weight:800;margin-bottom:2px;">{idx}. {esc(ac.get("titulo") or "")}</div>' if qtd_a > 1 else ""
            linhas_h = "".join(
                f'<div style="font-size:0.83rem;margin:1px 0;"><strong>{esc(k)}:</strong> {esc(v)}</div>'
                for k, v in (ac.get("resumo_linhas") or [])
            )
            blocos_html.append(f'<div class="ia-lote-item">{cab}{linhas_h}</div>')

        with st.container(border=True):
            render_html(
                f"""
                <span class="cv-confirm-marker" style="display:none;"></span>
                <div class="cv-confirm-title">{esc(titulo_card)}</div>
                <div style="margin:6px 0 10px 0;color:var(--confirm-text);">{"".join(blocos_html)}</div>
                """
            )
            cb_ok, cb_no = st.columns(2)
            with cb_ok:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                if cor_a == "red":
                    render_html('<span class="marker-red marker-hidden"></span>')
                elif cor_a == "green":
                    render_html('<span class="marker-green marker-hidden"></span>')
                if st.button(
                    rotulo_ok,
                    key="btn_ia_conf_ok",
                    type="primary" if cor_a == "purple" else "secondary",
                    use_container_width=True,
                ):
                    oks, erros = [], []
                    for ac in acoes_p:
                        ok_i, msg_i = _executar_acao_ia(ac)
                        (oks if ok_i else erros).append(msg_i)
                    st.session_state.ia_acoes_pendentes = []
                    resumo_exec = []
                    if oks:
                        resumo_exec.append("✅ " + "\n✅ ".join(oks))
                    if erros:
                        resumo_exec.append("⚠️ " + "\n⚠️ ".join(erros))
                    txt_final = "\n".join(resumo_exec)
                    if oks and not erros:
                        st.session_state.aviso_sucesso = f"{len(oks)} ação(ões) concluída(s) com sucesso!"
                    else:
                        st.session_state.aviso_alerta = f"{len(oks)} concluída(s) • {len(erros)} erro(s)."
                    st.session_state.ia_mensagens.append({"role": "assistant", "text": txt_final})
                    st.rerun()
            with cb_no:
                if st.button("✖ Cancelar" if qtd_a == 1 else "✖ Cancelar Tudo", key="btn_ia_conf_nao", use_container_width=True):
                    st.session_state.ia_acoes_pendentes = []
                    st.session_state.ia_mensagens.append({"role": "assistant", "text": "Cancelado. Nada foi alterado no sistema."})
                    st.rerun()

    render_html('<div class="cv-card-sep"></div>')

    # Campo principal (ideal para falar pelo microfone do teclado do celular ou digitar)
    render_html('<div class="ia-voz-label">🎤 Fale pelo microfone do teclado ou digite seu comando:</div>')
    with st.form("form_ia_chat", clear_on_submit=True):
        cmd_digitado = st.text_area(
            "Comando IA",
            placeholder="Toque aqui e aperte o microfone do teclado para falar (ou digite)...",
            height=90,
            label_visibility="collapsed",
            key="ia_input_cmd",
        )
        enviou = st.form_submit_button("➤ Enviar comando", type="primary", use_container_width=True)

    # Gravador interno opcional (recomendado para notebook ou áudios curtos de até 20s)
    audio_para_enviar = retry_audio
    audio_mime_enviar = retry_mime
    if hasattr(st, "audio_input"):
        with st.expander("🎙️ Gravador de áudio interno (opcional — melhor no PC ou áudios curtos)", expanded=False):
            ca_mic, ca_env = st.columns([4.0, 1.0])
            with ca_mic:
                render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                try:
                    audio_gravado = st.audio_input(
                        "Falar comando",
                        label_visibility="collapsed",
                        sample_rate=16000,
                        key=f"ia_audio_{st.session_state.ia_audio_key}",
                    )
                except TypeError:
                    audio_gravado = st.audio_input(
                        "Falar comando",
                        label_visibility="collapsed",
                        key=f"ia_audio_{st.session_state.ia_audio_key}",
                    )
            with ca_env:
                enviar_audio = st.button(
                    "➤",
                    key="btn_ia_enviar_audio",
                    type="primary",
                    disabled=(audio_gravado is None),
                    help="Enviar áudio gravado",
                    use_container_width=True,
                )

            if enviar_audio and audio_gravado is not None:
                audio_para_enviar = audio_gravado.getvalue()
                audio_mime_enviar = getattr(audio_gravado, "type", None) or "audio/wav"
                st.session_state.ia_audio_key += 1

    prompt_fila = st.session_state.pop("ia_prompt_rapido", "")
    eh_retry = bool(retry_prompt or retry_audio)
    prompt_final = (retry_prompt or prompt_fila or (cmd_digitado if enviou else "")).strip()

    if audio_para_enviar or prompt_final:
        hist_ant = list(st.session_state.ia_mensagens)
        st.session_state.ia_acoes_pendentes = []
        st.session_state.ia_whatsapp_prontos = []
        if not eh_retry:
            st.session_state.ia_mensagens.append(
                {"role": "user", "text": "🎤 Comando de voz enviado" if audio_para_enviar else prompt_final}
            )
        empresas = carregar_empresas()
        ctx = {
            "empresas": empresas,
            "mapa_empresas": {e["nome"]: e for e in empresas},
            "prestadores": carregar_prestadores(),
            "feriados": carregar_feriados(),
        }
        with st.spinner("Processando..."):
            resposta_bot = _chamar_assistente_gemini(
                prompt_final,
                hist_ant,
                ctx,
                audio_bytes=audio_para_enviar,
                audio_mime=audio_mime_enviar,
            )
        if resposta_bot.startswith("⚠️"):
            st.session_state.ia_ultimo_erro_cmd = {
                "prompt": prompt_final,
                "audio": audio_para_enviar,
                "mime": audio_mime_enviar,
            }
        else:
            st.session_state.ia_ultimo_erro_cmd = None
        st.session_state.ia_mensagens.append({"role": "assistant", "text": resposta_bot})
        st.rerun()
# =========================================================
# BARRA SUPERIOR E BARRA INFERIOR FIXA (ADM: 7 | PRESTADOR: 4)
# =========================================================
# =========================================================
# BARRA SUPERIOR E MENU DE ABAS NO TOPO (LIVRE DO SELO)
# =========================================================
# =========================================================
# TELA ESTOQUE AGRUPADO POR EMPRESA (GAVETAS EXPANSÍVEIS)
# =========================================================
def tela_estoque_agrupado():
    mostrar_aviso_pendente()

    modo_prest = eh_modo_prestador()
    prest_logado = (st.session_state.get("prestador_logado_nome") or "").strip()

    st.session_state.setdefault("est_abrir_cadastro", False)
    st.session_state.setdefault("est_gerenciar_id", None)
    st.session_state.setdefault("est_confirmar_exc_id", None)

    todos_r = carregar_rastreadores()
    empresas_cad = carregar_empresas()
    prestadores_cad = carregar_prestadores()
    nomes_prest_ativos = [
        (p.get("nome") or "").strip()
        for p in prestadores_cad
        if p.get("ativo") is not False and (p.get("nome") or "").strip()
    ]

    if modo_prest:
        p_low = prest_logado.lower()
        r_base = [
            r for r in todos_r
            if (r.get("prestador_nome") or "").strip().lower() == p_low
        ]
    else:
        r_base = list(todos_r)

    # Estilos das pílulas de resumo dentro das gavetas
    render_html(
        """
        <style>
        .est-pills { display:flex; flex-wrap:wrap; gap:6px; margin:2px 0 10px 0; }
        .est-pill {
            display:inline-block; padding:3px 10px; border-radius:999px;
            font-size:0.76rem; font-weight:700; border:1px solid var(--border);
            background: var(--surface-grad); color: var(--text);
        }
        .est-pill-central { background: rgba(34, 197, 94, 0.14); color: #15803d; border-color: rgba(34, 197, 94, 0.35); }
        .est-pill-prest { background: rgba(124, 58, 237, 0.14); color: #6d28d9; border-color: rgba(124, 58, 237, 0.35); }
        .est-pill-inst { background: rgba(59, 130, 246, 0.14); color: #1d4ed8; border-color: rgba(59, 130, 246, 0.35); }
        .est-pill-def { background: rgba(239, 68, 68, 0.14); color: #b91c1c; border-color: rgba(239, 68, 68, 0.35); }
        .est-row-card {
            background: var(--surface-grad);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 8px 12px;
            margin-bottom: 6px;
        }
        .est-row-title { font-size:0.88rem; font-weight:800; color:var(--text); }
        .est-row-sub { font-size:0.78rem; color:var(--muted); margin-top:2px; }
        </style>
        """
    )

    # Cabeçalho + botão de cadastrar (apenas ADM)
    if not modo_prest:
        ct1, ct2 = st.columns([2.6, 1.8])
        with ct1:
            render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
            tot_disp_geral = sum(1 for r in r_base if r.get("status") in ("Na Central", "Com Prestador"))
            render_html(f'<div class="cv-day-summary-slim" style="margin:0;">📡 Estoque • {tot_disp_geral} disponível(is)</div>')
        with ct2:
            rot_cad = "✖ Fechar" if st.session_state.est_abrir_cadastro else "+ Cadastrar"
            if st.button(rot_cad, key="btn_est_toggle_cad", type="primary", use_container_width=True):
                st.session_state.est_abrir_cadastro = not st.session_state.est_abrir_cadastro
                st.rerun()
    else:
        tot_comigo = sum(1 for r in r_base if r.get("status") == "Com Prestador")
        render_html(f'<div class="cv-day-summary-slim">📡 Meu Estoque • {tot_comigo} disponível(is) com você</div>')

    # Formulário de novo rastreador (ADM)
    if (not modo_prest) and st.session_state.est_abrir_cadastro:
        with st.container(border=True):
            render_html('<div class="cv-card-title" style="margin-bottom:8px;">📡 Cadastrar Novo Rastreador</div>')
            opcoes_emp = sorted({(e.get("nome") or "").strip() for e in empresas_cad if (e.get("nome") or "").strip()})
            for r in todos_r:
                en = (r.get("empresa_origem") or "").strip()
                if en and en not in opcoes_emp:
                    opcoes_emp.append(en)
            if not opcoes_emp:
                opcoes_emp = ["AD Rastreamento", "SAT Company"]
            opcoes_emp_form = opcoes_emp + ["Outra (digitar)"]

            with st.form("form_est_novo_rast", clear_on_submit=True):
                emp_sel = st.selectbox("Empresa dona do rastreador", opcoes_emp_form)
                emp_outra = st.text_input("Nome da outra empresa (se escolheu 'Outra')") if emp_sel == "Outra (digitar)" else ""
                fc1, fc2 = st.columns(2)
                with fc1:
                    novo_id = st.text_input("ID / Código do Rastreador", placeholder="Ex.: 4021")
                with fc2:
                    novo_imei = st.text_input("IMEI", placeholder="Ex.: 865432109876543")
                fc3, fc4 = st.columns(2)
                with fc3:
                    novo_mod = st.text_input("Modelo", placeholder="Ex.: Suntech ST310 / J16")
                with fc4:
                    loc_opcoes = ["Na Central (AD)"] + nomes_prest_ativos
                    novo_loc = st.selectbox("Localização inicial", loc_opcoes)

                if st.form_submit_button("✅ Salvar Rastreador", type="primary", use_container_width=True):
                    emp_final = emp_outra.strip() if emp_sel == "Outra (digitar)" else emp_sel
                    cid_l = novo_id.strip()
                    im_l = novo_imei.strip()
                    if not emp_final:
                        st.error("Informe a empresa dona do rastreador.")
                    elif not cid_l and not im_l:
                        st.error("Preencha pelo menos o ID ou o IMEI.")
                    else:
                        dup = None
                        for x in todos_r:
                            if cid_l and str(x.get("codigo_id") or "").strip().lower() == cid_l.lower():
                                dup = f"ID {cid_l}"
                                break
                            if im_l and str(x.get("imei") or "").strip().lower() == im_l.lower():
                                dup = f"IMEI {im_l}"
                                break
                        if dup:
                            st.error(f"Já existe um rastreador cadastrado com {dup}.")
                        else:
                            com_p = novo_loc != "Na Central (AD)"
                            payload = {
                                "empresa_origem": emp_final,
                                "codigo_id": cid_l or None,
                                "imei": im_l or None,
                                "modelo": novo_mod.strip() or None,
                                "status": "Com Prestador" if com_p else "Na Central",
                                "prestador_nome": novo_loc if com_p else None,
                                "data_transferencia": datetime.now(timezone.utc).isoformat() if com_p else None,
                            }
                            supabase.table("vistorias_rastreadores").insert(payload).execute()
                            limpar_cache_rastreadores()
                            st.session_state.est_abrir_cadastro = False
                            st.session_state.aviso_sucesso = f"Rastreador ({fmt_identificacao_rastreador(cid_l, im_l, novo_mod.strip())}) cadastrado em {emp_final}!"
                            st.rerun()

    # Busca e filtro de status
    fb1, fb2 = st.columns([2.4, 1.6])
    with fb1:
        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
        busca_est = st.text_input(
            "Buscar rastreador",
            placeholder="🔍 Buscar ID, IMEI, modelo, placa ou prestador...",
            label_visibility="collapsed",
            key="est_busca_txt",
        ).strip()
    with fb2:
        op_status = (
            ["Com você", "Instalados", "Todos"]
            if modo_prest
            else ["Disponíveis", "Na Central", "Com Prestador", "Instalados", "Defeito", "Todos"]
        )
        filtro_st = st.selectbox("Status", op_status, label_visibility="collapsed", key="est_filtro_st")

    def _passa_filtro_status(r: dict) -> bool:
        s = (r.get("status") or "").strip()
        if filtro_st == "Todos":
            return True
        if filtro_st == "Disponíveis":
            return s in ("Na Central", "Com Prestador")
        if filtro_st == "Com você":
            return s == "Com Prestador"
        if filtro_st == "Instalados":
            return s == "Instalado"
        return s == filtro_st

    # Agrupar por empresa (normalizando maiúsculas/minúsculas para não duplicar gavetas)
    grupos_todos = {}
    for r in r_base:
        emp_raw = (r.get("empresa_origem") or "Sem Empresa").strip() or "Sem Empresa"
        chave = normalizar_busca(emp_raw)
        if chave not in grupos_todos:
            grupos_todos[chave] = {"nome": emp_raw, "todos": [], "visiveis": []}
        grupos_todos[chave]["todos"].append(r)
        if _passa_filtro_status(r):
            if (not busca_est) or corresponde_busca(r, busca_est):
                grupos_todos[chave]["visiveis"].append(r)

    grupos_exibir = [g for g in grupos_todos.values() if g["visiveis"]]
    grupos_exibir.sort(key=lambda g: normalizar_busca(g["nome"]))

    if not grupos_exibir:
        render_html(
            """
            <div class="cv-card">
                <div class="cv-card-title">Nenhum rastreador encontrado</div>
                <div class="cv-card-sub">Altere o filtro acima ou cadastre novos rastreadores no botão <strong>+ Cadastrar</strong>.</div>
            </div>
            """
        )
        return

    for g in grupos_exibir:
        nome_emp = g["nome"]
        itens_todos = g["todos"]
        itens_vis = g["visiveis"]

        qtd_central = sum(1 for x in itens_todos if x.get("status") == "Na Central")
        qtd_inst = sum(1 for x in itens_todos if x.get("status") == "Instalado")
        qtd_def = sum(1 for x in itens_todos if x.get("status") == "Defeito")
        por_prest = {}
        for x in itens_todos:
            if x.get("status") == "Com Prestador":
                pn = (x.get("prestador_nome") or "Prestador").strip()
                por_prest[pn] = por_prest.get(pn, 0) + 1

        tot_disp_emp = qtd_central + sum(por_prest.values())

        # Montar título resumido da gaveta (ex.: SAT Company — 12 rastreadores • 6 na Central • 6 com Josué)
        partes_res = []
        if modo_prest:
            partes_res.append(f"{sum(por_prest.values())} com você")
            if qtd_inst:
                partes_res.append(f"{qtd_inst} instalado(s)")
        else:
            if qtd_central:
                partes_res.append(f"{qtd_central} na Central")
            for pn, qp in sorted(por_prest.items()):
                prim_nome = pn.split()[0] if pn.split() else pn
                partes_res.append(f"{qp} com {prim_nome}")
            if filtro_st in ("Instalados", "Todos") and qtd_inst:
                partes_res.append(f"{qtd_inst} instalado(s)")
            if filtro_st in ("Defeito", "Todos") and qtd_def:
                partes_res.append(f"{qtd_def} defeito")

        qtd_titulo = tot_disp_emp if filtro_st == "Disponíveis" else len(itens_vis)
        detalhe_txt = f" ({' • '.join(partes_res)})" if partes_res else ""
        titulo_exp = f"📡 {nome_emp} — {qtd_titulo} rastreador(es){detalhe_txt}"

        # Se o usuário buscou algo ou está editando um item desta empresa, abre automaticamente
        ids_desta_emp = {x.get("id") for x in itens_vis}
        abrir_auto = bool(busca_est) or (st.session_state.est_gerenciar_id in ids_desta_emp)

        with st.expander(titulo_exp, expanded=abrir_auto):
            # Pílulas coloridas com a divisão completa no topo da gaveta
            pills_html = []
            if (not modo_prest) and qtd_central:
                pills_html.append(f'<span class="est-pill est-pill-central">🏢 {qtd_central} na Central</span>')
            for pn, qp in sorted(por_prest.items()):
                rot_p = "com você" if modo_prest else f"com {esc(pn)}"
                pills_html.append(f'<span class="est-pill est-pill-prest">👷 {qp} {rot_p}</span>')
            if qtd_inst:
                pills_html.append(f'<span class="est-pill est-pill-inst">✅ {qtd_inst} instalado(s)</span>')
            if (not modo_prest) and qtd_def:
                pills_html.append(f'<span class="est-pill est-pill-def">⚠️ {qtd_def} defeito</span>')
            if pills_html:
                render_html(f'<div class="est-pills">{"".join(pills_html)}</div>')

            # Ordena: Na Central -> Com Prestador -> Instalado -> Defeito
            ordem_st = {"Na Central": 0, "Com Prestador": 1, "Instalado": 2, "Defeito": 3}
            itens_vis.sort(
                key=lambda x: (
                    ordem_st.get(x.get("status"), 9),
                    str(x.get("prestador_nome") or ""),
                    str(x.get("codigo_id") or ""),
                    str(x.get("imei") or ""),
                )
            )

            for r in itens_vis:
                rid = r["id"]
                st_r = (r.get("status") or "").strip()
                ident = fmt_identificacao_rastreador(r.get("codigo_id"), r.get("imei"), r.get("modelo"))

                if st_r == "Na Central":
                    cor_dot, desc_st = "🟢", "Na Central (AD)"
                elif st_r == "Com Prestador":
                    cor_dot = "🟣"
                    desc_st = f"Com {r.get('prestador_nome') or 'Prestador'}"
                elif st_r == "Instalado":
                    cor_dot = "🔵"
                    pl_v = (r.get("placa_veiculo") or "-").strip()
                    cl_v = (r.get("cliente_nome") or "").strip()
                    os_v = f" • OS #{r.get('vistoria_id')}" if r.get("vistoria_id") else ""
                    desc_st = f"Instalado • Placa {pl_v}" + (f" ({cl_v})" if cl_v else "") + os_v
                else:
                    cor_dot, desc_st = "🔴", "Com Defeito"

                if modo_prest:
                    render_html(
                        f"""
                        <div class="est-row-card">
                            <div class="est-row-title">{cor_dot} {esc(ident)}</div>
                            <div class="est-row-sub">{esc(desc_st)}</div>
                        </div>
                        """
                    )
                else:
                    cr1, cr2 = st.columns([4.1, 1.0])
                    with cr1:
                        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                        render_html(
                            f"""
                            <div class="est-row-card" style="margin-bottom:4px;">
                                <div class="est-row-title">{cor_dot} {esc(ident)}</div>
                                <div class="est-row-sub">{esc(desc_st)}</div>
                            </div>
                            """
                        )
                    with cr2:
                        aberto_r = st.session_state.est_gerenciar_id == rid
                        if st.button("✖" if aberto_r else "⚙️", key=f"btn_est_ger_{rid}", use_container_width=True):
                            st.session_state.est_gerenciar_id = None if aberto_r else rid
                            st.session_state.est_confirmar_exc_id = None
                            st.rerun()

                    # Painel rápido de ações só para o rastreador clicado (mantém a tela super leve)
                    if st.session_state.est_gerenciar_id == rid:
                        with st.container(border=True):
                            if st_r in ("Na Central", "Com Prestador"):
                                dest_ops = ["Na Central (AD)"] + nomes_prest_ativos
                                atual_loc = (
                                    r.get("prestador_nome")
                                    if (st_r == "Com Prestador" and r.get("prestador_nome") in dest_ops)
                                    else "Na Central (AD)"
                                )
                                idx_loc = dest_ops.index(atual_loc) if atual_loc in dest_ops else 0
                                cm1, cm2 = st.columns([2.6, 1.5])
                                with cm1:
                                    render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                                    novo_dest = st.selectbox(
                                        "Mover rastreador para",
                                        dest_ops,
                                        index=idx_loc,
                                        key=f"sel_est_mov_{rid}",
                                    )
                                with cm2:
                                    st.markdown("<div style='height:26px;'></div>", unsafe_allow_html=True)
                                    if st.button("⇄ Mover", key=f"btn_est_mov_{rid}", type="primary", use_container_width=True):
                                        if novo_dest == "Na Central (AD)":
                                            upd_m = {"status": "Na Central", "prestador_nome": None, "data_transferencia": None}
                                            msg_m = f"Rastreador ({ident}) devolvido para a Central!"
                                        else:
                                            upd_m = {
                                                "status": "Com Prestador",
                                                "prestador_nome": novo_dest,
                                                "data_transferencia": datetime.now(timezone.utc).isoformat(),
                                            }
                                            msg_m = f"Rastreador ({ident}) entregue para {novo_dest}!"
                                        supabase.table("vistorias_rastreadores").update(upd_m).eq("id", rid).execute()
                                        limpar_cache_rastreadores()
                                        st.session_state.est_gerenciar_id = None
                                        st.session_state.aviso_sucesso = msg_m
                                        st.rerun()

                            with st.form(f"form_est_edit_{rid}"):
                                ee1, ee2 = st.columns(2)
                                with ee1:
                                    ed_cid = st.text_input("ID", value=r.get("codigo_id") or "")
                                with ee2:
                                    ed_im = st.text_input("IMEI", value=r.get("imei") or "")
                                ee3, ee4 = st.columns(2)
                                with ee3:
                                    ed_mod = st.text_input("Modelo", value=r.get("modelo") or "")
                                with ee4:
                                    st_ops = ["Na Central", "Com Prestador", "Instalado", "Defeito"]
                                    idx_st = st_ops.index(st_r) if st_r in st_ops else 0
                                    ed_st = st.selectbox("Status", st_ops, index=idx_st)
                                ed_emp = st.text_input("Empresa dona", value=r.get("empresa_origem") or "")
                                if st.form_submit_button("💾 Salvar Alterações", use_container_width=True):
                                    upd_e = {
                                        "codigo_id": ed_cid.strip() or None,
                                        "imei": ed_im.strip() or None,
                                        "modelo": ed_mod.strip() or None,
                                        "empresa_origem": ed_emp.strip() or nome_emp,
                                        "status": ed_st,
                                    }
                                    if ed_st in ("Na Central", "Defeito"):
                                        upd_e["prestador_nome"] = None
                                        upd_e["data_transferencia"] = None
                                    supabase.table("vistorias_rastreadores").update(upd_e).eq("id", rid).execute()
                                    limpar_cache_rastreadores()
                                    st.session_state.est_gerenciar_id = None
                                    st.session_state.aviso_sucesso = "Rastreador atualizado!"
                                    st.rerun()

                            if st_r != "Instalado":
                                if st.session_state.est_confirmar_exc_id == rid:
                                    ex1, ex2 = st.columns(2)
                                    with ex1:
                                        render_html('<span class="cv-inline-pair-marker marker-hidden"></span>')
                                        render_html('<span class="marker-red marker-hidden"></span>')
                                        if st.button("🗑️ Confirmar Exclusão", key=f"btn_est_del_ok_{rid}", use_container_width=True):
                                            supabase.table("vistorias_rastreadores").delete().eq("id", rid).execute()
                                            limpar_cache_rastreadores()
                                            st.session_state.est_gerenciar_id = None
                                            st.session_state.est_confirmar_exc_id = None
                                            st.session_state.aviso_sucesso = "Rastreador excluído do estoque!"
                                            st.rerun()
                                    with ex2:
                                        if st.button("Cancelar", key=f"btn_est_del_no_{rid}", use_container_width=True):
                                            st.session_state.est_confirmar_exc_id = None
                                            st.rerun()
                                else:
                                    render_html('<span class="marker-red marker-hidden"></span>')
                                    if st.button("🗑️ Excluir Rastreador", key=f"btn_est_del_{rid}", use_container_width=True):
                                        st.session_state.est_confirmar_exc_id = rid
                                        st.rerun()


# =========================================================
# MENU SUPERIOR ENXUTO (ADM: 4 ABAS | PRESTADOR: 3 ABAS)
# =========================================================
def render_barra_inferior():
    render_html(
        """
        <style>
        div[data-testid="stElementContainer"]:has(.cv-top-nav-marker),
        div.element-container:has(.cv-top-nav-marker),
        div[data-testid="stElementContainer"]:has(.cv-sub-nav-marker),
        div.element-container:has(.cv-sub-nav-marker) {
            display: none !important;
            height: 0 !important;
            margin: 0 !important;
            padding: 0 !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) {
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            align-items: stretch !important;
            gap: 6px !important;
            background: var(--surface-grad) !important;
            border: 1px solid var(--border) !important;
            border-radius: 16px !important;
            padding: 6px !important;
            margin: 4px 0 8px 0 !important;
            box-shadow: var(--shadow) !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) > div[data-testid="column"] {
            flex: 1 1 0% !important;
            min-width: 0 !important;
            width: 0 !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) button {
            min-height: 48px !important;
            height: auto !important;
            padding: 6px 2px !important;
            border-radius: 12px !important;
            line-height: 1.2 !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) button[kind="secondary"],
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) button[data-testid="stBaseButton-secondary"] {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            color: var(--text) !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) button p {
            font-size: 0.78rem !important;
            font-weight: 700 !important;
            white-space: pre-line !important;
            margin: 0 !important;
            line-height: 1.2 !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) {
            display: flex !important;
            flex-direction: row !important;
            flex-wrap: nowrap !important;
            gap: 6px !important;
            background: var(--surface-grad) !important;
            border: 1px solid var(--border) !important;
            border-radius: 999px !important;
            padding: 4px !important;
            margin: 0 0 10px 0 !important;
            box-shadow: var(--shadow) !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) > div[data-testid="stColumn"],
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) > div[data-testid="column"] {
            flex: 1 1 0% !important;
            min-width: 0 !important;
            width: 0 !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) button {
            min-height: 36px !important;
            height: 36px !important;
            padding: 4px 10px !important;
            border-radius: 999px !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) button[kind="secondary"],
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) button[data-testid="stBaseButton-secondary"] {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            color: var(--text) !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) button p {
            font-size: 0.80rem !important;
            font-weight: 700 !important;
            margin: 0 !important;
        }
        @media (max-width: 640px) {
            div[data-testid="stHorizontalBlock"]:has(.cv-top-nav-marker) button p {
                font-size: 0.72rem !important;
            }
            div[data-testid="stHorizontalBlock"]:has(.cv-sub-nav-marker) button p {
                font-size: 0.75rem !important;
            }
        }
        </style>
        """
    )

    pag = st.session_state.pagina
    modo_prest = eh_modo_prestador()

    if modo_prest:
        grupos = [
            ("Agenda", "📅  \nAgenda", ("Agenda", "Ordem de Serviço"), "Agenda"),
            ("Estoque", "📡  \nEstoque", ("Estoque",), "Estoque"),
            ("Perfil", "👤  \nPerfil", ("Perfil",), "Perfil"),
        ]
    else:
        grupos = [
            ("Agenda", "📅  \nAgenda", ("Agenda", "Ordem de Serviço"), "Agenda"),
            ("Gestão", "📋  \nGestão", ("Estoque", "Empresas"), "Estoque"),
            ("IA", "✨  \nIA", ("Assistente IA",), "Assistente IA"),
            ("Perfil", "👤  \nPerfil", ("Financeiro", "Perfil"), "Financeiro"),
        ]

    cols_nav = st.columns(len(grupos))
    for idx, (col, (chave_g, rotulo_g, pags_g, pag_padrao)) in enumerate(zip(cols_nav, grupos)):
        with col:
            if idx == 0:
                render_html('<span class="cv-top-nav-marker marker-hidden"></span>')
            ativo = pag in pags_g
            if st.button(
                rotulo_g,
                key=f"nav_grp_{chave_g}",
                type="primary" if ativo else "secondary",
                use_container_width=True,
            ):
                if not ativo:
                    st.session_state.pagina = pag_padrao
                    fechar_paineis_abertos()
                    st.rerun()

    # Sub-menu em pílulas para grupos com 2 telas
    sub_abas = []
    if pag in ("Agenda", "Ordem de Serviço"):
        sub_abas = [
            ("Agenda", "📅 Agenda"),
            ("Ordem de Serviço", "✅ OS"),
        ]
    elif (not modo_prest) and pag in ("Estoque", "Empresas"):
        sub_abas = [
            ("Estoque", "📡 Estoque"),
            ("Empresas", "🤝 Empresas e Prestadores"),
        ]
    elif (not modo_prest) and pag in ("Financeiro", "Perfil"):
        sub_abas = [
            ("Financeiro", "💰 Financeiro"),
            ("Perfil", "👤 Perfil"),
        ]

    if sub_abas:
        cols_sub = st.columns(len(sub_abas))
        for idx, (col, (pag_s, rot_s)) in enumerate(zip(cols_sub, sub_abas)):
            with col:
                if idx == 0:
                    render_html('<span class="cv-sub-nav-marker marker-hidden"></span>')
                if st.button(
                    rot_s,
                    key=f"subnav_{pag_s}",
                    type="primary" if pag == pag_s else "secondary",
                    use_container_width=True,
                ):
                    if pag != pag_s:
                        st.session_state.pagina = pag_s
                        fechar_paineis_abertos()
                        st.rerun()


def main():
    sincronizar_sessao()

    if not st.session_state.autenticado:
        tela_login()
        return

    modo_prest = eh_modo_prestador()
    if modo_prest and st.session_state.pagina not in ("Agenda", "Ordem de Serviço", "Estoque", "Perfil"):
        st.session_state.pagina = "Agenda"
    elif (not modo_prest) and st.session_state.pagina == "PDF":
        st.session_state.pagina = "Agenda"

    titulo_topo = (
        f"👷 {esc(st.session_state.get('prestador_logado_nome') or 'Prestador')}"
        if modo_prest
        else "🚗 Controle de Vistorias"
    )

    top1, top2, top3 = st.columns([3.8, 0.55, 0.95])
    with top1:
        render_html(f'<div class="brand-bar cv-top-bar-marker">{titulo_topo}</div>')
    with top2:
        botao_alternar_tema("app")
    with top3:
        if st.button("🚪 Sair", key="btn_sair_app", use_container_width=True):
            encerrar_sessao()
            st.rerun()

    render_barra_inferior()

    if not modo_prest:
        render_alerta_armazenamento_90()

    if st.session_state.pagina == "Agenda":
        tela_agenda()
    elif st.session_state.pagina == "Ordem de Serviço":
        tela_ordem_servico()
    elif st.session_state.pagina == "Estoque":
        tela_estoque_agrupado()
    elif st.session_state.pagina == "Empresas" and (not modo_prest):
        tela_empresas()
    elif st.session_state.pagina == "Financeiro" and (not modo_prest):
        tela_financeiro()
    elif st.session_state.pagina == "Assistente IA" and (not modo_prest):
        tela_assistente_ia()
    elif st.session_state.pagina == "Perfil":
        tela_perfil()

    render_html('<div style="height:76px;"></div>')


if __name__ == "__main__":
    main()
