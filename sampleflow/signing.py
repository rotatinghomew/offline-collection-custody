"""按演练约定校验 Ed25519 分离签名，并支持演练用的一次性签名密钥。

可签字节是 UTF-8 JSON、按键排序、无空白、无行末换行。签名通过 OpenSSL
子进程完成，避免引入第三方依赖；公钥来自 evidence/ 下的 PEM 文件，或由
本次演练中本机生成并登记的密钥提供。
"""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path


class SignatureError(ValueError):
    """签名缺失、格式错误或验签不通过。"""


def canonical_json(body):
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class Verifier:
    """按密钥名保住一组候选 PEM；任一候选验签通过即可。"""

    def __init__(self, evidence_dir=None, extra_keys=None):
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        self._pems = {}
        self._cache = {}
        self.openssl = shutil.which("openssl")
        for name, pem in (extra_keys or {}).items():
            self.add_key(name, pem)

    def add_key(self, name, pem):
        self._pems.setdefault(name, [])
        if pem not in self._pems[name]:
            self._pems[name].append(pem)
        self._cache.clear()

    def has(self, name):
        return bool(self._pems.get(name)) or self._evidence_path(name).is_file()

    def _evidence_path(self, name):
        if self.evidence_dir is None:
            return Path("/nonexistent")
        return self.evidence_dir / f"{name}.pem"

    def candidates(self, name):
        pems = list(self._pems.get(name, []))
        path = self._evidence_path(name)
        if path.is_file():
            pems.append(path.read_bytes())
        return pems

    def verify(self, key_name, body, signature_hex):
        message = canonical_json(body)
        if not isinstance(signature_hex, str):
            raise SignatureError("缺少签名字样")
        cache_key = (key_name, signature_hex, hash(message))
        if cache_key in self._cache:
            if self._cache[cache_key]:
                return True
            raise SignatureError("签名校验不通过")
        pems = self.candidates(key_name)
        if not pems:
            raise SignatureError(f"没有可用的公钥 {key_name}")
        if not self.openssl:
            raise SignatureError("本机没有可用的 OpenSSL，无法校验演练签名")
        try:
            signature = bytes.fromhex(signature_hex)
        except ValueError as error:
            raise SignatureError("签名不是合法十六进制") from error
        for pem in pems:
            if self._verify_with(pem, message, signature):
                self._cache[cache_key] = True
                return True
        self._cache[cache_key] = False
        raise SignatureError("签名校验不通过")

    def _verify_with(self, pem, message, signature):
        with tempfile.TemporaryDirectory(prefix="sigcheck-") as workdir:
            key_path = Path(workdir, "key.pem")
            message_path = Path(workdir, "message.bin")
            signature_path = Path(workdir, "signature.bin")
            key_path.write_bytes(pem)
            message_path.write_bytes(message)
            signature_path.write_bytes(signature)
            result = subprocess.run(
                [self.openssl, "pkeyutl", "-verify", "-pubin", "-inkey", str(key_path),
                 "-rawin", "-in", str(message_path), "-sigfile", str(signature_path)],
                capture_output=True, text=True)
        return result.returncode == 0


class DrillSigner:
    """演练用的签名方：首次使用时生成 Ed25519 密钥并保存，公开部分供验签方登记。"""

    def __init__(self, key_dir, name):
        self.key_dir = Path(key_dir)
        self.name = name
        self.private_path = self.key_dir / f"{name}.key"
        self.openssl = shutil.which("openssl")

    def _need_openssl(self):
        if not self.openssl:
            raise SignatureError("本机没有可用的 OpenSSL，无法生成或使用演练密钥")

    def ensure(self):
        self._need_openssl()
        if not self.private_path.is_file():
            self.key_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [self.openssl, "genpkey", "-algorithm", "ED25519",
                 "-out", str(self.private_path)],
                check=True, capture_output=True)
        return self.private_path

    def public_pem(self):
        self.ensure()
        result = subprocess.run(
            [self.openssl, "pkey", "-in", str(self.private_path), "-pubout"],
            check=True, capture_output=True)
        return result.stdout

    def export_public(self):
        """把公开部分写成 <name>.pem，站点重启后仍可预置验签。"""
        self.key_dir.mkdir(parents=True, exist_ok=True)
        path = self.key_dir / f"{self.name}.pem"
        path.write_bytes(self.public_pem())
        return path

    def sign(self, body):
        self.ensure()
        message = canonical_json(body)
        with tempfile.TemporaryDirectory(prefix="signdrill-") as workdir:
            message_path = Path(workdir, "message.bin")
            signature_path = Path(workdir, "signature.bin")
            message_path.write_bytes(message)
            subprocess.run(
                [self.openssl, "pkeyutl", "-sign", "-rawin",
                 "-inkey", str(self.private_path),
                 "-in", str(message_path), "-out", str(signature_path)],
                check=True, capture_output=True)
            return signature_path.read_bytes().hex()
