import telebot
from telebot.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault
import json
import uuid
import datetime
import os
import logging
import threading
import time
import requests
import base64
import io
import re
import hashlib
import hmac
import struct
from flask import Flask, request, jsonify, redirect, Response
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

# ================= CẤU HÌNH SERVER =================
BOT_TOKEN = os.getenv("BOT_TOKEN") # Bot Quản lý Key (Gõ lệnh /vip, /free...)
FEEDBACK_BOT_TOKEN = os.getenv("FEEDBACK_BOT_TOKEN") # Bot chuyên gửi ảnh Top 1
ADMIN_ID = os.getenv("ADMIN_ID")
SERVER_URL = os.getenv("SERVER_URL")
FIREBASE_CONFIG = os.getenv("FIREBASE_JSON")
FEEDBACK_CHAT_ID = os.getenv("FEEDBACK_CHAT_ID")
AK_APP_SECRET = os.getenv("AK_APP_SECRET", "AKMOD48_SHIELD_2026_HMAC_9F3A7C1E")
SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts_store")

# API Key Link4m
LINK4M_API_KEY = os.getenv("LINK4M_API_KEY")

# Bộ nhớ đệm lưu thời gian gửi ảnh cuối cùng của từng HWID
LAST_FEEDBACK_TIME = {}
# Khoảng thời gian cấm gửi liên tiếp (Tính bằng giây, 300 giây = 5 phút)
COOLDOWN_SECONDS = 300

# Xử lý ADMIN_ID (Đây là Root Admin)
try:
    REAL_ADMIN_ID = str(ADMIN_ID).strip().replace("Value:", "").replace(" ", "")
except:
    REAL_ADMIN_ID = ""

# Thiết lập Log
logging.basicConfig(level=logging.INFO)
telebot.logger.setLevel(logging.INFO)

# Khởi tạo Bot và Flask
bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
server = Flask(__name__)
server.json.ensure_ascii = False

# Khóa mõm hacker gửi file rác. Nâng lên 20MB cho ảnh iOS
server.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024 

# ================= KẾT NỐI FIREBASE & TẢI ADMIN =================
db = None
EXTRA_ADMINS = []

try:
    if not FIREBASE_CONFIG:
        print("❌ LỖI: Chưa cấu hình biến môi trường 'FIREBASE_JSON'", flush=True)
    else:
        cred_dict = json.loads(FIREBASE_CONFIG)
        cred = credentials.Certificate(cred_dict)
        try:
            firebase_admin.get_app()
        except ValueError:
            firebase_admin.initialize_app(cred)
        db = firestore.client()
        print("✅ KẾT NỐI FIREBASE THÀNH CÔNG!", flush=True)
        
        # Tải danh sách Admin phụ từ Database
        try:
            admin_doc = db.collection('settings').document('admins').get()
            if admin_doc.exists:
                EXTRA_ADMINS = admin_doc.to_dict().get('admin_ids', [])
        except Exception as e:
            print(f"⚠ Lỗi tải danh sách Admin phụ: {e}", flush=True)

except Exception as e:
    print(f"⚠️ Lỗi kết nối Firebase: {e}", flush=True)

# ================= HÀM HỖ TRỢ =================
def get_vn_now():
    """Lấy thời gian hiện tại chuẩn theo múi giờ Việt Nam (UTC+7)"""
    return datetime.datetime.utcnow() + datetime.timedelta(hours=7)

def calculate_expiry(duration_str):
    """Tính toán thời gian hết hạn từ chuỗi (vd: 1d, 2h)"""
    now = get_vn_now()
    try:
        val = int(''.join(filter(str.isdigit, duration_str)))
        if 'd' in duration_str: return now + datetime.timedelta(days=val), f"{val} Ngày"
        if 'h' in duration_str: return now + datetime.timedelta(hours=val), f"{val} Giờ"
        if 'm' in duration_str: return now + datetime.timedelta(minutes=val), f"{val} Phút"
    except: pass
    return None, None

def shorten_link4m(long_url):
    """Gọi API Link4m để rút gọn link nhận Key"""
    try:
        api_url = f"https://link4m.co/api-shorten/v2?api={LINK4M_API_KEY}&url={long_url}"
        res = requests.get(api_url, timeout=10).json()
        if res.get("status") == "success":
            return res.get("shortenedUrl")
    except Exception as e:
        print(f"⚠️ Lỗi rút gọn Link4m: {e}", flush=True)
    return None

def check_root_admin(user_id):
    """Kiểm tra xem có phải là Root Admin (Chủ sở hữu) không"""
    return str(user_id) == REAL_ADMIN_ID

def check_admin(user_id):
    """Kiểm tra xem có phải là Admin (Root hoặc Sub-Admin) không"""
    user_str = str(user_id).strip()
    if user_str == REAL_ADMIN_ID:
        return True
    return user_str in [str(ad).strip() for ad in EXTRA_ADMINS]

def get_creator_name(m):
    """Lấy tên người tạo và lọc bỏ ký tự dễ lỗi Markdown"""
    name = m.from_user.first_name
    if not name: return "Admin"
    return name.replace("*", "").replace("_", "").replace("`", "")

def send_admin_notify(message):
    """Gửi thông báo về Telegram Root Admin"""
    try:
        if REAL_ADMIN_ID:
            bot.send_message(REAL_ADMIN_ID, message, parse_mode="Markdown")
    except Exception as e:
        print(f"⚠️ Lỗi gửi tin nhắn: {e}", flush=True)

def get_key_document(client_key, game_id):
    """Tìm key trong DB (Chính xác hoặc theo Game ID)"""
    try:
        doc_ref = db.collection('keys').document(client_key)
        doc = doc_ref.get()
        if doc.exists:
            return doc, client_key

        if game_id:
            prefixed_key = f"{game_id.upper()}-{client_key}"
            doc_ref_p = db.collection('keys').document(prefixed_key)
            doc_p = doc_ref_p.get()
            if doc_p.exists:
                return doc_p, prefixed_key
    except Exception:
        pass
    return None, None

# ================= BẢO MẬT HMAC & CHECK MD5 =================
def _ak_hmac_hex(message_str):
    """Tạo chữ ký HMAC-SHA256 hex khớp với client Lua."""
    return hmac.new(
        AK_APP_SECRET.encode('utf-8'),
        str(message_str).encode('utf-8'),
        hashlib.sha256
    ).hexdigest()

def _safe_tg_val(val):
    return str(val or "").replace("`", "'")

def is_hwid_blocked(hwid):
    """Kiểm tra HWID có nằm trong blocked_models hoặc settings/blacklist hay không."""
    if not db or not hwid:
        return False
    try:
        if db.collection('blocked_models').document(hwid).get().exists:
            return True
        blacklist_doc = db.collection('settings').document('blacklist').get()
        if blacklist_doc.exists:
            if hwid in blacklist_doc.to_dict().get('models', []):
                return True
    except Exception:
        pass
    return False

def auto_block_hwid(hwid, reason):
    """Tự động đưa HWID vi phạm vào blocked_models (nếu có hwid)."""
    if not db or not hwid:
        return
    try:
        db.collection('blocked_models').document(hwid).set({
            "creator_id": "AUTO_BAN",
            "creator": reason,
            "created_at": firestore.SERVER_TIMESTAMP
        })
    except Exception:
        pass

def get_security_config():
    """Đọc cấu hình tên+MD5 PAK/Lua và cờ bảo mật từ settings/security."""
    cfg = {
        "require_pak_hash": False,
        "valid_hashes": [],
        "valid_pak_pairs": {},
        "require_lua_hash": False,
        "valid_lua_hashes": [],
        "auto_ban_crack": False,
        "strict_ua_check": True
    }
    if not db:
        return cfg
    try:
        doc = db.collection('settings').document('security').get()
        if doc.exists:
            data = doc.to_dict() or {}
            v_hashes = [str(h).strip().lower() for h in data.get('valid_hashes', []) if h]
            l_hashes = [str(h).strip().lower() for h in data.get('valid_lua_hashes', []) if h]
            raw_pairs = data.get('valid_pak_pairs') or {}
            v_pairs = {}
            if isinstance(raw_pairs, dict):
                for pn, phs in raw_pairs.items():
                    kname = str(pn or "").strip().replace("\\", "/").split("/")[-1].lower()
                    if not kname:
                        continue
                    hl = [str(h).strip().lower() for h in (phs if isinstance(phs, (list, tuple, set)) else [phs]) if re.fullmatch(r'[0-9a-fA-F]{32}', str(h or "").strip())]
                    if hl:
                        v_pairs[kname] = hl
            cfg["valid_hashes"] = v_hashes
            cfg["valid_pak_pairs"] = v_pairs
            cfg["valid_lua_hashes"] = l_hashes
            cfg["require_pak_hash"] = bool(data.get('require_pak_hash', bool(v_hashes or v_pairs)))
            cfg["require_lua_hash"] = bool(data.get('require_lua_hash', bool(l_hashes)))
            cfg["auto_ban_crack"] = bool(data.get('auto_ban_crack', False))
            cfg["strict_ua_check"] = bool(data.get('strict_ua_check', True))
    except Exception:
        pass
    return cfg

_UA_DUMP_RE = re.compile(
    r'(python|requests|urllib|aiohttp|httpx|pycurl|curl|wget|httpie|postman|insomnia|'
    r'go-http-client|scrapy|axios|node-fetch|undici|powershell|libwww|lwp-|mechanize|'
    r'selenium|playwright|puppeteer|okhttp|java/)',
    re.I
)
_UE4_UA_RE = re.compile(
    r'^game=ShadowTrackerExtra,\s*engine=UE4,\s*version=4\.18\.1-0\+\+\+UE4\+Release-4\.18,\s*platform=(IOS|Android)(?:\b|,|$)',
    re.I
)

def _lock_key_and_ban_device(client_key="", client_hwid="", game_id="luavip", reason="Vi phạm bảo mật"):
    """Lập tức khóa key (is_locked=True) và chặn thiết bị (blocked_models) khi sai MD5 PAK hoặc sai UE."""
    locked_key = False
    banned_hwid = False
    clean_hwid = str(client_hwid or "").strip()
    clean_key = str(client_key or "").strip()
    if clean_hwid and clean_hwid.upper() != "UNKNOWN":
        auto_block_hwid(clean_hwid, reason)
        banned_hwid = True
    if db and clean_key:
        try:
            doc, real_id = _find_key_doc_any_game(clean_key, game_id)
            if doc and real_id:
                db.collection('keys').document(real_id).update({
                    "is_locked": True,
                    "lock_reason": reason
                })
                locked_key = True
        except Exception:
            pass
    return locked_key, banned_hwid

def _check_client_ua(req, sec_cfg, endpoint, client_key="", client_hwid="", game_id="luavip"):
    """Chặn tool Python/CLI dump và kiểm tra chuẩn User-Agent UE4 (Android + iOS); sai UE lập tức khóa key + chặn thiết bị."""
    try:
        ua = str(req.headers.get("User-Agent") or "").strip()
    except Exception:
        ua = ""
    bad_reason = ""
    if not ua or len(ua) < 8:
        bad_reason = "Thiếu hoặc User-Agent rỗng"
    elif _UA_DUMP_RE.search(ua):
        bad_reason = f"Tool/Python UA bị cấm ({ua[:64]})"
    elif sec_cfg.get("strict_ua_check", True) and not _UE4_UA_RE.match(ua):
        bad_reason = f"Sai UE4 Game Header Android/IOS ({ua[:80]})"

    if not bad_reason:
        return True, None

    locked_key, banned_hwid = _lock_key_and_ban_device(
        client_key, client_hwid, game_id, f"Sai UE/UA ({endpoint})"
    )
    send_admin_notify(
        f"🚨 *CHẶN SAI UE / PYTHON DUMP (UA)* 🚨\n"
        f"🌐 *API:* `{_safe_tg_val(endpoint)}`\n"
        f"🕵️ *UA:* `{_safe_tg_val(ua)}`\n"
        f"🔑 *Key:* `{_safe_tg_val(client_key)}` {'🔒 ĐÃ KHÓA' if locked_key else ''}\n"
        f"📱 *HWID:* `{_safe_tg_val(client_hwid)}` {'🚫 ĐÃ CHẶN' if banned_hwid else ''}\n"
        f"⚠️ *Chi tiết:* {_safe_tg_val(bad_reason)}"
    )
    return False, (jsonify({"status": False, "kick": True, "err": "ERR_UA", "msg": "Sai thiết bị UE4 hợp lệ! Key đã bị khóa & thiết bị đã bị chặn."}), 403)

def _parse_pak_hashes(pak_hashes_str):
    """Parse chuỗi fn1=md5_1;fn2=md5_2 thành danh sách (basename_lower, md5_lower)."""
    pairs = []
    if not pak_hashes_str:
        return pairs
    for item in str(pak_hashes_str).split(';'):
        item = item.strip()
        if '=' not in item:
            continue
        fname, hval = item.split('=', 1)
        fname_base = fname.strip().replace('\\', '/').split('/')[-1].lower()
        h_clean = hval.strip().lower()
        if re.fullmatch(r'[0-9a-f]{32}', h_clean):
            pairs.append((fname_base, h_clean))
    return pairs

def _check_pak_md5(sec_cfg, pak_md5, pak_name="", pak_hashes_str=""):
    """Kiểm tra Tên + MD5 file PAK (valid_pak_pairs) hoặc fallback MD5-only (valid_hashes)."""
    clean_md5 = str(pak_md5 or "").strip().lower()
    clean_name = str(pak_name or "").strip().replace("\\", "/").split("/")[-1].lower()
    if not sec_cfg.get("require_pak_hash"):
        return True, clean_md5, ""
    valid_pairs = sec_cfg.get("valid_pak_pairs") or {}
    valid_set = set(sec_cfg.get("valid_hashes") or [])
    if not valid_pairs and not valid_set:
        return False, "", "Server chưa cấu hình Tên + MD5 PAK (gửi file .pak cho BOT)!"

    candidates = _parse_pak_hashes(pak_hashes_str)
    if re.fullmatch(r'[0-9a-f]{32}', clean_md5):
        candidates.append((clean_name, clean_md5))

    if not candidates:
        return False, "", "Thiếu dữ liệu Tên + MD5 file PAK từ Game!"

    if valid_pairs:
        matched_name_wrong_hash = False
        for cand_name, cand_hash in candidates:
            if cand_name and cand_name in valid_pairs:
                if cand_hash in valid_pairs[cand_name]:
                    return True, cand_hash, ""
                matched_name_wrong_hash = True
        if matched_name_wrong_hash:
            return False, "", "Sai MD5 của file PAK! File PAK đã bị sửa đổi hoặc không khớp bản trên Server."
        return False, "", "Sai tên hoặc MD5 file PAK! File PAK đang chạy chưa được đăng ký trên Server."

    for _, cand_hash in candidates:
        if cand_hash in valid_set:
            return True, cand_hash, ""

    return False, "", "Sai MD5 file PAK! File PAK không hợp lệ hoặc đã bị sửa đổi."

def _check_lua_md5(sec_cfg, script_md5, raw_md5=""):
    """Kiểm tra MD5 bytecode/source script Lua nếu bật require_lua_hash (tự chấp nhận script do Admin up, không gắn cứng tên file)."""
    if not sec_cfg.get("require_lua_hash"):
        return True, ""
    valid_set = set(sec_cfg.get("valid_lua_hashes") or [])
    try:
        smeta = _get_scripts_meta()
        for info in (smeta.get("scripts") or {}).values():
            if info.get("orig_md5"): valid_set.add(info["orig_md5"].lower())
            if info.get("inner_md5"): valid_set.add(info["inner_md5"].lower())
    except Exception:
        pass
    if not valid_set:
        return False, "Server chưa cấu hình MD5 Script (/addluahash trên BOT)!"
    s_clean = str(script_md5 or "").strip().lower()
    r_clean = str(raw_md5 or "").strip().lower()
    if (s_clean and s_clean in valid_set) or (r_clean and r_clean in valid_set):
        return True, ""
    return False, "Sai MD5 Script Lua! Phát hiện file script đã bị sửa đổi."

def _find_key_doc_any_game(client_key, game_id="luavip"):
    """Tìm key theo game_id ưu tiên, fallback sang luapak/luavip để tương thích mọi tiền tố key."""
    tried = []
    for gid in (game_id, "luapak", "luavip"):
        g_norm = str(gid or "").strip().lower()
        if g_norm in tried:
            continue
        tried.append(g_norm)
        doc, real_id = get_key_document(client_key, g_norm)
        if doc:
            return doc, real_id
    return None, None

