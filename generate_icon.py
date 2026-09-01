"""One-off: draw a flat, simple app icon (phone silhouette + download-arrow badge)
and save it as icon.ico (Windows shortcuts/taskbar) and icon.png (cross-platform
Tk window icon). Run once; the output files are committed, this script isn't
needed at runtime.
"""
from PIL import Image, ImageDraw

SIZE = 256
BG = (58, 130, 168)       # muted teal-blue, flat
PHONE_BODY = (255, 255, 255)
PHONE_SCREEN = (223, 238, 244)
BADGE_BG = (64, 176, 108)  # green, "download complete" association
BADGE_ARROW = (255, 255, 255)


def draw_icon():
    img = Image.new('RGBA', (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # rounded-square flat background
    d.rounded_rectangle([0, 0, SIZE - 1, SIZE - 1], radius=56, fill=BG)

    # phone body, centered, slightly left to leave room for the badge
    pw, ph = 96, 168
    px, py = SIZE // 2 - pw // 2 - 14, SIZE // 2 - ph // 2
    d.rounded_rectangle([px, py, px + pw, py + ph], radius=18, fill=PHONE_BODY)
    d.rounded_rectangle([px + 8, py + 14, px + pw - 8, py + ph - 24], radius=6, fill=PHONE_SCREEN)
    d.ellipse([px + pw // 2 - 6, py + ph - 16, px + pw // 2 + 6, py + ph - 4], fill=BG)

    # download-arrow badge, bottom-right, overlapping the phone corner
    bx, by, br = SIZE - 92, SIZE - 92, 60
    d.ellipse([bx - br, by - br, bx + br, by + br], fill=BADGE_BG)
    ax = bx
    d.line([(ax, by - 26), (ax, by + 14)], fill=BADGE_ARROW, width=10)
    d.polygon([(ax - 20, by), (ax + 20, by), (ax, by + 26)], fill=BADGE_ARROW)

    return img


def main():
    img = draw_icon()
    img.save('icon.png')
    img.save('icon.ico', sizes=[(16, 16), (32, 32), (48, 48), (128, 128), (256, 256)])
    print('wrote icon.png and icon.ico')


if __name__ == '__main__':
    main()
