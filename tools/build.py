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
from openpyxl.cell.rich_text import CellRichText, TextBlock
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data.enc"
ITER = 600_000

# ===== 글자 서식 표시 =====
# 셀 안의 색·굵게·밑줄 구간을 사용자 영역 문자로 감싼다: \uE000{플래그}\uE002 … \uE001
#   플래그: r 빨강 / b 파랑 / g 초록 / B 굵게 / U 밑줄  (앱의 rich() 가 같은 규칙으로 해석)
M_OPEN, M_CLOSE, M_END = "\uE000", "\uE001", "\uE002"
MK = r"(?:\uE000[rbgBU]*\uE002|\uE001)"
MK_RE = re.compile(MK)

# [정의] (정의) [개념] (개념) [개념 정의] 같은 태그
DEF_TAG = re.compile(r"[\[\(]\s*(?:개념\s*정의|정의|개념)\s*[\]\)]")
# 다음 섹션 시작: 빈 줄, 또는 줄 첫머리의 [..] / (..) 태그 (사이에 서식 표시가 끼어 있어도 인식)
SECTION_END = re.compile(rf"\n\s*{MK}*\s*\n|\n\s*{MK}*[\[\(][^\]\)\n]{{1,25}}[\]\)]")
PARA_SPLIT = re.compile(rf"\n\s*{MK}*\s*\n")
# 기출 표기: (134회 관리), (118), 112회 모의 등
EXAM = re.compile(r"\d{3}\s*회|\(\s*\d{3}\s*\)")


def plain(s):
    """서식 표시 제거"""
    return MK_RE.sub("", s)


def clean(v):
    """셀 값을 문자열로. 앞뒤 공백 제거, 비어 있으면 ''"""
    if v is None:
        return ""
    return str(v).replace("\r\n", "\n").strip()


def color_flag(color):
    """글자 색 → r/b/g. 검정·회색·테마색(기본 글자색)은 표시 안 함"""
    if color is None or color.type != "rgb" or not isinstance(color.rgb, str) or len(color.rgb) != 8:
        return ""
    r, g, b = (int(color.rgb[i:i + 2], 16) for i in (2, 4, 6))
    if max(r, g, b) - min(r, g, b) < 60:  # 무채색
        return ""
    if r >= g and r >= b:
        return "r"
    return "g" if g > b else "b"


def font_flags(font, bold=True):
    if font is None:
        return ""
    f = color_flag(font.color)
    if bold and font.b:
        f += "B"
    if font.u and font.u != "none":
        f += "U"
    return f


def mstrip(s):
    """서식 표시는 남기고 앞뒤 공백만 제거"""
    s = re.sub(rf"^(?:{MK}|\s)+", lambda m: re.sub(r"\s", "", m.group(0)), s)
    return re.sub(rf"(?:{MK}|\s)+$", lambda m: re.sub(r"\s", "", m.group(0)), s)


def rich(cell):
    """셀 → 서식 표시가 들어간 문자열. 셀 전체 서식은 색·밑줄만 반영(전체 굵게는 무시)"""
    v = cell.value
    if v is None:
        return ""
    base = font_flags(cell.font, bold=False)
    wrap = lambda t, f: f"{M_OPEN}{f}{M_END}{t}{M_CLOSE}" if f and t.strip() else t
    if isinstance(v, CellRichText):
        out = []
        for part in v:
            if isinstance(part, TextBlock):
                out.append(wrap(part.text, font_flags(part.font)))
            else:
                out.append(wrap(str(part), base))
        s = "".join(out)
    else:
        s = wrap(str(v), base)
    return mstrip(s.replace("\r\n", "\n"))


def all_red(cell):
    """셀 글자 전체가 빨간색인지(예상토픽 표시). 공백은 무시"""
    s = rich(cell)
    rest = re.sub(r"\uE000[^\uE002]*r[^\uE002]*\uE002[^\uE001]*\uE001", "", s)
    return bool(plain(s).strip()) and not plain(rest).strip()


def one_line(s):
    return re.sub(r"\s+", " ", s).strip()


def cut(s, n):
    """글자 수(서식 표시 제외) 기준으로 자르기"""
    if len(plain(s)) <= n:
        return s
    out, count = [], 0
    for tok in re.finditer(rf"{MK}|[^\uE000\uE001]", s):
        t = tok.group(0)
        if not MK_RE.fullmatch(t):
            if count >= n - 1:
                break
            count += 1
        out.append(t)
    return balance(mstrip("".join(out))) + "…"


def lines(s):
    """줄바꿈은 살리고 줄마다 공백 정리, 빈 줄 제거 (목록형 내용 가독성 유지)
    서식 표시만 있는 줄은 버리지 않고 다음 줄 앞에 붙인다."""
    out, pending = [], ""
    for l in s.split("\n"):
        if not plain(l).strip():
            pending += "".join(MK_RE.findall(l))
            continue
        out.append(pending + one_line(l))
        pending = ""
    if pending and out:
        out[-1] += pending
    return "\n".join(out)


