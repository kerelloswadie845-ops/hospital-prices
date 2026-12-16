from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side


def build_invoice_excel(rows, total, sheet_title="الفاتورة"):
    """تبني ملف Excel منسق بعمودين (البيان / اجمالي المبلغ) وترجعه كـ bytes."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    ws.sheet_view.rightToLeft = True

    header_fill = PatternFill("solid", fgColor="2563EB")
    header_font = Font(name="Arial", size=12, bold=True, color="FFFFFF")
    body_font = Font(name="Arial", size=11)
    total_font = Font(name="Arial", size=11, bold=True)
    total_fill = PatternFill("solid", fgColor="EFF6FF")
    thin = Side(style="thin", color="D1D5DB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    headers = ["البيان", "اجمالي المبلغ"]
    ws.append(headers)
    ws.row_dimensions[1].height = 24
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    for idx, (label, value) in enumerate(rows, start=2):
        label_cell = ws.cell(row=idx, column=1, value=str(label))
        amount_cell = ws.cell(row=idx, column=2, value=float(value))
        amount_cell.number_format = "#,##0.00"
        for cell in (label_cell, amount_cell):
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(horizontal="right", vertical="center")

    total_row = len(rows) + 2
    total_label = ws.cell(row=total_row, column=1, value="الاجمالي")
    total_amount = ws.cell(row=total_row, column=2, value=float(total))
    total_amount.number_format = "#,##0.00"
    ws.row_dimensions[total_row].height = 22
    for cell in (total_label, total_amount):
        cell.font = total_font
        cell.fill = total_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="right", vertical="center")

    max_label_len = max([len("البيان"), len("الاجمالي")] + [len(str(label)) for label, _ in rows])
    ws.column_dimensions["A"].width = min(max(max_label_len + 4, 18), 60)
    ws.column_dimensions["B"].width = 20
    ws.freeze_panes = "A2"

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
