"""Geração do Termo de Responsabilidade de Guarda e Acesso (SEL/LSEE EESC-USP) em PDF e Word (.docx)."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict
from xml.sax.saxutils import escape as xml_esc

import pymupdf

LOGO_PATH = Path(__file__).resolve().parent.parent / "static" / "img" / "eesc_usp_logo.png"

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
    return {
        "nome": str(user.get("nome") or "").strip(),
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
    line_start = x + label_w + 4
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
    margin_l = 62.0
    margin_r = w - 62.0

    if LOGO_PATH.exists():
        page.insert_image(pymupdf.Rect(margin_l, 36, margin_l + 210, 88), filename=str(LOGO_PATH), keep_proportion=True)

    # Títulos centralizados
    titles = [
        ("Termo de Responsabilidade de Guarda e Acesso", "tiro", 15.0, False, 128.0),
        ("Departamento de Engenharia Elétrica - SEL", "tiro", 14.0, False, 148.0),
        ("Laboratório de Sistemas de Energia Elétrica - LSEE", "tibo", 14.0, True, 168.0),
        ("EESC – USP", "tiro", 14.0, False, 202.0),
    ]
    for txt, font, size, underline, y_pos in titles:
        tw = pymupdf.get_text_length(txt, fontname=font, fontsize=size)
        tx = (w - tw) / 2.0
        page.insert_text((tx, y_pos), txt, fontname=font, fontsize=size, color=(0, 0, 0))
        if underline:
            page.draw_line((tx, y_pos + 2), (tx + tw, y_pos + 2), color=(0, 0, 0), width=1.0)

    # Parágrafos declaratórios
    p1_rect = pymupdf.Rect(margin_l, 232, margin_r, 320)
    page.insert_textbox(p1_rect, TEXT_P1, fontname="tiro", fontsize=10.8, align=pymupdf.TEXT_ALIGN_JUSTIFY, lineheight=1.35)

    p2_rect = pymupdf.Rect(margin_l, 326, margin_r, 400)
    page.insert_textbox(p2_rect, TEXT_P2, fontname="tiro", fontsize=10.8, align=pymupdf.TEXT_ALIGN_JUSTIFY, lineheight=1.35)

    # Data
    date_txt = "São Carlos,____/____/_____"
    dw = pymupdf.get_text_length(date_txt, fontname="tiro", fontsize=10.8)
    page.insert_text(((w - dw) / 2.0, 434), date_txt, fontname="tiro", fontsize=10.8, color=(0, 0, 0))

    # Bloco de assinatura à direita
    rx = 235.0
    _draw_field_line(page, rx, 504, "Assinatura:", "", margin_r)
    _draw_field_line(page, rx, 528, "Nome:", fields["nome"], margin_r)
    _draw_field_line(page, rx, 552, "Número USP:", fields["nusp"], margin_r)
    _draw_field_line(page, rx, 576, "E-mail:", fields["email"], margin_r)
    _draw_field_line(page, rx, 600, "Nome do Responsável (orientador):", fields["orientador"], margin_r)


def build_access_term_pdf(user: Dict[str, Any]) -> bytes:
    """Gera o Termo de Responsabilidade em PDF (2 páginas: Aluno e Responsável)."""
    fields = _normalize_user_fields(user)
    doc = pymupdf.open()

    # Página 1: Dados do aluno
    p1 = doc.new_page(width=595, height=842)
    _draw_common_header_and_body(p1, fields)
    ml, mr = 62.0, 595.0 - 62.0
    _draw_field_line(p1, ml, 624, "Nome do aluno:", fields["nome"], mr - 30)
    _draw_field_line(p1, ml, 672, "Número USP:", fields["nusp"], 240.0)
    _draw_field_line(p1, 248.0, 672, "Assinatura do aluno:", "", mr - 30)
    _draw_field_line(p1, ml, 698, "CPF:", fields["cpf"], 240.0)
    _draw_field_line(p1, 248.0, 698, "Telefone p/ contato:", fields["telefone"], mr - 30)
    _draw_field_line(p1, ml, 724, "Data de Nascimento:", fields["data_nascimento"], 240.0)
    _draw_field_line(p1, 248.0, 724, "E-mail:", fields["email"], mr - 30)
    p1.draw_line((ml, 766), (mr, 766), color=(0, 0, 0), width=1.1)

    # Página 2: Dados do responsável (orientador)
    p2 = doc.new_page(width=595, height=842)
    _draw_common_header_and_body(p2, fields)
    _draw_field_line(p2, ml, 624, "Nome do Responsável (Orientador):", fields["orientador"], mr - 30)
    _draw_field_line(p2, ml, 672, "Assinatura do Responsável:", "", mr - 30)
    p2.draw_line((ml, 766), (mr, 766), color=(0, 0, 0), width=1.1)

    out = doc.tobytes(deflate=True)
    doc.close()
    return out


def _docx_p(
    text: str = "",
    *,
    align: str = "left",
    bold: bool = False,
    underline: bool = False,
    size_half_pt: int = 22,
    space_before: int = 0,
    space_after: int = 120,
    left_indent: int = 0,
    bottom_border: bool = False,
) -> str:
    ppr = [f'<w:jc w:val="{align}"/>', f'<w:spacing w:before="{space_before}" w:after="{space_after}" w:line="276" w:lineRule="auto"/>']
    if left_indent:
        ppr.append(f'<w:ind w:left="{left_indent}"/>')
    if bottom_border:
        ppr.append('<w:pBdr><w:bottom w:val="single" w:sz="8" w:space="4" w:color="000000"/></w:pBdr>')
    rpr = [
        '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:cs="Times New Roman"/>',
        f'<w:sz w:val="{size_half_pt}"/><w:szCs w:val="{size_half_pt}"/>',
    ]
    if bold:
        rpr.append("<w:b/>")
    if underline:
        rpr.append('<w:u w:val="single"/>')
    run_xml = f'<w:r><w:rPr>{"".join(rpr)}</w:rPr><w:t xml:space="preserve">{xml_esc(text)}</w:t></w:r>' if text else ""
    return f'<w:p><w:pPr>{"".join(ppr)}</w:pPr>{run_xml}</w:p>'


def _docx_line_val(label: str, value: str, total_chars: int = 62) -> str:
    if value:
        pad = max(4, total_chars - len(label) - len(value) - 2)
        return f"{label} {value} {'_' * pad}"
    pad = max(6, total_chars - len(label) - 1)
    return f"{label} {'_' * pad}"


def _docx_logo_para(has_logo: bool, doc_id: int) -> str:
    if not has_logo:
        return ""
    # ~4.5 cm x 1.3 cm em EMUs (1 cm = 360000 EMU)
    cx, cy = 1800000, 500000
    return (
        '<w:p><w:pPr><w:spacing w:before="0" w:after="160"/></w:pPr>'
        '<w:r><w:drawing>'
        '<wp:inline distT="0" distB="0" distL="0" distR="0" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        f'<wp:docPr id="{doc_id}" name="LogoEESC"/>'
        '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f'<pic:nvPicPr><pic:cNvPr id="{doc_id}" name="eesc_usp_logo.png"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rIdLogo" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        '</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
    )


def build_access_term_docx(user: Dict[str, Any]) -> bytes:
    """Gera o Termo de Responsabilidade em Word (.docx) com 2 páginas preenchidas."""
    fields = _normalize_user_fields(user)
    has_logo = LOGO_PATH.exists()

    def _header_and_body(doc_id: int) -> str:
        return "".join(
            [
                _docx_logo_para(has_logo, doc_id),
                _docx_p("Termo de Responsabilidade de Guarda e Acesso", align="center", size_half_pt=28, space_after=40),
                _docx_p("Departamento de Engenharia Elétrica - SEL", align="center", size_half_pt=26, space_after=40),
                _docx_p("Laboratório de Sistemas de Energia Elétrica - LSEE", align="center", bold=True, underline=True, size_half_pt=26, space_after=220),
                _docx_p("EESC – USP", align="center", size_half_pt=26, space_after=260),
                _docx_p(TEXT_P1, align="both", size_half_pt=22, space_after=180),
                _docx_p(TEXT_P2, align="both", size_half_pt=22, space_after=280),
                _docx_p("São Carlos,____/____/_____", align="center", size_half_pt=22, space_after=360),
                _docx_p(_docx_line_val("Assinatura:", "", 56), left_indent=3200, size_half_pt=22, space_after=140),
                _docx_p(_docx_line_val("Nome:", fields["nome"], 56), left_indent=3200, size_half_pt=22, space_after=140),
                _docx_p(_docx_line_val("Número USP:", fields["nusp"], 56), left_indent=3200, size_half_pt=22, space_after=140),
                _docx_p(_docx_line_val("E-mail:", fields["email"], 56), left_indent=3200, size_half_pt=22, space_after=140),
                _docx_p(_docx_line_val("Nome do Responsável (orientador):", fields["orientador"], 56), left_indent=3200, size_half_pt=22, space_after=140),
            ]
        )

    page1_footer = "".join(
        [
            _docx_p(_docx_line_val("Nome do aluno:", fields["nome"], 82), size_half_pt=21, space_after=220),
            _docx_p(
                f"{_docx_line_val('Número USP:', fields['nusp'], 32)}  {_docx_line_val('Assinatura do aluno:', '', 48)}",
                size_half_pt=21,
                space_after=140,
            ),
            _docx_p(
                f"{_docx_line_val('CPF:', fields['cpf'], 32)}  {_docx_line_val('Telefone p/ contato:', fields['telefone'], 48)}",
                size_half_pt=21,
                space_after=140,
            ),
            _docx_p(
                f"{_docx_line_val('Data de Nascimento:', fields['data_nascimento'], 32)}  {_docx_line_val('E-mail:', fields['email'], 48)}",
                size_half_pt=21,
                space_after=220,
                bottom_border=True,
            ),
        ]
    )

    page2_footer = "".join(
        [
            _docx_p(_docx_line_val("Nome do Responsável (Orientador):", fields["orientador"], 82), size_half_pt=21, space_after=260),
            _docx_p(_docx_line_val("Assinatura do Responsável:", "", 82), size_half_pt=21, space_after=480, bottom_border=True),
        ]
    )

    page_break = '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>"
        + _header_and_body(1)
        + page1_footer
        + page_break
        + _header_and_body(2)
        + page2_footer
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="850" w:right="1134" w:bottom="850" w:left="1134"/></w:sectPr>'
        "</w:body></w:document>"
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels_root = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + (
            '<Relationship Id="rIdLogo" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/eesc_usp_logo.png"/>'
            if has_logo
            else ""
        )
        + "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", rels_root.encode("utf-8"))
        zf.writestr("word/document.xml", document_xml.encode("utf-8"))
        zf.writestr("word/_rels/document.xml.rels", doc_rels.encode("utf-8"))
        if has_logo:
            zf.writestr("word/media/eesc_usp_logo.png", LOGO_PATH.read_bytes())
    return buf.getvalue()