def verify_vip_free_access(client_key, client_hwid, game_id="luavip", check_md5=True, pak_md5="", pak_name="", pak_hashes_str=""):
    """Xác thực dùng chung cho /match_radar và /send_feedback: HWID block, key tồn tại/hạn/khóa, khớp HWID, MD5 PAK."""
    if not db:
        return False, None, "Lỗi DB"
    if not client_key or not client_hwid:
        return False, None, "Thiếu Key hoặc HWID!"
    if is_hwid_blocked(client_hwid):
        return False, None, "Thiết bị đã bị Admin chặn!"

    doc, _ = _find_key_doc_any_game(client_key, game_id)
    if not doc:
        return False, None, "Key không tồn tại!"

    key_data = doc.to_dict() or {}
    if key_data.get('is_locked', False) is True:
        return False, None, "Key đã bị khóa!"

    expiry_str = key_data.get('expiry')
    if not expiry_str:
        return False, None, "Key chưa được kích hoạt!"
    try:
        expiry_dt = datetime.datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if get_vn_now() > expiry_dt:
            return False, None, "Key đã hết hạn!"
    except Exception:
        return False, None, "Lỗi định dạng hạn Key!"

    if key_data.get('type') == 'vip':
        stored_hwid = key_data.get('hwid')
        if not stored_hwid or stored_hwid != client_hwid:
            return False, None, "Sai thiết bị (HWID không khớp Key VIP)!"
    else:
        if client_hwid not in key_data.get('hwids', []):
            return False, None, "Thiết bị chưa kích hoạt Key FREE!"

    if check_md5:
        sec_cfg = get_security_config()
        ok_md5, _, md5_err = _check_pak_md5(sec_cfg, pak_md5, pak_name, pak_hashes_str)
        if not ok_md5:
            if sec_cfg.get("valid_hashes"):
                _lock_key_and_ban_device(client_key, client_hwid, game_id, "Sai MD5 file PAK")
            return False, None, md5_err

    return True, key_data, ""

# ================= MÃ HÓA WORD-STREAM 32-BIT + MAC 64-BIT & KHO SCRIPT =================
_AK_FAKE_HDR = bytes.fromhex(
    "1B4C7561530019930D0A1A0A0404040808785600000000000000000000002877"
    "40010000000000000000000001BDB8CC00002C00000052EEF210122EF310412E"
    "AE5C126EF3105F00AE5C1E0005A11E408EA512CFF005524F9B05A40E00022B4E"
    "00005C0E8000920EF105D20EF101D8CE0E00124FF105524F2005928FF105E40E"
    "00026B4E00009C0E8000D2CEF105120FF201180F0F00520FF205924FF205D28F"
    "F205240F0002AB4E0000DC0E800012CFF20552CFF201584F0F00920FF305D24F"
    "F3051290F305640F0002EB4E00001C0F800052CFF30592CFF301988F0F00D20F"
    "F40512D052045250"
)

def _rotl32(x, n):
    x &= 0xFFFFFFFF
    return ((x << n) & 0xFFFFFFFF) | (x >> (32 - n))

def _arx32_encrypt_etm(plain_bytes, kw_enc, kw_mac, hdr_bytes, nonce16):
    """Engine ARX word-stream 32-bit + Encrypt-then-MAC 64-bit dung chung cho lop custom va lop transport."""
    n0, n1, n2, n3 = struct.unpack('<4I', nonce16)
    s0 = (kw_enc[0] ^ n0 ^ 0xA5A55A5A) & 0xFFFFFFFF
    s1 = (kw_enc[1] ^ n1 ^ 0x3C6EF372) & 0xFFFFFFFF
    s2 = (kw_enc[2] ^ n2 ^ 0xBB67AE85) & 0xFFFFFFFF
    s3 = (kw_enc[3] ^ n3 ^ 0x510E527F) & 0xFFFFFFFF
    for _ in range(8):
        s0 = (s0 + _rotl32(s1, 7) + 0x9E3779B9) & 0xFFFFFFFF
        s1 = (s1 ^ _rotl32(s0, 21)) & 0xFFFFFFFF
        s2 = (s2 + _rotl32(s3, 13) + s0) & 0xFFFFFFFF
        s3 = (s3 ^ _rotl32(s2, 5)) & 0xFFFFFFFF

    m0 = (kw_mac[0] ^ n0 ^ n2 ^ 0x9B05688C) & 0xFFFFFFFF
    m1 = (kw_mac[1] ^ n1 ^ n3 ^ 0x1F83D9AB) & 0xFFFFFFFF
    mk0 = ((kw_mac[2] ^ n3) & 0xFFFF) | 0x8001
    mk1 = ((kw_mac[3] ^ n2) & 0xFFFF) | 0xA001

    hdr_words = len(hdr_bytes) // 4
    for hw in struct.unpack(f'<{hdr_words}I', hdr_bytes):
        m0 = ((m0 ^ hw) * mk0 + _rotl32(m1, 13)) & 0xFFFFFFFF
        m1 = ((m1 ^ _rotl32(hw, 7)) * mk1 + m0) & 0xFFFFFFFF

    pt_len = len(plain_bytes)
    ct = bytearray(pt_len)
    full_words = pt_len // 4
    for wi in range(full_words):
        s0 = (s0 + _rotl32(s1, 7) + 0x9E3779B9) & 0xFFFFFFFF
        s1 = (s1 ^ _rotl32(s0, 21)) & 0xFFFFFFFF
        s2 = (s2 + _rotl32(s3, 13) + s0) & 0xFFFFFFFF
        s3 = (s3 ^ _rotl32(s2, 5)) & 0xFFFFFFFF
        ks = ((s0 ^ s2) + (s1 ^ s3)) & 0xFFFFFFFF
        off = wi * 4
        w_pt = struct.unpack_from('<I', plain_bytes, off)[0]
        w_ct = w_pt ^ ks
        struct.pack_into('<I', ct, off, w_ct)
        m0 = ((m0 ^ w_ct) * mk0 + _rotl32(m1, 13)) & 0xFFFFFFFF
        m1 = ((m1 ^ _rotl32(w_ct, 7)) * mk1 + m0) & 0xFFFFFFFF

    rem = pt_len & 3
    if rem:
        s0 = (s0 + _rotl32(s1, 7) + 0x9E3779B9) & 0xFFFFFFFF
        s1 = (s1 ^ _rotl32(s0, 21)) & 0xFFFFFFFF
        s2 = (s2 + _rotl32(s3, 13) + s0) & 0xFFFFFFFF
        s3 = (s3 ^ _rotl32(s2, 5)) & 0xFFFFFFFF
        ks = ((s0 ^ s2) + (s1 ^ s3)) & 0xFFFFFFFF
        base = full_words * 4
        w_ct_tail = 0
        for bi in range(rem):
            cb = plain_bytes[base + bi] ^ ((ks >> (bi * 8)) & 0xFF)
            ct[base + bi] = cb
            w_ct_tail |= (cb << (bi * 8))
        m0 = ((m0 ^ w_ct_tail) * mk0 + _rotl32(m1, 13)) & 0xFFFFFFFF
        m1 = ((m1 ^ _rotl32(w_ct_tail, 7)) * mk1 + m0) & 0xFFFFFFFF

    m0 = (m0 ^ (pt_len & 0xFFFFFFFF)) & 0xFFFFFFFF
    m1 = (m1 ^ ((pt_len * 0x9E37 + 0x5A17) & 0xFFFFFFFF)) & 0xFFFFFFFF
    for _ in range(6):
        m0 = (m0 * mk0 + _rotl32(m1, 11) + 0x6A09E667) & 0xFFFFFFFF
        m1 = (m1 * mk1 ^ _rotl32(m0, 17)) & 0xFFFFFFFF
    return hdr_bytes + nonce16 + bytes(ct) + struct.pack('<2I', m0, m1)

def _vip_inject_kdf(key_bytes, name_bytes):
    k = [
        0x243F6A88, 0x85A308D3, 0x13198A2E, 0x03707344,
        0xA4093822, 0x299F31D0, 0x082EFA98, 0xEC4E6C89,
    ]
    inp = key_bytes + b'\xA7' + name_bytes
    for idx, b in enumerate(inp):
        i = idx & 7
        j = (i + 3) & 7
        v = ((k[i] ^ ((b * 0x9E37 + (idx + 1) * 0x85EB) & 0xFFFFFFFF)) * 0xC2B3) & 0xFFFFFFFF
        k[i] = _rotl32((v + k[j]) & 0xFFFFFFFF, ((b + idx) & 15) + 5)
        ni = (i + 1) & 7
        k[ni] = (k[ni] ^ k[i] ^ 0xA5A55A5A) & 0xFFFFFFFF
    for r in range(48):
        i, j, kk = r & 7, (r + 1) & 7, (r + 5) & 7
        x = (k[i] + _rotl32(k[j], (r % 23) + 3) + ((r + 1) * 0x9E37)) & 0xFFFFFFFF
        k[i] = (_rotl32(x, 11) ^ k[kk]) & 0xFFFFFFFF
        k[j] = ((k[j] + k[i]) * 0xE1D9) & 0xFFFFFFFF
    return k

_DEFAULT_WRAP_KW = (
    0xB983E7FD, 0xEF897D00, 0x86C03139, 0xA6A15C3E,
    0x1505A101, 0x49F864C7, 0xA239CAFC, 0x5366F4E7,
)

def _wrap_custom_fake_header(plain_bytes, key_str=None, name_str=None):
    if key_str is not None and name_str is not None:
        k = _vip_inject_kdf(str(key_str).encode('utf-8'), str(name_str).encode('utf-8'))
    else:
        env_k = os.getenv("VIP_WRAP_KEY_STR", "").strip()
        env_n = os.getenv("VIP_WRAP_NAME_STR", "").strip()
        if env_k and env_n:
            k = _vip_inject_kdf(env_k.encode('utf-8'), env_n.encode('utf-8'))
        else:
            k = _DEFAULT_WRAP_KW
    return _arx32_encrypt_etm(plain_bytes, k[:4], k[4:8], _AK_FAKE_HDR, os.urandom(16))

def _is_custom_fake_hdr_blob(raw_bytes):
    return isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) >= 256 and raw_bytes[:232] == _AK_FAKE_HDR

def ak_encrypt_transport_blob(inner_blob, client_key, client_hwid, pak_md5, c_nonce, srv_nonce):
    """Ma hoa lop ngoai bang word-stream 32-bit + MAC 64-bit tu (key, hwid, pak_md5, nonces). Khong chua key/hwid/md5 trong goi tin."""
    seed = f"AK_DL_WS_V1|{client_key}|{client_hwid}|{pak_md5}|{c_nonce}|{srv_nonce}".encode('utf-8')
    sec_b = AK_APP_SECRET.encode('utf-8')
    h_enc = hmac.new(sec_b, b"K1|" + seed, hashlib.sha256).digest()
    h_mac = hmac.new(sec_b, b"K2|" + seed, hashlib.sha256).digest()
    kw_enc = struct.unpack('<4I', h_enc[:16])
    kw_mac = struct.unpack('<4I', h_mac[:16])
    blob = _arx32_encrypt_etm(inner_blob, kw_enc, kw_mac, b"AKD1", os.urandom(16))
    return base64.b64encode(blob).decode('ascii')

_SCRIPT_RAM_CACHE = {}

def _sanitize_script_id(name):
    base = re.sub(r'[^a-zA-Z0-9._-]+', '_', str(name or "").strip()).strip('._')
    return (base or "script")[:64]

def _get_scripts_meta():
    meta = {"active": "", "scripts": {}}
    if db:
        try:
            doc = db.collection('settings').document('scripts_meta').get()
            if doc.exists:
                d = doc.to_dict() or {}
                meta["active"] = str(d.get("active", "") or "")
                meta["scripts"] = dict(d.get("scripts", {}) or {})
                return meta
        except Exception:
            pass
    meta_path = os.path.join(SCRIPTS_DIR, "meta.json")
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                d = json.load(f)
                meta["active"] = str(d.get("active", "") or "")
                meta["scripts"] = dict(d.get("scripts", {}) or {})
        except Exception:
            pass
    return meta

