# -*- coding: utf-8 -*-
"""
병무청 사회복무요원 공고/신청 감시기

- 병무청 공지사항(본청 + 지방청)에서 '사회복무' 관련 새 글을 찾는다.
- 병무민원포털 메뉴에서 '사회복무' 신청 메뉴가 새로 열리면(예: 본인선택 '신청') 감지한다.
- 새 항목이 있으면 이메일을 보내고, 대시보드용 docs/data.json 을 갱신한다.

표준 라이브러리만 사용하므로 별도 설치가 필요 없다.
환경변수(이메일 알림용, GitHub Secrets 로 설정):
  GMAIL_USER          보내는 Gmail 주소
  GMAIL_APP_PASSWORD  Gmail 앱 비밀번호(16자리)
  MAIL_TO             받는 주소(쉼표로 여러 개 가능, 비우면 GMAIL_USER)
"""
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.header import Header

KST = timezone(timedelta(hours=9))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "docs", "data.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

MMA = "https://www.mma.go.kr"
PORTAL = "https://mwpt.mma.go.kr/caisBMHS/index_mwps.jsp"

# 감시할 게시판: (이름, mc, gesipan_id)
BOARDS = [
    ("병무청 공지사항", "usr0000379", "2"),
    ("지방청 공지사항", "usr0000053", "16"),
]
# 게시판 서버 검색어(제목 검색)
SEARCH_WORDS = ["사회복무", "본인선택"]

# 최종 제목 필터: 이 중 하나라도 들어가면 '관련 공고'
MUST_ANY = ["사회복무"]
# 강조(수시/본인선택 등)
HOT_WORDS = ["수시", "본인선택", "추가", "잔여", "재학생입영"]

# 이메일을 받을 지역. 지방청 공고 제목 앞의 [인천] 같은 표시로 판단한다.
# 지역 표시가 없는 병무청 본청(전국) 공고와 민원포털 신청 메뉴 알림은 항상 받는다.
# 모든 지역을 받으려면 빈 목록 [] 으로 두면 된다. 예: ["인천", "서울"]
MY_REGIONS = ["인천"]

MAX_KEEP = 300        # 기억해 둘 관련 공고 수(검색 결과보다 넉넉해야 중복 알림이 없음)
FAIL_ALERT_AT = 12     # 연속 실패 n회(약 2시간)면 이메일로 알림


# ---------------------------------------------------------------- HTTP
def http(url, data=None, retries=3):
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers={
                "User-Agent": UA,
                "Accept-Language": "ko-KR,ko;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url} 접속 실패: {last}")


def clean(s):
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- 공지사항
ROW_RE = re.compile(
    r'<tr[^>]*>(?P<row>.*?)</tr>', re.S)
LINK_RE = re.compile(
    r'href="boardView\.do\?(?P<q>[^"]*?gsgeul_no=(?P<no>\d+)[^"]*)"[^>]*>(?P<title>.*?)</a>', re.S)
DATE_RE = re.compile(r'(\d{4}-\d{2}-\d{2})')


def list_board(board_name, mc, gid, word):
    page = http(f"{MMA}/board/boardList.do", {
        "mc": mc, "gesipan_id": gid, "searchCondition": "gsgjemok_nm",
        "searchKeyword": word, "pageIndex": "1", "pageUnit": "20",
    })
    tb = page.find("<tbody")
    if tb < 0:
        raise RuntimeError(f"{board_name}: 게시판 형식이 바뀐 것 같습니다(tbody 없음)")
    out = []
    for m in ROW_RE.finditer(page[tb:]):
        row = m.group("row")
        lk = LINK_RE.search(row)
        if not lk:
            continue
        d = DATE_RE.search(row[lk.end():])
        # 지방청 게시판은 글마다 실제 게시판 번호(gesipan_id)가 달라서 링크의 값을 그대로 쓴다
        q = urllib.parse.parse_qs(html.unescape(lk.group("q")))
        real_gid = (q.get("gesipan_id") or [gid])[0]
        params = {"gesipan_id": real_gid, "gsgeul_no": lk.group("no"), "mc": mc}
        for k in ("jbc_gonggibodo",):
            if q.get(k):
                params[k] = q[k][0]
        out.append({
            "id": lk.group("no"),
            "no": lk.group("no"),
            "board": board_name,
            "title": clean(lk.group("title")),
            "date": d.group(1) if d else "",
            "url": f"{MMA}/board/boardView.do?" + urllib.parse.urlencode(params),
        })
    return out


