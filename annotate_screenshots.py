"""One-off: annotate the real screenshots with numbered markers + a legend strip
for the README. Run once; output goes to docs/. Not needed at runtime.
"""
import os

from PIL import Image, ImageDraw, ImageFont

SRC1 = r'C:\Users\Bertrand\AppData\Local\Packages\MicrosoftWindows.Client.CBS_cw5n1h2txyewy\TempState\ScreenClip\{49CF27D1-9058-4658-903C-9A2A90302B48}.png'
SRC2 = r'C:\Users\Bertrand\AppData\Local\Packages\MicrosoftWindows.Client.CBS_cw5n1h2txyewy\TempState\ScreenClip\{7AECA794-1F87-4739-B29B-289860F6BC2C}.png'
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs')

HIGHLIGHT = (216, 67, 21)
LEGEND_BG = (255, 255, 255)
LEGEND_TEXT = (30, 30, 30)


def font(size):
    try:
        return ImageFont.truetype('segoeui.ttf', size)
    except OSError:
        return ImageFont.load_default()


def marker(draw, center, number):
    x, y = center
    r = 13
    draw.ellipse([x - r, y - r, x + r, y + r], fill=HIGHLIGHT, outline=(255, 255, 255), width=2)
    f = font(16)
    tb = draw.textbbox((0, 0), str(number), font=f)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    draw.text((x - tw / 2 - tb[0], y - th / 2 - tb[1]), str(number), fill=(255, 255, 255), font=f)


def with_legend(img, entries):
    """entries: list of (number, text). Appends a white legend strip below the image."""
    f = font(15)
    pad = 10
    line_h = 22
    w, h = img.size
    legend_h = pad * 2 + line_h * len(entries)
    out = Image.new('RGB', (w, h + legend_h), LEGEND_BG)
    out.paste(img, (0, 0))
    d = ImageDraw.Draw(out)
    y = h + pad
    for number, text in entries:
        marker(d, (pad + 12, y + 10), number)
        d.text((pad + 32, y + 2), text, fill=LEGEND_TEXT, font=f)
        y += line_h
    return out


def main():
    os.makedirs(OUT_DIR, exist_ok=True)

    # 1. Clean hero shot for the top of the README - no annotation
    img1 = Image.open(SRC1).convert('RGB')
    img1.save(os.path.join(OUT_DIR, 'screenshot-list.png'))

    # 2. Same screenshot, marker on the preview pane
    img2 = img1.copy()
    d = ImageDraw.Draw(img2)
    marker(d, (798, 108), 1)
    out2 = with_legend(img2, [(1, 'Preview pane - click any photo to see it here, decoded in memory only')])
    out2.save(os.path.join(OUT_DIR, 'screenshot-preview.png'))

    # 3. Transfer-in-progress shot, markers + legend
    img3 = Image.open(SRC2).convert('RGB')
    d = ImageDraw.Draw(img3)
    marker(d, (15, 33), 1)     # live status line
    marker(d, (122, 79), 2)    # Cancel button
    marker(d, (192, 79), 3)    # progress bar
    marker(d, (730, 79), 4)    # destination + Change...
    out3 = with_legend(img3, [
        (1, 'Live status: current file, bytes done/total, speed, ETA'),
        (2, 'Cancel - stops cleanly, keeps every file already finished'),
        (3, 'Progress bar - tracks the whole batch, not just one file'),
        (4, 'Destination shown here - "Change..." picks a different folder'),
    ])
    out3.save(os.path.join(OUT_DIR, 'screenshot-transfer.png'))

    for f in os.listdir(OUT_DIR):
        if f.endswith('v2-check.png'):
            os.remove(os.path.join(OUT_DIR, f))
    print('wrote', os.listdir(OUT_DIR))


if __name__ == '__main__':
    main()
