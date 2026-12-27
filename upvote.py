#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
윈도우포럼(windowsforum.kr) 특정 닉네임 댓글 추천 (+ 선택: 새 글에 댓글 달기)

- 나스 도커: WF_INTERVAL_MIN 마다 계속 돕니다.
- 깃허브 액션: WF_ONCE=1 이면 한 바퀴만 돌고 끝납니다.
- 닉네임 목록은 config.json 에서 읽습니다 (폰 제어판이나 깃허브에서 고칠 수 있음).

환경변수:
  WF_ID            윈도우포럼 아이디 (필수)
  WF_PW            윈도우포럼 비밀번호 (필수)
  WF_NICK          닉네임 (쉼표로 여러 개, 선택 — config.json 과 합쳐짐)
  WF_CONFIG        config.json 경로 (기본 /data/config.json)
  WF_INTERVAL_MIN  몇 분마다 확인할지 (기본 60)
  WF_HOURS         최근 몇 시간 안에 올라온 글만 볼지 (기본 24)
  WF_DRY_RUN       1 이면 실제로 누르지 않고 대상만 출력 (기본 0)
  WF_ONCE          1 이면 한 바퀴만 돌고 종료 (깃허브 액션용, 기본 0)
  WF_STATE_FILE    이미 추천한 댓글 번호 저장 파일 (기본 /data/state.json)
  NTFY_TOPIC       ntfy.sh 주제 이름 (폰 알림, 선택)
  TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID   텔레그램 알림 (선택)
