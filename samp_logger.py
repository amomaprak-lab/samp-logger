#!/usr/bin/env python3
"""
SA-MP -> Discord: пересылает логи сервера (по FTP) в Discord-вебхук.

Только чтение: скрипт ничего не отправляет на игровой сервер.
Сторонних библиотек не нужно, достаточно Python 3.8+.

Настройки задаются переменными окружения (удобно для хостинга)
или прямо в блоке НАСТРОЙКИ ниже.
"""
import os
import re
import sys
import json
import time
import ftplib
import hashlib
import urllib.request
import urllib.error


def cfg(name, default):
    value = os.environ.get(name, "").strip()
    return value if value else default  # пустое значение = берём по умолчанию


# ===================== НАСТРОЙКИ =====================
FTP_HOST = cfg("FTP_HOST", "5.182.4.101")
FTP_PORT = int(cfg("FTP_PORT", "21"))
FTP_USER = cfg("FTP_USER", "gs370432")
FTP_PASS = cfg("FTP_PASS", "QwNDy2frTVxi")
FTP_TLS = cfg("FTP_TLS", "0") == "1"          # 1 = FTPS, если хостинг поддерживает
WEBHOOK = cfg("WEBHOOK", "https://discord.com/api/webhooks/1579175601263218849/XcLm9ouQpQPq3VHGMLgVxUcbhg3Gu367-sxN-GrOFM_I2K8MkfqF0aNoRwXrq16G-G-j")

LOG_PATH = cfg("LOG_PATH", "server_log.txt")  # основной лог сервера
BAN_PATH = cfg("BAN_PATH", "samp.ban")        # файл банов (пусто = не следить)
EXTRA_FILES = [p.strip() for p in cfg("EXTRA_FILES", "").split(",") if p.strip()]
ENCODING = cfg("ENCODING", "cp1251")          # кодировка логов SA-MP

POLL_EVERY = int(cfg("POLL_EVERY", "15"))     # секунд между проверками
RUN_ONCE = cfg("RUN_ONCE", "0") == "1"        # 1 = один проход и выход (для GitHub Actions)
FLOOD_LIMIT = int(cfg("FLOOD_LIMIT", "3"))    # попыток с одного IP = флуд
FLOOD_COOLDOWN = int(cfg("FLOOD_COOLDOWN", "300"))
SHOW_OTHER = cfg("SHOW_OTHER", "1") == "1"    # показывать прочие строки лога
MAX_LINES = int(cfg("MAX_LINES", "60"))       # максимум строк за один опрос
MAX_READ = 512 * 1024                         # максимум байт за один опрос

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
# =====================================================

RE_TIME = re.compile(r"^\[(\d\d:\d\d:\d\d)\]\s*(.*)$")
RE_JOIN = re.compile(r"\[join\]\s*(.+?) has joined the server \((\d+):([\d.]+)\)")
RE_PART = re.compile(r"\[part\]\s*(.+?) has left the server \((\d+):(\d+)\)")
RE_CHAT = re.compile(r"\[chat\]\s*(.+?):\s*(.*)")
RE_INCOMING = re.compile(r"\[connection\] incoming connection: ([\d.]+):\d+")
RE_RCON_TRY = re.compile(r"([\d.]+) пытался войти в RCON")
RE_RCON_FAIL = re.compile(r"RCON \(In-Game\): Player #(\d+) \((.+?)\) failed login")
RE_RCON_OK = re.compile(r"RCON \(In-Game\): Player #(\d+) \((.+?)\) has logged in")
RE_RCON_CMD = re.compile(r"RCON \(In-Game\): Player \[(.+?)\] sent command: (.*)")
RE_BAD_RCON = re.compile(r"BAD RCON ATTEMPT BY: ([\d.]+)", re.I)
RE_BAN = re.compile(r"^([\d.*]+)\s+\[([^\]]+)\]\s+(\S+)\s*(.*)$")
# пароли и rcon login в тексте логов закрываем звёздочками
RE_SECRET = re.compile(r"((?:парол[ьяюе]|password|rcon\s+login)\s*[:=]?\s*)\S+", re.I)

