"""매일 아침 GitHub Actions가 실행하는 대회 정보 업데이트 스크립트.

하는 일
1. 코리아런 마라톤 캘린더에서 다가오는 대회 목록과 상세(날짜·출발 시간·접수 기간·공식 홈페이지)를 읽습니다.
2. 공식 홈페이지가 전국마라톤협회(mara1080.com)인 대회는 공식 공개 API로 접수 마감·참가비·기념품·종목을 읽습니다.
3. data/overrides.json 에 사람이 확인해 둔 값(색, ★, 공식 확인 결과, 안내 문구)을 덮어씁니다.
4. 어제 데이터와 비교해 바뀐 항목(마감일, 장소, 종목, 참가비, 기념품…)과 새 대회를 기록합니다.
5. 그 밖의 공식 홈페이지는 접수·기념품·코스 관련 문장을 저장해 두고, 문장이 바뀌면 '공식 페이지 변경'으로 표시합니다.
6. data/events.json, data/meta.json, data/watch.json 을 쓰고, index.html 의 내장 데이터도 같이 갱신합니다.
   바뀐 점은 report.md 로 남겨 워크플로가 GitHub 이슈로 알려 줍니다.

수집 원칙: 각 사이트의 robots.txt를 지키고, 요청 사이에 간격을 두며, 출처를 표기합니다.
러닝온(runningon.co.kr)은 robots.txt가 AI 수집기를 막고 있어 사용하지 않습니다.
"""
import asyncio
import calendar
import datetime as dt
import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
KST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime.now(KST)
TODAY = NOW.date()
UA = "Mozilla/5.0 (compatible; RUNCAL-updater/1.0; +https://github.com/choi96687188-lgtm/ig_runningcal)"
LIST_URL = "https://korearun.kr/marathon-calendar"
NEW_DAYS = 7          # NEW 배지·변경 안내를 보여 주는 기간
MIN_KEEP_RATIO = 0.6  # 새로 읽은 대회 수가 어제의 60% 미만이면 수집 오류로 보고 중단

STATUS_WORDS = {"접수중", "접수마감", "접수예정", "마감", "마감임박", "대회취소"}
DIST_LABEL = {"Full": "풀", "Half": "하프"}
FIELD_LABEL = {
    "eventDate": "대회 일시", "location": "장소", "registrationStart": "접수 시작", "registrationEnd": "접수 마감",
    "distances": "종목", "fee": "참가비", "souvenir": "기념품", "title": "대회명", "registrationUrl": "신청 링크",
}

# 대회 이름·장소로 고르는 썸네일 기본색 (overrides.json 에 color 가 있으면 그 색을 씁니다)
COLOR_RULES = [
    (r"트레일|산성|산\b|TRAIL", "#2F5D3A"), (r"스노우|북극곰|알몸|동계|겨울|윈터", "#9CC9E8"),
    (r"일출|해맞이|새해", "#F6A21E"), (r"바다|해양|오션|해변|브릿지|비치", "#0F6E8C"),
    (r"벚꽃|봄|플라워|꽃", "#F4B6C2"), (r"야간|나이트|밤", "#1B2A4A"), (r"한강|강변|천변|호수", "#2E5E8C"),
    (r"기부|희망|사랑|나눔|자선", "#F28C8C"), (r"크리스마스|산타", "#C8102E"), (r"울트라", "#3A3A3A"),
]
FALLBACK_COLORS = ["#2B59C3", "#4A7C59", "#B23A48", "#6B4E3D", "#5B7DB1", "#E76F51", "#3D5A80", "#7D7461"]


