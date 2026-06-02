#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf_to_md.py — 將 PDF 轉成 Markdown。

設計目標：
- 純文字 PDF：抽取文字、依字級推斷標題、保留閱讀順序。
- 表格：用 PyMuPDF find_tables() 轉成 Markdown 表格。
- 圖片：擷取嵌入圖片存檔，並在 Markdown 以連結引用。
- 掃描 PDF（影像、無文字層）：自動偵測並把該頁渲染成高解析 PNG，
  輸出一個 OCR 佔位標記，交由具視覺能力的模型（或 Tesseract）辨識後填回。

只依賴 PyMuPDF (fitz)，環境已安裝。不會刪除或覆蓋輸入檔。
"""

import argparse
import os
import sys

try:
    import fitz  # PyMuPDF
except ImportError:
    sys.stderr.write("需要 PyMuPDF：請執行 `python -m pip install pymupdf`\n")
    sys.exit(2)


# 一頁文字少於這個字元數，視為掃描頁（影像頁），需要 OCR。
SCANNED_TEXT_THRESHOLD = 12
# 小於這個寬或高（像素）的嵌入圖片忽略（多半是線條/裝飾）。
MIN_IMAGE_PX = 40


def _progress(msg, quiet=False):
    """把進度訊息印到 stderr 並即時 flush。

    走 stderr 是刻意的：stdout 保留給機器可解析的結果摘要（MARKDOWN_OUTPUT 等），
    進度走 stderr 才不會污染解析，又能在終端機/Code 即時看到，緩解等待焦慮。
    """
    if quiet:
        return
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def _escape_cell(text):
    if text is None:
        return ""
    return str(text).replace("\n", " ").replace("|", "\\|").strip()


def table_to_markdown(table):
    """把 PyMuPDF 的 table 物件轉成 Markdown 表格字串。"""
    rows = table.extract()
    if not rows:
        return ""
    # 過濾完全空白的列
    cleaned = [[_escape_cell(c) for c in row] for row in rows]
    cleaned = [r for r in cleaned if any(c for c in r)]
    if not cleaned:
        return ""
    ncols = max(len(r) for r in cleaned)
    cleaned = [r + [""] * (ncols - len(r)) for r in cleaned]

    header = cleaned[0]
    body = cleaned[1:]
    lines = []
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * ncols) + " |")
    for r in body:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _rects_intersect(a, b):
    """兩個 (x0,y0,x1,y1) 是否重疊。"""
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _overlap_ratio(block_bbox, table_bbox):
    """block 落在 table 內的面積比例。"""
    x0 = max(block_bbox[0], table_bbox[0])
    y0 = max(block_bbox[1], table_bbox[1])
    x1 = min(block_bbox[2], table_bbox[2])
    y1 = min(block_bbox[3], table_bbox[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    barea = (block_bbox[2] - block_bbox[0]) * (block_bbox[3] - block_bbox[1])
    return inter / barea if barea > 0 else 0.0


def _body_font_size(text_dict):
    """估算內文字級（取出現最多的字級），用來判斷標題。"""
    from collections import Counter
    counter = Counter()
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                size = round(span.get("size", 0))
                length = len(span.get("text", "").strip())
                if size and length:
                    counter[size] += length
    if not counter:
        return 12.0
    return float(counter.most_common(1)[0][0])


def _heading_prefix(max_size, body_size):
    if body_size <= 0:
        return ""
    ratio = max_size / body_size
    if ratio >= 1.6:
        return "# "
    if ratio >= 1.3:
        return "## "
    if ratio >= 1.12:
        return "### "
    return ""


def extract_text_page(page, table_bboxes, body_size):
    """回傳 [(y0, markdown_text)]，已排除落在表格內的文字。"""
    items = []
    data = page.get_text("dict")
    for block in data.get("blocks", []):
        if block.get("type") != 0:  # 0=文字 1=圖片
            continue
        bbox = block["bbox"]
        # 若這個 block 大半落在某個表格範圍內，交給表格處理，跳過。
        if any(_overlap_ratio(bbox, tb) > 0.5 for tb in table_bboxes):
            continue
        line_texts = []
        max_size = 0.0
        for line in block.get("lines", []):
            span_text = "".join(span.get("text", "") for span in line.get("spans", []))
            for span in line.get("spans", []):
                max_size = max(max_size, span.get("size", 0))
            if span_text.strip():
                line_texts.append(span_text.rstrip())
        text = "\n".join(line_texts).strip()
        if not text:
            continue
        prefix = _heading_prefix(max_size, body_size)
        if prefix:
            # 標題壓成單行
            text = prefix + " ".join(t.strip() for t in text.splitlines())
        items.append((bbox[1], text))
    return items


def extract_images(page, doc, assets_dir, assets_relpath, stem, page_no):
    """擷取嵌入圖片存檔，回傳 [(y0, markdown_link)]。"""
    items = []
    seen = set()
    idx = 0
    for img in page.get_images(full=True):
        xref = img[0]
        if xref in seen:
            continue
        seen.add(xref)
        try:
            info = doc.extract_image(xref)
        except Exception:
            continue
        width = info.get("width", 0)
        height = info.get("height", 0)
        if width < MIN_IMAGE_PX and height < MIN_IMAGE_PX:
            continue
        ext = info.get("ext", "png")
        idx += 1
        fname = "{}_p{:03d}_img{:02d}.{}".format(stem, page_no, idx, ext)
        os.makedirs(assets_dir, exist_ok=True)
        with open(os.path.join(assets_dir, fname), "wb") as f:
            f.write(info["image"])
        rel = "{}/{}".format(assets_relpath, fname)
        # 取得圖片在頁面上的位置以決定插入順序
        try:
            rects = page.get_image_rects(xref)
            y0 = rects[0].y0 if rects else 1e9
        except Exception:
            y0 = 1e9
        items.append((y0, "![{}]({})".format(fname, rel)))
    return items


def render_scanned_page(page, assets_dir, assets_relpath, stem, page_no, dpi):
    """把掃描頁渲染成 PNG，回傳 (markdown_placeholder, png_abspath, png_relpath)。"""
    os.makedirs(assets_dir, exist_ok=True)
    fname = "{}_page{:03d}_scan.png".format(stem, page_no)
    abspath = os.path.join(assets_dir, fname)
    pix = page.get_pixmap(dpi=dpi)
    pix.save(abspath)
    rel = "{}/{}".format(assets_relpath, fname)
    placeholder = (
        "<!-- OCR-PLACEHOLDER page={p} image={rel} -->\n"
        "> ⚠️ 第 {p} 頁為掃描影像，尚未辨識文字。請辨識 `{rel}` 後將文字填入此處。"
    ).format(p=page_no, rel=rel)
    return placeholder, abspath, rel


def convert(pdf_path, out_path=None, dpi=200, extract_imgs=True, force_ocr=False,
            quiet=False):
    if not os.path.isfile(pdf_path):
        sys.stderr.write("找不到檔案：{}\n".format(pdf_path))
        sys.exit(1)

    doc = fitz.open(pdf_path)
    src_dir = os.path.dirname(os.path.abspath(pdf_path))
    stem = os.path.splitext(os.path.basename(pdf_path))[0]

    if out_path is None:
        out_path = os.path.join(src_dir, stem + ".md")
    out_dir = os.path.dirname(os.path.abspath(out_path))
    assets_dir = os.path.join(out_dir, stem + "_assets")
    assets_relpath = stem + "_assets"

    md_parts = []
    ocr_pages = []  # [(page_no, png_relpath)]
    total_pages = len(doc)

    _progress(
        "[pdf-to-markdown] 共 {} 頁，開始轉換…（掃描頁需逐頁辨識，會慢一些）".format(
            total_pages
        ),
        quiet,
    )

    for pno in range(len(doc)):
        page = doc[pno]
        page_no = pno + 1
        raw_text = page.get_text("text").strip()
        is_scanned = force_ocr or len(raw_text) < SCANNED_TEXT_THRESHOLD

        md_parts.append("<!-- page {} -->".format(page_no))

        if is_scanned:
            _progress(
                "[進度] 第 {}/{} 頁：掃描頁 → 渲染影像供辨識…".format(page_no, total_pages),
                quiet,
            )
            placeholder, _abs, rel = render_scanned_page(
                page, assets_dir, assets_relpath, stem, page_no, dpi
            )
            md_parts.append(placeholder)
            ocr_pages.append((page_no, rel))
            continue

        _progress(
            "[進度] 第 {}/{} 頁：文字頁 → 抽取文字/表格/圖片…".format(page_no, total_pages),
            quiet,
        )

        # 文字頁
        text_dict = page.get_text("dict")
        body_size = _body_font_size(text_dict)

        try:
            tables = page.find_tables()
            table_list = list(tables)
        except Exception:
            table_list = []
        table_bboxes = [t.bbox for t in table_list]

        items = []  # (y0, markdown)
        items.extend(extract_text_page(page, table_bboxes, body_size))
        for t in table_list:
            md = table_to_markdown(t)
            if md:
                items.append((t.bbox[1], md))
        if extract_imgs:
            items.extend(
                extract_images(page, doc, assets_dir, assets_relpath, stem, page_no)
            )

        items.sort(key=lambda x: x[0])
        page_md = "\n\n".join(md for _y, md in items).strip()
        if page_md:
            md_parts.append(page_md)

    doc.close()

    output = "\n\n".join(p for p in md_parts if p).strip() + "\n"

    # 安全：不覆蓋既有檔案，改用 .md / -1.md / -2.md ...
    final_path = out_path
    if os.path.exists(final_path):
        base, ext = os.path.splitext(out_path)
        n = 1
        while os.path.exists(final_path):
            final_path = "{}-{}{}".format(base, n, ext)
            n += 1

    with open(final_path, "w", encoding="utf-8") as f:
        f.write(output)

    _progress(
        "[完成] 已輸出 Markdown：{}{}".format(
            os.path.abspath(final_path),
            "（其中 {} 頁為掃描頁，待視覺辨識補字）".format(len(ocr_pages))
            if ocr_pages else "",
        ),
        quiet,
    )

    # 結果摘要（給呼叫者 / 模型解析）
    print("MARKDOWN_OUTPUT: {}".format(os.path.abspath(final_path)))
    print("PAGES_TOTAL: {}".format(total_pages))
    if ocr_pages:
        print("OCR_PAGES: {}".format(len(ocr_pages)))
        for page_no, rel in ocr_pages:
            print("OCR_PAGE\t{}\t{}".format(page_no, os.path.join(out_dir, rel)))
    else:
        print("OCR_PAGES: 0")
    return final_path, ocr_pages


def main():
    # 確保跨平台都以 UTF-8 輸出（Windows 主控台預設 cp950 會讓中文進度變亂碼）
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(
        description="將 PDF 轉成 Markdown（文字/表格/圖片，含掃描頁偵測）"
    )
    ap.add_argument("pdf", help="輸入 PDF 路徑")
    ap.add_argument("-o", "--out", help="輸出 .md 路徑（預設與來源同目錄同名）")
    ap.add_argument("--dpi", type=int, default=200, help="掃描頁渲染解析度（預設 200）")
    ap.add_argument("--no-images", action="store_true", help="不擷取嵌入圖片")
    ap.add_argument(
        "--force-ocr",
        action="store_true",
        help="所有頁都當成掃描頁渲染（適用文字層損壞的 PDF）",
    )
    ap.add_argument(
        "--quiet",
        action="store_true",
        help="不顯示逐頁進度（仍會輸出最後的結果摘要）",
    )
    args = ap.parse_args()
    convert(
        args.pdf,
        out_path=args.out,
        dpi=args.dpi,
        extract_imgs=not args.no_images,
        force_ocr=args.force_ocr,
        quiet=args.quiet,
    )


if __name__ == "__main__":
    main()
