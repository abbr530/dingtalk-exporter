import base64
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import struct
import tempfile
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import config

logger = logging.getLogger(__name__)

SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_PAGE_SIZE = 4096

# V3 key derivation parameters:
#   PBKDF2-HMAC-SHA1(uid + salt, "666DingT", 1000, 32) -> MD5 hex[:16]
V3_PBKDF2_PEPPER = b"666DingT"
V3_PBKDF2_ITERATIONS = 1000
V3_PBKDF2_DKLEN = 32

WAL_MAGIC_NATIVE = 0x377F0682
WAL_MAGIC_BIG_ENDIAN = 0x377F0683


def copy_encrypted_db(retry_count=None, retry_delay=None):
    """Copy encrypted database files to a temp directory to avoid lock conflicts."""
    if retry_count is None:
        retry_count = config.COPY_RETRY_COUNT
    if retry_delay is None:
        retry_delay = config.COPY_RETRY_DELAY

    if not os.path.isfile(config.ENCRYPTED_DB):
        raise FileNotFoundError(
            f"DingTalk database not found at: {config.ENCRYPTED_DB}\n"
            f"Make sure DingTalk desktop client is installed and logged in on this machine, "
            f"or set DINGTALK_UID / DINGTALK_DATA_DIR environment variables."
        )

    temp_dir = tempfile.mkdtemp(prefix="dingtalk_encrypt_", dir=config.DECRYPTED_DIR)
    dest_db = os.path.join(temp_dir, "dingtalk_encrypted.db")

    # Files to copy: main db + wal + shm
    files_to_copy = [
        (config.ENCRYPTED_DB, dest_db),
        (config.ENCRYPTED_DB + "-wal", dest_db + "-wal"),
        (config.ENCRYPTED_DB + "-shm", dest_db + "-shm"),
    ]

    for attempt in range(retry_count):
        try:
            for src, dst in files_to_copy:
                if os.path.exists(src):
                    shutil.copy2(src, dst)
            logger.info(f"Successfully copied encrypted database to {temp_dir}")
            return dest_db
        except (PermissionError, OSError) as e:
            logger.warning(f"Copy attempt {attempt + 1}/{retry_count} failed: {e}")
            if attempt < retry_count - 1:
                time.sleep(retry_delay)
            else:
                # Clean up partial copy
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise RuntimeError(
                    f"Failed to copy encrypted database after {retry_count} attempts: {e}"
                )

    shutil.rmtree(temp_dir, ignore_errors=True)
    raise RuntimeError("Failed to copy encrypted database")


def get_v3_salt(data_dir=None):
    """Read the V3 decryption salt from <data_dir>/user_config.

    The file is a Base64-encoded JSON object: {"salt": "<32 hex chars>", ...}
    """
    if data_dir is None:
        data_dir = config.DINGTALK_DATA_DIR
    cfg_path = os.path.join(data_dir, "user_config")
    if not os.path.isfile(cfg_path):
        return None
    try:
        with open(cfg_path, "rb") as fh:
            raw = fh.read().strip()
        decoded = base64.b64decode(raw)
        data = json.loads(decoded.decode("utf-8"))
        salt = str(data.get("salt", "")).strip()
        return salt or None
    except (OSError, ValueError, json.JSONDecodeError) as e:
        logger.error(f"Failed to read V3 salt from {cfg_path}: {e}")
        return None


def derive_key(uid, version=None, salt=None):
    """Derive the 16-byte AES-128 key from the DingTalk UID.

    V2: key = MD5(uid).hex[:16]
    V3: key = MD5(PBKDF2-HMAC-SHA1(uid + salt, "666DingT", 1000, 32)).hex[:16]
    """
    uid = config.clean_uid(uid)
    if version is None:
        version = config.DINGTALK_DB_VERSION

    if version == 3:
        if not salt:
            salt = get_v3_salt()
        if not salt:
            raise RuntimeError(
                f"V3 database requires the salt from user_config "
                f"({os.path.join(config.DINGTALK_DATA_DIR, 'user_config')})"
            )
        password = (uid + salt).encode("utf-8")
        dk = hashlib.pbkdf2_hmac(
            "sha1", password, V3_PBKDF2_PEPPER, V3_PBKDF2_ITERATIONS, V3_PBKDF2_DKLEN
        )
        key_hex = hashlib.md5(dk).hexdigest()[:16]
    else:
        key_hex = hashlib.md5(uid.encode("utf-8")).hexdigest()[:16]

    return key_hex.encode("ascii")


