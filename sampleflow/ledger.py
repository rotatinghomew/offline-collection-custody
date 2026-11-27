"""载入演练资料，定义哪些字节参与签名。"""
import json
from pathlib import Path

REQUIRED_FIXTURES = (
    "shifts", "clock_anchors", "collection", "custody",
    "independent_evidence", "intake", "field_labels",
)


def load_fixtures(fixtures_dir, optional=("reviewers",)):
    fixtures_dir = Path(fixtures_dir)
    fixtures = {}
    for name in REQUIRED_FIXTURES + tuple(optional):
        path = fixtures_dir / f"{name}.json"
        if not path.is_file():
            fixtures[name] = [] if name in optional else None
            continue
        fixtures[name] = json.loads(path.read_text(encoding="utf-8"))
    missing = [name for name in REQUIRED_FIXTURES if fixtures[name] is None]
    if missing:
        raise FileNotFoundError("缺少演练资料：" + "、".join(missing))
    return fixtures


def signed_anchor_body(anchor):
    return dict(anchor)


def signed_record_body(record):
    """站端收件附记 uploaded 未进入设备签名。"""
    return {key: value for key, value in record.items() if key != "uploaded"}


def load_signature_table(evidence_dir):
    path = Path(evidence_dir) / "signatures.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))
