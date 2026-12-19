"""앱 아이콘 생성: 노랑→주황→분홍→보라 대각선 그라데이션 + 흰 선 카드 모양 + '정'"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent.parent / "docs" / "icons"
S = 1024
STOPS = [(0.0, (254, 218, 117)), (0.3, (250, 126, 30)), (0.6, (214, 41, 118)), (1.0, (110, 50, 200))]


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def grad(t):
    for (t0, c0), (t1, c1) in zip(STOPS, STOPS[1:]):
        if t <= t1:
            return lerp(c0, c1, (t - t0) / (t1 - t0))
    return STOPS[-1][1]


def main():
    img = Image.new("RGB", (S, S))
    px = img.load()
    for y in range(S):
        for x in range(S):
            # 왼쪽 아래 → 오른쪽 위 방향
            px[x, y] = grad(((x + (S - y)) / (2 * S)))

    base = img.copy()
    d = ImageDraw.Draw(img)
    w = 56  # 선 굵기
    # 뒤에 겹친 카드(얇은 선, 오프셋)
    d.rounded_rectangle((330, 180, 780, 760), radius=90, outline=(255, 236, 246), width=w // 2)
    # 앞 카드 안쪽은 배경으로 덮어 뒤 카드 선이 비치지 않게
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((244, 264, 694, 844), radius=90, fill=255)
    img.paste(base, (0, 0), mask)
    # 앞 카드
    d.rounded_rectangle((244, 264, 694, 844), radius=90, outline="white", width=w)
    font = ImageFont.truetype("C:/Windows/Fonts/malgunbd.ttf", 300)
    d.text((469, 540), "정", font=font, fill="white", anchor="mm")

    OUT.mkdir(parents=True, exist_ok=True)
    for size in (180, 192, 512):
        img.resize((size, size), Image.LANCZOS).save(OUT / f"icon-{size}.png", optimize=True)


if __name__ == "__main__":
    main()