# ---------------------------------------------------------------- 공통 유틸
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def ko_date(s):
    """'2026년12월5일' -> (date ISO, note). 2월 31일 같은 잘못된 날짜는 그 달 말일로 바꾸고 안내 문구를 돌려줍니다."""
    m = re.search(r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일", s or "")
    if not m:
        return None, None
    y, mo, d = map(int, m.groups())
    try:
        return dt.date(y, mo, d).isoformat(), None
    except ValueError:
        last = calendar.monthrange(y, mo)[1]
        return dt.date(y, mo, last).isoformat(), f"출처에 '{y}년 {mo}월 {d}일'이라는 없는 날짜가 적혀 있어 {mo}월 {last}일로 표시했어요."


def norm_time(t):
    t = (t or "").replace(";", ":").replace(".:", ":").replace("AM", "").replace("오전", "").strip()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*시?$", t)
    return f"{int(m.group(1)):02d}:{m.group(2) or '00'}" if m else ""


def norm_dist(tokens):
    out = []
    for t in tokens:
        t = t.strip()
        low = t.lower().replace(" ", "")
        if t in ("풀", "Full") or low.startswith("full"):
            v = "Full"
        elif t in ("하프", "Half") or low.startswith("half"):
            v = "Half"
        else:
            m = re.match(r"^([\d.]+)\s*k(?:m)?", low)
            if not m:
                continue
            v = f"{m.group(1)}K"
        if v not in out:
            out.append(v)
    def key(x):
        if x == "Full":
            return (0, 0)
        if x == "Half":
            return (1, 0)
        try:
            return (2, -float(x[:-1]))
        except ValueError:
            return (3, 0)
    return sorted(out, key=key)


def clean_title(t):
    # 코리아런은 '대회명,종목1,종목2' 처럼 부문을 쉼표로 붙여 적어요 → 첫 쉼표 앞까지만 대회명
    return re.split(r",", t)[0].strip()


def pick_color(title, location, idx):
    text = f"{title} {location}"
    for pat, color in COLOR_RULES:
        if re.search(pat, text, re.I):
            return color
    return FALLBACK_COLORS[idx % len(FALLBACK_COLORS)]


def won(n):
    return f"{int(n):,}원"


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- 1. 코리아런
LIST_JS = """() => [...document.querySelectorAll('a[href*="/marathon-calendar/"]')]
  .filter(a => /접수:/.test(a.innerText))
  .map(a => ({ href: a.href, text: a.innerText }))"""

DETAIL_JS = """() => {
  const a = [...document.querySelectorAll('a')].find(x => /대회 홈페이지 방문/.test(x.textContent));
  return { text: document.body.innerText, homepage: a ? a.getAttribute('href') : '' };
}"""


def parse_list_item(text):
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if "대회취소" in lines or "place" not in lines:
        return None
    pi = lines.index("place")
    head = [l for l in lines[:pi] if not re.fullmatch(r"\d{4}년", l)]
    if len(head) < 3:
        return None
    region = head[1]
    title = " ".join(l for l in head[2:] if l not in STATUS_WORDS)
    def after(marker):
        return lines[lines.index(marker) + 1] if marker in lines and lines.index(marker) + 1 < len(lines) else ""
    reg_line = next((l for l in lines if l.startswith("접수:")), "")
    dists = []
    if reg_line and "visibility" in lines:
        dists = lines[lines.index(reg_line) + 1: lines.index("visibility")]
    return {
        "region": region, "title": clean_title(title), "location": after("place"),
        "organizer": after("groups"), "reg": reg_line.replace("접수:", "").strip(), "distTokens": dists,
    }


def parse_detail(text):
    flat = re.sub(r"\s+", " ", text)
    date = re.search(r"대회 일시 (\d{4}년\s*\d{1,2}월\s*\d{1,2}일)", flat)
    time = re.search(r"출발시간\s*:\s*(\S+)", flat)
    reg = re.search(r"접수 기간 (\d{4}년\s*\d{1,2}월\s*\d{1,2}일)\s*~\s*(\d{4}년\s*\d{1,2}월\s*\d{1,2}일)", flat)
    return {
        "date": date.group(1) if date else "", "time": time.group(1) if time else "",
        "regStart": reg.group(1) if reg else "", "regEnd": reg.group(2) if reg else "",
    }


async def scrape_korearun(browser):
    page = await browser.new_page(user_agent=UA)
    await page.goto(LIST_URL, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_function(
        "document.querySelectorAll('a[href*=\"/marathon-calendar/\"]').length > 10", timeout=60000)
    await page.wait_for_timeout(1500)
    items = await page.evaluate(LIST_JS)
    print(f"[코리아런] 목록 {len(items)}개")
    races = []
    for it in items:
        m = re.search(r"/marathon-calendar/(\d+)", it["href"])
        info = parse_list_item(it["text"])
        if not m or not info or not info["title"]:
            continue
        kid = m.group(1)
        url = f"{LIST_URL}/{kid}/"
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_function("document.body.innerText.includes('접수 기간')", timeout=30000)
            d = await page.evaluate(DETAIL_JS)
        except Exception as e:  # 한 대회가 실패해도 계속 진행
            print(f"  ! {kid} 상세 읽기 실패: {e}")
            continue
        det = parse_detail(d["text"])
        info.update(det, id=kid, detailUrl=url, homepage=(d["homepage"] or "").strip())
        races.append(info)
        await page.wait_for_timeout(400)  # 요청 간격
    await page.close()
    print(f"[코리아런] 상세 {len(races)}개")
    return races


def build_event(r, idx):
    notes = []
    ed, n1 = ko_date(r["date"])
    rs, n2 = ko_date(r["regStart"] or r["reg"].split("~")[0])
    rend, n3 = ko_date(r["regEnd"] or (r["reg"].split("~")[1] if "~" in r["reg"] else ""))
    notes += [n for n in (n1, n2, n3) if n]
    if not ed or not rs or not rend:
        return None
    if rend > ed:
        nd = (dt.date.fromisoformat(ed) - dt.timedelta(days=1)).isoformat()
        notes.append(f"출처에 접수 마감일({rend})이 대회일보다 늦게 적혀 있어 대회 전날로 표시했어요.")
        rend = nd
    if rs > rend:
        notes.append(f"출처에 접수 시작일({rs})이 마감일({rend})보다 늦게 적혀 있어요. 공식 페이지에서 꼭 확인하세요.")
        rs = rend
    t = norm_time(r["time"])
    return {
        "id": f"korearun-{r['id']}",
        "title": r["title"],
        "eventDate": f"{ed}T{t}" if t else ed,
        "registrationStart": rs,
        "registrationEnd": rend,
        "registrationUrl": r["homepage"] or r["detailUrl"],
        "location": r["location"],
        "region": r["region"],
        "distances": norm_dist(r["distTokens"]),
        "organizer": r["organizer"],
        "description": "",
        "images": [],
        "color": pick_color(r["title"], r["location"], idx),
        "isFeatured": False,
        "sources": [{"name": "코리아런", "url": r["detailUrl"]}],
        "verified": "none",
        "_autoNotes": notes,
    }


# ---------------------------------------------------------------- 2. 전국마라톤협회 공식 API
MARA_RE = re.compile(r"mara1080\.com/event/([0-9a-f-]{36})")
SKIP_OPTIONS = re.compile(r"선택|단체전|팀|요일")


def enrich_mara1080(ev):
    url = ev.get("_official") or ev["registrationUrl"]
    m = MARA_RE.search(url or "")
    if not m:
        return False
    uid = m.group(1)
    try:
        j = http_json(f"https://user-api.mara1080.com/api/v1/public/event/{uid}")
    except Exception as e:
        print(f"  ! mara1080 {uid} 실패: {e}")
        return False
    info = j.get("eventInfo") or {}
    cats = j.get("eventCategories") or []
    deadline = (info.get("registDeadline") or "")[:10]
    korearun_end = ev["registrationEnd"]
    if deadline and deadline <= ev["eventDate"][:10]:
        ev["registrationEnd"] = deadline
        if deadline != korearun_end:
            ev["_autoNotes"].append(f"공식 기준 접수 마감은 {deadline}이에요. (코리아런에는 {korearun_end}로 적혀 있어요.)")
    if info.get("eventStatus") in ("CLOSED", "FINAL_CLOSED") and ev["registrationEnd"] >= TODAY.isoformat():
        ev["registrationEnd"] = (TODAY - dt.timedelta(days=1)).isoformat()
        ev["_autoNotes"].append("공식 사이트에서 접수가 마감된 상태예요.")
    if ev["registrationStart"] > ev["registrationEnd"]:
        ev["registrationStart"] = ev["registrationEnd"]
    dists = norm_dist([c.get("distance", "") for c in cats] + (j.get("distances") or []))
    if dists:
        ev["distances"] = dists
    fees = {}
    for c in cats:
        d = norm_dist([c.get("distance", "")])
        if d and c.get("amount"):
            fees.setdefault(d[0], set()).add(int(c["amount"]))
    if fees:
        parts = []
        for k in norm_dist(list(fees)):
            lo, hi = min(fees[k]), max(fees[k])
            price = won(lo) if lo == hi else f"{lo:,}~{won(hi)}"
            parts.append(f"{DIST_LABEL.get(k, k.replace('K', 'km'))} {price}")
        ev["fee"] = " · ".join(parts)
    sv = []
    for c in cats:
        for s in c.get("souvenirs") or []:
            name = re.sub(r"\s*-\s*품절.*$", "", s.get("name", "")).strip()
            if name and not SKIP_OPTIONS.search(name) and name not in sv:
                sv.append(name)
    if sv:
        ev["souvenir"] = ", ".join(sv[:4])
    banner = info.get("mainBannerMobileImageUrl") or info.get("mainBannerPcImageUrl")
    if banner:
        ev["_banner"] = banner  # 공식 대표 배너 (표지 후보)
    page = f"https://mara1080.com/event/{uid}"
    ev["registrationUrl"] = page
    ev["_official"] = page
    ev["verified"] = "official"
    return True


# ---------------------------------------------------------------- 3. 사람이 확인한 값 덮어쓰기
def apply_overrides(ev, ov, keywords):
    o = ov.get(ev["id"].replace("korearun-", ""), {})
    for k, v in o.items():
        if k == "official":
            ev["_official"] = v
        elif k == "note":
            ev["_manualNote"] = v
        else:
            ev[k] = v
    if "isFeatured" not in o and any(k in ev["title"] for k in keywords):
        ev["isFeatured"] = True


# ---------------------------------------------------------------- 4. 공식 홈페이지 문장 변화 감시
WATCH_RE = re.compile(r"(접수|마감|신청|기념품|지급품|코스|참가비|일시|장소|변경|취소|연기|추가)")


async def page_lines(browser, url):
    page = await browser.new_page(user_agent=UA)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    finally:
        await page.close()
    lines = []
    for l in (x.strip() for x in text.split("\n")):
        l = re.sub(r"\s+", " ", l)
        if 4 <= len(l) <= 160 and WATCH_RE.search(l) and re.search(r"\d", l) and l not in lines:
            lines.append(l)
    return lines[:80]


async def watch_official(browser, events, watch):
    report = []
    for ev in events:
        url = ev.get("_official") or ev["registrationUrl"]
        if not url or "korearun.kr" in url or MARA_RE.search(url):
            continue
        try:
            lines = await page_lines(browser, url)
        except Exception as e:
            print(f"  ! 공식 페이지 {url} 실패: {e}")
            continue
        if not lines:
            continue
        h = hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]
        prev = watch.get(ev["id"])
        if prev and prev.get("hash") != h:
            added = [l for l in lines if l not in prev.get("lines", [])][:6]
            if added:
                ev.setdefault("_changes", []).extend(f"공식 페이지: {l}" for l in added)
                report.append((ev, url, added))
        watch[ev["id"]] = {"url": url, "hash": h, "lines": lines, "checkedAt": TODAY.isoformat()}
        await asyncio.sleep(0.5)
    return report


# ---------------------------------------------------------------- 5. 어제 데이터와 비교
def fmt_val(k, v):
    if isinstance(v, list):
        return "/".join(DIST_LABEL.get(x, x) for x in v)
    if k == "eventDate" and isinstance(v, str):
        return v.replace("T", " ")
    return str(v) if v not in (None, "") else "(없음)"


def diff_fields(old, new):
    out = []
    for k, label in FIELD_LABEL.items():
        if old.get(k) != new.get(k) and not (not old.get(k) and not new.get(k)):
            out.append(f"{label}: {fmt_val(k, old.get(k))} → {fmt_val(k, new.get(k))}")
    return out


# ---------------------------------------------------------------- 6. 사진 폴더 (images/<대회번호>/)
IMG_DIR = ROOT / "images"
WEB_DIR = ROOT / "images-web"   # 휴대폰에서 빨리 뜨도록 줄인 사본 (자동 생성)
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}
IGNORE_FILES = {"readme.md", ".gitkeep", ".ds_store"}


