#!/usr/bin/env python3
"""
TDL WordPress Publisher v6 — thay n8n bằng GitHub Actions.

Nguyên tắc chống quá tải API:
- MỘT tiến trình duy nhất, đăng TUẦN TỰ từng bài, giãn cách DELAY_SECONDS giữa
  hai lần gọi AI. Không còn 24 nhánh cùng đọc bảng API và cùng chọn một key.
- Quota key được ghi lại NGAY sau mỗi lần gọi AI (trước bài tiếp theo),
  nên số "Đã dùng hôm nay" luôn đúng, key được chia đều.
- Khóa dòng (claim) trước khi viết: ghi trạng thái DANG_XU_LY + thời gian.
  Chạy chồng nhau không đăng trùng; claim quá 2 giờ tự được mở lại.
- Kiểm tra slug trên WordPress trước khi đăng: đã có bài thì chỉ ghi link,
  không tạo bài trùng khi retry.
- Lỗi 429/quota: bỏ cả nhóm key đó trong lượt này, chờ rồi chuyển nhà
  cung cấp khác; tối đa 3 key cho một bài.

Dữ liệu vẫn nằm trên Google Sheet cũ (Cấu_hình, API_Keys, Prompt,
Website_01..24) — không phải nhập lại. Xem HUONG-DAN.md.
"""
import argparse
import base64
import html as html_lib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

VN = timezone(timedelta(hours=7))
ENDPOINTS = {
    "Gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "Groq": "https://api.groq.com/openai/v1/chat/completions",
    "OpenRouter": "https://openrouter.ai/api/v1/chat/completions",
    "DeepSeek": "https://api.deepseek.com/chat/completions",
}
DEFAULT_MODELS = {
    "Gemini": "gemini-3.5-flash-lite",
    "Groq": "qwen/qwen3.8-27b",
    "OpenRouter": "",
    "DeepSeek": "deepseek-flash",
}
HOTLINE = "0986.474.671"
# Cột trong tab Website_XX (1-based): Kiến thức A-F, Tin tức H-M
COLS = {
    "Kiến thức": {"title": 1, "video": 2, "image": 3, "status": 4, "link": 5, "time": 6},
    "Tin tức": {"title": 8, "video": 9, "image": 10, "status": 11, "link": 12, "time": 13},
}
CLAIM_STALE_MINUTES = 120
FORCE_RETRY = False


class AiUnavailable(RuntimeError):
    pass


class SiteNetworkError(RuntimeError):
    pass


def is_network_error(e):
    t = str(e).lower()
    return any(s in t for s in ("network is unreachable", "name or service not known", "temporary failure in name resolution", "connection refused", "connection reset", "timed out", "timeout", "urlopen error", "errno 101", "errno 110", "errno 111", "eof occurred"))


