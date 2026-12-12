"""Geração do Termo de Responsabilidade de Guarda e Acesso (SEL/LSEE EESC-USP) em PDF."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import pymupdf

IMG_DIR = Path(__file__).resolve().parent.parent / "static" / "img"
EESC_LOGO_PATH = IMG_DIR / "eesc_usp_logo.png"
LSEE_LOGO_PATH = IMG_DIR / "etiqueta_logo.png"

TEXT_P1 = (
    "Declaro que cadastrei meu cartão USP para ter acesso às instalações do Departamento de "
    "Engenharia Elétrica (SEL) e ao Laboratório de Sistemas de Energia Elétrica (LSEE) e que estou "
    "ciente que é para uso pessoal e intransferível, sendo que em nenhuma hipótese poderá ser cedido ou "
    "emprestado com a finalidade de ter acesso ao referido Departamento e Laboratório."
)

TEXT_P2 = (
    "Declaro ainda, que estou ciente que deverei responder por qualquer registro efetuado através deste "
    "cartão, devendo comunicar imediatamente o Departamento e ao Laboratório em caso de roubo ou "
    "perda do mesmo, para que possam fazer o bloqueio de acesso."
)


def _fmt_birth_br(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            return datetime.strptime(s, "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        pass
    return s


def _normalize_user_fields(user: Dict[str, Any]) -> Dict[str, str]:
    full_name = str(user.get("nome_completo") or "").strip() or str(user.get("nome") or "").strip()
    return {
        "nome": full_name,
        "nusp": str(user.get("registration") or "").strip(),
        "cpf": str(user.get("cpf") or "").strip(),
        "telefone": str(user.get("telefone") or "").strip(),
        "data_nascimento": _fmt_birth_br(user.get("data_nascimento")),
        "email": str(user.get("email") or "").strip(),
        "orientador": str(user.get("orientador_nome") or "").strip(),
    }


def _draw_field_line(
    page: pymupdf.Page,
    x: float,
    y: float,
    label: str,
    value: str,
    end_x: float,
    fontname: str = "tiro",
    fontsize: float = 10.5,
) -> None:
    page.insert_text((x, y), label, fontname=fontname, fontsize=fontsize, color=(0, 0, 0))
    label_w = pymupdf.get_text_length(label, fontname=fontname, fontsize=fontsize)
    line_start = x + label_w + 3
    if line_start < end_x:
        page.draw_line((line_start, y + 2), (end_x, y + 2), color=(0, 0, 0), width=0.7)
        if value:
            max_w = max(10.0, end_x - line_start - 4)
            txt = value
            while txt and pymupdf.get_text_length(txt, fontname=fontname, fontsize=fontsize) > max_w:
                txt = txt[:-1]
            page.insert_text((line_start + 3, y), txt, fontname=fontname, fontsize=fontsize, color=(0, 0, 0))


def _draw_common_header_and_body(page: pymupdf.Page, fields: Dict[str, str]) -> None:
    w = page.rect.width  # 595 pt (A4)
    margin_l = 65.0
    margin_r = w - 55.0

    # Cabeçalho institucional idêntico ao modelo (LSEE à esquerda + USP/EESC/SEL ao centro)
    if LSEE_LOGO_PATH.exists():
        page.insert_image(pymupdf.Rect(margin_l, 42, margin_l + 95, 78), filename=str(LSEE_LOGO_PATH), keep_proportion=True)

    eesc_x = 178.0
    if EESC_LOGO_PATH.exists():
        page.insert_image(pymupdf.Rect(eesc_x, 42, eesc_x + 36, 78), filename=str(EESC_LOGO_PATH), keep_proportion=True)
        txt_x = eesc_x + 42.0
    else:
        txt_x = eesc_x

    page.insert_text((txt_x, 53), "UNIVERSIDADE DE SÃO PAULO", fontname="helv", fontsize=7.5, color=(0.05, 0.45, 0.15))
    page.insert_text((txt_x, 64), "ESCOLA DE ENGENHARIA DE SÃO CARLOS", fontname="helv", fontsize=7.5, color=(0.05, 0.2, 0.55))
    page.insert_text((txt_x, 75), "DEPARTAMENTO DE ENGENHARIA ELÉTRICA", fontname="heit", fontsize=7.5, color=(0, 0, 0))

    # Títulos centralizados
    titles = [
        ("Termo de Responsabilidade de Guarda e Acesso", "tiro", 16.0, False, 134.0),
        ("Departamento de Engenharia Elétrica - SEL", "tiro", 15.0, False, 155.0),
        ("Laboratório de Sistemas de Energia Elétrica - LSEE", "tibo", 15.0, True, 176.0),
        ("EESC – USP", "tiro", 15.0, False, 212.0),
    ]
    for txt, font, size, underline, y_pos in titles:
        tw = pymupdf.get_text_length(txt, fontname=font, fontsize=size)
        tx = (w - tw) / 2.0
        page.insert_text((tx, y_pos), txt, fontname=font, fontsize=size, color=(0, 0, 0))
        if underline:
            page.draw_line((tx, y_pos + 2), (tx + tw, y_pos + 2), color=(0, 0, 0), width=1.1)

    # Parágrafos declaratórios
    p1_rect = pymupdf.Rect(margin_l, 240, margin_r, 326)
    page.insert_textbox(p1_rect, TEXT_P1, fontname="tiro", fontsize=11.0, align=pymupdf.TEXT_ALIGN_JUSTIFY, lineheight=1.32)

    p2_rect = pymupdf.Rect(margin_l, 330, margin_r, 400)
    page.insert_textbox(p2_rect, TEXT_P2, fontname="tiro", fontsize=11.0, align=pymupdf.TEXT_ALIGN_JUSTIFY, lineheight=1.32)

    # Data centralizada
    date_txt = "São Carlos,____/____/_____"
    dw = pymupdf.get_text_length(date_txt, fontname="tiro", fontsize=11.0)
    page.insert_text(((w - dw) / 2.0, 428), date_txt, fontname="tiro", fontsize=11.0, color=(0, 0, 0))

    # Bloco de assinatura à direita
    rx = 232.0
    sig_end_x = margin_r - 22.0
    _draw_field_line(page, rx, 492, "Assinatura:", "", sig_end_x)
    _draw_field_line(page, rx, 516, "Nome:", fields["nome"], sig_end_x)
    _draw_field_line(page, rx, 540, "Número USP:", fields["nusp"], sig_end_x)
    _draw_field_line(page, rx, 564, "E-mail:", fields["email"], sig_end_x)
    _draw_field_line(page, rx, 588, "Nome do Responsável (orientador):", fields["orientador"], sig_end_x)


def build_access_term_pdf(user: Dict[str, Any]) -> bytes:
    """Gera o Termo de Responsabilidade em PDF (2 páginas: Aluno e Responsável)."""
    fields = _normalize_user_fields(user)
    doc = pymupdf.open()

    # Página 1: Dados do aluno
    p1 = doc.new_page(width=595, height=842)
    _draw_common_header_and_body(p1, fields)
    ml, mr = 65.0, 595.0 - 55.0
    _draw_field_line(p1, ml, 610, "Nome do aluno:", fields["nome"], mr - 48)
    _draw_field_line(p1, ml, 658, "Número USP:", fields["nusp"], 228.0)
    _draw_field_line(p1, 232.0, 658, "Assinatura do aluno:", "", mr - 48)
    _draw_field_line(p1, ml, 683, "CPF:", fields["cpf"], 228.0)
    _draw_field_line(p1, 232.0, 683, "Telefone p/ contato:", fields["telefone"], mr - 48)
    _draw_field_line(p1, ml, 708, "Data de Nascimento:", fields["data_nascimento"], 228.0)
    _draw_field_line(p1, 232.0, 708, "E-mail:", fields["email"], mr - 48)
    p1.draw_line((ml, 748), (mr + 15, 748), color=(0, 0, 0), width=1.2)

    # Página 2: Dados do responsável (orientador)
    p2 = doc.new_page(width=595, height=842)
    _draw_common_header_and_body(p2, fields)
    _draw_field_line(p2, ml, 610, "Nome do Responsável (Orientador):", fields["orientador"], mr - 48)
    _draw_field_line(p2, ml, 658, "Assinatura do Responsável:", "", mr - 48)
    p2.draw_line((ml, 748), (mr + 15, 748), color=(0, 0, 0), width=1.2)

    out = doc.tobytes(deflate=True)
    doc.close()
    return out
