"""仅供父进程调用的本地 PDF 文本读取器，不启动链接、脚本或附件。"""

import json
import re
import sys


def read(raw):
    import pymupdf as pdf

    with pdf.open(stream=raw, filetype="pdf") as doc:
        if doc.is_encrypted or doc.needs_pass or doc.metadata.get("encryption"):
            raise ValueError("encrypted")
        if doc.is_repaired or not 1 <= len(doc) <= 80 or doc.xref_length() > 30000:
            raise ValueError("damaged_or_limit")
        if doc.embfile_count():
            raise ValueError("embedded_file")
        for i in range(1, doc.xref_length()):
            if re.search(r"/(?:JavaScript|JS|Launch|OpenAction|AA|EmbeddedFile|RichMedia|SubmitForm|XFA)\b",
                         doc.xref_object(i)):
                raise ValueError("active_content")
        pages, size = [], 0
        for p in doc:
            if p.first_widget or p.first_annot or p.get_links():
                raise ValueError("interactive_content")
            text = p.get_text("text", sort=True).strip()
            size += len(text)
            if size > 120000:
                raise ValueError("text_limit")
            pages.append([text, bool(p.get_image_info())])
        return pages


if __name__ == "__main__":
    try:
        result = read(sys.stdin.buffer.read())
    except ImportError:
        result = "missing_pymupdf"
    except Exception as exc:
        result = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]+", str(exc)) else "invalid_pdf"
    print(json.dumps(result, ensure_ascii=True))