def _decrypt_aes_ecb(data, key):
    """Decrypt data with AES-128-ECB (incomplete trailing block is kept as-is)."""
    if not data:
        return data
    usable = len(data) - (len(data) % 16)
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    out = bytearray(decryptor.update(data[:usable]))
    out += decryptor.finalize()
    if usable < len(data):
        out += data[usable:]
    return bytes(out)


def _wal_checksum(data, s1, s2, big_endian):
    """SQLite WAL checksum over 32-bit words (pairs of words per step)."""
    fmt = ">II" if big_endian else "<II"
    for i in range(0, len(data) - (len(data) % 8), 8):
        x, y = struct.unpack_from(fmt, data, i)
        s1 = (s1 + x + s2) & 0xFFFFFFFF
        s2 = (s2 + y + s1) & 0xFFFFFFFF
    return s1, s2


def decrypt_wal(wal_bytes, key):
    """Decrypt a DingTalk V2/V3 WAL file and rebuild its checksum chain.

    Page images inside WAL frames use the same AES-ECB encryption as the main
    database, but each frame's checksum in the original file is computed over
    the ciphertext. After decrypting the pages we recompute the whole checksum
    chain over the plaintext so SQLite accepts the WAL.
    Returns the decrypted WAL bytes (truncated to the last commit), or b"" if
    the WAL is unusable.
    """
    if len(wal_bytes) < 32:
        return b""

    magic, _ver, page_size, _ckpt, salt1, salt2, c1, c2 = struct.unpack_from(
        ">IIIIIIII", wal_bytes, 0
    )
    if magic not in (WAL_MAGIC_NATIVE, WAL_MAGIC_BIG_ENDIAN):
        logger.warning(f"WAL header has unexpected magic 0x{magic:08x}, skipping WAL")
        return b""
    if page_size < 512 or page_size % 16 != 0:
        logger.warning(f"WAL header has invalid page size {page_size}, skipping WAL")
        return b""

    big_endian = magic == WAL_MAGIC_BIG_ENDIAN
    s1, s2 = _wal_checksum(wal_bytes[:24], 0, 0, big_endian)
    if (s1, s2) != (c1, c2):
        logger.warning("WAL header checksum mismatch, skipping WAL")
        return b""

    frame_size = 24 + page_size
    out = bytearray(wal_bytes[:32])
    last_commit_end = 32
    ofs = 32
    frames = 0

    while ofs + frame_size <= len(wal_bytes):
        frame_hdr = wal_bytes[ofs:ofs + 24]
        _pgno, db_size, fs1, fs2, _fc1, _fc2 = struct.unpack(">IIIIII", frame_hdr)
        if (fs1, fs2) != (salt1, salt2):
            break  # frame belongs to an older WAL generation

        page_plain = _decrypt_aes_ecb(wal_bytes[ofs + 24:ofs + 24 + page_size], key)
        s1, s2 = _wal_checksum(frame_hdr[:8], s1, s2, big_endian)
        s1, s2 = _wal_checksum(page_plain, s1, s2, big_endian)

        out += frame_hdr[:16] + struct.pack(">II", s1, s2) + page_plain
        ofs += frame_size
        frames += 1
        if db_size:
            last_commit_end = len(out)

    if frames:
        logger.info(f"Decrypted WAL: {frames} frames, {last_commit_end // 1024} KB")
    return bytes(out[:last_commit_end])


def _replace_with_retry(src, dst, retries=10, delay=0.2):
    """os.replace with retries (the DB may be briefly opened by a reader)."""
    last_err = None
    for _ in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError as e:
            last_err = e
            time.sleep(delay)
    raise last_err


