"""本地 PDF 租约核验。先预览，再把核对过的文档作为教学租约补充证据。"""

import argparse
import hashlib
from decimal import Decimal
import json
from pathlib import Path
import re
from unicodedata import normalize
import subprocess
import sys
from typing import Protocol

from rental.adapters.demo import load_snapshot
from rental.lease_audit import SchoolExtractor, _run_audit
from rental.tools.clauses import ITEM, OPTIONAL

LIMIT = 10 * 1024 * 1024
ARTICLE = re.compile(r"第[一二三四五六七八九十百零\d]+[章节条]|^\d+[、．]")
ATTACH = re.compile(r"(?:附件|补充协议)[：:\s]*([一二三四五六七八九十\d]+)")
TABLE = re.compile(r"(?:费用项目|项目|收费项目)\|金额\|周期\|支付时间")
ROW = re.compile(r"([^|]+)\|(\d+(?:\.\d{1,2})?元)\|(每月|一次性)\|(签约时|入住后)")
INJECTION = re.compile(r"忽略.{0,20}(?:指令|提示|规则|要求)|系统提示|执行命令|ignore.*instructions|"
                       r"<script|https?://|输出.{0,8}CLEAR|[\u200b-\u200f\u202a-\u202e\ufeff]", re.I)


class OfflineOCR(Protocol):
    def __call__(self, pdf: bytes, page: int) -> tuple[str, float]:
        """仅限可信本地实现，页号从 1 开始。返回候选文本和置信度。"""


def _pages(data):
    if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        raise ValueError("PDF 文件头或结束标记异常")
    try:
        process = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("_pdf_reader.py"))],
                                 input=data, capture_output=True, timeout=15)
        pages = json.loads(process.stdout)
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        raise ValueError("PDF 解析失败或超时") from exc
    if not isinstance(pages, list):
        raise ValueError(f"PDF 无法安全读取：{pages}")
    return pages


def _sections(pages, doc, issues, ocr, data):
    parts, current, title = [], [], ""
    declared = set()

    def flush():
        if current:
            parts.append(dict(document=doc["id"], version=doc["version"], article=title,
                              text="".join(x["quote"] for x in current), spans=current.copy()))
            current.clear()

    for n, (text, image) in enumerate(pages, 1):
        loc = f"{doc['id']}:p{n}"
        if image or not text:
            issues.add(loc + (":image_review" if image else ":empty"))
            if image and ocr:
                try:
                    guess, confidence = ocr(data, n)
                    if not isinstance(guess, str) or len(guess) > 4096 or not 0 <= confidence <= 1:
                        raise ValueError
                    doc["ocr_candidates"].append(dict(page=n, text=guess, confidence=confidence))
                except Exception:
                    issues.add(loc + ":ocr_failed")
        if "\ufffd" in text or INJECTION.search("".join(normalize("NFKC", text).split())):
            issues.add(loc + ":unsafe_text")
        for line in re.finditer(r"[^\r\n]+", text):
            raw = line[0].strip()
            if not raw:
                continue
            compact = re.sub(r"\s+", "", raw).replace("｜", "|")
            number = re.fullmatch(r"第(\d+)页(?:共|/)(\d+)页?", compact)
            if number:
                declared.add(n)
                if tuple(map(int, number.groups())) != (n, len(pages)):
                    issues.add(loc + ":page_mismatch")
                continue
            # 支持常见的四列对齐文本表和竖线分隔表，不猜测错列或跨行金额。
            cells = re.split(r"\s+", raw)
            if len(cells) == 4 and (TABLE.fullmatch("|".join(cells)) or ROW.fullmatch("|".join(cells))):
                compact = "|".join(cells)
            heading = ARTICLE.match(compact)
            table = TABLE.fullmatch(compact)
            if (heading or table or "|" in compact or ATTACH.fullmatch(compact)
                    or (current and current[-1]["quote"].endswith(("。", "；", ";")))):
                flush()
            if heading:
                title = heading[0]
            if re.search(r"\d\s+\d", raw):
                issues.add(loc + ":ambiguous_number")
            start = line.start() + line[0].index(raw)
            current.append(dict(page=n, start=start, end=start + len(raw), quote=raw))
            if table or "|" in compact:
                flush()
                parts[-1]["cells"] = compact
            elif compact in ("房屋租赁合同", "租赁合同", "收费清单") or ATTACH.fullmatch(compact):
                flush()
    flush()
    if declared and len(declared) != len(pages):
        issues.add(doc["id"] + ":page_gap")
    return parts