PART_REASONS = {"0": "вылет / потеря связи", "1": "вышел сам", "2": "кикнут или забанен"}
_last_flood = {}


# ---------- вспомогательное ----------
def mask(s):
    return RE_SECRET.sub(r"\1***", s)


def esc(s):
    """Экранирует markdown Discord в тексте игроков."""
    return re.sub(r"([\\*_`~|>])", r"\\\1", str(s))


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print("Не удалось сохранить state:", e)


# ---------- Discord ----------
def post(payload):
    data = json.dumps(payload).encode("utf-8")
    for _ in range(4):
        req = urllib.request.Request(WEBHOOK, data=data, headers={
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (samp-logger, 1.0)",  # без него Discord может отдать 403
        })
        try:
            urllib.request.urlopen(req, timeout=15).close()
            return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(json.loads(e.read().decode("utf-8")).get("retry_after", 2))
                except Exception:
                    wait = 2.0
                time.sleep(wait + 0.5)
                continue
            print("Discord вернул ошибку:", e.code)
            return False
        except Exception as e:
            print("Ошибка отправки в Discord:", e)
            time.sleep(2)
    return False


def send_lines(lines):
    ok = True
    chunk = ""
    for line in lines:
        line = line[:1500]
        if chunk and len(chunk) + len(line) + 1 > 1900:
            ok = post({"content": chunk, "allowed_mentions": {"parse": []}}) and ok
            time.sleep(0.5)
            chunk = ""
        chunk += ("\n" if chunk else "") + line
    if chunk:
        ok = post({"content": chunk, "allowed_mentions": {"parse": []}}) and ok
    return ok


def send_embed(title, desc, color):
    return post({
        "embeds": [{"title": title, "description": desc[:3500], "color": color}],
        "allowed_mentions": {"parse": []},
    })


# ---------- FTP ----------
_ftp = None


def ftp_close():
    global _ftp
    if _ftp is not None:
        try:
            _ftp.close()
        except Exception:
            pass
    _ftp = None


def ftp_get():
    global _ftp
    if _ftp is None:
        f = ftplib.FTP_TLS() if FTP_TLS else ftplib.FTP()
        try:
            f.connect(FTP_HOST, FTP_PORT, timeout=20)
            f.login(FTP_USER, FTP_PASS)
            if FTP_TLS:
                f.prot_p()
            f.set_pasv(True)
            f.voidcmd("TYPE I")
        except Exception:
            try:
                f.close()
            except Exception:
                pass
            raise
        _ftp = f
    return _ftp


def file_size(path):
    try:
        return ftp_get().size(path)
    except ftplib.error_perm:
        return None  # файла нет


def read_range(path, offset, max_bytes):
    """Читает до max_bytes байт файла, начиная с offset."""
    f = ftp_get()
    conn = f.transfercmd("RETR " + path, rest=offset if offset else None)
    data = b""
    try:
        while len(data) < max_bytes:
            chunk = conn.recv(min(8192, max_bytes - len(data)))
            if not chunk:
                break
            data += chunk
    finally:
        conn.close()
    try:
        f.voidresp()
    except (ftplib.error_temp, ftplib.error_perm):
        pass  # сервер сообщил об обрыве передачи: это нормально
    except ftplib.all_errors:
        ftp_close()
    return data


def first_line_sig(path):
    """Отпечаток первой строки файла: так видно, что лог перезаписан после рестарта."""
    head = read_range(path, 0, 256)
    nl = head.find(b"\n")
    if nl == -1:
        return None
    return hashlib.md5(head[:nl]).hexdigest()