VIEW_TITLE_RE = re.compile(r'<th[^>]*>\s*제목\s*</th>\s*<td[^>]*>(.*?)</td>', re.S)


def full_title(item):
    """목록 제목은 '...'으로 잘리므로 상세 페이지에서 전체 제목을 가져온다."""
    if not item["title"].endswith("..."):
        return item["title"]
    try:
        m = VIEW_TITLE_RE.search(http(item["url"]))
        if m and clean(m.group(1)):
            full = clean(m.group(1))
            tag = re.match(r"\[[^\]]+\]\s*", item["title"])   # [강원] 같은 지역 표시 유지
            if tag and not full.startswith("["):
                full = tag.group(0) + full
            return full
    except Exception:
        pass
    return item["title"]


# ---------------------------------------------------------------- 민원포털 메뉴
MENU_OBJ_RE = re.compile(r'\{"page_line"[^{}]*\}')


def portal_menus():
    page = http(PORTAL)
    items = {}
    for m in MENU_OBJ_RE.finditer(page):
        o = m.group(0)
        path = re.search(r'"menu_mn_path":"([^"]*)"', o)
        no = re.search(r'"menu_no":"(\d+)"', o)
        use = re.search(r'"sayong_yn":"([^"]*)"', o)
        if not (path and no):
            continue
        p = path.group(1)
        if "|사회복무|" not in p:
            continue
        if use and use.group(1) != "Y":
            continue
        name = " > ".join(p.split("|")[3:])
        items[no.group(1)] = {
            "no": no.group(1),
            "name": name,
            "url": f"{PORTAL}?menuNo={no.group(1)}",
        }
    if not items:
        raise RuntimeError("민원포털: 사회복무 메뉴를 찾지 못했습니다(형식 변경 가능)")
    return items