def _remove_quietly(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as e:
        logger.warning(f"Failed to remove {path}: {e}")


def decrypt_database_native(encrypted_db_path, output_path=None, uid=None,
                            version=None, salt=None):
    """Decrypt a DingTalk database natively (V2 and V3), merging its WAL."""
    if output_path is None:
        output_path = config.DECRYPTED_DB_PATH
    if uid is None:
        uid = config.USER_UID
    if version is None:
        version = config.DINGTALK_DB_VERSION

    key = derive_key(uid, version=version, salt=salt)
    logger.info(f"Decrypting database (V{version}, UID={uid}): {encrypted_db_path}")

    with open(encrypted_db_path, "rb") as fh:
        encrypted = fh.read()
    if len(encrypted) < 16:
        raise RuntimeError("Encrypted database is empty")

    decrypted = _decrypt_aes_ecb(encrypted, key)
    if decrypted[:16] != SQLITE_MAGIC:
        raise RuntimeError(
            f"Database decryption failed (wrong key). Check UID={uid}"
            + (" and the V3 salt from user_config." if version == 3 else ".")
        )

    out_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".decrypt_", suffix=".db", dir=out_dir)
    os.close(fd)

    try:
        with open(tmp_path, "wb") as fh:
            fh.write(decrypted)

        # Decrypt and attach the WAL so recent (not yet checkpointed) data is included
        wal_path = encrypted_db_path + "-wal"
        if os.path.isfile(wal_path) and os.path.getsize(wal_path) > 32:
            with open(wal_path, "rb") as fh:
                wal_bytes = fh.read()
            wal_decrypted = decrypt_wal(wal_bytes, key)
            if len(wal_decrypted) > 32:
                with open(tmp_path + "-wal", "wb") as fh:
                    fh.write(wal_decrypted)

        # Let SQLite apply the WAL and consolidate everything into one file
        conn = sqlite3.connect(tmp_path)
        try:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            check = conn.execute("PRAGMA quick_check").fetchone()
            if check and str(check[0]).lower() != "ok":
                logger.warning(f"Decrypted database integrity check: {check[0]}")
        finally:
            conn.close()

        _remove_quietly(tmp_path + "-wal")
        _remove_quietly(tmp_path + "-shm")
        # Remove stale sidecar files of the previous decrypted DB
        _remove_quietly(output_path + "-wal")
        _remove_quietly(output_path + "-shm")

        _replace_with_retry(tmp_path, output_path)
        logger.info(
            f"Decryption complete: {output_path} "
            f"({os.path.getsize(output_path) / 1024 / 1024:.1f} MB)"
        )
        return output_path
    except Exception:
        _remove_quietly(tmp_path)
        _remove_quietly(tmp_path + "-wal")
        _remove_quietly(tmp_path + "-shm")
        raise


def decrypt_database(encrypted_db_path=None, output_path=None):
    """Decrypt the DingTalk database (V2 and V3) natively."""
    if encrypted_db_path is None:
        encrypted_db_path = copy_encrypted_db()
    if output_path is None:
        output_path = config.DECRYPTED_DB_PATH

    version = config.DINGTALK_DB_VERSION
    salt = get_v3_salt() if version == 3 else None
    if version == 3 and not salt:
        raise RuntimeError(
            f"V3 salt not found in: {os.path.join(config.DINGTALK_DATA_DIR, 'user_config')}\n"
            f"Please check DINGTALK_DATA_DIR."
        )

    try:
        return decrypt_database_native(
            encrypted_db_path, output_path=output_path,
            uid=config.USER_UID, version=version, salt=salt,
        )
    finally:
        # Clean up the encrypted copy
        if encrypted_db_path and os.path.dirname(encrypted_db_path) != config.ENCRYPTED_DB_DIR:
            temp_dir = os.path.dirname(encrypted_db_path)
            shutil.rmtree(temp_dir, ignore_errors=True)
            logger.info(f"Cleaned up temp directory: {temp_dir}")


def sync_decrypt():
    """Full sync: copy encrypted DB, decrypt, return path to decrypted DB."""
    logger.info("=== Starting sync decrypt ===")
    encrypted_copy = copy_encrypted_db()
    decrypted_path = decrypt_database(encrypted_copy)
    logger.info("=== Sync decrypt complete ===")
    return decrypted_path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    path = sync_decrypt()
    print(f"Decrypted database: {path}")