def retry_after_minutes(e, default=15):
    t = str(e).lower()
    m = re.search(r"try again in (?:(\d+)m)?([0-9.]+)s", t)
    if m:
        return max(1, int((int(m.group(1) or 0) * 60 + float(m.group(2)) + 59) // 60))
    m = re.search(r"retry in ([0-9.]+)s", t)
    if m:
        return max(1, int((float(m.group(1)) + 59) // 60))
    return default


def now_vn():
    return datetime.now(VN)


def slugify(text):
    text = unicodedata.normalize("NFD", str(text)).replace("đ", "d").replace("Đ", "D")
    text = "".join(c for c in text if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:180]


def parse_time(s):
    for fmt in ("%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s).strip()[:16], fmt).replace(tzinfo=VN)
        except (ValueError, TypeError):
            continue
    return None


def is_pending(status):
    """Trống = chờ. LOI(...) quá 1 giờ = thử lại. Claim quá 2 giờ = mở lại."""
    s = str(status or "").strip()
    if not s:
        return True
    if s.startswith("LOI"):
        if FORCE_RETRY:
            return True
        m = re.search(r"\((\d+)\)", s)
        if m and int(m.group(1)) >= 3:
            return False  # lỗi 3 lần: để người kiểm tra, không đốt API
        t = parse_time(s.split(" ", 1)[1] if " " in s else "")
        return t is None or now_vn() - t > timedelta(hours=1)
    if s.startswith("DANG_XU_LY"):
        t = parse_time(s.split(" ", 1)[1] if " " in s else "")
        return t is None or now_vn() - t > timedelta(minutes=CLAIM_STALE_MINUTES)
    return False


def error_count(status):
    m = re.search(r"LOI\((\d+)\)", str(status or ""))
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- Google Sheet
class Sheet:
    def __init__(self, sheet_id, service_account_json):
        import gspread
        from google.oauth2.service_account import Credentials

        creds = Credentials.from_service_account_info(
            json.loads(service_account_json),
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
        )
        self.book = gspread.authorize(creds).open_by_key(sheet_id)
        self._cache = {}
        self._ws = {}

    def worksheet(self, tab):
        if tab not in self._ws:
            self._ws[tab] = self.book.worksheet(tab)
        return self._ws[tab]

    def prefetch(self, tabs):
        """Đọc nhiều tab trong MỘT request, tránh quota đọc/phút của Sheets API."""
        todo = [t for t in tabs if t not in self._cache]
        if not todo:
            return
        ranges = [f"'{t}'" for t in todo]
        resp = self.book.values_batch_get(ranges)
        for tab, vr in zip(todo, resp.get("valueRanges", [])):
            self._cache[tab] = vr.get("values", [])

    def rows(self, tab):
        if tab not in self._cache:
            self._cache[tab] = self.worksheet(tab).get_all_values()
        return self._cache[tab]

    def dicts(self, tab):
        values = self.rows(tab)
        if not values:
            return []
        header = [h.strip() for h in values[0]]
        out = []
        for i, row in enumerate(values[1:], start=2):
            row = row + [""] * (len(header) - len(row))
            d = dict(zip(header, row))
            d["_row"] = i
            out.append(d)
        return out

    def set_cell(self, tab, row, col, value):
        self.worksheet(tab).update_cell(row, col, value)
        if tab in self._cache and row - 1 < len(self._cache[tab]):
            r = self._cache[tab][row - 1]
            while len(r) < col:
                r.append("")
            r[col - 1] = value

    def set_cells(self, tab, row, col_values):
        """col_values: {col: value} — ghi một lần theo dải liên tục nếu có thể."""
        for col, value in col_values.items():
            self.set_cell(tab, row, col, value)

    def append_log(self, values):
        try:
            ws = self.worksheet("LOG_DANG")
        except Exception:
            ws = self.book.add_worksheet("LOG_DANG", rows=1000, cols=8)
            ws.append_row(["Thời gian", "Website", "Loại", "Tiêu đề", "Kết quả", "Link / Lỗi", "Key", "Model"])
        ws.append_row(values)


# ------------------------------------------------------------------- AI + WP
def http_json(url, payload=None, headers=None, timeout=180):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    # Tránh Cloudflare chặn IP datacenter (403 error 1010 ở Groq)
    req.add_header("User-Agent", "Mozilla/5.0 (compatible; TDL-WordPress-Publisher/1.0)")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode() or "{}")
            return resp.status, data if isinstance(data, (dict, list)) else {"data": data}
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="ignore")
        try:
            data = json.loads(body or "{}")
            return e.code, data if isinstance(data, dict) else {"error": data}
        except json.JSONDecodeError:
            return e.code, {"error": body[:500]}


def choose_key(keys, excluded_rows, excluded_groups):
    # Pool xoay vòng: mọi key Hoạt động đều vào pool, không phụ thuộc cột Dùng cho trống hay đã gán.
    keys = list(keys)
      
    usable = []
    for k in keys:
        provider = str(k.get("Nhà cung cấp") or "").strip()
        if provider not in ENDPOINTS:
            continue
        if str(k.get("Trạng thái") or "").strip() not in ("Hoạt động", "Hết quota"):  # hết quota chỉ nghỉ tới Nghỉ đến, sau đó tự quay lại pool xoay hết mọi key:
            continue
        if not str(k.get("API Key") or "").strip():
            continue
        used = float(k.get("Đã dùng hôm nay") or 0)
        limit = float(k.get("Giới hạn (request/ngày)") or 0)
        if limit and used >= limit:
            continue
        pool = ""  # không lọc theo Dùng cho
        if pool and pool not in ("Viết bài", "Chung"):
            continue  # key dành riêng cho sinh tiêu đề thì không dùng viết bài
        rest_until = parse_time(k.get("Nghỉ đến"))
        if rest_until and rest_until > now_vn():
            continue  # nhóm key đang nghỉ sau lỗi 429
        model0 = str(k.get("Model") or "").strip() or ("gemini-3.5-flash-lite" if provider == "Gemini" else "")
        k["Model"] = model0
        group = str(k.get("Nhóm quota") or "").strip() or f"{provider.lower()}_{k.get('Mã Key', '')}_{model0}"
        k["_group"] = group
        if k["_row"] in excluded_rows or group in excluded_groups:
            continue
        usable.append((used, int(k.get("_seq") or 0), k["_row"], k))  # đều theo lượt dùng hôm nay, lâu chưa dùng trước, tránh dồn một key
    usable.sort(key=lambda x: (x[0], x[1], x[2]))
    return usable[0][3] if usable else None


def call_ai(sheet, keys, prompt):
    """Trả (nội dung, mã key, model). Tự xoay key, ghi quota ngay sau mỗi lần gọi."""
    excluded_rows, excluded_groups = set(), set()
    last_error = ""
    for attempt in range(max(5, len(keys))):  # thử toàn bộ pool Hoạt động, Gemini/Groq fallback lẫn nhau
        key = choose_key(keys, excluded_rows, excluded_groups)
        if not key:
            raise AiUnavailable(f"Hết key khả dụng. Lỗi cuối: {last_error}")
        provider = str(key["Nhà cung cấp"]).strip()
        model = str(key.get("Model") or "").strip() or DEFAULT_MODELS[provider]
        key["_seq"] = max([int(k.get("_seq") or 0) for k in keys], default=0) + 1  # key vừa dùng xuống cuối hàng đợi
        group = str(key.get("_group") or key.get("Nhóm quota") or f"{provider.lower()}_{key.get('Mã Key', '')}_{model}").strip()
        try:
            status, data = http_json(
            ENDPOINTS[provider],
            {"model": model, "messages": [{"role": "user", "content": prompt}],
             "temperature": 0.7, "max_tokens": int(float(key.get("Max tokens") or 8192))},
            {"Authorization": f"Bearer {str(key['API Key']).strip()}"},
        )
        except Exception as e:  # mạng tới nhà cung cấp lỗi: nghỉ key này trong lượt, chuyển key/provider khác
            last_error = str(e)
            excluded_rows.add(key["_row"])
            print(f"  ! Key {key.get('Mã Key')} ({provider}/{model}) lỗi mạng: {last_error}")
            continue
        # Ghi quota ngay, kể cả khi lỗi — request đã bị tính.
        used = int(float(key.get("Đã dùng hôm nay") or 0)) + 1
        key["Đã dùng hôm nay"] = used
        try:
            sheet.set_cell("API_Keys", key["_row"], 6, used)
        except Exception as e:
            print(f"  ! Không ghi được quota key {key.get('Mã Key')}: {e}")
        content = ""
        try:
            choice = data["choices"][0]
            if choice.get("finish_reason") != "length":
                content = str(choice["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError):
            content = ""
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
        if status == 200 and len(content) > 500:
            return content, str(key.get("Mã Key") or key["_row"]), model
        err_obj = data.get('error', data) if isinstance(data, dict) else data
        last_error = f"HTTP {status} {json.dumps(err_obj, ensure_ascii=False)[:300]}"
        print(f"  ! Key {key.get('Mã Key')} ({provider}/{model}) lỗi: {last_error}")
        excluded_rows.add(key["_row"])
        if status in (401, 403) and "Nghỉ đến" in key:
            # Key sai/bị thu hồi: cho nghỉ 60 phút, không thử lại liên tục
            rest = (now_vn() + timedelta(minutes=60)).strftime("%d/%m/%Y %H:%M")
            key["Nghỉ đến"] = rest
            try:
                sheet.set_cell("API_Keys", key["_row"], 12, rest)
            except Exception:
                pass
        if status == 429 or re.search(
                r"quota|RESOURCE_EXHAUSTED|rate.?limit|overload|UNAVAILABLE", last_error, re.I):
            if str(key.get("Nhóm quota") or "").strip():
                excluded_groups.add(group)  # quota tính theo project/nhóm
            # Ghi "Nghỉ đến" +15 phút: cả nhóm nếu đã khai Nhóm quota,
            # chưa khai thì chỉ key này (các key khác có thể khác project)
            rest = (now_vn() + timedelta(minutes=retry_after_minutes(last_error, 15))).strftime("%d/%m/%Y %H:%M")  # nghỉ đúng key/model/org theo retry-after
            explicit_group = bool(str(key.get("Nhóm quota") or "").strip())
            for other in keys:
                og = str(other.get("_group") or other.get("Nhóm quota") or "").strip()
                if (og == group if explicit_group else other["_row"] == key["_row"]) and "Nghỉ đến" in other:
                    other["Nghỉ đến"] = rest
                    try:
                        sheet.set_cell("API_Keys", other["_row"], 12, rest)
                    except Exception:
                        pass
        elif status in (500, 502, 503, 504):  # lỗi nhà cung cấp: chỉ nghỉ key này 5 phút, không nghỉ cả nhóm
            rest = (now_vn() + timedelta(minutes=5)).strftime("%d/%m/%Y %H:%M")
            key["Nghỉ đến"] = rest
            try:
                sheet.set_cell("API_Keys", key["_row"], 12, rest)
            except Exception:
                pass
        if attempt < 999:
            time.sleep(1 if status == 429 else 3)  # 429 chuyển key kế ngay, không chờ dài
    raise AiUnavailable(f"AI lỗi sau khi thử hết pool key khả dụng: {last_error}")


def wp_auth(site):
    token = base64.b64encode(
        f"{site['WordPress Username']}:{site['WordPress App Password']}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def wp_find_by_slug(site, slug):
    base = str(site["WordPress URL"]).rstrip("/")
    url = f"{base}/posts?slug={urllib.parse.quote(slug)}&status=publish,draft,pending,future"
    status, data = http_json(url, headers=wp_auth(site), timeout=60)
    if status == 200 and isinstance(data, list) and data:
        return data[0].get("link", "")
    return ""


def wp_publish(site, title, content_html, category_ids, slug, post_status="publish"):
    base = str(site["WordPress URL"]).rstrip("/")
    status, data = http_json(
        f"{base}/posts",
        {"title": title, "content": content_html, "status": post_status,
         "slug": slug, "categories": category_ids},
        wp_auth(site), timeout=120,
    )
    if status in (200, 201) and isinstance(data, dict) and data.get("link"):
        return data["link"]
    raise RuntimeError(f"WordPress HTTP {status}: {json.dumps(data, ensure_ascii=False)[:300]}")


# ----------------------------------------------------------------- Nội dung
def youtube_embed(url):
    m = re.search(r"(?:v=|youtu\.be/|embed/|shorts/)([A-Za-z0-9_-]{11})", str(url))
    return f"https://www.youtube.com/embed/{m.group(1)}" if m else None


def url_list(value):
    return [u.strip() for u in re.split(r"[\n,]+", str(value or "")) if u.strip()]


def markdown_to_html(text, title, images, videos, related=None):
    text = re.sub(r"09\d{2}[.\s]?\d{3}[.\s]?\d{3}", HOTLINE, text)
    blocks = []
    for line in [ln.strip() for ln in text.split("\n") if ln.strip()]:
        clean = re.sub(r"^[\s#*\->]+", "", line)
        clean = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", clean)
        clean = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
                       r'<a href="\2">\1</a>', clean)
        if line.startswith("###"):
            blocks.append(f'<h3 style="color:#1e3a8a;margin-top:24px;font-size:18px">{clean}</h3>')
        elif line.startswith("##"):
            blocks.append(f'<h2 style="color:#1e3a8a;margin-top:28px;font-size:22px">{clean}</h2>')
        else:
            blocks.append(f"<p>{clean}</p>")
    # Chèn 1-2 ảnh trong thân bài, alt/title gắn tiêu đề (chuẩn SEO của Tuấn)
    alt = html_lib.escape(title, quote=True)
    for i, img in enumerate(images[:2]):
        pos = min(len(blocks), 2 + i * 4)
        blocks.insert(pos, f'<figure style="text-align:center"><img src="{html_lib.escape(img, quote=True)}" '
                           f'alt="{alt}" title="{alt}" loading="lazy" style="max-width:100%;height:auto"/>'
                           f"<figcaption>{html_lib.escape(title)}</figcaption></figure>")
    for v in videos[:1]:
        embed = youtube_embed(v)
        if embed:
            blocks.append(f'<div style="text-align:center;margin:20px 0"><iframe width="560" height="315" '
                          f'src="{embed}" title="{alt}" frameborder="0" allowfullscreen '
                          f'style="max-width:100%"></iframe></div>')
    if related:
        items = "".join(f'<li><a href="{html_lib.escape(u, quote=True)}">'
                        f'{html_lib.escape(t)}</a></li>' for t, u in related[:4])
        blocks.append(f'<h2 style="color:#1e3a8a;margin-top:28px;font-size:22px">'
                      f'Bài viết liên quan</h2><ul>{items}</ul>')
    blocks.append(f'<p style="text-align:center;font-size:18px"><strong>📞 Hotline tư vấn kỹ thuật '
                  f'và báo giá: {HOTLINE}</strong></p>')
    return "\n".join(blocks)


def build_prompt(prompts, site_code, loai, title, related=None):
    chosen = None
    for p in prompts:
        if str(p.get("Loại") or "").strip() != loai:
            continue
        applies = str(p.get("Áp dụng Website (để trống = tất cả)") or "").strip()
        if applies == site_code:
            chosen = p
            break
        if not applies and chosen is None:
            chosen = p
    base = str(chosen.get("Nội dung Prompt") or "") if chosen else (
        "Viết bài chuẩn SEO tiếng Việt, có H2/H3, khoảng 1200-1500 từ, "
        "không bịa thông số, kết bài có kêu gọi liên hệ.")
    link_block = ""
    if related:
        lines = "\n".join(f"- {t}: {u}" for t, u in related)
        link_block = ("\n\nLIÊN KẾT NỘI BỘ: chèn 2-3 link vào đúng ngữ cảnh trong thân bài "
                      "dạng Markdown [cụm từ tự nhiên](URL), anchor đa dạng, không lặp từ khóa, "
                      "CHỈ dùng các URL thật sau đây, tuyệt đối không tự bịa link:\n" + lines)
    return (f"{base}{link_block}\n\nTiêu đề bài viết: {title}\n"
            f"Thương hiệu: Thành Đạt LED TDL. Hotline chuẩn duy nhất: {HOTLINE}. "
            f"Chỉ trả nội dung bài viết dạng Markdown (##, ###), không giải thích thêm.")


def related_links(sheet, site, title, limit=6):
    """Tự chọn bài DONE cùng website, gần chủ đề nhất, để chèn link nội bộ."""
    tab = "Website_" + site["Mã Website"].replace("WS", "")
    words = {w for w in re.findall(r"[a-zà-ỹ0-9]+", title.lower()) if len(w) > 2}
    scored = []
    for row in sheet.rows(tab)[1:]:
        row = row + [""] * (13 - len(row))
        for c in COLS.values():
            t = str(row[c["title"] - 1] or "").strip()
            status = str(row[c["status"] - 1] or "").strip()
            link = str(row[c["link"] - 1] or "").strip()
            if t and t != title and status.upper().startswith("DONE") and link.startswith("http"):
                overlap = len(words & {w for w in re.findall(r"[a-zà-ỹ0-9]+", t.lower()) if len(w) > 2})
                scored.append((overlap, t, link))
    scored.sort(key=lambda x: -x[0])
    seen, out = set(), []
    for _, t, link in scored:
        if link not in seen:
            seen.add(link); out.append((t, link))
        if len(out) >= limit:
            break
    return out


# -------------------------------------------------------------------- Hàng đợi
def site_queue(sheet, site):
    """Bài chờ của một website + số bài đã đăng hôm nay."""
    tab = "Website_" + site["Mã Website"].replace("WS", "")
    values = sheet.rows(tab)
    today = now_vn().strftime("%d/%m/%Y")
    pending, done_today = [], 0
    done_by_loai = {"Kiến thức": 0, "Tin tức": 0}
    for idx, row in enumerate(values[1:], start=2):
        row = row + [""] * (13 - len(row))
        for loai, c in COLS.items():
            title = str(row[c["title"] - 1] or "").strip()
            if not title:
                continue
            status = str(row[c["status"] - 1] or "").strip()
            when = str(row[c["time"] - 1] or "")
            if status.upper().startswith("DONE") and today in when:
                done_today += 1
                done_by_loai[loai] += 1
            elif is_pending(status):
                pending.append({"tab": tab, "row": idx, "loai": loai, "title": title,
                                "video": row[c["video"] - 1], "image": row[c["image"] - 1],
                                "status": status})
    return pending, done_today, done_by_loai


def pick_next(sheet, sites, daily_cap, only_site=None, excluded_sites=None, attempted=None):
    """Chọn website đến lượt: ít bài hôm nay nhất, còn bài chờ, chưa đủ cap.
    Trong website: luân phiên Kiến thức/Tin tức theo bài chờ đầu tiên của
    loại ít chờ hơn không — ưu tiên loại có bài chờ lâu nhất (dòng nhỏ nhất)."""
    candidates = []
    for site in sites:
        code = str(site.get("Mã Website") or "").strip()
        if not re.fullmatch(r"WS\d+", code):
            continue
        if str(site.get("Trạng thái hoạt động") or "").strip() != "Bật":
            continue
        if (only_site and code != only_site) or code in (excluded_sites or set()):  # site lỗi mạng nghỉ hết lượt này
            continue
        pending, done_today, done_by_loai = site_queue(sheet, site)
        pending = [p for p in pending if (p["tab"], p["row"], p["loai"]) not in (attempted or set())]
        if pending and done_today < daily_cap:
            candidates.append((done_today, sum(1 for a in (attempted or set()) if a[0] == pending[0]["tab"]), code, site, pending, done_by_loai))  # tránh dồn một site trong cùng lượt
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    _, _, code, site, pending, done_by_loai = candidates[0]
    # Đăng so le Kiến thức/Tin tức: ưu tiên loại đã đăng ít hơn hôm nay (mục tiêu 4+4)
    pending.sort(key=lambda p: (done_by_loai.get(p["loai"], 0), 0 if p["loai"] == "Kiến thức" else 1, p["row"]))
    return site, pending[0]


def telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        return
    payload = {"chat_id": chat, "text": text}
    thread = os.environ.get("TELEGRAM_THREAD_ID", "")
    if thread:
        payload["message_thread_id"] = int(thread)
    try:
        http_json(f"https://api.telegram.org/bot{token}/sendMessage", payload, timeout=30)
    except Exception as e:
        print(f"! Telegram lỗi: {e}")


def test_keys(sheet, keys):
    """Test từng key đã đặt, gán Model/Nhóm/Dùng cho và cập nhật trạng thái. Không in key."""
    stamp = now_vn().strftime("%d/%m/%Y %H:%M")
    ok = 0
    for key in keys:
        provider = str(key.get("Nhà cung cấp") or "").strip()
        code = str(key.get("Mã Key") or "").strip()
        model = "gemini-3.5-flash-lite" if provider == "Gemini" else (str(key.get("Model") or "").strip() or DEFAULT_MODELS.get(provider, ""))
        group = str(key.get("Nhóm quota") or "").strip() or f"{provider.lower()}_{code}_{model}"
        for col, val in ((9, model), (10, group), (11, "Viết bài")):
            try:
                sheet.set_cell("API_Keys", key["_row"], col, val)
            except Exception:
                pass
        status, data, err = 0, {}, ""
        try:
            if provider not in ENDPOINTS or not model or not str(key.get("API Key") or "").strip():
                raise RuntimeError("thiếu provider/model/key")
            status, data = http_json(ENDPOINTS[provider], {"model": model, "messages": [{"role": "user", "content": "Trả lời đúng một từ: OK"}], "max_tokens": 8, "temperature": 0}, {"Authorization": f"Bearer {str(key.get('API Key')).strip()}"})
        except Exception as e:
            err = str(e)
        if status == 200:
            ok += 1
            new_status, rest = "Hoạt động", ""
            note = f"Test {stamp} OK {provider}/{model}"
        elif status == 429:
            new_status = "Hết quota"
            rest = (now_vn() + timedelta(minutes=retry_after_minutes(str(data), 15))).strftime("%d/%m/%Y %H:%M")
            note = f"Test {stamp} 429 {provider}/{model} nghỉ đến {rest}"
        elif status in (401, 403):
            new_status = "Lỗi"
            rest = (now_vn() + timedelta(minutes=60)).strftime("%d/%m/%Y %H:%M")
            note = f"Test {stamp} HTTP {status} {provider}/{model} nghỉ đến {rest}"
        else:
            new_status = "Lỗi"
            rest = (now_vn() + timedelta(minutes=15)).strftime("%d/%m/%Y %H:%M")
            note = f"Test {stamp} HTTP {status} {provider}/{model} {err or str(data)[:160]}"
        key["Trạng thái"], key["Nghỉ đến"], key["Model"], key["_group"] = new_status, rest, model, group
        for col, val in ((7, new_status), (8, note[:300]), (12, rest)):
            try:
                sheet.set_cell("API_Keys", key["_row"], col, val)
            except Exception:
                pass
        print(f"TEST {code} {provider}/{model} -> {new_status} HTTP {status}" + (f" nghỉ đến {rest}" if rest else ""))
        time.sleep(1)
    print(f"Test xong {len(keys)} key: {ok} Hoạt động, {len(keys) - ok} nghỉ/lỗi.")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=int(os.environ.get("POSTS_PER_RUN", "6")))
    ap.add_argument("--daily-cap", type=int, default=int(os.environ.get("DAILY_CAP_PER_SITE", "3")))
    ap.add_argument("--delay", type=int, default=int(os.environ.get("DELAY_SECONDS", "45")))
    ap.add_argument("--site", default="")
    ap.add_argument("--post-status", default=os.environ.get("POST_STATUS", "publish"),
                    choices=["publish", "draft"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-keys", action="store_true", help="test từng key trong API_Keys, cập nhật trạng thái, không đăng bài")
    ap.add_argument("--force-retry", action="store_true",
                    help="Thử lại ngay cả dòng LOI chưa đủ 1 giờ (chạy tay)")
    args = ap.parse_args()
    global FORCE_RETRY
    FORCE_RETRY = args.force_retry

    sheet_id = os.environ.get("SHEET_ID", "")
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    if not sheet_id or not sa_json:
        sys.exit("Thiếu secret SHEET_ID hoặc GOOGLE_SERVICE_ACCOUNT_JSON (xem HUONG-DAN.md)")

    with open(os.path.join(os.path.dirname(__file__), "sites.json"), encoding="utf-8") as f:
        categories = json.load(f)

    sheet = Sheet(sheet_id, sa_json)
    sheet.prefetch(["CONFIG", "Cấu_hình", "API_Keys", "Prompt"] +
                   [f"Website_{i:02d}" for i in range(1, 25)])
    # Cài đặt điều khiển ngay trên Sheet tab CONFIG (không cần sửa code):
    # BAI_MOI_NGAY_MOI_SITE, GIAN_CACH_GIAY, GIO_BAT_DAU, GIO_KET_THUC
    try:
        cfg = {str(r[0]).strip(): str(r[1]).strip()
               for r in sheet.rows("CONFIG") if len(r) > 1 and r[0]}
    except Exception:
        cfg = {}
    if cfg.get("BAI_MOI_NGAY_MOI_SITE", "").isdigit():
        args.daily_cap = int(cfg["BAI_MOI_NGAY_MOI_SITE"])
    if cfg.get("GIAN_CACH_GIAY", "").isdigit():
        args.delay = max(30, int(cfg["GIAN_CACH_GIAY"]))
    gio_bd = int(cfg["GIO_BAT_DAU"]) if cfg.get("GIO_BAT_DAU", "").isdigit() else 0
    gio_kt = int(cfg["GIO_KET_THUC"]) if cfg.get("GIO_KET_THUC", "").isdigit() else 24
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not (gio_bd <= now_vn().hour < gio_kt):
        print(f"Ngoài khung giờ {gio_bd}h-{gio_kt}h trong CONFIG, bỏ qua lượt này.")
        return
    sites = sheet.dicts("Cấu_hình")
    keys = sheet.dicts("API_Keys")
    if args.test_keys:
        test_keys(sheet, keys)
        return
    prompts = sheet.dicts("Prompt")
    results = []
    pool = [str(k.get("Mã Key")) for k in keys if str(k.get("Trạng thái") or "").strip() in ("Hoạt động", "Hết quota") and not (parse_time(k.get("Nghỉ đến")) and parse_time(k.get("Nghỉ đến")) > now_vn())]
    print(f"Pool xoay vòng {len(pool)}/{len(keys)} key khả dụng: {', '.join(pool)}")
    attempted = set()
    excluded_sites = set()  # site lỗi mạng nghỉ hết lượt, chuyển site khác bù slot
    done_count = 0
    attempts = 0

    while done_count < args.limit and attempts < max(args.limit * 4, args.limit + 12):  # bù đủ DONE trong cùng lượt
        attempts += 1
        n = done_count
        picked = pick_next(sheet, sites, args.daily_cap, args.site or None, excluded_sites=excluded_sites, attempted=attempted)
        if not picked:
            print("Không còn website nào đến lượt (đủ cap hôm nay hoặc hết bài chờ).")
            break
        site, item = picked
        if (item["tab"], item["row"], item["loai"]) in attempted:
            print("Bài này đã thử trong lượt này, dừng để tránh lặp lỗi.")
            break
        attempted.add((item["tab"], item["row"], item["loai"]))
        code = site["Mã Website"].strip()
        cols = COLS[item["loai"]]
        stamp = now_vn().strftime("%d/%m/%Y %H:%M")
        print(f"[{n+1}/{args.limit}] {code} {site.get('Domain','')} | {item['loai']} | {item['title']}")
        if args.dry_run:
            results.append(f"{code}: (dry-run) {item['title']}")
            break
        # Khóa dòng trước khi gọi AI
        sheet.set_cell(item["tab"], item["row"], cols["status"], f"DANG_XU_LY {stamp}")
        try:
            slug = slugify(item["title"])
            existing = wp_find_by_slug(site, slug)
            if existing:
                link, key_code, model = existing, "-", "đã có trên WP"
                print(f"  Bài đã tồn tại, không đăng trùng: {link}")
            else:
                related = related_links(sheet, site, item["title"])
                prompt = build_prompt(prompts, code, item["loai"], item["title"], related)
                content, key_code, model = call_ai(sheet, keys, prompt)
                content_html = markdown_to_html(
                    content, item["title"], url_list(item["image"]), url_list(item["video"]),
                    related)
                cat = categories.get(code, {}).get(
                    "kien_thuc" if item["loai"] == "Kiến thức" else "tin_tuc", 1)
                link = wp_publish(site, item["title"], content_html, [int(cat)], slug,
                                  args.post_status)
            sheet.set_cells(item["tab"], item["row"], {
                cols["status"]: "DONE", cols["link"]: link,
                cols["time"]: now_vn().strftime("%d/%m/%Y %H:%M")})
            sheet.append_log([stamp, code, item["loai"], item["title"], "DONE", link, key_code, model])
            results.append(f"✅ {code} {item['loai']}: {link}")
            print(f"  ✅ {link} (key {key_code}, {model})")
            done_count += 1
        except Exception as e:
            if isinstance(e, AiUnavailable) or is_network_error(e):  # lỗi tạm thời: không nhân LOI
                if is_network_error(e) and not isinstance(e, AiUnavailable):
                    excluded_sites.add(code)  # nghỉ site này hết lượt
                sheet.set_cell(item["tab"], item["row"], cols["status"], item["status"])
                sheet.append_log([stamp, code, item["loai"], item["title"], "NGHI_SITE" if code in excluded_sites else "NGHI_AI", str(e)[:300], "", ""])
                results.append(f"⏸ {code} {item['loai']}: {str(e)[:160]}")
                print(f"  ⏸ {e} — không tăng LOI, chuyển site khác bù slot DONE")
                if isinstance(e, AiUnavailable):
                    break  # hết key khả dụng: dừng lượt, không LOI hàng loạt
                continue
            fails = error_count(item["status"]) + 1
            sheet.set_cell(item["tab"], item["row"], cols["status"],
                           f"LOI({fails}) {stamp}")
            sheet.append_log([stamp, code, item["loai"], item["title"], f"LOI({fails})",
                              str(e)[:300], "", ""])
            results.append(f"❌ {code} {item['loai']}: {str(e)[:160]}")
            print(f"  ❌ {e}")
        if done_count < args.limit:
            time.sleep(args.delay)  # giãn cách AI — điểm mấu chốt chống quá tải

    if results and not args.dry_run:
        errors = [r for r in results if r.startswith("❌")]
        report_all = cfg.get("TG_BAO_MOI_LUOT", "0") == "1"
        if errors or report_all:
            telegram("📝 Đăng bài WordPress (GitHub) " + now_vn().strftime("%d/%m %H:%M")
                     + "\n" + "\n".join(results if report_all else errors))
    print("\n".join(results) if results else "Không có bài nào được xử lý.")


if __name__ == "__main__":
    main()