# ---------------------------------------------------------------- 이메일
def send_mail(subject, body_html):
    user = os.environ.get("GMAIL_USER", "").strip()
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    to = os.environ.get("MAIL_TO", "").strip() or user
    if not (user and pw):
        print("[메일] GMAIL_USER / GMAIL_APP_PASSWORD 가 없어 메일을 보내지 않습니다.")
        return False
    msg = MIMEText(body_html, "html", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = user
    msg["To"] = to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        s.sendmail(user, [a.strip() for a in to.split(",") if a.strip()], msg.as_string())
    print(f"[메일] 발송 완료 → {to}")
    return True


def dashboard_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return ""


def mail_body(new_notices, new_menus):
    parts = ["<div style='font-family:sans-serif;font-size:15px;line-height:1.6'>"]
    if new_menus:
        parts.append("<h2 style='color:#c62828'>🚨 민원포털에 사회복무 신청 메뉴가 새로 열렸어요</h2><ul>")
        for m in new_menus:
            parts.append(f"<li><a href='{m['url']}'><b>{html.escape(m['name'])}</b></a></li>")
        parts.append("</ul>")
    if new_notices:
        parts.append("<h2>📢 새 사회복무요원 공고</h2><ul>")
        for n in new_notices:
            hot = " 🔥" if n.get("hot") else ""
            parts.append(
                f"<li><a href='{n['url']}'><b>{html.escape(n['title'])}</b></a>{hot}"
                f"<br><small>{n['board']} · {n['date']}</small></li>")
        parts.append("</ul>")
    parts.append(
        f"<p><a href='{PORTAL}?menuNo=11324' style='display:inline-block;padding:12px 18px;"
        "background:#1565c0;color:#fff;border-radius:8px;text-decoration:none'>"
        "본인선택(선발) 신청 페이지 열기</a></p>")
    d = dashboard_url()
    if d:
        parts.append(f"<p><a href='{d}'>내 대시보드 열기</a></p>")
    parts.append("<p style='color:#888;font-size:12px'>신청은 병무청 본인인증 후 직접 진행하세요.</p></div>")
    return "".join(parts)


# ---------------------------------------------------------------- 메인
def region_ok(title):
    """[인천] 같은 지역 표시가 MY_REGIONS 에 있거나, 지역 표시가 없는(전국) 공고면 True."""
    if not MY_REGIONS:
        return True
    m = re.match(r"\s*\[([^\]]+)\]", title)
    if not m:
        return True
    return any(r in m.group(1) for r in MY_REGIONS)


def load_state():
    try:
        with open(DATA_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def main():
    dry = "--dry" in sys.argv          # 메일 안 보내고 결과만 출력
    test_mail = "--test-mail" in sys.argv
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")

    if test_mail:
        send_mail("[사회복무 알리미] 테스트 메일",
                  "<p>알림 설정이 잘 됐어요! 새 공고가 뜨면 이렇게 메일이 와요.</p>" + mail_body([], []))
        return

    st = load_state()
    first_run = not st.get("notices") and not st.get("menus")
    known = {n["id"]: n for n in st.get("notices", [])}
    errors = []

    # 1) 공지사항
    found = {}
    for bname, mc, gid in BOARDS:
        for w in SEARCH_WORDS:
            try:
                for it in list_board(bname, mc, gid, w):
                    found.setdefault(it["id"], it)
            except Exception as e:
                errors.append(str(e))

    new_notices = []
    for nid, it in found.items():
        if nid in known:
            continue
        it["title"] = full_title(it)
        if not any(k in it["title"] for k in MUST_ANY):
            # 관련 없는 글도 기억해 두어 상세 페이지를 반복 조회하지 않음
            it["related"] = False
        else:
            it["related"] = True
            it["hot"] = any(k in it["title"] for k in HOT_WORDS)
            it["seen_at"] = "" if first_run else now
            new_notices.append(it)
        known[nid] = it

    # 2) 민원포털 메뉴
    old_menus = st.get("menus", {})
    new_menus = []
    try:
        menus = portal_menus()
        for no, m in menus.items():
            if no not in old_menus:
                if old_menus:          # 처음 기준을 잡을 때는 알리지 않음
                    m["seen_at"] = now
                    new_menus.append(m)
                else:
                    m["seen_at"] = ""
            else:
                m["seen_at"] = old_menus[no].get("seen_at", "")
    except Exception as e:
        errors.append(str(e))
        menus = old_menus

    # 저장할 공고 목록: 관련 공고는 최신순으로, 무관한 글은 id만 기억
    related = sorted([n for n in known.values() if n.get("related")],
                     key=lambda n: (n.get("date", ""), int(n.get("no", 0))), reverse=True)[:MAX_KEEP]
    unrelated = [n for n in known.values() if not n.get("related")][-300:]

    fails = st.get("consecutive_failures", 0)
    fails = fails + 1 if errors else 0

    st.update({
        "last_checked": now,
        "ok": not errors,
        "errors": errors,
        "consecutive_failures": fails,
        "notices": related + unrelated,
        "menus": menus,
    })
    if new_notices or new_menus:
        st["last_new_at"] = now
    save_state(st)

    print(f"[{now}] 관련 공고 {len(related)}건, 새 공고 {len(new_notices)}건, "
          f"사회복무 메뉴 {len(menus)}개(새 {len(new_menus)}개), 오류 {len(errors)}건")
    for n in new_notices:
        print("  NEW 공고:", n["title"], n["url"])
    for m in new_menus:
        print("  NEW 메뉴:", m["name"], m["url"])
    for e in errors:
        print("  오류:", e)

    if dry:
        return
    if first_run:
        print("첫 실행: 현재 목록을 기준으로 저장만 하고 메일은 보내지 않습니다.")
        return
    skipped = [n for n in new_notices if not region_ok(n["title"])]
    new_notices = [n for n in new_notices if region_ok(n["title"])]
    for n in skipped:
        print("  (다른 지역이라 메일 생략):", n["title"])
    if new_notices or new_menus:
        tag ="🚨 신청 메뉴 오픈" if new_menus else ("🔥 수시/본인선택 공고" if any(n.get("hot") for n in new_notices) else "새 공고")
        first = (new_menus[0]["name"] if new_menus else new_notices[0]["title"])
        send_mail(f"[사회복무 알리미] {tag}: {first}", mail_body(new_notices, new_menus))
    if fails == FAIL_ALERT_AT:
        send_mail("[사회복무 알리미] ⚠️ 병무청 사이트 확인 실패",
                  "<p>약 2시간째 병무청 사이트를 읽지 못하고 있어요. 사이트 점검 중이거나 구조가 바뀌었을 수 있어요.</p><pre>"
                  + html.escape("\n".join(errors)) + "</pre>")


if __name__ == "__main__":
    main()