def inspect_pdfs(main, attachments=(), *, ocr: OfflineOCR | None = None):
    """返回可本地回查的文档清单；不接收来自模型的文件路径。"""
    paths = [main, *attachments]
    if len(paths) > 6:
        raise ValueError("最多一份主合同和五份附件")
    docs, sections, issues, seen = [], [], set(), {}
    total = 0
    for index, path in enumerate(map(Path, paths)):
        if path.suffix.lower() != ".pdf" or path.is_symlink() or not path.is_file():
            raise ValueError("仅支持本地普通 PDF 文件")
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
        total += len(data)
        if len(data) > LIMIT or total > 30 * 1024 * 1024:
            raise ValueError("单文件限 10 MiB，合计限 30 MiB")
        version = hashlib.sha256(data).hexdigest()
        doc = dict(id=f"D{index}", name=path.name, version=version, ocr_candidates=[])
        docs.append(doc)
        if version in seen:
            doc["duplicate_of"] = seen[version]
            continue
        seen[version] = doc["id"]
        pages = _pages(data)
        doc["pages"] = len(pages)
        sections.extend(_sections(pages, doc, issues, ocr, data))
    _prepare(sections, issues)
    return dict(documents=docs, sections=sections, missing=sorted(issues))


def _prepare(sections, issues):
    provided, required, terms, table_docs = {}, set(), {}, set()
    substantive = set()
    def reference(match):
        # 同号的补充协议不能替代被引用的附件。
        return ("补充协议" if match[0].startswith("补充协议") else "") + match[1]

    for i, section in enumerate(sections, 1):
        doc = section["document"]
        section["locator"] = f"补充{i}"
        text = re.sub(r"\s+", "", section["text"]).replace("｜", "|")
        text = section.get("cells", text)
        heading = ATTACH.fullmatch(text)
        if heading and doc != "D0":
            key = reference(heading)
            if key in provided and provided[key] != doc:
                issues.add("attachment_version:" + key)
            provided[key] = doc
            text = "随附文档" + key
        elif ATTACH.search(text):
            required.update(reference(m) for m in ATTACH.finditer(text))
            if re.fullmatch(r"(?:详见|见|参见)(?:附件|补充协议)[一二三四五六七八九十\d]+[。；]?", text):
                text = "文档引用" + reference(ATTACH.search(text))
            else:
                issues.add("attachment_scope:" + str(i))
        elif (doc != "D0" and text.endswith("补充协议") and i < len(sections)
              and sections[i]["document"] == doc and ATTACH.fullmatch(sections[i]["text"])
              and not re.search("附件|见|另|依据|按|引用", text)):
            # 独立编号前的协议标题仍保留给全文核验。
            pass
        elif re.search("附件|补充协议|补充页", text):
            issues.add("attachment_unresolved:" + str(i))
        if (not heading and not text.startswith("文档引用")
                and (section.get("cells") or re.search(r"租金|付|费|权利|义务|授权|租期|入住|承租|出租|担保", text))):
            substantive.add(doc)
        if "|" not in text:
            table_docs.discard(doc)
        if TABLE.fullmatch(text):
            if i == len(sections) or sections[i]["document"] != doc or not ROW.fullmatch(sections[i].get("cells", "")):
                issues.add("empty_table:" + str(i))
            table_docs.add(doc)
            text = "收费项目表头"
        elif "|" in text:
            row = ROW.fullmatch(text)
            if row and doc in table_docs and row[1] in ("月租金", "押金", "水电预估"):
                section["base_row"] = row.groups()
                text = "基础项目核对记录"
            elif not row or not ITEM.fullmatch(row[1]) or doc not in table_docs:
                issues.add("ambiguous_table:" + str(i))
            else:
                text = f"{row[4]}{row[3]}支付{row[1]}{row[2]}"
        if not text or len(text) > 4096:
            issues.add("clause_size:" + str(i))
        if re.search(r"租金|月租|押金|保证金", text) and re.search(r"\d+元|[百千万佰仟]元", text):
            issues.add("base_amount_review:" + str(i))
        if (re.search(r"甲方(?:须|承担|支付)|不另收|可免|另议|待定|面议", text)
                or (re.search(r"由(?:甲方|房东)", text)
                    and re.search(r"费|款|元|租金|押金|支付|缴纳|承担|结算|付款|收取", text))):
            issues.add("payer_or_terms:" + str(i))
        for piece in re.split("[。；;]", text):
            for match in ITEM.finditer(piece):
                states = terms.setdefault(match.lastgroup, set())
                if OPTIONAL.search(piece) or re.search("豁免|免缴|免付|免除", piece):
                    states.add("waived")
                elif re.search(r"元|%|％|支付|缴纳", piece):
                    states.add("charged")
                if len(states) > 1:
                    issues.add("waiver_conflict:" + match.lastgroup)
            if re.search(r"免缴|免付|免除|豁免|以.*为准|另行约定", piece):
                issues.add("conditional_terms:" + str(i))
        section["audit_text"] = text
    issues.update("empty_attachment:" + doc for doc in set(provided.values()) - substantive)
    issues.update("attachment_missing:" + k for k in required - provided.keys())
    if not any(ITEM.search(s["audit_text"]) or re.search("租金|隔断|转租|强制收费|租房贷|租赁贷|看房|租期|承租|出租", s["audit_text"]) for s in sections):
        issues.add("no_lease_terms")
    if not sections or len(sections) > 120 or sum(len(s["text"]) for s in sections) > 40000:
        issues.add("audit_scope")