def poll_file(key, path, state):
    """Возвращает (новые строки, новая позиция или None, если читать нечего)."""
    st = state.setdefault(key, {})
    size = file_size(path)
    if size is None:
        return [], None
    if "offset" not in st:  # первый запуск: старое не шлём, стартуем с конца
        st["offset"] = size
        st["sig"] = first_line_sig(path) if size else None
        return [], None
    offset = st["offset"]
    if size == offset:
        return [], None
    sig = first_line_sig(path) if size else None
    if size < offset or (sig and st.get("sig") and sig != st["sig"]):
        offset = 0  # файл перезаписан
        st["offset"] = 0
    if sig:
        st["sig"] = sig
    data = read_range(path, offset, MAX_READ)
    if not data:
        return [], None
    end = data.rfind(b"\n")
    if end == -1:
        if len(data) < MAX_READ:
            return [], None  # строка ещё дописывается
        end = len(data) - 1
    complete = data[:end + 1]
    lines = complete.decode(ENCODING, errors="replace").splitlines()
    lines = [l.strip() for l in lines if l.strip()]
    return lines, offset + len(complete)


# ---------- обработка строк ----------
def process_log(lines):
    out, alerts, attempts = [], [], {}
    for raw in lines:
        raw = mask(raw)
        m = RE_TIME.match(raw)
        t, body = (m.group(1), m.group(2)) if m else ("", raw)
        stamp = "`%s` " % t if t else ""

        if "requests connection cookie" in body:
            continue

        m = RE_INCOMING.search(body)
        if m:
            attempts[m.group(1)] = attempts.get(m.group(1), 0) + 1
            continue

        m = RE_JOIN.search(body)
        if m:
            out.append("%s🟢 **%s** зашёл на сервер (ID %s, IP `%s`)"
                       % (stamp, esc(m.group(1)), m.group(2), m.group(3)))
            continue

        m = RE_PART.search(body)
        if m:
            code = m.group(3)
            reason = PART_REASONS.get(code, "причина " + code)
            icon = "👢" if code == "2" else "🔴"
            out.append("%s%s **%s** вышел с сервера (%s)" % (stamp, icon, esc(m.group(1)), reason))
            continue

        m = RE_CHAT.search(body)
        if m:
            out.append("%s💬 **%s**: %s" % (stamp, esc(m.group(1)), esc(m.group(2))))
            continue

        m = RE_RCON_TRY.search(body)
        if m:
            out.append("%s🚨 Попытка входа в RCON с IP `%s`" % (stamp, m.group(1)))
            continue

        m = RE_RCON_FAIL.search(body)
        if m:
            out.append("%s🚨 Неудачный вход в RCON: **%s** (ID %s)" % (stamp, esc(m.group(2)), m.group(1)))
            continue

        m = RE_RCON_OK.search(body)
        if m:
            out.append("%s🔑 **%s** (ID %s) вошёл в RCON" % (stamp, esc(m.group(2)), m.group(1)))
            continue

        m = RE_RCON_CMD.search(body)
        if m:
            out.append("%s⌨️ **%s** выполнил RCON-команду: `%s`"
                       % (stamp, esc(m.group(1)), m.group(2).replace("`", "'")))
            continue

        m = RE_BAD_RCON.search(body)
        if m:
            out.append("%s🚨 Неверный RCON-пароль, IP `%s`" % (stamp, m.group(1)))
            continue

        if SHOW_OTHER:
            out.append("%sℹ️ %s" % (stamp, esc(body)))

    if len(out) > MAX_LINES:
        skipped = len(out) - MAX_LINES
        out = out[:MAX_LINES] + ["… ещё %d строк пропущено" % skipped]

    now = time.time()
    for ip, n in attempts.items():
        if n >= FLOOD_LIMIT and now - _last_flood.get(ip, 0) > FLOOD_COOLDOWN:
            _last_flood[ip] = now
            alerts.append((
                "⚠️ Подозрение на флуд",
                "С IP `%s` за последние секунды было **%d** попыток подключения.\n"
                "Если это не игрок, заблокируй IP на хостинге." % (ip, n),
                0xF39C12))
    return out, alerts


def process_bans(lines):
    alerts = []
    for raw in lines:
        m = RE_BAN.match(raw)
        if m:
            ip, when, name, reason = m.groups()
            desc = "Ник: **%s**\nIP: `%s`\nВремя: %s" % (esc(name), ip, when)
            if reason.strip():
                desc += "\nПричина: " + esc(reason.strip())
        else:
            desc = esc(raw)
        alerts.append(("⛔ Новый бан", desc, 0xE74C3C))
    return [], alerts