def find_images(kid):
    """images/41784/아무이름.jpg (폴더 방식) 또는 images/41784-1.jpg (파일 이름 방식)을 이름 순서대로."""
    files = []
    d = IMG_DIR / kid
    if d.is_dir():
        files += sorted(p for p in d.iterdir() if p.is_file())
    if IMG_DIR.is_dir():
        files += sorted(p for p in IMG_DIR.iterdir()
                        if p.is_file() and re.match(rf"^{kid}(?:[-_. ]|$)", p.stem + "."))
    return files


def web_copy(p, kid):
    """가로 1200px 이하 JPEG 사본을 images-web/<대회번호>/ 에 만듭니다.
    이미 작은 JPEG(가로 1200px 이하, 450KB 이하)이면 사본 없이 원본을 씁니다. Pillow가 없어도 원본을 씁니다."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return p.relative_to(ROOT).as_posix()
    if p.suffix.lower() in (".jpg", ".jpeg") and p.stat().st_size <= 450_000:
        with Image.open(p) as im:
            if im.size[0] <= 1200:
                return p.relative_to(ROOT).as_posix()
    out = WEB_DIR / kid / (p.stem + ".jpg")
    if not out.exists() or out.stat().st_mtime < p.stat().st_mtime:
        with Image.open(p) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((1200, 2400))
            out.parent.mkdir(parents=True, exist_ok=True)
            im.save(out, "JPEG", quality=82, optimize=True, progressive=True)
    return out.relative_to(ROOT).as_posix()


def attach_images(events, posters=None):
    """각 대회에 사진을 붙이고, 쓸 수 없는 파일 목록을 돌려줍니다.
    표지(00-poster)를 공식 홈페이지에서 가져왔다면 출처(imageSource)도 붙입니다."""
    posters = posters if posters is not None else load_json(DATA / "posters.json", {})
    problems, used, web_used = [], set(), set()
    known = {e["id"].replace("korearun-", "") for e in events}
    for ev in events:
        kid = ev["id"].replace("korearun-", "")
        imgs = []
        for p in find_images(kid):
            rel = p.relative_to(ROOT).as_posix()
            used.add(rel)
            if p.name.lower() in IGNORE_FILES:
                continue
            if p.suffix.lower() not in IMG_EXT:
                problems.append(f"{rel} — jpg·png·webp 파일만 쓸 수 있어요 (아이폰 HEIC는 jpg로 바꿔 올려 주세요)")
                continue
            try:
                imgs.append(web_copy(p, kid))
            except Exception as e:
                problems.append(f"{rel} — 이미지를 열 수 없어요 ({e})")
        ev["images"] = imgs
        web_used.update(imgs)
        src = posters.get(kid, {}).get("page")
        if src and any("00-poster" in i for i in imgs):
            ev["imageSource"] = src
        else:
            ev.pop("imageSource", None)
    # 더 이상 쓰지 않는 줄인 사본 정리
    if WEB_DIR.is_dir():
        for p in WEB_DIR.rglob("*"):
            if p.is_file() and p.relative_to(ROOT).as_posix() not in web_used:
                p.unlink()
    # 대회 번호와 맞지 않는 사진도 알려 줘요 (오타·지난 대회)
    if IMG_DIR.is_dir():
        for p in IMG_DIR.rglob("*"):
            rel = p.relative_to(ROOT).as_posix()
            if p.is_file() and rel not in used and p.name.lower() not in IGNORE_FILES:
                m = re.match(r"^(\d+)", p.relative_to(IMG_DIR).parts[0])
                if not m or m.group(1) not in known:
                    problems.append(f"{rel} — 지금 목록에 없는 대회 번호예요 (번호 오타이거나 이미 끝난 대회)")
    return problems


POSTER_JS = r"""() => {
  const A = (u) => { try { return new URL(u, location.href).href } catch (e) { return '' } };
  const bad = /logo|icon|favicon|btn|sponsor|bib|map|course|medal|qr|kakao|naver|insta|facebook|popup|notice/i;
  const imgs = [];
  for (const i of document.images) {
    const s = i.currentSrc || i.src;
    if (!/^https?:/.test(s) || bad.test(s)) continue;
    if (i.naturalWidth >= 600 && i.naturalHeight >= 600) imgs.push({ s, w: i.naturalWidth, h: i.naturalHeight });
  }
  const p = imgs.filter((x) => x.h / x.w >= 1.2 && x.h / x.w <= 1.65).sort((a, b) => b.w * b.h - a.w * a.h)[0];
  const og = A(document.querySelector("meta[property='og:image']")?.content || '');
  return { poster: p ? p.s : '', og: (/^https?:/.test(og) && !bad.test(og) && !/\/$/.test(og)) ? og : '', title: document.title || '' };
}"""
POSTER_RETRY_DAYS = 14
_robots = {}


def robots_ok(url):
    """그 사이트의 robots.txt가 수집을 막고 있으면 False."""
    import urllib.robotparser
    from urllib.parse import urlparse
    u = urlparse(url)
    base = f"{u.scheme}://{u.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            req = urllib.request.Request(base + "/robots.txt", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=10) as r:
                rp.parse(r.read().decode("utf-8", "ignore").splitlines())
        except Exception:
            rp.parse([])  # robots.txt가 없으면 허용
        _robots[base] = rp
    return _robots[base].can_fetch("RUNCAL-updater", url)


def save_poster(img_url, referer, kid):
    """표지 이미지를 받아 images/<번호>/00-poster.jpg 로 저장 (가로 최대 1200px)."""
    import io
    from PIL import Image, ImageOps
    req = urllib.request.Request(img_url, headers={"User-Agent": UA, "Referer": referer, "Accept": "image/*,*/*"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if not r.headers.get("Content-Type", "").startswith("image/"):
            raise ValueError("이미지가 아니에요")
        data = r.read(15_000_001)
    if len(data) > 15_000_000:
        raise ValueError("파일이 너무 커요")
    with Image.open(io.BytesIO(data)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        if im.size[0] < 500 or im.size[1] < 300:
            raise ValueError(f"너무 작아요 {im.size}")
        im.thumbnail((1200, 2400))
        out = IMG_DIR / kid / "00-poster.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        im.save(out, "JPEG", quality=82, optimize=True, progressive=True)


async def auto_posters(browser, events, posters):
    """표지가 없는 대회는 공식 홈페이지의 포스터(세로 이미지) 또는 대표 공유 이미지(og:image)를 가져옵니다.
    한 번 가져온 뒤 사람이 지우면 다시 가져오지 않습니다. 가져온 것은 이슈로 알려 확인받습니다."""
    got = []
    for ev in events:
        kid = ev["id"].replace("korearun-", "")
        if find_images(kid):
            continue
        rec = posters.get(kid)
        if rec and (rec.get("image") or rec.get("skipped")):
            continue  # 이미 가져왔다가 지웠거나, 사람이 보류한 대회
        if rec and rec.get("tried", "") > (TODAY - dt.timedelta(days=POSTER_RETRY_DAYS)).isoformat():
            continue
        page_url = ev.get("_official") or ev["registrationUrl"]
        if not page_url or "korearun.kr" in page_url:
            continue
        try:
            img, why = "", ""
            if ev.get("_banner"):
                img = ev["_banner"]
            else:
                if not robots_ok(page_url):
                    raise ValueError("robots.txt가 수집을 막고 있어요")
                page = await browser.new_page(user_agent=UA)
                try:
                    await page.goto(page_url, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(2000)
                    found = await page.evaluate(POSTER_JS)
                finally:
                    await page.close()
                years = set(re.findall(r"20\d\d", found.get("title", "")))
                if years and ev["eventDate"][:4] not in years:
                    raise ValueError(f"홈페이지가 아직 지난 대회({', '.join(sorted(years))}) 안내예요")
                img = found.get("poster") or found.get("og")
            if not img:
                raise ValueError("표지로 쓸 이미지를 찾지 못했어요")
            if not robots_ok(img):
                raise ValueError("이미지 주소를 robots.txt가 막고 있어요")
            save_poster(img, page_url, kid)
            posters[kid] = {"page": page_url, "image": img, "fetchedAt": TODAY.isoformat(), "checked": False}
            got.append((ev, page_url, img))
        except Exception as e:
            posters[kid] = {"tried": TODAY.isoformat(), "reason": str(e)[:120]}
        await asyncio.sleep(0.5)
    return got


def images_only():
    """사진만 새로 올렸을 때: 수집 없이 사진만 붙이고 저장합니다."""
    events = load_json(DATA / "events.json", [])
    problems = attach_images(events)
    write_json(DATA / "events.json", events)
    embed_into_html(events)
    with_photo = sum(1 for e in events if e["images"])
    print(f"사진 붙이기 완료: 사진 있는 대회 {with_photo}개")
    for line in problems:
        print("  !", line)


# ---------------------------------------------------------------- 7. index.html 내장 데이터
def embed_into_html(events):
    html_path = ROOT / "index.html"
    s = html_path.read_text(encoding="utf-8")
    line = "const EMBEDDED_EVENTS = " + json.dumps(events, ensure_ascii=False, separators=(",", ":")) + ";"
    s2, n = re.subn(r"^const EMBEDDED_EVENTS = .*;$", lambda m: line, s, count=1, flags=re.M)
    if n == 1:
        html_path.write_text(s2, encoding="utf-8")


# ---------------------------------------------------------------- 실행
async def main():
    from playwright.async_api import async_playwright

    prev_events = {e["id"]: e for e in load_json(DATA / "events.json", [])}
    overrides = load_json(DATA / "overrides.json", {})
    keywords = overrides.get("_featuredKeywords", [])
    watch = load_json(DATA / "watch.json", {})
    sources = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            raw = await scrape_korearun(browser)
            sources["korearun"] = {"ok": True, "count": len(raw)}
        except Exception as e:
            print(f"[코리아런] 실패: {e}")
            sources["korearun"] = {"ok": False, "error": str(e)[:200]}
            raw = []

        upcoming_prev = [e for e in prev_events.values() if (e.get("eventEndDate") or e["eventDate"])[:10] >= TODAY.isoformat()]
        if len(raw) < max(5, int(len(upcoming_prev) * MIN_KEEP_RATIO)):
            await browser.close()
            print(f"수집된 대회가 너무 적어요({len(raw)}개, 어제 다가오는 대회 {len(upcoming_prev)}개). 데이터를 바꾸지 않고 멈춥니다.")
            sys.exit(1)

        events = []
        for i, r in enumerate(raw):
            ev = build_event(r, i)
            if not ev or (ev["eventDate"][:10] < TODAY.isoformat()):
                continue
            apply_overrides(ev, overrides, keywords)
            enrich_mara1080(ev)
            events.append(ev)
        sources["mara1080"] = {"ok": True, "count": sum(1 for e in events if MARA_RE.search(e.get("_official") or e["registrationUrl"]))}

        report_watch = await watch_official(browser, events, watch)
        posters = load_json(DATA / "posters.json", {})
        try:
            report_posters = await auto_posters(browser, events, posters)
        except Exception as e:  # 표지 가져오기가 실패해도 업데이트는 계속
            print(f"[표지] 실패: {e}")
            report_posters = []
        await browser.close()

    # 어제와 비교: 새 대회 / 바뀐 항목 / 사라진 대회
    # meta.json 이 아직 없으면 첫 자동 실행이라 '기준점'만 저장하고 변경으로 치지 않습니다.
    baseline = not (DATA / "meta.json").exists()
    new_list, changed_list = [], []
    new_ids = {e["id"] for e in events}
    removed_list = [e for e in upcoming_prev if e["id"] not in new_ids and e["eventDate"][:10] > TODAY.isoformat()]
    for ev in events:
        old = prev_events.get(ev["id"])
        if not old:
            ev["addedAt"] = "" if baseline else TODAY.isoformat()
            if not baseline:
                new_list.append(ev)
        else:
            ev["addedAt"] = old.get("addedAt", "")
            diffs = [] if baseline else diff_fields(old, ev)
            if diffs:
                ev.setdefault("_changes", []).extend(diffs)
                changed_list.append((ev, diffs))
        if ev.get("_changes"):
            ev["changes"] = {"date": TODAY.isoformat(), "items": ev.pop("_changes")[:8]}
        elif old and old.get("changes") and old["changes"].get("date", "") >= (TODAY - dt.timedelta(days=NEW_DAYS)).isoformat():
            ev["changes"] = old["changes"]  # 최근 일주일 동안은 변경 안내를 유지
        # 안내 문구 합치기 (사람이 쓴 문구가 먼저)
        notes = ([ev.pop("_manualNote")] if ev.get("_manualNote") else []) + ev.pop("_autoNotes", [])
        if notes:
            ev["note"] = " ".join(dict.fromkeys(notes))
        if ev.get("_official"):
            off = ev.pop("_official")
            if not any(s["url"] == off for s in ev["sources"]):
                ev["sources"].insert(0, {"name": "공식 홈페이지", "url": off})
        ev["updatedAt"] = TODAY.isoformat()
        for k in [k for k in ev if k.startswith("_")]:
            ev.pop(k)

    events.sort(key=lambda e: (e["eventDate"], e["title"]))
    image_problems = attach_images(events, posters)
    write_json(DATA / "posters.json", dict(sorted(posters.items())))
    write_json(DATA / "events.json", events)
    write_json(DATA / "watch.json", {k: v for k, v in watch.items() if k in {e["id"] for e in events}})
    write_json(DATA / "meta.json", {
        "updatedAt": NOW.isoformat(timespec="minutes"), "count": len(events),
        "new": len(new_list), "changed": len(changed_list) + len(report_watch), "sources": sources,
    })
    embed_into_html(events)

    # GitHub 이슈로 보낼 요약
    lines = []
    if new_list:
        lines.append(f"## 새 대회 {len(new_list)}개")
        lines += [f"- {e['title']} ({e['eventDate'][:10]}, {e['region']}) — 썸네일 색·★ 여부를 overrides.json 에서 확인해 주세요" for e in new_list]
    if changed_list:
        lines.append(f"\n## 정보가 바뀐 대회 {len(changed_list)}개")
        for e, diffs in changed_list:
            lines.append(f"- **{e['title']}**")
            lines += [f"  - {d}" for d in diffs]
    if removed_list and not baseline:
        lines.append(f"\n## 목록에서 사라진 대회 {len(removed_list)}개 (취소됐을 수 있어요)")
        lines += [f"- {e['title']} ({e['eventDate'][:10]})" for e in removed_list]
    if report_watch:
        lines.append(f"\n## 공식 홈페이지 문장이 바뀐 대회 {len(report_watch)}개 (사람 확인 필요)")
        for e, url, added in report_watch:
            lines.append(f"- **{e['title']}** — {url}")
            lines += [f"  - {l}" for l in added]
    if report_posters:
        lines.append(f"\n## 공식 홈페이지에서 자동으로 가져온 표지 {len(report_posters)}개 (맞는지 확인해 주세요)")
        lines.append("틀린 이미지면 관리자 페이지 → 사진 바꾸기·지우기에서 `00-poster.jpg`를 지우세요. 지운 표지는 다시 가져오지 않아요.")
        lines += [f"- **{e['title']}** — 이미지: {img} (페이지: {page})" for e, page, img in report_posters]
    if image_problems:
        lines.append(f"\n## 확인이 필요한 사진 {len(image_problems)}개")
        lines += [f"- {l}" for l in image_problems]
    report = ROOT / "report.md"
    if lines:
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif report.exists():
        report.unlink()
    print(f"완료: 대회 {len(events)}개, 새 대회 {len(new_list)}개, 변경 {len(changed_list)}개, 공식 페이지 변경 {len(report_watch)}개")


if __name__ == "__main__":
    if "--images-only" in sys.argv:
        images_only()
    else:
        asyncio.run(main())
