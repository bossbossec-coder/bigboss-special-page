"""「取り組みメモ」（今年・昨年の施策の記録）を入力するためのExcelテンプレートを生成する。

生成物: dashboard/templates/取り組みメモ_入力テンプレート.xlsx

- 「使い方」シート: 入力方法の説明と入力例
- 「取り組み入力」シート: 実際に入力していくシート（店舗名はプルダウン選択）
- 「店舗一覧」シート: プルダウンに出す店舗名の一覧

使うときはファイル名を「取り組みメモ.xlsx」にして、売上Excelと同じ incoming フォルダに置く
（ファイル名に「取り組みメモ」が入っていれば、売上データとしては読まずに別枠で読み込む）。

実行方法:
    python3 scripts/generate_activity_template.py
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

OUTPUT_PATH = (
    Path(__file__).resolve().parent.parent / "templates" / "取り組みメモ_入力テンプレート.xlsx"
)

HEADER_FILL = PatternFill(start_color="F28E2B", end_color="F28E2B", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)
THIN_BORDER = Border(*(Side(style="thin", color="D9D9D9"),) * 4)
INPUT_ROWS = 500

# プルダウンに出す店舗名。「全店」はグループ全体の取り組み用。
STORES = [
    "全店", "本店", "矢切店", "楽天", "Yahoo", "ドリクラ", "amazon", "auPAY1", "winecom",
    "auPAY2", "dショッピング", "LINEギフト", "ストーリーセゾン", "Qoo10", "外販",
]

USAGE_LINES = [
    ("このファイルの使い方", True),
    ("", False),
    ("ダッシュボードの「店舗別・月別売上」グラフの上に、「今年の取り組み」と「昨年やったこと」を表示するためのファイルです。", False),
    ("", False),
    ("① 「取り組み入力」シートに、1行に1件ずつ入力してください。", False),
    ("　・開始日：取り組みを始めた日（例：2026/1/9）", False),
    ("　・終了日：終わった日。1日だけなら空欄でOK（開始日と同じ日として扱います）", False),
    ("　・店舗名：プルダウンから選択。グループ全体の取り組みは「全店」、空欄でも「全店」扱いです", False),
    ("　・内容：何をしたか（例：スーパーセール　ワイン半額企画）", False),
    ("", False),
    ("　入力例）", True),
    ("　　2026/1/1　｜　2026/1/3　｜　楽天　｜　福袋販売（300セット完売）", False),
    ("　　2026/1/17　｜　（空欄）　｜　本店　｜　日本酒の試飲会（来店120名）", False),
    ("　　2026/1/20　｜　2026/1/22　｜　全店　｜　新春クーポン配布", False),
    ("", False),
    ("② ファイル名は「取り組みメモ.xlsx」のまま保存し、売上Excelと同じフォルダ（incoming）に入れてください。", False),
    ("　毎朝の自動アップロード、またはダッシュボードの「データ登録（Excelアップロード）」で反映されます。", False),
    ("", False),
    ("③ 表示のされ方", True),
    ("　・ダッシュボードで選んでいる月にかかる取り組みが、今年の枠・昨年の枠にそれぞれ表示されます。", False),
    ("　・昨年の枠には、その期間のその店舗の売上と、さらに1年前の同じ期間との前年比が自動で表示されます。", False),
    ("　・何年分でも同じシートに追記していけます。行の順番はバラバラでも大丈夫です。", False),
    ("", False),
    ("注意", True),
    ("　・日付として読めない値や、内容が空欄の行は表示されません（ダッシュボードに「読み込めなかった行」として表示されます）。", False),
    ("　・「店舗一覧」シートに無い店舗名を使いたいときは、店舗一覧に追加してください。", False),
]


def build_usage_sheet(wb: Workbook) -> None:
    ws = wb.active
    ws.title = "使い方"
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 110
    for i, (text, bold) in enumerate(USAGE_LINES, start=1):
        cell = ws.cell(row=i, column=1, value=text)
        cell.font = Font(bold=bold, size=14 if i == 1 else 11)


def build_store_sheet(wb: Workbook) -> None:
    ws = wb.create_sheet("店舗一覧")
    ws.column_dimensions["A"].width = 20
    ws.cell(row=1, column=1, value="店舗名").font = Font(bold=True)
    for i, name in enumerate(STORES, start=2):
        ws.cell(row=i, column=1, value=name)


def build_input_sheet(wb: Workbook) -> None:
    ws = wb.create_sheet("取り組み入力", index=1)
    headers = ["開始日", "終了日", "店舗名", "内容"]
    widths = [14, 14, 18, 70]
    for col, (name, width) in enumerate(zip(headers, widths), start=1):
        cell = ws.cell(row=1, column=col, value=name)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
        ws.column_dimensions[cell.column_letter].width = width
    ws.freeze_panes = "A2"

    for row in range(2, INPUT_ROWS + 2):
        for col in range(1, 5):
            cell = ws.cell(row=row, column=col)
            cell.border = THIN_BORDER
            if col <= 2:
                cell.number_format = "yyyy/m/d"

    store_list = DataValidation(
        type="list",
        formula1=f"=店舗一覧!$A$2:$A${len(STORES) + 30}",
        allow_blank=True,
        showErrorMessage=False,  # 一覧に無い店舗名も入力できるようにする
    )
    ws.add_data_validation(store_list)
    store_list.add(f"C2:C{INPUT_ROWS + 1}")


def main() -> None:
    wb = Workbook()
    build_usage_sheet(wb)
    build_input_sheet(wb)
    build_store_sheet(wb)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUTPUT_PATH)
    print(f"生成しました: {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
