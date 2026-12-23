"""生成 Windows 托盘使用的多尺寸 mrec.ico。"""

from pathlib import Path

from PIL import Image, ImageDraw


def draw_icon() -> Image.Image:
    scale = 4
    size = 256 * scale
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def rect(box: tuple[int, int, int, int], radius: int, fill: tuple[int, int, int, int]) -> None:
        draw.rounded_rectangle(tuple(value * scale for value in box), radius=radius * scale, fill=fill)

    rect((8, 8, 248, 248), 54, (22, 70, 62, 255))
    rect((16, 16, 240, 240), 47, (28, 84, 74, 255))
    bars = ((48, 98, 70, 158), (88, 74, 110, 182), (128, 58, 150, 198), (168, 82, 190, 174))
    for left, top, right, bottom in bars:
        rect((left, top, right, bottom), 11, (247, 241, 227, 255))
    draw.ellipse(
        tuple(value * scale for value in (198, 52, 226, 80)),
        fill=(234, 116, 69, 255),
    )
    return image.resize((256, 256), Image.Resampling.LANCZOS)


def main() -> None:
    output = Path(__file__).resolve().parents[1] / "mrec" / "assets" / "mrec.ico"
    output.parent.mkdir(parents=True, exist_ok=True)
    icon = draw_icon()
    icon.save(
        output,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)],
    )
    print(f"wrote {output} ({output.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
