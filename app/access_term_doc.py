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
    line_start = x + label_w + 6
    if line_start < end_x:
        page.draw_line((line_start, y + 2), (end_x, y + 2), color=(0, 0, 0), width=0.7)
        if value:
            max_w = max(10.0, end_x - line_start - 6)
            txt = value
            while txt and pymupdf.get_text_length(txt, fontname=fontname, fontsize=fontsize) > max_w:
                txt = txt[:-1]
            page.insert_text((line_start + 5, y), txt, fontname=fontname, fontsize=fontsize, color=(0, 0, 0))


def _draw_header_and_body(page: pymupdf.Page) -> None:
    w = page.rect.width  # 595 pt (A4)
    margin_l = 65.0
    margin_r = w - 65.0

    # Cabeçalho institucional (LSEE à esquerda + USP/EESC/SEL ao centro)
    if LSEE_LOGO_PATH.exists():
        page.insert_image(pymupdf.Rect(margin_l, 42, margin_l + 95, 78), filename=str(LSEE_LOGO_PATH), keep_proportion=True)

    eesc_x = 182.0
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
        ("Termo de Responsabilidade de Guarda e Acesso", "tiro", 15.5, False, 134.0),
        ("Departamento de Engenharia Elétrica - SEL", "tiro", 14.5, False, 155.0),
        ("Laboratório de Sistemas de Energia Elétrica - LSEE", "tibo", 14.5, True, 176.0),
        ("EESC - USP", "tiro", 14.5, False, 210.0),
    ]
    for txt, font, size, underline, y_pos in titles:
        tw = pymupdf.get_text_length(txt, fontname=font, fontsize=size)
        tx = (w - tw) / 2.0
        page.insert_text((tx, y_pos), txt, fontname=font, fontsize=size, color=(0, 0, 0))
        if underline:
            hits = page.search_for(txt)
            if hits:
                r = hits[0]
                page.draw_line((r.x0, y_pos + 2.5), (r.x1, y_pos + 2.5), color=(0, 0, 0), width=1.1)
            else:
                page.draw_line((tx, y_pos + 2.5), (tx + tw + 14.0, y_pos + 2.5), color=(0, 0, 0), width=1.1)

    # Parágrafos declaratórios
    p1_rect = pymupdf.Rect(margin_l, 238, margin_r, 320)
    page.insert_textbox(p1_rect, TEXT_P1, fontname="tiro", fontsize=10.5, align=pymupdf.TEXT_ALIGN_JUSTIFY, lineheight=1.32)

    p2_rect = pymupdf.Rect(margin_l, 322, margin_r, 392)
    page.insert_textbox(p2_rect, TEXT_P2, fontname="tiro", fontsize=10.5, align=pymupdf.TEXT_ALIGN_JUSTIFY, lineheight=1.32)

    # Data centralizada
    date_txt = "São Carlos, ____ / ____ / ____"
    dw = pymupdf.get_text_length(date_txt, fontname="tiro", fontsize=10.5)
    page.insert_text(((w - dw) / 2.0, 418), date_txt, fontname="tiro", fontsize=10.5, color=(0, 0, 0))


def build_access_term_pdf(user: Dict[str, Any]) -> bytes:
    """Gera o Termo de Responsabilidade em PDF (1 página, modelo oficial LSEE/SEL)."""
    fields = _normalize_user_fields(user)
    doc = pymupdf.open()

    p1 = doc.new_page(width=595, height=842)
    _draw_header_and_body(p1)

    ml, mr = 65.0, 595.0 - 65.0
    mid_end = 228.0
    col2_x = 236.0

    _draw_field_line(p1, ml, 456, "Nome do aluno:", fields["nome"], mr)

    _draw_field_line(p1, ml, 504, "Número USP:", fields["nusp"], mid_end)
    _draw_field_line(p1, col2_x, 504, "Assinatura do aluno:", "", mr)

    _draw_field_line(p1, ml, 530, "CPF:", fields["cpf"], mid_end)
    _draw_field_line(p1, col2_x, 530, "Telefone p/ contato:", fields["telefone"], mr)

    _draw_field_line(p1, ml, 556, "Data de Nascimento:", fields["data_nascimento"], mid_end)
    _draw_field_line(p1, col2_x, 556, "E-mail:", fields["email"], mr)

    _draw_field_line(p1, ml, 608, "Nome do Responsável (Orientador):", fields["orientador"], mr)
    _draw_field_line(p1, ml, 656, "Assinatura do Responsável:", "", mr)

    # Rodapé institucional
    p1.draw_line((ml, 748), (mr, 748), color=(0, 0, 0), width=0.9)
    f1 = "Av. Trabalhador São-carlense, 400 - C.P.: 359 - CEP: 13560-970 - São Carlos - SP - Brasil"
    f2 = "Fone (16)3373-9365 - FAX (16)3373-9372 - E-mail: ee@sc.usp.br - http://www.sel.eesc.usp.br"
    f1w = pymupdf.get_text_length(f1, fontname="tiit", fontsize=8.0)
    f2w = pymupdf.get_text_length(f2, fontname="tiit", fontsize=8.0)
    p1.insert_text(((595.0 - f1w) / 2.0, 764), f1, fontname="tiit", fontsize=8.0, color=(0.2, 0.2, 0.2))
    p1.insert_text(((595.0 - f2w) / 2.0, 777), f2, fontname="tiit", fontsize=8.0, color=(0.2, 0.2, 0.2))

    out = doc.tobytes(deflate=True)
    doc.close()
    return out
