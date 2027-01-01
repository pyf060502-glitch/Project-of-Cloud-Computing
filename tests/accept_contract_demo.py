"""对展示目录执行真实离线调度。仅将 LangExtract 模型替换为本地受限语法适配器。"""
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from rental.tools.pdf_lease import audit_pdf
from rental.tools.lease_extraction import LangExtractExtractor, KINDS
from langextract.core import base_model, types


class LocalGrammar(base_model.BaseLanguageModel):
    """仅对明确主语、义务、时间、周期及金额的单句生成候选。仍由原文校验器复核。"""
    def infer(self, batch_prompts, **kwargs):
        for prompt in batch_prompts:
            rows = []
            match = re.fullmatch(r"(签约时|入住后)乙方须(每月|一次性)支付(.+?费)([零壹贰叁肆伍陆柒捌玖拾佰仟万\d]+元)",
                                 self.sentence)
            if match and self.sentence in prompt:
                timing, period, item, value = match.groups()
                for kind, pattern in KINDS.items():
                    if re.fullmatch(pattern, item):
                        attrs = dict(kind=kind, value=value, obligation="REQUIRED",
                                     period="MONTHLY" if period == "每月" else "ONCE",
                                     timing="SIGNING" if timing == "签约时" else "LATER")
                        rows.append(dict(fee=self.sentence, fee_attributes=attrs))
            yield [types.ScoredOutput(score=1.0, output=json.dumps(dict(extractions=rows), ensure_ascii=False))]


class Offline:
    calls = 0

    def extract(self, text):
        self.calls += 1
        model = LocalGrammar()
        model.sentence = text.removesuffix("。")
        return LangExtractExtractor(model, approve=lambda s: s == text).extract(text)


def run(folder):
    main, *annexes = sorted(folder.glob("*.pdf"))
    engine = Offline()
    result = audit_pdf("H05", main, annexes, extractor=engine)
    fields = ("status", "verdict", "rule_ids", "missing", "monthly_fen", "upfront_fen", "recommendations")
    risk = result.get("risk_eval") or {}
    print(folder.name, json.dumps(dict(**{k: result.get(k) for k in fields}, sdk_calls=engine.calls,
          risk=risk.get("state"), reason=risk.get("reason"),
          changes=[c["after_fen"] for c in result.get("changes", [])]), ensure_ascii=False))
    return result


if __name__ == "__main__":
    cases = sorted(p for p in (ROOT / "docs" / "演示材料" / "租赁合同").iterdir() if p.is_dir())
    if len(sys.argv) > 1:
        cases = [p for p in cases if p.name.split("-")[0] in sys.argv[1:]]
    if not cases:
        raise SystemExit("请选择演示目录编号")
    for folder in cases:
        run(folder)