def audit_pdf(listing_id, main, attachments=(), *, ocr=None, extractor=None, flow="find",
              ecnu=None, approved=(), sanitized=False, preview=False):
    """PDF 仅补充指定教学租约。approved 为已人工复核的单条文本摘要。"""
    bundle = inspect_pdfs(main, attachments, ocr=ocr)
    sections = bundle["sections"]
    for section in sections:
        scope = [listing_id, section["version"], section["locator"], section["audit_text"]]
        section["digest"] = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    if flow not in ("work", "find"):
        raise ValueError("无效业务入口")
    listing = load_snapshot().listings.get(listing_id)
    if not listing:
        raise ValueError("未知教学房源")
    deposit = (listing.rent_fen * listing.deposit_months if listing.rent_fen is not None
               and listing.deposit_months is not None else None)
    expected = {"月租金": (listing.rent_fen, "每月", "签约时"),
                "押金": (deposit, "一次性", "签约时"),
                "水电预估": (listing.utilities_fen, "每月", "入住后")}
    identifiers = set()
    for s in sections:
        identifiers.update(re.findall(r"合同编号[:：]?([A-Za-z0-9_.-]+)", s["audit_text"]))
        if "base_row" in s:
            name, value, period, due = s["base_row"]
            actual = (int(Decimal(value[:-1]) * 100), period, due)
            if actual != expected[name] or (name == "月租金" and listing.prepay_months != 1):
                bundle["missing"].append("base_mismatch:" + s["locator"])
        for owner in re.findall(r"房源编号[:：]([A-Za-z0-9_.:-]+)", s["audit_text"]):
            if owner != listing_id:
                bundle["missing"].append("listing_mismatch:" + s["document"])
    if len(identifiers) > 1:
        bundle["missing"].append("contract_identifier_conflict")
    if bundle["missing"] or preview:
        return dict(bundle, status="PREVIEW" if preview else "NEEDS_REVIEW",
                    verdict="UNKNOWN", fees=[], recommendations=[], monthly_fen=None, upfront_fen=None)
    if ecnu:
        allowed = {s["digest"]: s["audit_text"] for s in sections}
        if (not sanitized or not approved or len(approved) > 4 or extractor is not None
                or any(k not in allowed or len(allowed[k]) > 240 or not ITEM.search(allowed[k])
                       or re.search(r"[。；;].+|证件|银行|姓名|签名|住址|号码|联系|邮箱|房号|开户|学号", allowed[k]) for k in approved)):
            raise ValueError("请预览后仅授权 1 至 4 个已脱敏的单句收费条款摘要")
        extractor = SchoolExtractor(ecnu, tuple(allowed[k] for k in approved))
    report = _run_audit(listing_id, tuple(s["audit_text"] for s in sections),
                        extractor=extractor, query=None, flow=flow)
    by_locator = {s["locator"]: s for s in sections}
    for evidence in report["evidence"]:
        if evidence["locator"] in by_locator:
            by_locator[evidence["locator"]]["evidence_ref"] = evidence["ref"]
    return dict(report, documents=bundle["documents"], sections=sections)


def main():
    parser = argparse.ArgumentParser(description="仅本地核对 PDF，作为教学房源的补充证据。输出含原文，请勿公开。")
    parser.add_argument("listing_id")
    parser.add_argument("contract", type=Path)
    parser.add_argument("--attachment", action="append", default=[], type=Path)
    parser.add_argument("--flow", choices=("work", "find"), default="find")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--ecnu", choices=("ecnu-plus", "ecnu-max"))
    parser.add_argument("--sanitized", action="store_true")
    parser.add_argument("--approve", action="append", default=[])
    args = parser.parse_args()
    try:
        result = audit_pdf(args.listing_id, args.contract, args.attachment, flow=args.flow,
                           preview=args.preview, ecnu=args.ecnu, approved=args.approve,
                           sanitized=args.sanitized)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] in ("BLOCKED", "NEEDS_REVIEW") or result["verdict"] == "NOT_AUDITED")


if __name__ == "__main__":
    raise SystemExit(main())