def make_extra(path):
    label = os.path.basename(path)

    def proc(lines):
        out = ["📄 `%s`: %s" % (label, esc(mask(l))) for l in lines]
        if len(out) > MAX_LINES:
            skipped = len(out) - MAX_LINES
            out = out[:MAX_LINES] + ["… ещё %d строк пропущено" % skipped]
        return out, []
    return proc


# ---------- основной цикл ----------
def run_job(key, path, proc, state):
    lines, new_off = poll_file(key, path, state)
    if new_off is None:
        save_state(state)
        return
    texts, alerts = proc(lines)
    ok = send_lines(texts)
    for title, desc, color in alerts[:10]:
        ok = send_embed(title, desc, color) and ok
        time.sleep(0.4)
    if len(alerts) > 10:
        ok = send_lines(["… и ещё %d уведомлений" % (len(alerts) - 10)]) and ok
    if ok:
        state[key]["offset"] = new_off  # двигаем позицию, только если всё доставлено
    save_state(state)


def build_jobs():
    jobs = [("log", LOG_PATH, process_log)]
    if BAN_PATH:
        jobs.append(("ban", BAN_PATH, process_bans))
    for i, p in enumerate(EXTRA_FILES):
        jobs.append(("extra%d" % i, p, make_extra(p)))
    return jobs


def check_config():
    if "ID/TOKEN" in WEBHOOK or "ВАШ_" in FTP_USER or "ВАШ_" in FTP_PASS:
        print("Заполни настройки: WEBHOOK, FTP_USER, FTP_PASS (в файле или переменных окружения).")
        sys.exit(1)


def main_once():
    """Один проход: для запуска по расписанию (GitHub Actions). Позиция хранится в state.json."""
    first = not os.path.exists(STATE_FILE)
    state = load_state()
    _last_flood.update(state.get("_flood", {}))
    jobs = build_jobs()
    if first:
        send_embed("✅ Логгер запущен",
                   "Режим по расписанию: логи приходят пачками с задержкой в несколько минут.", 0x2ECC71)
    try:
        for key, path, proc in jobs:
            run_job(key, path, proc, state)
        if state.get("_fails", 0) >= 3:
            send_embed("✅ Связь с FTP восстановлена", "Логи снова приходят.", 0x2ECC71)
        state["_fails"] = 0
    except Exception as e:
        n = state.get("_fails", 0) + 1
        state["_fails"] = n
        ftp_close()
        print("Ошибка (%d подряд): %s" % (n, e))
        if n == 3:
            send_embed("⚠️ Нет связи с FTP",
                       "Не удаётся подключиться к `%s`.\nПоследняя ошибка: %s" % (FTP_HOST, e),
                       0xF39C12)
    now = time.time()
    state["_flood"] = {ip: t for ip, t in _last_flood.items() if now - t < FLOOD_COOLDOWN * 2}
    save_state(state)
    ftp_close()


def main():
    check_config()
    if RUN_ONCE:
        main_once()
        return

    state = load_state()
    jobs = build_jobs()
    print("Старт. Слежу за:", ", ".join(p for _, p, _ in jobs))
    send_embed("✅ Логгер запущен", "Слежу за: " + ", ".join("`%s`" % p for _, p, _ in jobs), 0x2ECC71)

    fails = 0
    down = False
    while True:
        try:
            for key, path, proc in jobs:
                run_job(key, path, proc, state)
            if down:
                send_embed("✅ Связь с FTP восстановлена", "Логи снова приходят.", 0x2ECC71)
                down = False
            fails = 0
            delay = POLL_EVERY
        except Exception as e:
            fails += 1
            ftp_close()
            print("Ошибка (%d подряд): %s" % (fails, e))
            if fails == 3 and not down:
                down = True
                send_embed("⚠️ Нет связи с FTP",
                           "Не удаётся подключиться к `%s`.\nПоследняя ошибка: %s" % (FTP_HOST, e),
                           0xF39C12)
            delay = min(300, POLL_EVERY * (2 ** min(fails, 5)))
        time.sleep(delay)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Остановлено.")