"""密码学底座：只用标准库原语，不自己发明密码算法。

需要解决的问题：生物特征（人脸向量、声纹向量）**不能存哈希**。
哈希只能验证"是否完全相同"，而生物特征每次采集都有噪声，
验证时必须拿到原始向量做相似度比对。所以必须可逆加密。

标准库没有 AES，但有 HMAC-SHA256。用标准原语拼一个 AEAD：

    加密密钥  = scrypt(密码, salt, n=2^15)[0:32]
    MAC 密钥  = scrypt(密码, salt, n=2^15)[32:64]
    keystream = HMAC-SHA256(加密密钥, nonce ‖ counter) 逐块拼接
    密文      = 明文 XOR keystream          （计数器模式）
    标签      = HMAC-SHA256(MAC 密钥, nonce ‖ 密文)   （Encrypt-then-MAC）

这不是"自创密码学"：CTR 模式 + Encrypt-then-MAC 是标准构造，
底层全部是标准库的 HMAC-SHA256 与 scrypt，没有任何自研的分组密码或 S 盒。

关键性质：**密钥由密码派生**。密码错 → 密钥错 → 标签校验失败 → 拿不到特征。
即使整个 E 盘被拷走，没有密码也解不出任何生物特征。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets

VERSION = 1
SALT_LEN = 16
NONCE_LEN = 16
KEY_LEN = 32
SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
# n=2^15, r=8 需要 128*N*r = 32 MiB，正好卡在 OpenSSL 默认 32 MiB 上限，
# 不显式放宽就会抛 "memory limit exceeded"。
SCRYPT_MAXMEM = 128 * 1024 * 1024


class CryptoError(Exception):
    """解密失败：密码错误，或数据被篡改。"""


def derive_keys(password: str, salt: bytes) -> tuple[bytes, bytes]:
    """从密码派生 (加密密钥, MAC 密钥)。

    scrypt 内存硬：n=2^15, r=8 约需 32 MB，单次约 0.1–0.3 秒。
    这个开销是故意的 —— 拖慢暴力破解。
    """
    if not password:
        raise CryptoError("密码不能为空")
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=KEY_LEN * 2,
        maxmem=SCRYPT_MAXMEM,
    )
    return dk[:KEY_LEN], dk[KEY_LEN:]


def _keystream_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """计数器模式：HMAC(key, nonce‖counter) 作为密钥流。"""
    out = bytearray(len(data))
    for off in range(0, len(data), KEY_LEN):
        block = hmac.new(
            key, nonce + (off // KEY_LEN).to_bytes(8, "big"), hashlib.sha256
        ).digest()
        chunk = data[off:off + KEY_LEN]
        for i, b in enumerate(chunk):
            out[off + i] = b ^ block[i]
    return bytes(out)


def _tag(mac_key: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    return hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()


def split_master_key(master: bytes) -> tuple[bytes, bytes]:
    """主密钥 → (加密子密钥, MAC 子密钥)。用 HMAC 做域分离。"""
    enc = hmac.new(master, b"jarvis/enc", hashlib.sha256).digest()
    mac = hmac.new(master, b"jarvis/mac", hashlib.sha256).digest()
    return enc, mac


def seal_raw(master: bytes, plaintext: bytes, *, salt: bytes | None = None,
             nonce: bytes | None = None) -> dict:
    """用已有主密钥加密（不再跑 scrypt，用于高频路径）。"""
    salt = salt or secrets.token_bytes(SALT_LEN)
    nonce = nonce or secrets.token_bytes(NONCE_LEN)
    enc_key, mac_key = split_master_key(master)
    ct = _keystream_xor(enc_key, nonce, plaintext)
    return {
        "v": VERSION,
        "salt": salt.hex(),
        "nonce": nonce.hex(),
        "ct": ct.hex(),
        "tag": _tag(mac_key, nonce, ct).hex(),
        "kdf": "master-key",
    }


def open_raw(master: bytes, blob: dict) -> bytes:
    try:
        if int(blob.get("v", 0)) != VERSION:
            raise CryptoError(f"不支持的密文版本 {blob.get('v')}")
        nonce = bytes.fromhex(blob["nonce"])
        ct = bytes.fromhex(blob["ct"])
        tag = bytes.fromhex(blob["tag"])
    except (KeyError, ValueError, TypeError) as e:
        raise CryptoError(f"密文结构损坏：{e}") from e
    enc_key, mac_key = split_master_key(master)
    if not hmac.compare_digest(tag, _tag(mac_key, nonce, ct)):
        raise CryptoError("主密钥不匹配，或数据已被篡改")
    return _keystream_xor(enc_key, nonce, ct)


def seal(password: str, plaintext: bytes, *, salt: bytes | None = None,
         nonce: bytes | None = None) -> dict:
    """加密并附加完整性标签。返回可直接 JSON 序列化的字典。"""
    salt = salt or secrets.token_bytes(SALT_LEN)
    nonce = nonce or secrets.token_bytes(NONCE_LEN)
    enc_key, mac_key = derive_keys(password, salt)
    ct = _keystream_xor(enc_key, nonce, plaintext)
    return {
        "v": VERSION,
        "salt": salt.hex(),
        "nonce": nonce.hex(),
        "ct": ct.hex(),
        "tag": _tag(mac_key, nonce, ct).hex(),
        "kdf": f"scrypt-n{SCRYPT_N}-r{SCRYPT_R}-p{SCRYPT_P}",
    }


def open_sealed(password: str, blob: dict) -> bytes:
    """解密。密码错误或数据被改，一律抛 CryptoError。"""
    try:
        if int(blob.get("v", 0)) != VERSION:
            raise CryptoError(f"不支持的密文版本 {blob.get('v')}")
        salt = bytes.fromhex(blob["salt"])
        nonce = bytes.fromhex(blob["nonce"])
        ct = bytes.fromhex(blob["ct"])
        tag = bytes.fromhex(blob["tag"])
    except (KeyError, ValueError, TypeError) as e:
        raise CryptoError(f"密文结构损坏：{e}") from e

    enc_key, mac_key = derive_keys(password, salt)
    # 先验标签再解密（Encrypt-then-MAC 的正确顺序）
    if not hmac.compare_digest(tag, _tag(mac_key, nonce, ct)):
        raise CryptoError("密码错误，或数据已被篡改")
    return _keystream_xor(enc_key, nonce, ct)


def password_hash(password: str, salt: bytes | None = None) -> dict:
    """密码本身的存储形式。与生物特征分开存，用于"先验密码再解特征"。"""
    salt = salt or secrets.token_bytes(SALT_LEN)
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32,
        maxmem=SCRYPT_MAXMEM,
    )
    return {"v": VERSION, "salt": salt.hex(), "h": dk.hex(),
            "kdf": f"scrypt-n{SCRYPT_N}-r{SCRYPT_R}-p{SCRYPT_P}"}


def verify_password(password: str, record: dict) -> bool:
    try:
        salt = bytes.fromhex(record["salt"])
        want = bytes.fromhex(record["h"])
    except (KeyError, ValueError, TypeError):
        return False
    got = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32,
        maxmem=SCRYPT_MAXMEM,
    )
    return hmac.compare_digest(got, want)


def fingerprint(data: bytes) -> str:
    """文件完整性指纹（用于模型与配置的防篡改校验）。"""
    return hashlib.sha256(data).hexdigest()


def file_fingerprint(path, chunk: int = 8 * 1024 * 1024) -> str:
    """大文件分块哈希，避免把 4GB 模型整个读进内存。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def random_token(n: int = 32) -> str:
    return secrets.token_urlsafe(n)