def _save_scripts_meta(meta):
    os.makedirs(SCRIPTS_DIR, exist_ok=True)
    with open(os.path.join(SCRIPTS_DIR, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    if db:
        try:
            db.collection('settings').document('scripts_meta').set(meta)
        except Exception:
            pass

def _save_vip_script(name, raw_bytes, set_active=False):
    sid = _sanitize_script_id(name)
    prewrapped = _is_custom_fake_hdr_blob(raw_bytes)
    inner_blob = bytes(raw_bytes) if prewrapped else _wrap_custom_fake_header(bytes(raw_bytes))
    orig_md5 = hashlib.md5(raw_bytes).hexdigest()
    inner_md5 = hashlib.md5(inner_blob).hexdigest()

    os.makedirs(SCRIPTS_DIR, exist_ok=True)
    with open(os.path.join(SCRIPTS_DIR, f"{sid}.bin"), "wb") as f:
        f.write(inner_blob)
    _SCRIPT_RAM_CACHE[sid] = inner_blob

    if db:
        try:
            b64_all = base64.b64encode(inner_blob).decode('ascii')
            chunk_sz = 600000
            num_chunks = (len(b64_all) + chunk_sz - 1) // chunk_sz
            for idx in range(num_chunks):
                db.collection('vip_scripts_data').document(f"{sid}_c_{idx}").set({
                    "data": b64_all[idx * chunk_sz:(idx + 1) * chunk_sz]
                })
        except Exception:
            num_chunks = 0
    else:
        num_chunks = 0

    meta = _get_scripts_meta()
    meta["scripts"][sid] = {
        "name": sid,
        "size": len(inner_blob),
        "orig_size": len(raw_bytes),
        "orig_md5": orig_md5,
        "inner_md5": inner_md5,
        "prewrapped": prewrapped,
        "chunks": num_chunks,
        "updated_at": get_vn_now().strftime("%Y-%m-%d %H:%M:%S")
    }
    if set_active or not meta.get("active"):
        meta["active"] = sid
    _save_scripts_meta(meta)
    return sid, meta["scripts"][sid], meta["active"] == sid

def _get_active_script_info():
    meta = _get_scripts_meta()
    active_id = meta.get("active", "")
    info = meta.get("scripts", {}).get(active_id)
    if not active_id or not info:
        return "", None
    return active_id, info

def _load_active_script_blob():
    active_id, info = _get_active_script_info()
    if not active_id or not info:
        return "", None, None
    if active_id in _SCRIPT_RAM_CACHE:
        return active_id, info, _SCRIPT_RAM_CACHE[active_id]
    disk_path = os.path.join(SCRIPTS_DIR, f"{active_id}.bin")
    if os.path.exists(disk_path):
        with open(disk_path, "rb") as f:
            blob = f.read()
        _SCRIPT_RAM_CACHE[active_id] = blob
        return active_id, info, blob
    if db and info.get("chunks", 0) > 0:
        try:
            parts = []
            for idx in range(int(info["chunks"])):
                cdoc = db.collection('vip_scripts_data').document(f"{active_id}_c_{idx}").get()
                if not cdoc.exists:
                    return "", None, None
                parts.append((cdoc.to_dict() or {}).get("data", ""))
            blob = base64.b64decode("".join(parts))
            _SCRIPT_RAM_CACHE[active_id] = blob
            os.makedirs(SCRIPTS_DIR, exist_ok=True)
            with open(disk_path, "wb") as f:
                f.write(blob)
            return active_id, info, blob
        except Exception:
            pass
    return "", None, None

def _delete_vip_script(name):
    sid = _sanitize_script_id(name)
    meta = _get_scripts_meta()
    info = meta.get("scripts", {}).pop(sid, None)
    if not info:
        return False
    _SCRIPT_RAM_CACHE.pop(sid, None)
    disk_path = os.path.join(SCRIPTS_DIR, f"{sid}.bin")
    if os.path.exists(disk_path):
        try: os.remove(disk_path)
        except Exception: pass
    if db:
        for idx in range(int(info.get("chunks", 0))):
            try: db.collection('vip_scripts_data').document(f"{sid}_c_{idx}").delete()
            except Exception: pass
    if meta.get("active") == sid:
        rem = sorted(meta["scripts"].keys())
        meta["active"] = rem[0] if rem else ""
    _save_scripts_meta(meta)
    return True


# ================= HỆ THỐNG MENU ĐỘNG TỪNG USER =================
def setup_user_menu(user_id):
    """Tạo menu Telegram dựa theo quyền của User"""
    try:
        user_id_str = str(user_id)
        
        # 1. MENU CHO USER BÌNH THƯỜNG
        cmd_user = [
            BotCommand("start", "Khởi động lại Bot"),
            BotCommand("help", "Xem hướng dẫn tự reset Key"),
            BotCommand("reset", "Tự động reset Key VIP (1 lần/ngày)")
        ]
        
        # 2. MENU CHO ADMIN PHỤ
        cmd_sub_admin = [
            BotCommand("start", "Xem Menu hệ thống"),
            BotCommand("help", "Xem cẩm nang Admin phụ"),
            BotCommand("vip", "Tạo 1 Key VIP"),
            BotCommand("list", "Xem danh sách Key bạn tạo"),
            BotCommand("reset", "Reset thiết bị cho Key của bạn")
        ]
        
        # 3. MENU CHO ROOT ADMIN (FULL)
        cmd_root = [
            BotCommand("start", "Xem Menu hệ thống"),
            BotCommand("help", "Cẩm nang toàn tập"),
            BotCommand("vip", "Tạo 1 Key VIP"),
            BotCommand("vipkey", "Tạo SLL Key VIP xuất file .txt"),
            BotCommand("free", "Tạo 1 Key FREE nhiều thiết bị"),
            BotCommand("custom", "Tạo Key theo tên tự chọn"),
            BotCommand("list", "Xem danh sách toàn bộ Key"),
            BotCommand("delete", "Xóa Key khỏi hệ thống"),
            BotCommand("deleteallkey", "Xóa TOÀN BỘ Key khỏi hệ thống"),
            BotCommand("reset", "Reset thiết bị cho 1 Key"),
            BotCommand("resetallkey", "Reset thiết bị TOÀN BỘ Key VIP"),
            BotCommand("lockkey", "Khóa không cho Key hoạt động"),
            BotCommand("unlockkey", "Mở khóa cho Key"),
            BotCommand("listlockkey", "Xem danh sách Key bị khóa"),
            BotCommand("blockmodel", "Đưa thiết bị vào Blacklist"),
            BotCommand("unlockmodel", "Xóa thiết bị khỏi Blacklist"),
            BotCommand("listblock", "Xem danh sách máy bị chặn"),
            BotCommand("addhash", "Thêm MD5 file PAK hợp lệ"),
            BotCommand("delhash", "Xóa MD5 file PAK"),
            BotCommand("listhash", "Xem cấu hình MD5 PAK & Lua"),
            BotCommand("clearhash", "Xóa toàn bộ MD5 PAK"),
            BotCommand("togglepakcheck", "Bật/tắt check MD5 PAK"),
            BotCommand("addluahash", "Thêm MD5 Script Lua hợp lệ"),
            BotCommand("delluahash", "Xóa MD5 Script Lua"),
            BotCommand("toggleluacheck", "Bật/tắt check MD5 Lua"),
            BotCommand("toggleuacheck", "Bật/tắt strict Game User-Agent"),
            BotCommand("listscripts", "Danh sách Script trên Server"),
            BotCommand("setscript", "Chọn Script đang chạy cho User"),
            BotCommand("delscript", "Xóa Script khỏi Server"),
            BotCommand("addadmin", "Thêm Admin phụ (Chỉ ROOT)"),
            BotCommand("deladmin", "Xóa Admin phụ (Chỉ ROOT)"),
            BotCommand("listadmin", "Xem danh sách Admin phụ")
        ]

        if check_root_admin(user_id_str):
            bot.set_my_commands(cmd_root, scope=BotCommandScopeChat(user_id_str))
        elif check_admin(user_id_str):
            bot.set_my_commands(cmd_sub_admin, scope=BotCommandScopeChat(user_id_str))
        else:
            bot.set_my_commands(cmd_user, scope=BotCommandScopeChat(user_id_str))
    except Exception as e:
        print(f"Lỗi set menu cho {user_id}: {e}", flush=True)

# ================= AUTO CLEAN EXPIRED KEYS =================
def auto_clean_expired_keys():
    """Background thread: Scan and delete expired keys (Only activated keys)"""
    print("⏳ Waiting for server stabilization (30s)...", flush=True)
    time.sleep(30)
    
    print("🧹 Starting expired key cleaner...", flush=True)
    while True:
        try:
            if db:
                now = get_vn_now()
                now_str = now.strftime("%Y-%m-%d %H:%M:%S")
                
                expired_docs = (
                    db.collection('keys')
                    .where(filter=FieldFilter('expiry', '>', ''))
                    .where(filter=FieldFilter('expiry', '<', now_str))
                    .stream()
                )
                
                for doc in expired_docs:
                    key_id = doc.id
                    print(f"🗑️ Deleting expired key: {key_id}", flush=True)
                    db.collection('keys').document(key_id).delete()
                    msg = f"🗑 *Deleted expired key*\n`{key_id}`"
                    send_admin_notify(msg)
        except Exception as e:
            print(f"⚠️ Auto Clean thread error: {e}", flush=True)
        
        time.sleep(7200)

def _build_auth_ok(client_key, client_hwid, c_nonce, matched_md5, key_type, msg, sec_cfg):
    """Tạo JSON phản hồi xác thực kèm chữ ký HMAC auth_sig và dl_token ngắn hạn để tải script."""
    srv_nonce = uuid.uuid4().hex[:16]
    auth_sig = _ak_hmac_hex(
        f"AUTH|{client_key}|{client_hwid}|{c_nonce}|{srv_nonce}|{matched_md5}|{key_type}"
    )
    exp_ts = int(time.time()) + 120
    dl_sig = _ak_hmac_hex(
        f"DL_TOK|{client_key}|{client_hwid}|{matched_md5}|{c_nonce}|{srv_nonce}|{exp_ts}"
    )
    pak_tag = hashlib.sha256(
        f"PAK_TAG|{c_nonce}|{srv_nonce}|{matched_md5}".encode('utf-8')
    ).hexdigest()[:16] if matched_md5 else ""
    active_id, active_info = _get_active_script_info()
    return jsonify({
        "status": True,
        "msg": msg,
        "type": key_type,
        "srv_nonce": srv_nonce,
        "auth_sig": auth_sig,
        "dl_token": f"{exp_ts}.{dl_sig}",
        "has_remote_script": bool(active_info),
        "active_script": active_id,
        "script_inner_md5": (active_info or {}).get("inner_md5", ""),
        "script_orig_md5": (active_info or {}).get("orig_md5", ""),
        "pak_tag": pak_tag,
        "md5_required": bool(sec_cfg.get("require_pak_hash"))
    })

# ================= API CHECK KEY =================
@server.route('/check_vip_key', methods=['POST'])
def api_check_key():
    try:
        if not db: return jsonify({"status": False, "msg": "Lỗi Server Database"})

        data = request.get_json(silent=True) or {}
        def _get_f(name, default=""):
            v = request.form.get(name)
            if v is None:
                v = data.get(name, default)
            return str(v if v is not None else default).strip()

        client_key = _get_f('key')
        client_hwid = _get_f('hwid')
        client_game_id = _get_f('game_id').lower()
        c_nonce = _get_f('c_nonce')
        ts = _get_f('ts')
        pak_md5 = _get_f('pak_md5')
        pak_name = _get_f('pak_name')
        pak_hashes = _get_f('pak_hashes')
        script_name = _get_f('script_name')
        script_md5 = _get_f('script_md5')
        raw_md5 = _get_f('raw_md5')
        pre_dl = _get_f('pre_dl')
        sig = _get_f('sig')

        sec_cfg = get_security_config()

        ok_ua, ua_err_resp = _check_client_ua(request, sec_cfg, "/check_vip_key", client_key, client_hwid, client_game_id)
        if not ok_ua:
            return ua_err_resp

        if not client_key:
            return jsonify({"status": False, "msg": "Không nhận được dữ liệu Key từ Game!"})

        # --- 0. KIỂM TRA CHỮ KÝ HMAC REQUEST (CHỐNG PATCH / GIẢ MẠO REQUEST) ---
        expected_sig = _ak_hmac_hex(
            f"AUTH_REQ|{client_key}|{client_hwid}|{c_nonce}|{pak_md5}|{ts}"
        )
        if (not c_nonce) or (not ts) or (not sig) or (not hmac.compare_digest(sig.lower(), expected_sig)):
            if sec_cfg.get("auto_ban_crack") and client_hwid:
                auto_block_hwid(client_hwid, "Hệ Thống (Giả mạo HMAC CheckKey)")
            send_admin_notify(
                f"🚨 *PHÁT HIỆN GIẢ MẠO XÁC THỰC* 🚨\n"
                f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                f"⚠️ *Lý do:* Sai chữ ký HMAC `/check_vip_key`."
            )
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Phát hiện giả mạo xác thực! Thoát game."})

        # --- 1. CHECK BLOCK HWID ---
        if is_hwid_blocked(client_hwid):
            return jsonify({"status": False, "kick": True, "err": "ERR_BLOCK", "msg": "Thiết bị của bạn đã bị Admin chặn!"})

        # --- 1.5 CHECK TÊN + MD5 FILE PAK & SCRIPT LUA ---
        ok_pak, matched_md5, pak_err = _check_pak_md5(sec_cfg, pak_md5, pak_name, pak_hashes)
        if not ok_pak:
            has_hashes = bool(sec_cfg.get("valid_hashes") or sec_cfg.get("valid_pak_pairs"))
            do_ban = bool(has_hashes and sec_cfg.get("auto_ban_crack"))
            locked_key, banned_hwid = (False, False)
            if do_ban:
                locked_key, banned_hwid = _lock_key_and_ban_device(
                    client_key, client_hwid, client_game_id, "Sai Tên/MD5 file PAK"
                )
            if has_hashes:
                send_admin_notify(
                    f"🚫 *SAI TÊN / MD5 FILE PAK* 🚫\n"
                    f"🔑 *Key:* `{_safe_tg_val(client_key)}` {'🔒 ĐÃ KHÓA' if locked_key else ''}\n"
                    f"📱 *HWID:* `{_safe_tg_val(client_hwid)}` {'🚫 ĐÃ CHẶN' if banned_hwid else ''}\n"
                    f"📦 *PAK gửi lên:* `{_safe_tg_val(pak_name)}`\n"
                    f"🧬 *MD5 gửi lên:* `{_safe_tg_val(pak_md5)}`\n"
                    f"ℹ️ *Chi tiết:* {_safe_tg_val(pak_err)}"
                )
            return jsonify({"status": False, "kick": do_ban, "err": "ERR_MD5", "msg": pak_err})

        if script_name and sec_cfg.get("require_lua_hash"):
            act_id, _ = _get_active_script_info()
            if act_id and script_name.lower() != str(act_id).lower():
                return jsonify({"status": False, "kick": False, "err": "ERR_LUA_NAME", "msg": f"Sai tên Script ({script_name} != {act_id})!"})

        if pre_dl != "1":
            ok_lua, lua_err = _check_lua_md5(sec_cfg, script_md5, raw_md5)
            if not ok_lua:
                has_lua_hashes = bool(sec_cfg.get("valid_lua_hashes"))
                if has_lua_hashes:
                    send_admin_notify(
                        f"🚫 *SAI MD5 SCRIPT LUA* 🚫\n"
                        f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                        f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                        f"🧬 *script_md5:* `{_safe_tg_val(script_md5)}`"
                    )
                return jsonify({"status": False, "kick": has_lua_hashes, "err": "ERR_LUA_MD5", "msg": lua_err})

        # --- 2. TÌM KEY ---
        doc, real_key_id = get_key_document(client_key, client_game_id)

        if not doc:
            return jsonify({"status": False, "msg": "Key không tồn tại!"})

        key_data = doc.to_dict()
        doc_ref = db.collection('keys').document(real_key_id) 

        # --- 3. CHECK GAME ID ---
        key_game_id = key_data.get('game_id', 'all').lower()
        if key_game_id != 'all' and key_game_id != client_game_id:
             return jsonify({
                 "status": False, 
                 "msg": f"Key này dành cho Tool: {key_game_id.upper()}\nBạn đang dùng Tool: {client_game_id.upper()}"
             })

        # --- 4. CHECK KHÓA & HẠN ---
        if key_data.get('is_locked', False) is True:
             return jsonify({"status": False, "kick": True, "err": "ERR_LOCKED", "msg": "Key này đã bị khóa vĩnh viễn!"})

        now = get_vn_now()
        expiry_str = key_data.get('expiry')
        remain_str = ""

        # Nếu key ĐÃ được kích hoạt trước đó (đã có expiry) thì kiểm tra hạn ngay
        if expiry_str:
            try:
                expiry_dt = datetime.datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
                if now > expiry_dt:
                    return jsonify({"status": False, "msg": "Key đã hết hạn!"})

                remaining = expiry_dt - now
                remain_str = str(remaining).split('.')[0].replace("days", "ngày").replace("day", "ngày")
            except:
                return jsonify({"status": False, "msg": "Lỗi định dạng ngày tháng."})

        # --- 5. XỬ LÝ LOGIC VIP ---
        if key_data['type'] == 'vip':
            stored_hwid = key_data.get('hwid')

            if stored_hwid is None:
                update_fields = {
                    "hwid": client_hwid,
                    "info": f"Active {client_hwid}"  
                }
                if not expiry_str:
                    duration_str = key_data.get('duration', '1d')
                    expiry_dt, _ = calculate_expiry(duration_str)
                    if not expiry_dt:
                        expiry_dt = now + datetime.timedelta(days=1)
                    expiry_str = expiry_dt.strftime("%Y-%m-%d %H:%M:%S")
                    update_fields["expiry"] = expiry_str
                    remaining = expiry_dt - now
                    remain_str = str(remaining).split('.')[0].replace("days", "ngày").replace("day", "ngày")

                doc_ref.update(update_fields)
                notify_msg = (
                    f"👑 *ĐÃ KÍCH HOẠT KEY VIP ({key_game_id.upper()})* 👑\n"
                    f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                    f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                    f"🕒 *Thời gian:* `{now.strftime('%H:%M:%S %d/%m/%y')}`\n"
                    f"⏳ *Hết hạn:* `{expiry_str}`\n"
                    f"⏳ *Còn lại:* `{remain_str}`"
                )
                send_admin_notify(notify_msg)
                return _build_auth_ok(client_key, client_hwid, c_nonce, matched_md5, "VIP", "VIP Active Success", sec_cfg)

            elif stored_hwid == client_hwid:
                # Nếu key đã gắn sẵn HWID (từ Link4m) nhưng lần đầu vào game (chưa có expiry) -> Bắt đầu tính 24h
                if not expiry_str:
                    duration_str = key_data.get('duration', '1d')
                    expiry_dt, _ = calculate_expiry(duration_str)
                    if not expiry_dt:
                        expiry_dt = now + datetime.timedelta(days=1)
                    expiry_str = expiry_dt.strftime("%Y-%m-%d %H:%M:%S")
                    doc_ref.update({"expiry": expiry_str, "info": f"Active {client_hwid}"})
                    remaining = expiry_dt - now
                    remain_str = str(remaining).split('.')[0].replace("days", "ngày").replace("day", "ngày")
                    notify_msg = (
                        f"👑 *KÍCH HOẠT KEY VƯỢT LINK ({key_game_id.upper()})* 👑\n"
                        f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                        f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                        f"⏳ *Hết hạn:* `{expiry_str}`\n"
                        f"⏳ *Còn lại:* `{remain_str}`"
                    )
                    send_admin_notify(notify_msg)
                return _build_auth_ok(client_key, client_hwid, c_nonce, matched_md5, "VIP", "VIP Login Success", sec_cfg)
            else:
                return jsonify({"status": False, "msg": "❌ Sai thiết bị! Vui lòng liên hệ Admin reset."})

        # --- 6. XỬ LÝ LOGIC FREE ---
        elif key_data['type'] == 'free':
            hwids = key_data.get('hwids', [])
            max_dev = key_data.get('max_devices', 1)

            if client_hwid in hwids:
                return _build_auth_ok(client_key, client_hwid, c_nonce, matched_md5, "FREE", "FREE Login Success", sec_cfg)

            elif len(hwids) < max_dev:
                update_fields = {
                    "hwids": firestore.ArrayUnion([client_hwid])
                }
                if not expiry_str:
                    duration_str = key_data.get('duration', '1d')
                    expiry_dt, _ = calculate_expiry(duration_str)
                    if not expiry_dt:
                        expiry_dt = now + datetime.timedelta(days=1)
                    expiry_str = expiry_dt.strftime("%Y-%m-%d %H:%M:%S")
                    update_fields["expiry"] = expiry_str
                    remaining = expiry_dt - now
                    remain_str = str(remaining).split('.')[0].replace("days", "ngày").replace("day", "ngày")

                doc_ref.update(update_fields)
                notify_msg = (
                    f"🎁 *ĐÃ KÍCH HOẠT KEY FREE ({key_game_id.upper()})* 🎁\n"
                    f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                    f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                    f"🔢 *Slot:* {len(hwids) + 1}/{max_dev}\n"
                    f"⏳ *Hết hạn:* `{expiry_str}`\n"
                    f"⏳ *Còn lại:* `{remain_str}`"
                )
                send_admin_notify(notify_msg)
                return _build_auth_ok(client_key, client_hwid, c_nonce, matched_md5, "FREE", "FREE Active Success", sec_cfg)
            else:
                return jsonify({"status": False, "msg": "Key đã đầy slot (Full Devices)"})

        return jsonify({"status": False, "msg": "Lỗi dữ liệu Key."})
    except Exception as e:
        return jsonify({"status": False, "msg": f"System Error: {str(e)}"})

# ================= API TẢI SCRIPT BẢO MẬT (SAU KHI QUA 3/3 XÁC THỰC) =================
@server.route('/download_vip_script', methods=['POST'])
def api_download_vip_script():
    try:
        if not db:
            return jsonify({"status": False, "msg": "Lỗi DB"}), 500

        data = request.get_json(silent=True) or {}
        def _gf(name, default=""):
            v = request.form.get(name)
            if v is None:
                v = data.get(name, default)
            return str(v if v is not None else default).strip()

        client_key = _gf('key')
        client_hwid = _gf('hwid')
        client_game_id = _gf('game_id', 'luavip').lower()
        c_nonce = _gf('c_nonce')
        srv_nonce = _gf('srv_nonce')
        dl_token = _gf('dl_token')
        pak_md5 = _gf('pak_md5')
        pak_name = _gf('pak_name')
        pak_hashes = _gf('pak_hashes')
        script_name = _gf('script_name')
        ts = _gf('ts')
        sig = _gf('sig')

        sec_cfg = get_security_config()
        ok_ua, ua_err_resp = _check_client_ua(request, sec_cfg, "/download_vip_script", client_key, client_hwid, client_game_id)
        if not ok_ua:
            return ua_err_resp

        # --- BẮT BUỘC PHẢI CÓ ĐỦ CHỨNG THỰC TỪ /check_vip_key ---
        if not client_key or not client_hwid or not c_nonce or not srv_nonce or not dl_token or not ts or not sig:
            send_admin_notify(
                f"🚨 *CHẶN TẢI SCRIPT TRÁI PHÉP (/download_vip_script)* 🚨\n"
                f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                f"⚠️ *Lý do:* Gọi thẳng API tải mà chưa xác thực 3/3!"
            )
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Chưa xác thực 3/3 điều kiện!"}), 403

        exp_req_sig = _ak_hmac_hex(
            f"DL_REQ|{client_key}|{client_hwid}|{c_nonce}|{srv_nonce}|{pak_md5}|{ts}"
        )
        if not hmac.compare_digest(sig.lower(), exp_req_sig):
            send_admin_notify(
                f"🚨 *GIẢ MẠO CHỮ KÝ TẢI SCRIPT* 🚨\n"
                f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`"
            )
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Sai chữ ký tải Script!"}), 403

        # Kiểm tra dl_token cấp từ /check_vip_key
        if '.' not in dl_token:
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Token tải không hợp lệ!"}), 403
        exp_s, tok_sig = dl_token.split('.', 1)
        try:
            exp_val = int(exp_s)
        except Exception:
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Token lỗi định dạng!"}), 403
        if int(time.time()) > exp_val + 30:
            return jsonify({"status": False, "msg": "Phiên tải hết hạn, vui lòng xác thực lại!"}), 403
        exp_tok_sig = _ak_hmac_hex(
            f"DL_TOK|{client_key}|{client_hwid}|{pak_md5}|{c_nonce}|{srv_nonce}|{exp_s}"
        )
        if not hmac.compare_digest(tok_sig.lower(), exp_tok_sig):
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Token không khớp phiên xác thực!"}), 403

        # --- KIỂM TRA LẠI 3/3 ĐIỀU KIỆN TRỰC TIẾP TRÊN DB TRƯỚC KHI XUẤT SCRIPT ---
        sec_cfg = get_security_config()
        ok_pak, matched_md5, pak_err = _check_pak_md5(sec_cfg, pak_md5, pak_name, pak_hashes)
        if not ok_pak:
            has_hashes = bool(sec_cfg.get("valid_hashes") or sec_cfg.get("valid_pak_pairs"))
            do_ban = bool(has_hashes and sec_cfg.get("auto_ban_crack"))
            locked_key, banned_hwid = (False, False)
            if do_ban:
                locked_key, banned_hwid = _lock_key_and_ban_device(
                    client_key, client_hwid, client_game_id, "Sai Tên/MD5 file PAK (/download_vip_script)"
                )
            if has_hashes:
                send_admin_notify(
                    f"🚫 *CHẶN TẢI SCRIPT DO SAI TÊN / MD5 PAK* 🚫\n"
                    f"🔑 *Key:* `{_safe_tg_val(client_key)}` {'🔒 ĐÃ KHÓA' if locked_key else ''}\n"
                    f"📱 *HWID:* `{_safe_tg_val(client_hwid)}` {'🚫 ĐÃ CHẶN' if banned_hwid else ''}\n"
                    f"📦 *PAK:* `{_safe_tg_val(pak_name)}` (`{_safe_tg_val(pak_md5)}`)"
                )
            return jsonify({"status": False, "kick": do_ban, "err": "ERR_MD5", "msg": pak_err}), 403

        ok_acc, _, acc_err = verify_vip_free_access(
            client_key, client_hwid, client_game_id, check_md5=False
        )
        if not ok_acc:
            send_admin_notify(
                f"🚫 *CHẶN TẢI SCRIPT DO KEY/HWID* 🚫\n"
                f"🔑 *Key:* `{_safe_tg_val(client_key)}`\n"
                f"📱 *HWID:* `{_safe_tg_val(client_hwid)}`\n"
                f"⚠️ *Lý do:* {_safe_tg_val(acc_err)}"
            )
            return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": acc_err}), 403

        active_id, active_info, inner_blob = _load_active_script_blob()
        if not inner_blob:
            return jsonify({"status": False, "msg": "Server chưa có Script active (/setscript trên BOT)!"}), 404
        if script_name and active_id and script_name.lower() != str(active_id).lower():
            return jsonify({"status": False, "kick": False, "err": "ERR_LUA_NAME", "msg": f"Sai tên Script ({script_name} != {active_id})!"}), 403

        # Mã hóa lớp ngoài bằng word-stream 32-bit + MAC 64-bit từ (key + hwid + pak_md5). Tuyệt đối không chứa key/hwid/md5.
        payload_b64 = ak_encrypt_transport_blob(
            inner_blob, client_key, client_hwid, matched_md5, c_nonce, srv_nonce
        )
        return Response(payload_b64, status=200, mimetype="text/plain; charset=utf-8")
    except Exception as e:
        return jsonify({"status": False, "msg": f"Download Error: {str(e)}"}), 500

# ================= API STATS =================
@server.route('/stats', methods=['GET'])
def api_stats():
    try:
        if not db: return jsonify({"status": False, "vip": 0, "free": 0})
        vip_c, free_c = 0, 0
        docs = db.collection('keys').stream()
        for doc in docs:
            d = doc.to_dict()
            if d.get('type') == 'vip' and d.get('hwid'): vip_c += 1
            elif d.get('type') == 'free': free_c += len(d.get('hwids', []))
        return jsonify({"status": True, "vip": vip_c, "free": free_c})
    except:
        return jsonify({"status": False, "vip": 0, "free": 0})

# ================= WEBHOOK & ROUTES =================
@server.route('/webhook', methods=['POST'])
def webhook_handler():
    if request.headers.get('content-type') == 'application/json':
        json_string = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_string)
        t = threading.Thread(target=bot.process_new_updates, args=([update],))
        t.start()
        return "OK", 200
    return "Access Denied", 403

@server.route("/")
def index():
    return f"✅ Server is Running... Time: {get_vn_now()}", 200

@server.route("/set_webhook")
def set_webhook():
    bot.remove_webhook()
    clean_url = SERVER_URL.strip().rstrip('/')
    webhook_url = f"{clean_url}/webhook"
    bot.set_webhook(url=webhook_url)
    return f"✅ Webhook set to: {webhook_url}", 200

# ================= BOT COMMANDS =================
def show_menu(m):
    menu_msg = (
        "🔥 *AKMODPUBG - SERVER QUẢN LÝ KEY* 🔥\n\n"
        "✅ *Xác thực Admin thành công!*\n"
        "Hệ thống máy chủ đang hoạt động ổn định.\n\n"
        "👉 *Hướng dẫn:* Hãy nhấn vào nút **Menu** ở góc dưới bên trái thanh chat (hoặc gõ `/help`) để xem và sử dụng nhanh các tính năng quản lý."
    )
    bot.reply_to(m, menu_msg, parse_mode="Markdown")

@bot.message_handler(commands=['start'])
def send_welcome(m):
    setup_user_menu(m.from_user.id)
    
    if check_admin(m.from_user.id): 
        show_menu(m)
    else:
        welcome_msg = (
            "👋 *CHÀO MỪNG BẠN ĐẾN VỚI HỆ THỐNG QUẢN LÝ KEY*\n\n"
            "🤖 *Hỗ trợ tự động Reset thiết bị KEY VIP (1 ngày/lần)*\n"
            "Để tự reset key, vui lòng nhấn vào menu bên góc trái hoặc gõ lệnh:\n"
            "`/reset <tên_key_vip_của_bạn>`\n\n"
            "📌 *Ví dụ:* `/reset LUATOOL-VIP-0AF3F8`\n\n"
            "💡 Gõ lệnh `/help` để xem hướng dẫn chi tiết hơn."
        )
        bot.reply_to(m, welcome_msg, parse_mode="Markdown")

@bot.message_handler(commands=['help'])
def send_detailed_help(m):
    if check_root_admin(m.from_user.id):
        help_text = """
📖 *HƯỚNG DẪN SỬ DỤNG BOT* 📖

*1️⃣ LỆNH TẠO KEY*
▪️ `/vip <LUAPAK> <thời_gian>`
Tạo 1 key VIP ngẫu nhiên cho 1 máy. 
_VD: `/vip LUAPAK 30d` (30 ngày), `/vip LUAPAK 12h` (12 giờ)_

▪ `/free <tool> <số_máy> <thời_gian>`
Tạo 1 key Free dùng chung cho nhiều máy. 
_VD: `/free LUAFREE 10 7d` (10 máy, 7 ngày)_

▪️ `/vipkey <tool> <số_lượng> <thời_gian>`
Tạo nhiều key VIP cùng lúc và xuất ra file .txt. 
_VD: `/vipkey LUAPAK 50 30d` (Tạo 50 key, mỗi key 30 ngày)_

▪️ `/custom vip <tool> <thời_gian> <tên_key_muốn_tạo>`
Tạo key VIP với TÊN tự chọn. 
_VD: `/custom vip LUAPAK 30d AKMOD-PRO`_

▪️ `/custom free <tool> <số_máy> <thời_gian> <tên_key_muốn_tạo>`
Tạo key Free với TÊN tự chọn. 
_VD: `/custom free LUAPAK 100 30d AKMOD-FREE`_

*2️⃣ LỆNH QUẢN LÝ KEY*
▪️ `/list` : Xem toàn bộ danh sách Key trên hệ thống.
▪️ `/delete <Tên_Key>` : Xóa vĩnh viễn key khỏi hệ thống.
▪️ `/deleteallkey` : Xóa vĩnh viễn TOÀN BỘ key khỏi hệ thống.
▪️ `/reset <Tên_Key>` : Reset key thiết bị, cho phép key đăng nhập vào máy mới.
▪️ `/resetallkey` : Reset thiết bị cho TOÀN BỘ key VIP.
▪️ `/lockkey <Tên_Key>` : Khóa ngay lập tức 1 key.
▪️ `/unlockkey <Tên_Key>` : Mở khóa lại key đã bị khóa.
▪️ `/listlockkey` : Liệt kê tất cả các key đang bị khóa.

*3️⃣ LỆNH BLACKLIST (CHẶN MÁY)*
▪️ `/blockmodel <HWID>` : Đưa 1 thiết bị vào danh sách chặn.
▪️ `/unlockmodel <HWID>` : Gỡ thiết bị ra khỏi danh sách chặn.
▪️ `/listblock` : Xem danh sách các HWID đang bị chặn.

*4️⃣ QUẢN LÝ ADMIN (CHỈ DÀNH CHO ROOT)*
▪ `/addadmin <ID_Telegram>` : Cấp quyền Admin cho người khác.
▪️ `/deladmin <ID_Telegram>` : Thu hồi quyền Admin phụ.
▪️ `/listadmin` : Xem danh sách Admin phụ đang hoạt động.

*5️⃣ BẢO MẬT MD5 PAK & LUA (CHỈ ROOT)*
▪️ `/addhash <md5>` : Thêm MD5 file `.pak` hợp lệ (tự bật check, không gắn cứng tên file).
▪️ `/delhash <md5>` : Xóa 1 MD5 `.pak`.
▪️ `/clearhash` : Xóa toàn bộ danh sách MD5 `.pak`.
▪️ `/togglepakcheck` : Bật/tắt kiểm tra MD5 `.pak`.
▪️ `/addluahash <md5>` : Thêm MD5 script Lua hợp lệ (không gắn cứng tên file).
▪️ `/delluahash <md5>` : Xóa MD5 script Lua.
▪️ `/toggleluacheck` : Bật/tắt kiểm tra MD5 script Lua.
▪️ `/toggleautoban` : Bật/tắt tự động ban HWID khi sai HMAC/MD5.
▪️ `/toggleuacheck` : Bật/tắt kiểm tra nghiêm ngặt User-Agent Game (luôn chặn Python/curl UA).
▪️ `/listhash` : Xem toàn bộ cấu hình MD5 hiện tại.
_💡 Mẹo: Gửi thẳng file `.pak` cho Bot để tự lấy MD5 và thêm vào whitelist!_

*6️⃣ QUẢN LÝ NHIỀU SCRIPT TRÊN SERVER (CHỈ ROOT)*
▪️ Gửi thẳng file `.lua` / `.luac` / `.bin` (đã bọc custom+fake header hoặc bytecode/SM4+LZ4 thô) cho Bot để upload lên Server (1 MD5 PAK dùng chung cho mọi Script!).
▪️ `/listscripts` : Xem tất cả Script đã upload & Script đang active.
▪️ `/setscript <ten_script>` : Chọn Script người dùng sẽ tải về & chạy.
▪️ `/delscript <ten_script>` : Xóa Script khỏi Server.
"""
        bot.reply_to(m, help_text, parse_mode="Markdown")
        
    elif check_admin(m.from_user.id):
         help_text = """
📖 *HƯỚNG DẪN SỬ DỤNG BOT* 📖

*1️⃣ LỆNH TẠO KEY*
▪ `/vip <LUAPAK> <thời_gian>`
Tạo 1 key VIP ngẫu nhiên cho 1 máy. 
_VD: `/vip LUAPAK 30d` (30 ngày), `/vip LUAPAK 12h` (12 giờ)_

*2️⃣ LỆNH QUẢN LÝ KEY (Chỉ quản lý Key của bạn tạo)*
▪️ `/list` : Xem toàn bộ danh sách Key do bạn tạo.
▪️ `/reset <Tên_Key>` : Reset key thiết bị, cho phép key đăng nhập vào máy mới.
"""
         bot.reply_to(m, help_text, parse_mode="Markdown")
         
    else:
        user_help_msg = (
            "📖 *HƯỚNG DẪN DÀNH CHO KHÁCH HÀNG*\n\n"
            "🤖 *Tính năng: Tự động Reset thiết bị KEY VIP*\n"
            "Khi bạn đổi điện thoại, cài lại ROM, hoặc xóa dữ liệu game, ID máy (HWID) sẽ bị thay đổi khiến Key không nhận diện được thiết bị cũ. Lúc này bạn cần dùng lệnh Reset.\n\n"
            "👉 *Cú pháp thực hiện:*\n"
            "`/reset <tên_key_vip_của_bạn>`\n\n"
            "📌 *Ví dụ:*\n`/reset LUATOOL-VIP-0AF3F8`\n\n"
            "⚠️ *Quy định của hệ thống:*\n"
            "- Tính năng này *chỉ áp dụng cho Key VIP*.\n"
            "- Mỗi Key VIP chỉ được phép tự reset *1 lần duy nhất trong vòng 24 giờ* (Tính từ lần reset gần nhất).\n"
            "- Nếu gặp lỗi hoặc bị khóa, vui lòng liên hệ trực tiếp với Admin để được hỗ trợ."
        )
        bot.reply_to(m, user_help_msg, parse_mode="Markdown")

# --- LỆNH QUẢN LÝ ADMIN PHỤ (CHỈ ROOT MỚI XÀI ĐƯỢC) ---
@bot.message_handler(commands=['addadmin'])
def add_admin(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN (Chủ sở hữu) mới có quyền thêm Admin khác!", parse_mode="Markdown")
    try:
        args = m.text.split()
        if len(args) < 2:
            return bot.reply_to(m, "⚠ *Sai cú pháp!* Ví dụ: `/addadmin 123456789`", parse_mode="Markdown")
        new_admin = args[1].strip()
        
        if new_admin in EXTRA_ADMINS or new_admin == REAL_ADMIN_ID:
            return bot.reply_to(m, "⚠️ Admin ID này đã tồn tại trong hệ thống!")
            
        admin_name = "Unknown"
        try:
            chat_info = bot.get_chat(new_admin)
            admin_name = chat_info.first_name or "Admin"
        except:
            pass
            
        EXTRA_ADMINS.append(new_admin)
        
        admin_doc = db.collection('settings').document('admins').get()
        admin_details = admin_doc.to_dict().get('admin_details', {}) if admin_doc.exists else {}
        
        admin_details[new_admin] = {
            "name": admin_name
        }
        
        db.collection('settings').document('admins').set({
            "admin_ids": EXTRA_ADMINS,
            "admin_details": admin_details
        }, merge=True)
        
        bot.reply_to(m, f"✅ Đã thêm Admin: `{admin_name}` (ID: `{new_admin}`) thành công!", parse_mode="Markdown")
        setup_user_menu(new_admin)
        
    except Exception as e:
        bot.reply_to(m, f"❌ Lỗi: {e}")

@bot.message_handler(commands=['deladmin'])
def del_admin(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới có quyền xóa Admin!", parse_mode="Markdown")
    try:
        args = m.text.split()
        if len(args) < 2:
            return bot.reply_to(m, "⚠️ *Sai cú pháp!* Ví dụ: `/deladmin 123456789`", parse_mode="Markdown")
        del_id = args[1].strip()
        
        if del_id in EXTRA_ADMINS:
            EXTRA_ADMINS.remove(del_id)
            
            admin_doc = db.collection('settings').document('admins').get()
            admin_details = admin_doc.to_dict().get('admin_details', {}) if admin_doc.exists else {}
            if del_id in admin_details:
                del admin_details[del_id]
                
            db.collection('settings').document('admins').set({
                "admin_ids": EXTRA_ADMINS,
                "admin_details": admin_details
            }, merge=True)
            
            bot.reply_to(m, f"🗑️ Đã xóa Admin ID: `{del_id}` khỏi hệ thống!", parse_mode="Markdown")
            setup_user_menu(del_id)
            
        else:
            bot.reply_to(m, "⚠ ID này không có trong danh sách Admin phụ.")
    except Exception as e:
        bot.reply_to(m, f"❌ Lỗi: {e}")

@bot.message_handler(commands=['listadmin'])
def list_admin(m):
    if not check_root_admin(m.from_user.id):
        return
    if not EXTRA_ADMINS:
        return bot.reply_to(m, "📋 Hiện tại chưa có Admin phụ nào được thêm.")
    
    msg = "👑 *DANH SÁCH ADMIN PHỤ:*\n\n"
    
    admin_details = {}
    try:
        doc = db.collection('settings').document('admins').get()
        if doc.exists:
            admin_details = doc.to_dict().get('admin_details', {})
    except: pass
    
    admin_stats = {}
    try:
        docs = db.collection('keys').stream()
        for doc in docs:
            v = doc.to_dict()
            c_id = v.get('creator_id')
            if not c_id: continue
            
            if c_id not in admin_stats:
                admin_stats[c_id] = {'total': 0, 'active': 0}
                
            admin_stats[c_id]['total'] += 1
            
            key_type = v.get('type')
            if key_type == 'vip' and v.get('hwid'):
                admin_stats[c_id]['active'] += 1
            elif key_type == 'free' and len(v.get('hwids', [])) > 0:
                admin_stats[c_id]['active'] += 1
    except: pass
    
    for ad_id in EXTRA_ADMINS:
        details = admin_details.get(ad_id, {})
        name = details.get("name", "Unknown")
        stats = admin_stats.get(ad_id, {'total': 0, 'active': 0})
        
        if name == "Unknown":
            try:
                chat_info = bot.get_chat(ad_id)
                name = chat_info.first_name or "Admin"
            except: pass

        msg += f"👤 *Tên admin:* `{name}`\n"
        msg += f"🆔 *ID:* `{ad_id}`\n"
        msg += f"🔑 *Số key đã tạo:* `{stats['total']}`\n"
        msg += f"🟢 *Số key hoạt động:* `{stats['active']}`\n"
        msg += "➖➖➖➖➖➖➖➖\n"
        
    bot.reply_to(m, msg, parse_mode="Markdown")


# --- LỆNH TẠO KEY VIP (ADMIN & SUB-ADMIN) ---
@bot.message_handler(commands=['vip'])
def create_vip(m):
    if not check_admin(m.from_user.id): return
    try:
        args = m.text.split()
        if len(args) < 3: return bot.reply_to(m, "⚠️ Sai cú pháp. Ví dụ: `/vip LUAPAK 1d`")
        game_id = args[1].lower()
        duration_str = args[2].lower()
        _, label = calculate_expiry(duration_str)
        if not label: return bot.reply_to(m, "⚠️ Sai định dạng thời gian.")
        
        key = f"{game_id.upper()}-VIP-{str(uuid.uuid4())[:6].upper()}"
        creator = get_creator_name(m)
        user_id = str(m.from_user.id)
        
        data = {
            "type": "vip",
            "game_id": game_id,
            "hwid": None,
            "expiry": None,
            "duration": duration_str,
            "duration_label": label,
            "info": "Chưa kích hoạt",
            "is_locked": False,
            "created_at": firestore.SERVER_TIMESTAMP,
            "creator": creator,
            "creator_id": user_id
        }
        db.collection('keys').document(key).set(data)
        
        file_data = io.BytesIO(key.encode('utf-8'))
        file_data.name = "AKMOD_VIP_KEY.txt"
        
        caption = (
            f"👑 *TẠO KEY VIP {game_id.upper()} ({label})*\n"
            f"🔑 *Key:* `{key}`\n"
            f"👤 *Người tạo:* `{creator}`\n\n"
            f"📱 *Dán key Android:*\n`/storage/emulated/0/Android/data/com.vng.pubgmobile/files/UE4Game/ShadowTrackerExtra/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt`\n\n"
            f"🍏 *Dán key IOS:*\n`/Documents/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt`"
        )
        
        bot.send_document(m.chat.id, document=file_data, caption=caption, parse_mode="Markdown")
        
        if not check_root_admin(m.from_user.id):
            send_admin_notify(
                f"⚠️ *ADMIN PHỤ TẠO KEY VIP*\n"
                f"👤 Tên: `{creator}` (ID: `{user_id}`)\n"
                f"🎮 Game: `{game_id.upper()}`\n"
                f"🔑 Key: `{key}`\n"
                f"⏳ Hạn: `{label}` (Tính khi kích hoạt)"
            )
            
    except Exception as e: bot.reply_to(m, f"❌ Error: {e}")

# --- LỆNH TẠO KEY SLL (CHỈ ROOT) ---
@bot.message_handler(commands=['vipkey'])
def create_bulk_vip(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        args = m.text.split()
        if len(args) < 4: 
            return bot.reply_to(m, "⚠️ Sai cú pháp. Ví dụ: `/vipkey LUAPAK 50 60d`", parse_mode="Markdown")
        
        game_id = args[1].lower()
        creator = get_creator_name(m)
        user_id = str(m.from_user.id)
        
        try:
            amount = int(args[2])
            if amount <= 0 or amount > 1000:
                return bot.reply_to(m, "⚠️ Số lượng key hợp lệ từ 1 đến 1000 để tránh máy chủ bị quá tải.")
        except ValueError:
            return bot.reply_to(m, "⚠️ Số lượng phải là một số nguyên.")
            
        duration_str = args[3].lower()
        _, label = calculate_expiry(duration_str)
        if not label: 
            return bot.reply_to(m, "⚠️ Sai định dạng thời gian.")
        
        msg_process = bot.reply_to(m, f"⏳ Đang tiến hành tạo {amount} key VIP cho {game_id.upper()}, vui lòng đợi một chút...")
        
        generated_keys = []
        batch = db.batch()
        batch_count = 0
        
        for _ in range(amount):
            key = f"{game_id.upper()}-VIP-{str(uuid.uuid4())[:8].upper()}"
            doc_ref = db.collection('keys').document(key)
            data = {
                "type": "vip", 
                "game_id": game_id,
                "hwid": None, 
                "expiry": None,
                "duration": duration_str,
                "duration_label": label,
                "info": "Chưa kích hoạt",
                "is_locked": False,
                "created_at": firestore.SERVER_TIMESTAMP,
                "creator": creator,
                "creator_id": user_id
            }
            batch.set(doc_ref, data)
            generated_keys.append(key)
            batch_count += 1
            
            if batch_count == 500:
                batch.commit()
                batch = db.batch()
                batch_count = 0
                
        if batch_count > 0:
            batch.commit()
            
        file_content = "\n".join(generated_keys)
        file_data = io.BytesIO(file_content.encode('utf-8'))
        file_data.name = f"List_Key_VIP_{game_id.upper()}_{amount}Keys_{label.replace(' ', '')}.txt"
        
        caption = (
            f"✅ *ĐÃ TẠO THÀNH CÔNG {amount} KEY VIP*\n\n"
            f"🎮 *Tool:* `{game_id.upper()}`\n"
            f"⏳ *Hạn sử dụng:* `{label}` (Tính khi kích hoạt)\n"
            f"⚙️ *Thiết bị:* `1 Thiết bị (VIP)`\n"
            f"👤 *Người tạo:* `{creator}`\n\n"
            f"⬇ _Tải file đính kèm bên dưới để lấy danh sách key._"
        )
        bot.send_document(m.chat.id, document=file_data, caption=caption, parse_mode="Markdown")
        
        try: bot.delete_message(m.chat.id, msg_process.message_id)
        except: pass

    except Exception as e: 
        bot.reply_to(m, f"❌ Lỗi hệ thống: {e}")

# --- LỆNH TẠO KEY FREE (CHỈ ROOT) ---
@bot.message_handler(commands=['free'])
def create_free(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        args = m.text.split()
        if len(args) < 4: return bot.reply_to(m, "⚠️ Sai cú pháp. Ví dụ: `/free LUAPAK 10 1d`")
        game_id = args[1].lower()
        max_d = int(args[2])
        duration_str = args[3].lower()
        _, label = calculate_expiry(duration_str)
        if not label: return bot.reply_to(m, "⚠️ Sai định dạng thời gian.")
        
        key = f"{game_id.upper()}-FREE-{str(uuid.uuid4())[:6].upper()}"
        creator = get_creator_name(m)
        user_id = str(m.from_user.id)
        
        data = {
            "type": "free",
            "game_id": game_id,
            "max_devices": max_d,
            "hwids": [],
            "expiry": None,
            "duration": duration_str,
            "duration_label": label,
            "info": f"Free ({max_d} slots)",
            "is_locked": False,
            "created_at": firestore.SERVER_TIMESTAMP,
            "creator": creator,
            "creator_id": user_id
        }
        db.collection('keys').document(key).set(data)
        
        file_data = io.BytesIO(key.encode('utf-8'))
        file_data.name = "AKMOD_VIP_KEY.txt"
        
        caption = (
            f"🎁 *TẠO KEY FREE {game_id.upper()} ({max_d} SLOT - {label})*\n"
            f"🔑 *Key:* `{key}`\n"
            f"👤 *Người tạo:* `{creator}`\n\n"
            f"📱 *Dán key Android:*\n`/storage/emulated/0/Android/data/com.vng.pubgmobile/files/UE4Game/ShadowTrackerExtra/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt`\n\n"
            f"🍏 *Dán key IOS:*\n`/Documents/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt`"
        )
        
        bot.send_document(m.chat.id, document=file_data, caption=caption, parse_mode="Markdown")

    except Exception as e: bot.reply_to(m, f"❌ Error: {e}")

# --- LỆNH TẠO CUSTOM KEY (CHỈ ROOT) ---
@bot.message_handler(commands=['custom'])
def create_custom(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        args = m.text.split()
        type_k = args[1].lower()
        creator = get_creator_name(m)
        user_id = str(m.from_user.id)
        
        instructions = (
            f"\n\n📱 *Dán key Android:*\n`/storage/emulated/0/Android/data/com.vng.pubgmobile/files/UE4Game/ShadowTrackerExtra/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt`\n\n"
            f"🍏 *Dán key IOS:*\n`/Documents/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt`"
        )

        if type_k == 'vip':
            game_id = args[2].lower()
            duration_str = args[3].lower()
            _, label = calculate_expiry(duration_str)
            if not label: return bot.reply_to(m, "⚠️ Sai định dạng thời gian.")
            user_key_name = args[4].strip()
            db_id = f"{game_id.upper()}-{user_key_name}"
            
            if db.collection('keys').document(db_id).get().exists: 
                return bot.reply_to(m, f"⚠️ Key `{user_key_name}` cho game {game_id} đã tồn tại!")
                
            data = {
                "type": "vip",
                "game_id": game_id,
                "hwid": None,
                "expiry": None,
                "duration": duration_str,
                "duration_label": label,
                "info": "Chưa kích hoạt",
                "is_locked": False,
                "created_at": firestore.SERVER_TIMESTAMP,
                "creator": creator,
                "creator_id": user_id
            }
            db.collection('keys').document(db_id).set(data)
            
            file_data = io.BytesIO(user_key_name.encode('utf-8'))
            file_data.name = "AKMOD_VIP_KEY.txt"
            
            caption = f"👑 *CUSTOM VIP {game_id.upper()} ({label})*\n🔑 *Key:* `{user_key_name}`\n(Hệ thống: `{db_id}`)\n👤 *Người tạo:* `{creator}`" + instructions
            bot.send_document(m.chat.id, document=file_data, caption=caption, parse_mode="Markdown")

        elif type_k == 'free':
            game_id = args[2].lower()
            max_d = int(args[3])
            duration_str = args[4].lower()
            _, label = calculate_expiry(duration_str)
            if not label: return bot.reply_to(m, "⚠️ Sai định dạng thời gian.")
            user_key_name = args[5].strip()
            db_id = f"{game_id.upper()}-{user_key_name}"
            
            if db.collection('keys').document(db_id).get().exists: 
                return bot.reply_to(m, f"⚠️ Key `{user_key_name}` cho game {game_id} đã tồn tại!")
                
            data = {
                "type": "free",
                "game_id": game_id,
                "max_devices": max_d,
                "hwids": [],
                "expiry": None,
                "duration": duration_str,
                "duration_label": label,
                "info": f"Free ({max_d} slots)",
                "is_locked": False,
                "created_at": firestore.SERVER_TIMESTAMP,
                "creator": creator,
                "creator_id": user_id
            }
            db.collection('keys').document(db_id).set(data)
            
            file_data = io.BytesIO(user_key_name.encode('utf-8'))
            file_data.name = "AKMOD_VIP_KEY.txt"
            
            caption = f"🎁 *CUSTOM FREE {game_id.upper()} ({max_d} SLOT - {label})*\n🔑 *Key:* `{user_key_name}`\n(Hệ thống: `{db_id}`)\n👤 *Người tạo:* `{creator}`" + instructions
            bot.send_document(m.chat.id, document=file_data, caption=caption, parse_mode="Markdown")
            
    except: bot.reply_to(m, "⚠️ Sai cú pháp custom.\nVIP: `/custom vip LUAPAK 1d KEYNAME`\nFREE: `/custom free LUAPAK 10 1d KEYNAME`")

# --- LỆNH XEM DANH SÁCH (ADMIN & SUB-ADMIN) ---
@bot.message_handler(commands=['list'])
def list_keys(m):
    if not check_admin(m.from_user.id): return
    docs = db.collection('keys').stream()
    grouped_keys = {}
    total_count = 0
    
    user_id = str(m.from_user.id)
    is_root = check_root_admin(user_id)
    
    for doc in docs:
        v = doc.to_dict()
        
        if not is_root and v.get('creator_id') != user_id:
            continue
            
        total_count += 1
        k_id = doc.id
        game_tag = v.get('game_id', 'KHÁC').upper()
        creator = v.get('creator', 'Admin')
        is_expired = False
        is_locked = v.get('is_locked', False)
        expiry_str = v.get('expiry')
        
        if expiry_str:
            try:
                exp = datetime.datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
                if get_vn_now() > exp: is_expired = True
            except: pass
        else:
            dur_label = v.get('duration_label', v.get('duration', 'N/A'))
            expiry_str = f"Chưa kích hoạt ({dur_label})"

        if is_locked: stt_icon = "🔒 ĐÃ KHÓA"
        elif is_expired: stt_icon = "🔴 Hết hạn"
        else:
            if v.get('type') == 'vip':
                if v.get('hwid'):
                    raw_info = v.get('info', '')
                    dev_name = raw_info.replace("Active ", "").strip() if "Active" in raw_info else "Online"
                    stt_icon = f"🟢 {dev_name}"
                else: stt_icon = "⚪ Chưa dùng"
            else:
                used = len(v.get('hwids', []))
                mx = v.get('max_devices', 0)
                stt_icon = f"🎁 {used}/{mx} Slot"

        key_line = f"  ▪ `{k_id}`\n    ├ {stt_icon} | ⏳ {expiry_str}\n    └ 👤 Tạo bởi: {creator}"
        if game_tag not in grouped_keys: grouped_keys[game_tag] = []
        grouped_keys[game_tag].append(key_line)

    if total_count == 0: return bot.reply_to(m, "📭 Danh sách Key trống (Hoặc bạn chưa tạo Key nào).")

    msg = "📊 *DANH SÁCH KEY THEO GAME*\n"
    sorted_games = sorted(grouped_keys.keys())
    for game in sorted_games:
        key_list = grouped_keys[game]
        msg += f"\n➖➖➖➖➖➖➖➖➖➖\n🎮 *{game}* ({len(key_list)} key)\n"
        for line in key_list: msg += line + "\n"

    if len(msg) > 4000:
        safe_part = msg[:4000].replace("`", "").replace("*", "") 
        part_1 = safe_part + "\n\n⚠ Danh sách quá dài, chỉ hiển thị một phần..."
        bot.reply_to(m, part_1)
    else:
        try: bot.reply_to(m, msg, parse_mode="Markdown")
        except Exception: bot.reply_to(m, msg.replace("`", "").replace("*", ""))

# --- LỆNH XÓA KEY (CHỈ ROOT) ---
@bot.message_handler(commands=['delete'])
def delete_key(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        key = m.text.split()[1]
        doc_ref = db.collection('keys').document(key)
        doc = doc_ref.get()
        
        if not doc.exists:
            return bot.reply_to(m, "❌ Key không tồn tại.", parse_mode="Markdown")
            
        doc_ref.delete()
        bot.reply_to(m, f"🗑️ Đã xóa key: `{key}`", parse_mode="Markdown")
        
    except: pass

# --- LỆNH XÓA TOÀN BỘ KEY (CHỈ ROOT) ---
@bot.message_handler(commands=['deleteallkey'])
def delete_all_keys(m):
    if not check_root_admin(m.from_user.id): 
        return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    
    msg = bot.reply_to(m, "⏳ *Đang tiến hành xóa toàn bộ Key trên hệ thống. Vui lòng đợi...*", parse_mode="Markdown")
    try:
        docs = db.collection('keys').stream()
        batch = db.batch()
        batch_count = 0
        total_deleted = 0
        
        for doc in docs:
            batch.delete(db.collection('keys').document(doc.id))
            batch_count += 1
            total_deleted += 1
            
            if batch_count == 500:
                batch.commit()
                batch = db.batch()
                batch_count = 0
                
        if batch_count > 0:
            batch.commit()
            
        if total_deleted == 0:
            bot.edit_message_text("📭 *Hệ thống hiện tại không có Key nào để xóa.*", chat_id=m.chat.id, message_id=msg.message_id, parse_mode="Markdown")
        else:
            bot.edit_message_text(f"🗑️ *Hoàn tất!*\nĐã xóa vĩnh viễn toàn bộ `{total_deleted}` Key khỏi hệ thống.", chat_id=m.chat.id, message_id=msg.message_id, parse_mode="Markdown")
            
    except Exception as e:
        bot.edit_message_text(f"❌ *Có lỗi xảy ra khi xóa Key:*\n`{e}`", chat_id=m.chat.id, message_id=msg.message_id, parse_mode="Markdown")

# --- LỆNH RESET KEY (ADMIN & SUB-ADMIN & USER) ---
@bot.message_handler(commands=['reset'])
def reset_key(m):
    try:
        args = m.text.split()
        if len(args) < 2:
            return bot.reply_to(m, "⚠️ *Sai cú pháp!*\nVui lòng nhập key cần reset.\nVí dụ: `/reset LUATOOL-VIP-0AF3F8`", parse_mode="Markdown")
        
        key = args[1].strip()
        ref = db.collection('keys').document(key)
        doc = ref.get()
        
        if not doc.exists:
            return bot.reply_to(m, "❌ *Lỗi:* Key không tồn tại trên hệ thống. Vui lòng kiểm tra lại chính xác tên Key của bạn.", parse_mode="Markdown")
        
        dt = doc.to_dict()
        user_id_str = str(m.from_user.id).strip()
        is_root = check_root_admin(user_id_str)
        is_sub_admin = (not is_root) and check_admin(user_id_str)
        now = get_vn_now()

        # 1. KIỂM TRA QUYỀN CỦA ADMIN PHỤ (CHỈ ĐƯỢC RESET KEY CHÍNH MÌNH TẠO)
        if is_sub_admin:
            key_creator_id = str(dt.get('creator_id') or '').strip()
            if not key_creator_id or key_creator_id != user_id_str:
                return bot.reply_to(
                    m, 
                    "❌ *TỪ CHỐI:* Bạn chỉ được phép Reset Key do **chính bạn tạo ra**! Không thể can thiệp vào Key của Admin khác.", 
                    parse_mode="Markdown"
                )

        # 2. KIỂM TRA QUYỀN CỦA USER THƯỜNG (GIỚI HẠN 1 LẦN / 24 GIỜ)
        elif not is_root:
            if dt.get('type') != 'vip':
                return bot.reply_to(m, "❌ *Từ chối:* Tính năng tự reset thiết bị chỉ áp dụng cho **KEY VIP**.", parse_mode="Markdown")

            last_reset_str = dt.get('last_reset_time')
            if last_reset_str:
                try:
                    last_reset = datetime.datetime.strptime(last_reset_str, "%Y-%m-%d %H:%M:%S")
                    next_reset = last_reset + datetime.timedelta(days=1)
                    if now < next_reset:
                        time_str = next_reset.strftime("%H:%M, ngày %d tháng %m năm %Y")
                        return bot.reply_to(m, f"⏳ *Key này đã được reset trước đó!*\nBạn chỉ có thể reset 1 lần/ngày.\n\n👉 Vui lòng quay lại vào lúc: *{time_str}*", parse_mode="Markdown")
                except Exception:
                    pass

        # 3. TIẾN HÀNH RESET THIẾT BỊ
        update_data = {
            "last_reset_time": now.strftime("%Y-%m-%d %H:%M:%S")
        }
        
        if dt.get('type') == 'vip':
            update_data["hwid"] = None
            if is_root:
                update_data["info"] = "Đã Reset (Root Admin)"
            elif is_sub_admin:
                update_data["info"] = f"Đã Reset (Sub-Admin: {get_creator_name(m)})"
            else:
                update_data["info"] = "Đã Reset (User tự Reset)"
        else:
            update_data["hwids"] = []
            
        ref.update(update_data)
        
        bot.reply_to(m, f"✅ *Thành công!*\nĐã Reset thiết bị cho Key:\n`{key}`\n\nBây giờ bạn có thể đăng nhập vào thiết bị mới.", parse_mode="Markdown")
        
        # 4. GỬI THÔNG BÁO VỀ ROOT ADMIN
        if is_sub_admin:
            admin_name = get_creator_name(m)
            send_admin_notify(
                f"⚠️ *ADMIN PHỤ RESET KEY*\n"
                f"👤 Tên: `{admin_name}` (ID: `{user_id_str}`)\n"
                f"🔑 Key: `{key}`\n"
                f"🕒 Thời gian: `{now.strftime('%H:%M:%S %d/%m/%y')}`"
            )
        elif not is_root:
            user_name = get_creator_name(m)
            send_admin_notify(
                f"♻️ *USER TỰ RESET KEY VIP*\n"
                f"🔑 Key: `{key}`\n"
                f"👤 Khách hàng: `{user_name}` (ID: `{user_id_str}`)\n"
                f"🕒 Thời gian: `{now.strftime('%H:%M:%S %d/%m/%y')}`"
            )
            
    except Exception as e:
        bot.reply_to(m, f"❌ Có lỗi hệ thống xảy ra: {e}")


# --- LỆNH RESET TOÀN BỘ KEY (CHỈ ROOT) ---
@bot.message_handler(commands=['resetallkey'])
def reset_all_vip_keys(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    msg = bot.reply_to(m, "⏳ *Đang tiến hành reset thiết bị. Vui lòng đợi...*", parse_mode="Markdown")
    try:
        docs = db.collection('keys').where(filter=FieldFilter('type', '==', 'vip')).stream()
        count = 0
        for doc in docs:
            ref = db.collection('keys').document(doc.id)
            ref.update({"hwid": None, "info": "Đã Reset"})
            count += 1
            
        bot.edit_message_text(f"✅ *Hoàn tất!*\nĐã reset thành công thiết bị cho `{count}` KEY VIP.", chat_id=m.chat.id, message_id=msg.message_id, parse_mode="Markdown")
            
    except Exception as e:
        bot.edit_message_text(f"❌ *Có lỗi xảy ra:*\n`{e}`", chat_id=m.chat.id, message_id=msg.message_id, parse_mode="Markdown")

# --- LỆNH KHÓA KEY (CHỈ ROOT) ---
@bot.message_handler(commands=['lockkey'])
def lock_key_cmd(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        args = m.text.split()
        if len(args) < 2: return bot.reply_to(m, "⚠️ Nhập tên key!")
        key = args[1]
        ref = db.collection('keys').document(key)
        doc = ref.get()
        if doc.exists:
            ref.update({"is_locked": True})
            bot.reply_to(m, f"🔒 Đã KHÓA key: `{key}`\n(User sẽ bị đá sau 30s)", parse_mode="Markdown")
                
        else: bot.reply_to(m, "❌ Key không tồn tại.")
    except Exception as e: bot.reply_to(m, f"Lỗi: {e}")

# --- LỆNH MỞ KHÓA KEY (CHỈ ROOT) ---
@bot.message_handler(commands=['unlockkey'])
def unlock_key_cmd(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        args = m.text.split()
        if len(args) < 2: return bot.reply_to(m, "⚠️ Nhập tên key!")
        key = args[1]
        ref = db.collection('keys').document(key)
        doc = ref.get()
        if doc.exists:
            ref.update({"is_locked": False})
            bot.reply_to(m, f"🔓 Đã MỞ KHÓA key: `{key}`", parse_mode="Markdown")
                
        else: bot.reply_to(m, "❌ Key không tồn tại.")
    except Exception as e: bot.reply_to(m, f"Lỗi: {e}")

# --- LỆNH DANH SÁCH KEY BỊ KHÓA (CHỈ ROOT) ---    
@bot.message_handler(commands=['listlockkey'])
def list_locked_keys_cmd(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        docs = db.collection('keys').where(filter=FieldFilter('is_locked', '==', True)).stream()
        count = 0
        msg = "🔒 *DANH SÁCH KEY ĐANG BỊ KHÓA* 🔒\n\n"
        
        for doc in docs:
            v = doc.to_dict()
            count += 1
            k_id = doc.id
            game_tag = v.get('game_id', 'KHÁC').upper()
            key_type = v.get('type', 'Unknown').upper()
            info = v.get('info', 'Không có ghi chú')
            hwid = v.get('hwid', 'Chưa Active')
            msg += f"▪ `{k_id}` ({game_tag} - {key_type})\n  ├ 📱 HWID: `{hwid}`\n  └ ⚠ Lý do: {info}\n\n"
            
        if count == 0: return bot.reply_to(m, "📭 Hiện tại không có Key nào bị khóa.")
        
        final_msg = f"📊 *Tổng cộng:* {count} Key bị khóa.\n" + "="*20 + "\n\n" + msg
        
        if len(final_msg) > 4000:
            safe_part = final_msg[:4000].replace("`", "").replace("*", "") 
            part_1 = safe_part + "\n\n⚠️ Danh sách quá dài, chỉ hiển thị một phần..."
            bot.reply_to(m, part_1)
        else:
            try: bot.reply_to(m, final_msg, parse_mode="Markdown")
            except Exception: bot.reply_to(m, final_msg.replace("`", "").replace("*", ""))
            
    except Exception as e: bot.reply_to(m, f"Lỗi: {e}")

# --- LỆNH CHẶN THIẾT BỊ (CHỈ ROOT) ---
@bot.message_handler(commands=['blockmodel'])
def block_model_cmd(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        cmd_text = m.text.replace("/blockmodel", "").strip()
        if not cmd_text: return bot.reply_to(m, "⚠️ Nhập HWID Thiết bị!")
        
        db.collection('blocked_models').document(cmd_text).set({
            "creator_id": str(m.from_user.id),
            "creator": get_creator_name(m),
            "created_at": firestore.SERVER_TIMESTAMP
        })
        
        bot.reply_to(m, f"🚫 Đã thêm Model vào Blacklist:\n`{cmd_text}`", parse_mode="Markdown")
            
    except Exception as e: bot.reply_to(m, f"Lỗi: {e}")

# --- LỆNH MỞ CHẶN THIẾT BỊ (CHỈ ROOT) ---
@bot.message_handler(commands=['unlockmodel'])
def unlock_model_cmd(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        cmd_text = m.text.replace("/unlockmodel", "").strip()
        if not cmd_text: return bot.reply_to(m, "⚠️ Nhập HWID Thiết bị!")
        
        doc_ref = db.collection('blocked_models').document(cmd_text)
        doc = doc_ref.get()
        
        legacy_ref = db.collection('settings').document('blacklist')
        legacy_doc = legacy_ref.get()
        in_legacy = False
        if legacy_doc.exists and cmd_text in legacy_doc.to_dict().get('models', []):
            in_legacy = True
            
        if not doc.exists and not in_legacy:
            return bot.reply_to(m, "❌ Thiết bị này không có trong danh sách chặn.")

        if doc.exists:
            doc_ref.delete()
            
        if in_legacy:
            legacy_ref.update({"models": firestore.ArrayRemove([cmd_text])})

        bot.reply_to(m, f"✅ Đã gỡ chặn Model:\n`{cmd_text}`", parse_mode="Markdown")
            
    except Exception as e: bot.reply_to(m, f"Lỗi: {e}")

# --- LỆNH DANH SÁCH THIẾT BỊ BỊ CHẶN (CHỈ ROOT) ---
@bot.message_handler(commands=['listblock'])
def list_block_cmd(m):
    if not check_root_admin(m.from_user.id): 
         return bot.reply_to(m, "❌ *TỪ CHỐI:* Chỉ có ROOT ADMIN mới được sử dụng tính năng này!", parse_mode="Markdown")
    try:
        msg = "🚫 **DANH SÁCH THIẾT BỊ BỊ CHẶN** 🚫\n"
        count = 0
        
        docs = db.collection('blocked_models').stream()
        for doc in docs:
            count += 1
            msg += f"- `{doc.id}` (Bởi {doc.to_dict().get('creator', 'Admin')})\n"
            
        legacy_ref = db.collection('settings').document('blacklist').get()
        if legacy_ref.exists:
            for mod in legacy_ref.to_dict().get('models', []):
                count += 1
                msg += f"- `{mod}` (Hệ thống cũ)\n"
                
        if count == 0:
            return bot.reply_to(m, "📋 Danh sách chặn trống.")
            
        bot.reply_to(m, msg, parse_mode="Markdown")
    except Exception as e: bot.reply_to(m, f"Lỗi: {e}")

# --- LỆNH QUẢN LÝ MD5 PAK & SCRIPT LUA (CHỈ ROOT) ---
def _sec_doc_ref():
    return db.collection('settings').document('security')

def _extract_md5_tokens(text):
    return [t.lower() for t in re.findall(r'\b[0-9a-fA-F]{32}\b', text or "")]

@bot.message_handler(commands=['addhash'])
def add_hash_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được cấu hình MD5!")
    if not db: return bot.reply_to(m, "❌ Lỗi DB.")
    hashes = _extract_md5_tokens(m.text)
    if not hashes:
        return bot.reply_to(m, "⚠️ Dùng: `/addhash <md5_32_ky_tu>` (hoặc gửi thẳng file `.pak` cho Bot)", parse_mode="Markdown")
    _sec_doc_ref().set({"valid_hashes": firestore.ArrayUnion(hashes), "pak_names": [], "require_pak_hash": True}, merge=True)
    bot.reply_to(m, f"✅ Đã thêm {len(hashes)} MD5 PAK và BẬT check MD5 (không giới hạn tên `.pak`):\n" + "\n".join(f"- `{h}`" for h in hashes), parse_mode="Markdown")

@bot.message_handler(commands=['delhash'])
def del_hash_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được cấu hình MD5!")
    if not db: return bot.reply_to(m, "❌ Lỗi DB.")
    hashes = _extract_md5_tokens(m.text)
    if not hashes:
        return bot.reply_to(m, "⚠️ Dùng: `/delhash <md5>`", parse_mode="Markdown")
    _sec_doc_ref().set({"valid_hashes": firestore.ArrayRemove(hashes)}, merge=True)
    bot.reply_to(m, f"🗑 Đã xóa MD5 PAK: `{', '.join(hashes)}`", parse_mode="Markdown")

@bot.message_handler(commands=['clearhash'])
def clear_hash_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được cấu hình MD5!")
    if not db: return bot.reply_to(m, "❌ Lỗi DB.")
    _sec_doc_ref().set({"valid_hashes": [], "valid_pak_pairs": {}, "pak_names": [], "require_pak_hash": False}, merge=True)
    bot.reply_to(m, "🧹 Đã xóa toàn bộ Tên+MD5 PAK và tạm tắt check PAK.")

@bot.message_handler(commands=['pakname', 'delpakname'])
def pak_name_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được cấu hình!")
    bot.reply_to(
        m,
        "ℹ️ Gửi thẳng file `.pak` (hoặc `/clearhash`) để quản lý danh sách *Tên + MD5* file PAK.",
        parse_mode="Markdown"
    )

def del_pak_name_cmd(m):
    return pak_name_cmd(m)

@bot.message_handler(commands=['addluahash'])
def add_lua_hash_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được cấu hình!")
    if not db: return bot.reply_to(m, "❌ Lỗi DB.")
    hashes = _extract_md5_tokens(m.text)
    if not hashes:
        return bot.reply_to(m, "⚠️ Dùng: `/addluahash <md5_script>`", parse_mode="Markdown")
    _sec_doc_ref().set({"valid_lua_hashes": firestore.ArrayUnion(hashes), "require_lua_hash": True}, merge=True)
    bot.reply_to(m, f"✅ Đã thêm {len(hashes)} MD5 Script Lua và BẬT check Lua MD5!", parse_mode="Markdown")

@bot.message_handler(commands=['delluahash'])
def del_lua_hash_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được cấu hình!")
    if not db: return bot.reply_to(m, "❌ Lỗi DB.")
    hashes = _extract_md5_tokens(m.text)
    if not hashes:
        return bot.reply_to(m, "⚠️ Dùng: `/delluahash <md5_script>`", parse_mode="Markdown")
    _sec_doc_ref().set({"valid_lua_hashes": firestore.ArrayRemove(hashes)}, merge=True)
    bot.reply_to(m, f"🗑 Đã xóa MD5 Script Lua: `{', '.join(hashes)}`", parse_mode="Markdown")

def _toggle_sec_flag(m, field_name, label):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được dùng lệnh này!")
    if not db: return bot.reply_to(m, "❌ Lỗi DB.")
    cfg = get_security_config()
    new_val = not bool(cfg.get(field_name))
    _sec_doc_ref().set({field_name: new_val}, merge=True)
    bot.reply_to(m, f"🛡 {label}: *{'BẬT' if new_val else 'TẮT'}*", parse_mode="Markdown")

@bot.message_handler(commands=['togglepakcheck'])
def toggle_pak_check_cmd(m):
    _toggle_sec_flag(m, "require_pak_hash", "Check MD5 PAK")

@bot.message_handler(commands=['toggleluacheck'])
def toggle_lua_check_cmd(m):
    _toggle_sec_flag(m, "require_lua_hash", "Check MD5 Script Lua")

@bot.message_handler(commands=['toggleautoban'])
def toggle_auto_ban_cmd(m):
    _toggle_sec_flag(m, "auto_ban_crack", "Auto-Ban HWID khi sai HMAC/MD5")

@bot.message_handler(commands=['toggleuacheck'])
def toggle_ua_check_cmd(m):
    _toggle_sec_flag(m, "strict_ua_check", "Check UE4 Android+iOS User-Agent (luôn chặn Python/curl UA)")

@bot.message_handler(commands=['listhash'])
def list_hash_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được xem cấu hình MD5!")
    cfg = get_security_config()
    pair_lines = []
    for pname, phs in sorted((cfg.get("valid_pak_pairs") or {}).items()):
        for ph in phs:
            pair_lines.append(f"  • `{pname}` → `{ph}`")
    pak_list = "\n".join(pair_lines) or "\n".join(f"  • `{h}`" for h in cfg["valid_hashes"]) or "  (Trống)"
    lua_list = "\n".join(f"  • `{h}`" for h in cfg["valid_lua_hashes"]) or "  (Trống)"
    msg = (
        f"🛡 *CẤU HÌNH BẢO MẬT TÊN + MD5 & UE4* 🛡\n"
        f"• Check Tên+MD5 PAK: *{'BẬT' if cfg['require_pak_hash'] else 'TẮT'}*\n"
        f"• Danh sách PAK:\n{pak_list}\n\n"
        f"• Check Tên+MD5 Lua: *{'BẬT' if cfg['require_lua_hash'] else 'TẮT'}*\n"
        f"• Danh sách MD5 Lua:\n{lua_list}\n\n"
        f"• Auto-Ban Crack (HMAC/MD5): *{'BẬT' if cfg['auto_ban_crack'] else 'TẮT'}*\n"
        f"• Check UE4 (Android+iOS): *{'BẬT' if cfg.get('strict_ua_check', True) else 'TẮT'}* _(Sai UE: Khóa Key + Chặn Thiết Bị)_"
    )
    bot.reply_to(m, msg, parse_mode="Markdown")

@bot.message_handler(commands=['listscripts'])
def list_scripts_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được xem danh sách Script!")
    meta = _get_scripts_meta()
    scripts = meta.get("scripts") or {}
    active = meta.get("active", "")
    if not scripts:
        return bot.reply_to(m, "📭 Server chưa có Script nào.\n_Gửi thẳng file `.lua` / `.luac` vào chat này để upload!_", parse_mode="Markdown")
    lines = ["📂 *DANH SÁCH SCRIPT TRÊN SERVER* 📂\n_(1 MD5 PAK dùng được cho tất cả Script)_\n"]
    for sid in sorted(scripts.keys()):
        info = scripts[sid]
        mark = "✅ *ĐANG CHỌN*" if sid == active else "▫️"
        kb = info.get("size", 0) / 1024.0
        wrap_lbl = "Custom+FakeHdr gốc" if info.get("prewrapped") else "Auto-Wrap Custom+FakeHdr"
        lines.append(f"{mark} `{sid}` ({kb:.1f} KB • {wrap_lbl})\n   MD5: `{info.get('inner_md5', '')[:12]}...`")
    lines.append("\n👉 Đổi script người dùng tải bằng: `/setscript <ten_script>`")
    bot.reply_to(m, "\n".join(lines), parse_mode="Markdown")

@bot.message_handler(commands=['setscript'])
def set_script_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được chọn Script!")
    parts = m.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return bot.reply_to(m, "⚠️ Dùng: `/setscript <ten_script>` (gõ `/listscripts` để xem tên)", parse_mode="Markdown")
    sid = _sanitize_script_id(parts[1].strip())
    meta = _get_scripts_meta()
    if sid not in (meta.get("scripts") or {}):
        return bot.reply_to(m, f"❌ Không tìm thấy script `{_safe_tg_val(sid)}`.", parse_mode="Markdown")
    meta["active"] = sid
    _save_scripts_meta(meta)
    bot.reply_to(m, f"✅ Đã chuyển Script active sang: `{sid}`!\nTất cả user có Key + HWID + PAK MD5 hợp lệ sẽ tự động tải `{sid}`.", parse_mode="Markdown")

@bot.message_handler(commands=['delscript'])
def del_script_cmd(m):
    if not check_root_admin(m.from_user.id):
        return bot.reply_to(m, "❌ Chỉ ROOT ADMIN mới được xóa Script!")
    parts = m.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return bot.reply_to(m, "⚠️ Dùng: `/delscript <ten_script>`", parse_mode="Markdown")
    target = parts[1].strip()
    if _delete_vip_script(target):
        active_id, _ = _get_active_script_info()
        bot.reply_to(m, f"🗑 Đã xóa script `{_safe_tg_val(target)}`.\nActive hiện tại: `{active_id or 'Không có'}`", parse_mode="Markdown")
    else:
        bot.reply_to(m, f"❌ Không tìm thấy script `{_safe_tg_val(target)}`.", parse_mode="Markdown")

@bot.message_handler(content_types=['document'])
def handle_security_document(m):
    if not check_root_admin(m.from_user.id):
        return
    try:
        doc_obj = m.document
        fname = (doc_obj.file_name or "").strip()
        lower_name = fname.lower()
        if not (lower_name.endswith('.pak') or lower_name.endswith('.lua') or lower_name.endswith('.luac') or lower_name.endswith('.bin')):
            return
        file_info = bot.get_file(doc_obj.file_id)
        raw_bytes = bot.download_file(file_info.file_path)
        file_md5 = hashlib.md5(raw_bytes).hexdigest()
        if lower_name.endswith('.pak') and db:
            pak_base = lower_name.replace('\\', '/').split('/')[-1]
            cur_cfg = get_security_config()
            pairs = dict(cur_cfg.get("valid_pak_pairs") or {})
            lst = list(pairs.get(pak_base) or [])
            if file_md5 not in lst:
                lst.append(file_md5)
            pairs[pak_base] = lst
            _sec_doc_ref().set({
                "valid_hashes": firestore.ArrayUnion([file_md5]),
                "valid_pak_pairs": pairs,
                "require_pak_hash": True
            }, merge=True)
            bot.reply_to(
                m,
                f"✅ Đã thêm Tên + MD5 file PAK vào whitelist!\n📦 Tên PAK: `{_safe_tg_val(fname)}`\n🧬 MD5: `{file_md5}`\n_(Bắt buộc khớp cả Tên file + MD5)_",
                parse_mode="Markdown"
            )
            return

        caption = (getattr(m, "caption", None) or "").strip()
        if caption.lower().startswith("/hash"):
            if db:
                _sec_doc_ref().set({"valid_lua_hashes": firestore.ArrayUnion([file_md5])}, merge=True)
            bot.reply_to(m, f"🧬 MD5 Script `{_safe_tg_val(fname)}`:\n`{file_md5}`", parse_mode="Markdown")
            return

        # Lưu làm Script có thể chọn trên Server (giữ nguyên Custom+FakeHdr nếu đã bọc sẵn)
        custom_name = fname
        set_active = True if "active" in caption.lower() or "use" in caption.lower() else False
        clean_cap = re.sub(r'^/(addscript|upload)\s*', '', caption, flags=re.I).strip()
        if clean_cap and not clean_cap.startswith('/'):
            toks = clean_cap.split()
            if toks and toks[0].lower() not in ("active", "use"):
                custom_name = toks[0]

        sid, info, is_now_active = _save_vip_script(custom_name, raw_bytes, set_active=set_active)
        if db:
            _sec_doc_ref().set({
                "valid_lua_hashes": firestore.ArrayUnion([info["orig_md5"], info["inner_md5"]])
            }, merge=True)
        wrap_mode = "Giữ nguyên Custom+FakeHdr gốc" if info["prewrapped"] else "Đã tự bọc Custom+FakeHdr"
        act_line = "🔥 *ĐANG ACTIVE NGAY*" if is_now_active else f"👉 Gõ `/setscript {sid}` để cho user dùng bản này."
        bot.reply_to(
            m,
            f"✅ Đã lưu Script lên Server!\n📄 ID: `{sid}`\n📦 Size: `{info['size']:,}` bytes ({wrap_mode})\n🧬 MD5 inner: `{info['inner_md5']}`\n{act_line}",
            parse_mode="Markdown"
        )
    except Exception as e:
        bot.reply_to(m, f"⚠️ Lỗi xử lý file: {e}")

# ================= STARTUP =================
def start_services():
    try:
        cmd_user = [
            BotCommand("start", "Khởi động lại Bot"),
            BotCommand("help", "Xem hướng dẫn tự reset Key"),
            BotCommand("reset", "Tự động reset Key VIP (1 lần/ngày)")
        ]
        bot.set_my_commands(cmd_user, scope=BotCommandScopeDefault())
    except Exception as e:
        print(f"Lỗi set menu mặc định: {e}", flush=True)

    try:
        if REAL_ADMIN_ID:
            setup_user_menu(REAL_ADMIN_ID)
    except: pass

    if not any(t.name == "AutoCleanThread" for t in threading.enumerate()):
        t = threading.Thread(target=auto_clean_expired_keys, name="AutoCleanThread", daemon=True)
        t.start()

start_services()

# ================= API GỬI ẢNH FEEDBACK TOP 1 =================
@server.route('/send_feedback', methods=['POST'])
def send_top1():
    base64_image = request.form.get('base64_image')
    caption = request.form.get('caption')
    vip_key = request.form.get('vip_key', '').strip()
    hwid = request.form.get('hwid', '').strip()
    game_id = request.form.get('game_id', 'luavip').strip().lower()
    pak_md5 = request.form.get('pak_md5', '').strip()
    pak_name = request.form.get('pak_name', '').strip()
    pak_hashes = request.form.get('pak_hashes', '').strip()
    ts = request.form.get('ts', '').strip()
    sig = request.form.get('sig', '').strip()

    sec_cfg = get_security_config()
    ok_ua, ua_err_resp = _check_client_ua(request, sec_cfg, "/send_feedback", vip_key, hwid, game_id)
    if not ok_ua:
        return ua_err_resp

    if not vip_key or not hwid or not ts or not sig:
        send_admin_notify(
            f"🚨 *CHẶN FEEDBACK THIẾU XÁC THỰC* 🚨\n"
            f"🔑 *Key:* `{_safe_tg_val(vip_key)}`\n"
            f"📱 *HWID:* `{_safe_tg_val(hwid)}`"
        )
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Thiếu Key, HWID hoặc chữ ký bảo mật!"}), 403

    expected_sig = _ak_hmac_hex(f"FB_REQ|{vip_key}|{hwid}|{pak_md5}|{ts}")
    if not hmac.compare_digest(sig.lower(), expected_sig):
        send_admin_notify(
            f"🚨 *GIẢ MẠO CHỮ KÝ /send_feedback* 🚨\n"
            f"🔑 *Key:* `{_safe_tg_val(vip_key)}`\n"
            f"📱 *HWID:* `{_safe_tg_val(hwid)}`"
        )
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Sai chữ ký bảo mật Feedback!"}), 403

    if not base64_image or not caption:
        return jsonify({"status": False, "msg": "Thiếu dữ liệu ảnh hoặc caption"}), 400

    clean_caption = caption.replace('\r', '')
    safe_pattern = r"^🏆 <b>PAK LUA VIP AKMODPUBG</b> 🏆\n🔥 <b>AUTO FEEDBACK GROUP VIP</b> 🔥\n⏰ <b>Thời gian: .*</b>\n👤 <b>Tên nhân vật: \*\*\*\*\*</b>\n🔑 <b>UID: .*</b>\n🔫 <b>Số Kill: \d+</b>\n🎖 <b>Rank: .*</b>\n💬 <b>MUA MOD VIP IB ADMIN @nanamod96</b>$"

    if not re.match(safe_pattern, clean_caption):
        try:
            auto_block_hwid(hwid, "Hệ Thống (Sửa Text Feedback)")
            notify_msg = (
                f"🚫 *CHẶN THIẾT BỊ SỬA TEXT FEEDBACK* 🚫\n"
                f"🔑 *Key đang dùng:* `{_safe_tg_val(vip_key)}`\n"
                f"📱 *HWID bị chặn:* `{_safe_tg_val(hwid)}` (Đã đưa vào Blacklist)\n"
                f"⚠️ *Lý do:* Cố tình sửa đoạn Text gửi ảnh Feedback.\n"
            )
            use_token = FEEDBACK_BOT_TOKEN if FEEDBACK_BOT_TOKEN else BOT_TOKEN
            requests.post(f"https://api.telegram.org/bot{use_token}/sendMessage", data={
                "chat_id": REAL_ADMIN_ID,
                "text": notify_msg,
                "parse_mode": "Markdown"
            })
        except Exception:
            pass
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Phát hiện sửa đổi dữ liệu! Thiết bị của bạn đã bị chặn."}), 403

    if not db:
        return jsonify({"status": False, "msg": "Lỗi DB"}), 500

    ok_auth, _, auth_err = verify_vip_free_access(
        vip_key, hwid, game_id, check_md5=True,
        pak_md5=pak_md5, pak_name=pak_name, pak_hashes_str=pak_hashes
    )
    if not ok_auth:
        send_admin_notify(
            f"🚫 *CHẶN /send_feedback KHÔNG HỢP LỆ* 🚫\n"
            f"🔑 *Key:* `{_safe_tg_val(vip_key)}`\n"
            f"📱 *HWID:* `{_safe_tg_val(hwid)}`\n"
            f"⚠️ *Lý do:* {_safe_tg_val(auth_err)}"
        )
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": auth_err}), 403

    current_time = time.time()
    if hwid in LAST_FEEDBACK_TIME:
        time_passed = current_time - LAST_FEEDBACK_TIME[hwid]
        if time_passed < COOLDOWN_SECONDS:
            try:
                auto_block_hwid(hwid, "Hệ Thống (Spam API Feedback)")
                notify_msg = (
                    f"🚫 *CHẶN THIẾT BỊ SPAM FEEDBACK* 🚫\n"
                    f"🔑 *Key đang dùng:* `{_safe_tg_val(vip_key)}`\n"
                    f"📱 *HWID bị chặn:* `{_safe_tg_val(hwid)}` (Đã đưa vào Blacklist)\n"
                    f"⚠️ *Lý do:* Cố tình dùng Tool Spam gửi ảnh liên tục."
                )
                use_token = FEEDBACK_BOT_TOKEN if FEEDBACK_BOT_TOKEN else BOT_TOKEN
                noti_url = f"https://api.telegram.org/bot{use_token}/sendMessage"
                requests.post(noti_url, data={
                    "chat_id": REAL_ADMIN_ID,
                    "text": notify_msg,
                    "parse_mode": "Markdown"
                })
            except Exception:
                pass
            return jsonify({"status": False, "kick": True, "err": "ERR_SPAM", "msg": "Phát hiện Spam! Thiết bị của bạn đã bị chặn."}), 429

    LAST_FEEDBACK_TIME[hwid] = current_time

    try:
        base64_image = base64_image.replace(" ", "+")
        padding_needed = len(base64_image) % 4
        if padding_needed:
            base64_image += '=' * (4 - padding_needed)

        raw_image_bytes = base64.b64decode(base64_image)

        from PIL import Image
        with Image.open(io.BytesIO(raw_image_bytes)) as img:
            width, height = img.size
            crop_height = int(height * 0.95)
            cropped_img = img.crop((0, 0, width, crop_height))
            
            output_io = io.BytesIO()
            cropped_img.save(output_io, format='JPEG', quality=85)
            final_image_bytes = output_io.getvalue()
        
    except Exception as e:
        return jsonify({"status": False, "msg": f"Lỗi xử lý ảnh: {str(e)}"}), 400

    use_token = FEEDBACK_BOT_TOKEN if FEEDBACK_BOT_TOKEN else BOT_TOKEN
    tg_data = {
        "chat_id": FEEDBACK_CHAT_ID,
        "caption": caption,
        "parse_mode": "HTML"
    }
    
    if len(final_image_bytes) > 9.5 * 1024 * 1024:
        tg_url = f"https://api.telegram.org/bot{use_token}/sendDocument"
        tg_files = {"document": ("top1_akmod_safe.jpg", final_image_bytes, "image/jpeg")}
    else:
        tg_url = f"https://api.telegram.org/bot{use_token}/sendPhoto"
        tg_files = {"photo": ("top1_akmod_safe.jpg", final_image_bytes, "image/jpeg")}
    
    try:
        r_tg = requests.post(tg_url, data=tg_data, files=tg_files)
        r_json = r_tg.json()
        
        if r_tg.status_code == 200 and r_json.get('ok'):
            ack_sig = _ak_hmac_hex(f"FB_ACK|{vip_key}|{hwid}|{ts}")
            return jsonify({"status": True, "msg": "Đã gửi vào Group VIP!", "ack_sig": ack_sig})
        else:
            err_desc = r_json.get('description', 'Unknown Error')
            return jsonify({"status": False, "msg": f"Lỗi Telegram: {err_desc}"}), 500
    except Exception as e:
        return jsonify({"status": False, "msg": f"Lỗi kết nối Telegram: {str(e)}"}), 500

# ===============================================================
# HỆ THỐNG RADAR TOÀN CẦU (ĐỒNG BỘ NGƯỜI CHƠI TRONG TRẬN)
# ===============================================================
MATCH_SESSIONS = {}

@server.route('/match_radar', methods=['POST'])
def match_radar():
    match_id = request.form.get('match_id', '').strip()
    uid = request.form.get('uid', '').strip()
    status = request.form.get('status', 'alive').strip()
    vip_key = request.form.get('vip_key', '').strip()
    hwid = request.form.get('hwid', '').strip()
    game_id = request.form.get('game_id', 'luavip').strip().lower()
    pak_md5 = request.form.get('pak_md5', '').strip()
    pak_name = request.form.get('pak_name', '').strip()
    pak_hashes = request.form.get('pak_hashes', '').strip()
    ts = request.form.get('ts', '').strip()
    sig = request.form.get('sig', '').strip()

    sec_cfg = get_security_config()
    ok_ua, ua_err_resp = _check_client_ua(request, sec_cfg, "/match_radar", vip_key, hwid, game_id)
    if not ok_ua:
        return ua_err_resp

    if not vip_key or not hwid or not ts or not sig:
        send_admin_notify(
            f"🚨 *CHẶN /match_radar THIẾU KEY/HWID/SIG* 🚨\n"
            f"🔑 *Key:* `{_safe_tg_val(vip_key)}`\n"
            f"📱 *HWID:* `{_safe_tg_val(hwid)}`"
        )
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Thiếu Key, HWID hoặc chữ ký Radar!"}), 403

    expected_sig = _ak_hmac_hex(f"RADAR_REQ|{vip_key}|{hwid}|{match_id}|{uid}|{pak_md5}|{ts}")
    if not hmac.compare_digest(sig.lower(), expected_sig):
        send_admin_notify(
            f"🚨 *GIẢ MẠO CHỮ KÝ /match_radar* 🚨\n"
            f"🔑 *Key:* `{_safe_tg_val(vip_key)}`\n"
            f"📱 *HWID:* `{_safe_tg_val(hwid)}`"
        )
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": "Sai chữ ký bảo mật Radar!"}), 403

    ok_auth, _, auth_err = verify_vip_free_access(
        vip_key, hwid, game_id, check_md5=True,
        pak_md5=pak_md5, pak_name=pak_name, pak_hashes_str=pak_hashes
    )
    if not ok_auth:
        send_admin_notify(
            f"🚫 *CHẶN /match_radar TRÁI PHÉP* 🚫\n"
            f"🔑 *Key:* `{_safe_tg_val(vip_key)}`\n"
            f"📱 *HWID:* `{_safe_tg_val(hwid)}`\n"
            f"⚠️ *Lý do:* {_safe_tg_val(auth_err)}"
        )
        return jsonify({"status": False, "kick": True, "err": "ERR_AUTH", "msg": auth_err}), 403

    ack_sig = _ak_hmac_hex(f"RADAR_ACK|{match_id}|{uid}|{vip_key}|{hwid}|{ts}")

    if not match_id or not uid or match_id == "LOBBY":
        return jsonify({"status": False, "ack_sig": ack_sig})

    now = time.time()

    if match_id not in MATCH_SESSIONS:
        MATCH_SESSIONS[match_id] = {}

    if status == "left":
        MATCH_SESSIONS[match_id].pop(uid, None)
    elif uid not in MATCH_SESSIONS[match_id]:
        MATCH_SESSIONS[match_id][uid] = {"status": status, "last_ping": now, "notified_death": False}
    else:
        MATCH_SESSIONS[match_id][uid]["last_ping"] = now
        if status == "dead" and MATCH_SESSIONS[match_id][uid]["status"] == "alive":
            MATCH_SESSIONS[match_id][uid]["status"] = "dead"
            MATCH_SESSIONS[match_id][uid]["notified_death"] = False

    alive_count = 0
    new_deaths = 0
    uids_to_remove = []
    mod_uids_list = []

    for p_uid, p_data in MATCH_SESSIONS[match_id].items():
        if now - p_data["last_ping"] > 120:
            uids_to_remove.append(p_uid)
        else:
            mod_uids_list.append(str(p_uid))
            if p_data["status"] == "alive":
                alive_count += 1
            elif p_data["status"] == "dead" and not p_data["notified_death"]:
                new_deaths += 1
                p_data["notified_death"] = True

    for p_uid in uids_to_remove:
        del MATCH_SESSIONS[match_id][p_uid]
        
    if not MATCH_SESSIONS[match_id]:
        del MATCH_SESSIONS[match_id]
        
    mod_uids_string = ",".join(mod_uids_list)

    return jsonify({
        "status": True,
        "alive_count": alive_count,
        "new_deaths": new_deaths,
        "mod_uids": mod_uids_string,
        "ack_sig": ack_sig
    })

# ===============================================================
# HỆ THỐNG VƯỢT LINK4M NHẬN KEY TRÊN WEB (1 NGÀY / 1 MÁY)
# ===============================================================

# 1. ROUTE MỞ TRÌNH DUYỆT NGOÀI TỪ GAME -> CHUYỂN HƯỚNG SANG LINK4M
@server.route('/go_getkey', methods=['GET'])
def browser_go_getkey():
    if not db:
        return "<h3>❌ Lỗi kết nối Database!</h3>", 500

    hwid = request.args.get('hwid', '').strip()
    game_id = request.args.get('game_id', 'luapak').strip().lower()

    if not hwid:
        return "<h2 style='color:red;text-align:center;margin-top:50px;'>❌ Không nhận được mã thiết bị (HWID)!</h2>", 400

    # Kiểm tra Blacklist
    try:
        if db.collection('blocked_models').document(hwid).get().exists:
            return "<h2 style='color:red;text-align:center;margin-top:50px;'>🚫 Thiết bị của bạn đã bị Admin chặn!</h2>", 403
    except Exception:
        pass

    now = get_vn_now()
    today_str = now.strftime("%Y-%m-%d")

    limit_ref = db.collection('daily_getkey').document(hwid)
    limit_doc = limit_ref.get()

    if limit_doc.exists:
        data = limit_doc.to_dict()
        # Nếu hôm nay máy này đã vượt link xong rồi -> Chuyển thẳng tới trang hiển thị lại Key đó luôn
        if data.get('date') == today_str and data.get('claimed') is True and data.get('token'):
            return redirect(f"/claim_key/{data.get('token')}")

        # Nếu hôm nay đã tạo link rút gọn mà chưa vượt xong -> Chuyển hướng thẳng sang link Link4m đó
        if data.get('date') == today_str and data.get('claimed') is False and data.get('short_url'):
            return redirect(data.get('short_url'))

    # Tạo token mới và rút gọn qua Link4m
    secret_token = str(uuid.uuid4())
    clean_url = SERVER_URL.strip().rstrip('/')
    destination_url = f"{clean_url}/claim_key/{secret_token}"

    short_url = shorten_link4m(destination_url)
    if not short_url:
        return "<h2 style='color:red;text-align:center;margin-top:50px;'>❌ Lỗi kết nối API Link4m, vui lòng tải lại trang!</h2>", 500

    db.collection('link_sessions').document(secret_token).set({
        "hwid": hwid,
        "game_id": game_id,
        "date": today_str,
        "used": False,
        "created_at": firestore.SERVER_TIMESTAMP
    })

    limit_ref.set({
        "hwid": hwid,
        "date": today_str,
        "claimed": False,
        "short_url": short_url,
        "token": secret_token,
        "updated_at": firestore.SERVER_TIMESTAMP
    })

    return redirect(short_url)


# 2. TRANG WEB ĐÍCH CẤP KEY SAU KHI VƯỢT LINK4M XONG
@server.route('/claim_key/<token>', methods=['GET'])
def web_claim_key(token):
    if not db:
        return "<h3>❌ Lỗi kết nối cơ sở dữ liệu!</h3>", 500

    session_ref = db.collection('link_sessions').document(token)
    session_doc = session_ref.get()

    if not session_doc.exists:
        return "<h2 style='color:#ff4d4d;text-align:center;margin-top:50px;font-family:sans-serif;'>❌ Link không hợp lệ hoặc đã hết hạn!</h2>", 404

    s_data = session_doc.to_dict()
    hwid = s_data.get('hwid', '')
    game_id = s_data.get('game_id', 'luapak').lower()
    now = get_vn_now()
    today_str = now.strftime("%Y-%m-%d")

    if not s_data.get('used'):
        limit_ref = db.collection('daily_getkey').document(hwid)
        limit_doc = limit_ref.get()
        
        if limit_doc.exists:
            l_data = limit_doc.to_dict()
            if l_data.get('date') == today_str and l_data.get('claimed') is True:
                final_key = l_data.get('key', 'Không rõ')
            else:
                final_key = None
        else:
            final_key = None

        if not final_key:
            final_key = f"{game_id.upper()}-FREE1D-{str(uuid.uuid4())[:6].upper()}"
            key_data = {
                "type": "vip",
                "game_id": game_id,
                "hwid": hwid,
                "expiry": None,
                "duration": "1d",
                "duration_label": "1 Ngày",
                "info": f"Link4m ({hwid})",
                "is_locked": False,
                "created_at": firestore.SERVER_TIMESTAMP,
                "creator": "Link4m Auto",
                "creator_id": "SYSTEM_LINK4M"
            }
            db.collection('keys').document(final_key).set(key_data)

            limit_ref.set({
                "hwid": hwid,
                "key": final_key,
                "date": today_str,
                "claimed": True,
                "updated_at": firestore.SERVER_TIMESTAMP
            }, merge=True)

            session_ref.update({"used": True, "generated_key": final_key})

            send_admin_notify(
                f"🔗 *USER VƯỢT LINK KEY*\n"
                f"🎮 *Tool:* `{game_id.upper()}`\n"
                f"🔑 *Key:* `{final_key}`\n"
                f"📱 *HWID:* `{hwid}`\n"
                f"🕒 *Lúc:* `{now.strftime('%H:%M:%S %d/%m/%y')}`"
            )
    else:
        final_key = s_data.get('generated_key', 'Không rõ')

    return f"""
    <!DOCTYPE html>
    <html lang="vi">
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Nhận Key VIP 1 Ngày - AKMODPUBG</title>
        <style>
            body {{ background: #0f0f12; color: #fff; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; text-align: center; padding: 30px 15px; margin: 0; }}
            .card {{ max-width: 460px; margin: auto; background: #1a1a22; padding: 25px 20px; border-radius: 14px; border: 1px solid #2ecc71; box-shadow: 0 8px 25px rgba(0,0,0,0.6); }}
            h2 {{ color: #2ecc71; margin-top: 0; font-size: 22px; }}
            .info {{ color: #bbb; font-size: 14px; margin-bottom: 15px; }}
            .key-box {{ width: 92%; padding: 13px; font-size: 18px; font-weight: bold; text-align: center; background: #08080a; color: #00ff7f; border: 1px dashed #2ecc71; border-radius: 8px; margin-bottom: 18px; outline: none; }}
            .btn-group {{ display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; }}
            .btn {{ border: none; padding: 13px 18px; font-size: 15px; border-radius: 8px; cursor: pointer; font-weight: bold; text-decoration: none; color: #fff; transition: 0.2s; }}
            .btn-copy {{ background: #27ae60; }}
            .btn-download {{ background: #2980b9; }}
            .path-box {{ text-align: left; background: #121217; padding: 12px; border-radius: 8px; font-size: 12px; color: #aaa; margin-top: 20px; word-break: break-all; border: 1px solid #2a2a35; }}
            .path-box b {{ color: #f39c12; }}
        </style>
    </head>
    <body>
        <div class="card">
            <h2>🎉 VƯỢT LINK THÀNH CÔNG!</h2>
            <div class="info">
                Thiết bị: <b style="color:#fff;">{hwid}</b><br>
                Thời hạn: <b style="color:#f1c40f;">24 Giờ (1 Máy)</b>
            </div>
            
            <input type="text" value="{final_key}" id="keyInput" class="key-box" readonly>
            
            <div class="btn-group">
                <button onclick="copyKey()" class="btn btn-copy">📋 Sao Chép Key</button>
                <a href="data:text/plain;charset=utf-8,{final_key}" download="AKMOD_VIP_KEY.txt" class="btn btn-download">⬇️ Tải AKMOD_VIP_KEY.txt</a>
            </div>

            <div class="path-box">
                📱 <b>Đường dẫn dán file Android:</b><br>
                <code>/storage/emulated/0/Android/data/com.vng.pubgmobile/files/UE4Game/ShadowTrackerExtra/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt</code><br><br>
                🍏 <b>Đường dẫn dán file iOS:</b><br>
                <code>/Documents/ShadowTrackerExtra/Saved/Paks/AKMOD_VIP_KEY.txt</code>
            </div>
        </div>

        <script>
            function copyKey() {{
                var copyText = document.getElementById("keyInput");
                copyText.select();
                copyText.setSelectionRange(0, 99999);
                navigator.clipboard.writeText(copyText.value);
                alert("✅ Đã sao chép Key: " + copyText.value);
            }}
        </script>
    </body>
    </html>
    """

if __name__ == "__main__":
    port = int(os.environ.get('PORT', 5000))
    server.run(host="0.0.0.0", port=port)