def balance(s):
    """잘라낸 조각의 서식 표시 짝 맞추기: 짝 없는 닫힘은 버리고, 열린 채 끝나면 닫아 줌"""
    out, depth = [], 0
    for tok in re.finditer(rf"{MK}|[^\uE000\uE001]+", s):
        t = tok.group(0)
        if t == M_CLOSE:
            if depth == 0:
                continue
            depth -= 1
        elif t.startswith(M_OPEN):
            if depth:  # 겹침은 없지만 혹시 있으면 앞 구간을 닫고 시작
                out.append(M_CLOSE)
                depth -= 1
            depth += 1
        out.append(t)
    return "".join(out) + M_CLOSE * depth


def extract_def(body):
    """내용에서 정의 문장을 뽑는다. 태그가 없으면 첫 단락."""
    return balance(_extract_def(body))


def _extract_def(body):
    m = DEF_TAG.search(body)
    if m:
        rest = body[m.end():]
        e = SECTION_END.search(rest)
        text = rest[: e.start()] if e else rest
        # 앞쪽 공백·':'·'-' 제거(서식 표시는 유지)
        text = re.sub(rf"^(?:{MK}|[\s:\-])+", lambda m: "".join(MK_RE.findall(m.group(0))), text)
        text = lines(text)
        if plain(text).strip():
            return cut(text, 220)
    # 태그 없음: 첫 번째 비어 있지 않은 단락
    for para in PARA_SPLIT.split(body):
        p = lines(para)
        if plain(p).strip():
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
    # rich_text=True: 셀 안 부분 서식을 읽음(read_only 모드에서는 지원 안 됨)
    wb = openpyxl.load_workbook(xlsx, data_only=True, rich_text=True)
    cards, used, stats = [], set(), {}
    for ws in wb.worksheets:
        rows = list(ws.iter_rows())
        if not rows:
            continue
        # P(i): 서식 없는 글자 (ID·제목·기출 판정용, 이전 버전과 같은 값) / R(i): 서식 표시 포함
        hdr = [clean(c.value) for c in rows[0]]
        label = sheet_label(ws.title)
        n = 0

        if "내용" in hdr:  # 내용 열이 있는 시트
            ci = hdr.index("내용")
            gi = hdr.index("기본오브젝트")
            ti = hdr.index("심화오브젝트")
            ni = hdr.index("비고") if "비고" in hdr else None
            ki = next((i for i, h in enumerate(hdr) if h.startswith("키워드")), None)
            for r in rows[1:]:
                P = lambda i: clean(r[i].value) if i is not None and i < len(r) else ""
                R = lambda i: rich(r[i]) if i is not None and i < len(r) else ""
                body = P(ci)
                if not body:
                    continue
                group = one_line(P(gi))
                title = one_line(P(ti)) or group
                rbody = R(ci)
                cards.append({
                    "id": card_id(label, title, body, used),
                    "s": label, "g": group, "t": title,
                    "d": extract_def(rbody), "b": rbody, "n": R(ni), "k": R(ki),
                    "x": 1 if EXAM.search(title + " " + body[:200]) else 0,
                    "p": 1 if ti < len(r) and all_red(r[ti]) else 0,  # 심화토픽명이 빨간색 = 예상토픽
                })
                n += 1

        elif ws.title == "법령":  # NO / 법 / 토픽 / 비고
            for r in rows[1:]:
                law, topic = clean(r[1].value), clean(r[2].value)
                if not (law and topic):
                    continue
                note = rich(r[3]) if len(r) > 3 else ""
                cards.append({
                    "id": card_id(label, topic, law, used),
                    "s": label, "g": "법령", "t": one_line(topic),
                    "d": one_line(law), "b": "", "n": note, "k": "", "x": 0,
                })
                n += 1

        elif ws.title == "표준":  # 구분 / 표준 / 설명
            for r in rows[1:]:
                group, std, desc = clean(r[0].value), clean(r[1].value), clean(r[2].value)
                if not (std and desc):
                    continue
                rdesc = rich(r[2])
                cards.append({
                    "id": card_id(label, std, desc, used),
                    "s": label, "g": one_line(group), "t": one_line(std),
                    "d": cut(one_line(rdesc), 220), "b": rdesc if len(desc) > 220 else "",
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


def existing_salt(out):
    try:
        return base64.b64decode(json.loads(out.read_text("utf-8"))["salt"])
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
    ap.add_argument("--out", type=Path, default=OUT, help="출력 경로(기본 docs/data.enc, 테스트 빌드용)")
    a = ap.parse_args()

    cards, stats = read_cards(a.xlsx)
    for k, v in stats.items():
        print(f"  {k:8s} {v:5d}")
    print(f"  합계     {len(cards):5d}  (예상토픽 {sum(c.get('p', 0) for c in cards)})")

    data = {"version": os.path.basename(a.xlsx), "cards": cards}
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if a.dump:
        (ROOT / "build").mkdir(exist_ok=True)
        (ROOT / "build" / "cards.json").write_bytes(raw)

    salt = None if a.new_salt else existing_salt(a.out)
    salt = salt or os.urandom(16)
    enc = encrypt(gzip.compress(raw, 9), read_password(), salt)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(enc), "utf-8")
    print(f"  → {a.out} ({a.out.stat().st_size // 1024} KB, 평문 {len(raw) // 1024} KB)")


if __name__ == "__main__":
    main()