"""

import json
import logging
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from bs4 import BeautifulSoup

BASE = "https://windowsforum.kr"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wf-upvote")


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


ID = env("WF_ID")
PW = env("WF_PW")
INTERVAL_MIN = int(env("WF_INTERVAL_MIN", "60") or 60)
HOURS = float(env("WF_HOURS", "24") or 24)
DRY = env("WF_DRY_RUN", "0") == "1"
ONCE = env("WF_ONCE", "0") == "1"
STATE_FILE = env("WF_STATE_FILE", "/data/state.json")
CONFIG_FILE = env("WF_CONFIG", "/data/config.json")
NTFY_TOPIC = env("NTFY_TOPIC")
TG_TOKEN = env("TELEGRAM_BOT_TOKEN")
TG_CHAT = env("TELEGRAM_CHAT_ID")


# ---------------------------------------------------------------- 설정 파일
def load_config():
    cfg = {"nicknames": [], "comment": {"enabled": False, "text": ""}, "schedule": {"interval_min": 0}}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            cfg["nicknames"] = [str(x).strip() for x in d.get("nicknames", []) if str(x).strip()]
            c = d.get("comment") or {}
            cfg["comment"] = {
                "enabled": bool(c.get("enabled")),
                "text": str(c.get("text") or "").strip(),
            }
            s = d.get("schedule") or {}
            try:
                cfg["schedule"]["interval_min"] = int(s.get("interval_min") or 0)
            except Exception:
                cfg["schedule"]["interval_min"] = 0
    except Exception:
        pass
    for n in [x.strip() for x in env("WF_NICK").split(",") if x.strip()]:
        if n not in cfg["nicknames"]:
            cfg["nicknames"].append(n)
    return cfg


# ---------------------------------------------------------------- 폰 알림
def notify(text):
    if NTFY_TOPIC:
        try:
            requests.post(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=text.encode("utf-8"),
                headers={"Title": "WindowsForum"},
                timeout=15,
            )
        except Exception as e:
            log.warning("ntfy 알림 실패: %s", e)
    if TG_TOKEN and TG_CHAT:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": text},
                timeout=15,
            )
        except Exception as e:
            log.warning("텔레그램 알림 실패: %s", e)


# ---------------------------------------------------------------- 상태 저장
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("voted", [])
                d.setdefault("commented", [])
                return d
    except Exception:
        pass
    return {"voted": [], "commented": []}


def save_state(state):
    folder = os.path.dirname(STATE_FILE) or "."
    os.makedirs(folder, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- 로그인
def login(session):
    form_url = f"{BASE}/index.php?mid=home&act=dispMemberLoginForm"
    r0 = session.get(form_url, timeout=20)
    # 실제 로그인 폼의 숨은 항목(xe_validator_id 등)을 그대로 읽어 와서 보냅니다. 캡차는 없습니다.
    data = {}
    m = re.search(r"<form[^>]*procMemberLogin[^>]*>(.*?)</form>", r0.text or "", re.S)
    if m:
        for tag in re.findall(r"<input[^>]+>", m.group(1)):
            nm = re.search(r'name="([^"]+)"', tag)
            if not nm:
                continue
            name = nm.group(1)
            if name in ("user_id", "password"):
                continue
            vm = re.search(r'value="([^"]*)"', tag)
            data[name] = (vm.group(1) if vm else "").replace("&amp;", "&")
    data.setdefault("act", "procMemberLogin")
    data.setdefault("mid", "home")
    data["user_id"] = ID
    data["password"] = PW
    r = session.post(
        f"{BASE}/index.php?act=procMemberLogin",
        data=data,
        headers={"Referer": form_url, "Origin": BASE},
        timeout=20,
        allow_redirects=True,
    )
    page = session.get(f"{BASE}/index.php?mid=free", timeout=20).text
    ok = ("dispMemberLogout" in page) or ("fo_login_widget" not in page)
    if not ok:
        msg = ""
        mm = re.search(r'<div class="message error">\s*<p>([^<]+)', r.text or "")
        if mm:
            msg = " — " + mm.group(1).strip()
        log.warning("로그인 확인 실패%s (응답 일부: %s)", msg, (r.text or "")[:120].replace("\n", " "))
    return ok


# ---------------------------------------------------------------- 최근 글 목록
def rss_docs(session):
    r = session.get(f"{BASE}/rss", timeout=20)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    docs = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        m = re.match(r"https?://windowsforum\.kr/([A-Za-z0-9_]+)/(\d+)", link)
        if not m:
            continue
        dt = None
        try:
            dt = parsedate_to_datetime(item.findtext("pubDate") or "")
        except Exception:
            pass
        docs.append({"board": m.group(1), "doc": m.group(2), "url": link, "dt": dt})
    return docs


# ---------------------------------------------------------------- 글 한 장 분석
def scan_doc(session, url):
    """글쓴이와, 그 글에 달린 댓글 중 닉네임이 일치하는 것들을 돌려줍니다."""
    r = session.get(url, timeout=20)
    soup = BeautifulSoup(r.text, "html.parser")

    doc_author = None
    for a in soup.find_all("a", class_=re.compile(r"^member_\d+$")):
        if a.find_parent("li", class_="fbItem"):
            continue
        doc_author = a.get_text(strip=True)
        break

    hits = []
    for li in soup.select('li.fbItem[id^="comment_"]'):
        a = li.select_one("h3.author > a")
        if not a:
            continue
        srl = (li.get("id") or "").replace("comment_", "", 1)
        has_btn = False
        for el in li.find_all(attrs={"onclick": True}):
            if "procCommentVoteUp" in (el.get("onclick") or ""):
                has_btn = True
                break
        if not has_btn:
            for el in li.find_all(["a", "button"]):
                txt = el.get_text(" ", strip=True)
                if txt.startswith("추천") and "비추천" not in txt:
                    has_btn = True
                    break
        hits.append({"comment_srl": srl, "author": a.get_text(strip=True), "has_button": has_btn})
    return doc_author, hits


def vote(session, url, comment_srl, document_srl):
    r = session.post(
        url,
        data={
            "module": "comment",
            "act": "procCommentVoteUp",
            "target_srl": comment_srl,
            "document_srl": document_srl,
        },
        headers={"Referer": url, "X-Requested-With": "XMLHttpRequest"},
        timeout=20,
        allow_redirects=True,
    )
    return r.status_code, (r.text or "")[:100].replace("\n", " ")


def post_comment(session, url, document_srl, content):
    r = session.post(
        url,
        data={
            "module": "comment",
            "act": "procCommentInsert",
            "document_srl": document_srl,
            "comment_srl": "0",
            "parent_srl": "0",
            "content": content,
        },
        headers={"Referer": url},
        timeout=20,
        allow_redirects=True,
    )
    return r.status_code, (r.text or "")[:100].replace("\n", " ")


# ---------------------------------------------------------------- 한 바퀴
def run_cycle():
    cfg = load_config()
    names = set(cfg["nicknames"])
    if not names:
        log.warning("닉네임이 비어 있어요. config.json 이나 WF_NICK 에 넣어 주세요.")
        return 0

    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    if not login(session):
        log.error("로그인 실패 — WF_ID / WF_PW 를 확인해 주세요.")
        return 0

    state = load_state()
    voted = set(state.get("voted", []))
    commented = set(state.get("commented", []))
    n_vote, n_comment = 0, 0

    docs = rss_docs(session)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=HOURS)
    targets = [d for d in docs if d["dt"] is None or d["dt"] >= cutoff]
    log.info("최근 %.0f시간 글 %d개를 확인합니다 (닉네임 %s)", HOURS, len(targets), ", ".join(sorted(names)))

    for d in targets:
        try:
            doc_author, hits = scan_doc(session, d["url"])
        except Exception as e:
            log.warning("글을 못 열었어요 %s (%s)", d["url"], e)
            continue

        for h in hits:
            if h["author"] not in names:
                continue
            if h["comment_srl"] in voted:
                continue
            if not h["has_button"]:
                log.info("댓글 %s — 추천 버튼이 없어 건너뜁니다", h["comment_srl"])
                continue
            if DRY:
                log.info("[연습 모드] 댓글 %s 를 추천할 대상입니다", h["comment_srl"])
                continue
            code, body = vote(session, d["url"], h["comment_srl"], d["doc"])
            log.info("댓글 %s 추천 요청 → HTTP %s %s", h["comment_srl"], code, body[:60])
            voted.add(h["comment_srl"])
            n_vote += 1
            state["voted"] = sorted(voted)
            save_state(state)
            time.sleep(random.uniform(2.0, 4.5))

        # 선택 기능: 그 닉네임이 쓴 새 글에 댓글 달기
        c = cfg["comment"]
        if c["enabled"] and c["text"] and doc_author in names and d["doc"] not in commented:
            if DRY:
                log.info("[연습 모드] 글 %s 에 댓글을 달 대상입니다", d["doc"])
            else:
                code, body = post_comment(session, d["url"], d["doc"], c["text"])
                log.info("글 %s 댓글 요청 → HTTP %s %s", d["doc"], code, body[:60])
                commented.add(d["doc"])
                n_comment += 1
                state["commented"] = sorted(commented)
                save_state(state)
                time.sleep(random.uniform(2.0, 4.5))

        time.sleep(random.uniform(1.0, 2.5))

    if n_vote or n_comment:
        parts = []
        if n_vote:
            parts.append(f"추천 {n_vote}개")
        if n_comment:
            parts.append(f"댓글 {n_comment}개")
        msg = f"윈도우포럼: {' · '.join(parts)} 완료 ({', '.join(sorted(names))})"
        log.info(msg)
        notify(msg)
    return n_vote + n_comment


def main():
    if not (ID and PW):
        sys.exit("WF_ID / WF_PW 환경변수를 넣어 주세요.")

    if ONCE:
        log.info("한 바퀴 실행%s", " (연습 모드)" if DRY else "")
        run_cycle()
        return

    log.info("시작 — %d분마다 확인%s", INTERVAL_MIN, " (연습 모드)" if DRY else "")
    while True:
        try:
            run_cycle()
        except Exception as e:
            log.exception("실행 중 오류: %s", e)
        cfg = load_config()
        minutes = cfg["schedule"]["interval_min"] or INTERVAL_MIN
        log.info("다음 확인까지 %d분 쉬어요", minutes)
        time.sleep(max(1, minutes) * 60)


if __name__ == "__main__":
    main()
