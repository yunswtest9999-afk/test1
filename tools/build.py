"""엑셀 → 카드 JSON → gzip → AES-GCM 암호화 → docs/data.enc

사용법 (PowerShell):
    python tools/build.py "<엑셀 파일 경로>"
비밀번호는 실행 중에 입력(화면에 안 보임). 환경변수 CARDS_PW 가 있으면 그것을 사용.

- 평문 카드 데이터는 저장소에 남기지 않는다. --dump 를 주면 build/cards.json 에만 쓴다(.gitignore 대상).
- 기존 docs/data.enc 가 있으면 그 salt 를 재사용한다.
  → 비밀번호가 같으면 폰에 저장된 키가 그대로 맞아서, 엑셀을 갱신해도 비밀번호를 다시 입력하지 않아도 된다.
"""
import argparse
import base64
import getpass
import gzip
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import openpyxl
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data.enc"
ITER = 600_000

# [정의] (정의) [개념] (개념) [개념 정의] 같은 태그
DEF_TAG = re.compile(r"[\[\(]\s*(?:개념\s*정의|정의|개념)\s*[\]\)]")
# 다음 섹션 시작: 빈 줄, 또는 줄 첫머리의 [..] / (..) 태그
SECTION_END = re.compile(r"\n\s*\n|\n\s*[\[\(][^\]\)\n]{1,25}[\]\)]")
# 기출 표기: (134회 관리), (118), 112회 모의 등
EXAM = re.compile(r"\d{3}\s*회|\(\s*\d{3}\s*\)")


def clean(v):
    """셀 값을 문자열로. 앞뒤 공백 제거, 비어 있으면 ''"""
    if v is None:
        return ""
    return str(v).replace("\r\n", "\n").strip()


def one_line(s):
    return re.sub(r"\s+", " ", s).strip()


def cut(s, n):
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def lines(s):
    """줄바꿈은 살리고 줄마다 공백 정리, 빈 줄 제거 (목록형 내용 가독성 유지)"""
    return "\n".join(one_line(l) for l in s.split("\n") if l.strip())


def extract_def(body):
    """내용에서 정의 문장을 뽑는다. 태그가 없으면 첫 단락."""
    m = DEF_TAG.search(body)
    if m:
        rest = body[m.end():]
        e = SECTION_END.search(rest)
        text = rest[: e.start()] if e else rest
        text = lines(text.lstrip(" :-\n"))
        if text:
            return cut(text, 220)
    # 태그 없음: 첫 번째 비어 있지 않은 단락
    for para in re.split(r"\n\s*\n", body):
        p = lines(para)
        if p:
            return cut(p, 180)
    return ""


def card_id(sheet, title, body, used):
    h = hashlib.sha1(f"{sheet}|{title}|{body[:200]}".encode("utf-8")).hexdigest()[:10]
    cid, i = h, 1
    while cid in used:  # 제목·내용 앞부분까지 같은 중복 행
        i += 1
        cid = f"{h}-{i}"
    used.add(cid)
    return cid


def sheet_label(name):
    # "01.SW" → "SW"
    return re.sub(r"^\d+\.\s*", "", name)


def read_cards(xlsx):
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    cards, used, stats = [], set(), {}
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue
        hdr = [clean(h) for h in rows[0]]
        label = sheet_label(ws.title)
        n = 0

        if "내용" in hdr:  # 내용 열이 있는 시트
            ci = hdr.index("내용")
            gi = hdr.index("기본오브젝트")
            ti = hdr.index("심화오브젝트")
            ni = hdr.index("비고") if "비고" in hdr else None
            ki = next((i for i, h in enumerate(hdr) if h.startswith("키워드")), None)
            for r in rows[1:]:
                body = clean(r[ci]) if ci < len(r) else ""
                if not body:
                    continue
                group = one_line(clean(r[gi]))
                title = one_line(clean(r[ti])) or group
                note = clean(r[ni]) if ni is not None and ni < len(r) else ""
                kw = clean(r[ki]) if ki is not None and ki < len(r) else ""
                cards.append({
                    "id": card_id(label, title, body, used),
                    "s": label, "g": group, "t": title,
                    "d": extract_def(body), "b": body, "n": note, "k": kw,
                    "x": 1 if EXAM.search(title + " " + body[:200]) else 0,
                })
                n += 1

        elif ws.title == "법령":  # NO / 법 / 토픽 / 비고
            for r in rows[1:]:
                law, topic = clean(r[1]), clean(r[2])
                if not (law and topic):
                    continue
                note = clean(r[3]) if len(r) > 3 else ""
                cards.append({
                    "id": card_id(label, topic, law, used),
                    "s": label, "g": "법령", "t": one_line(topic),
                    "d": one_line(law), "b": "", "n": note, "k": "", "x": 0,
                })
                n += 1

        elif ws.title == "표준":  # 구분 / 표준 / 설명
            for r in rows[1:]:
                group, std, desc = clean(r[0]), clean(r[1]), clean(r[2])
                if not (std and desc):
                    continue
                cards.append({
                    "id": card_id(label, std, desc, used),
                    "s": label, "g": one_line(group), "t": one_line(std),
                    "d": cut(one_line(desc), 220), "b": desc if len(desc) > 220 else "",
                    "n": "", "k": "", "x": 0,
                })
                n += 1
        else:
            print(f"  [건너뜀] 알 수 없는 시트 구조: {ws.title}", file=sys.stderr)
            continue
        stats[label] = n
    return cards, stats


def read_password():
    pw = os.environ.get("CARDS_PW")
    if pw:
        return pw
    pw = getpass.getpass("비밀번호: ")
    if pw != getpass.getpass("비밀번호 확인: "):
        sys.exit("비밀번호가 서로 다릅니다.")
    if len(pw) < 8:
        sys.exit("비밀번호는 8자 이상으로 해 주세요.")
    return pw


def existing_salt():
    try:
        return base64.b64decode(json.loads(OUT.read_text("utf-8"))["salt"])
    except Exception:
        return None


def encrypt(payload: bytes, password: str, salt: bytes):
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER).derive(password.encode("utf-8"))
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, payload, None)  # ct||tag (WebCrypto AES-GCM 과 같은 형식)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return {"v": 1, "iter": ITER, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("xlsx")
    ap.add_argument("--dump", action="store_true", help="build/cards.json 에 평문 저장(확인용)")
    ap.add_argument("--new-salt", action="store_true", help="salt 새로 생성(폰에서 비밀번호 재입력 필요)")
    a = ap.parse_args()

    cards, stats = read_cards(a.xlsx)
    for k, v in stats.items():
        print(f"  {k:8s} {v:5d}")
    print(f"  합계     {len(cards):5d}")

    data = {"version": os.path.basename(a.xlsx), "cards": cards}
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if a.dump:
        (ROOT / "build").mkdir(exist_ok=True)
        (ROOT / "build" / "cards.json").write_bytes(raw)

    salt = None if a.new_salt else existing_salt()
    salt = salt or os.urandom(16)
    enc = encrypt(gzip.compress(raw, 9), read_password(), salt)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(enc), "utf-8")
    print(f"  → {OUT} ({OUT.stat().st_size // 1024} KB, 평문 {len(raw) // 1024} KB)")


if __name__ == "__main__":
    main()
