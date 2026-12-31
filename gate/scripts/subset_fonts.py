"""Make the page's font files: only the characters that the page uses, in ``tsumgi_gate/ui/fonts``.

    python scripts/subset_fonts.py FOLDER      # needs fonttools and brotli

FOLDER holds the unpacked npm packages @fontsource/barlow-condensed, @fontsource/shippori-mincho-b1 and
@fontsource/noto-sans-jp, each under its short name. Run it again when a test says that a character is missing.
Any other character, such as in a model's name, is drawn with a font of the device.
"""

import re
import sys
from pathlib import Path

from fontTools import subset
from fontTools.merge import Merger
from fontTools.ttLib import TTFont

HERE = Path(__file__).parent.parent / "tsumgi_gate"
OUT = HERE / "ui/fonts"
ASCII = "".join(map(chr, range(0x20, 0x7F)))
KANA = "".join(map(chr, (*range(0x3041, 0x3097), *range(0x30A1, 0x30FD))))
# Words that a config or the old TSUMGI may put on the page.
MORE = "文章生成画像動画音声認識合成翻訳要約検索分類判定選択肢埋込数値化文字起書読上作高速軽量大小新旧用途実験試計測開発本番機械学習対話質問回答推論切離途登録正常処理失敗応答途切、。・「」（）〜ー"
FONTS = {
    "barlow-condensed-500": ("barlow-condensed", 500, ("latin",)), "barlow-condensed-600": ("barlow-condensed", 600, ("latin",)),
    "barlow-condensed-700": ("barlow-condensed", 700, ("latin",)), "shippori-mincho-b1-800": ("shippori-mincho-b1", 800, ("latin", "japanese")),
    "noto-sans-jp-400": ("noto-sans-jp", 400, ("latin", "japanese")), "noto-sans-jp-700": ("noto-sans-jp", 700, ("latin", "japanese")),
}


def characters() -> str:
    """Everything outside comments that this package can write on the page."""
    texts = [re.sub(r"^\s*//.*$", "", p.read_text(), flags=re.M) for p in (HERE / "ui/index.html", HERE / "ui/app.js")]
    texts += [re.sub(r"\s#.*$", "", (HERE / f"{name}.py").read_text(), flags=re.M) for name in ("overview", "old_console", "fleet", "admin", "auth")]
    return "".join(sorted({*ASCII, *KANA, *MORE, *(c for c in "".join(texts) if c > "\x7f")}))


def main(folder: str) -> None:
    OUT.mkdir(exist_ok=True)
    wanted, drawn = characters(), set()
    for name, (family, weight, scripts) in FONTS.items():
        parts = []
        for script in scripts:
            font = TTFont(Path(folder) / family / "files" / f"{family}-{script}-{weight}-normal.woff2", recalcTimestamp=False)
            options = subset.Options(layout_features=["kern", "palt", "vert", "ccmp", "locl", "mark", "tnum"], notdef_outline=True)
            maker = subset.Subsetter(options)
            maker.populate(text=wanted)
            maker.subset(font)
            font.flavor = None
            parts.append(OUT / f"{name}.{script}.ttf")
            font.save(parts[-1])
        font = Merger().merge([str(p) for p in parts]) if len(parts) > 1 else TTFont(parts[0], recalcTimestamp=False)
        font.recalcTimestamp, font["head"].created, font["head"].modified = False, 0, 0  # the same input makes the same file
        drawn |= {chr(c) for c in font.getBestCmap()}
        font.flavor = "woff2"
        font.save(OUT / f"{name}.woff2")
        for part in parts:
            part.unlink()
    for family in sorted({f[0] for f in FONTS.values()}):
        (OUT / f"{family}.LICENSE.txt").write_text((Path(folder) / family / "LICENSE").read_text())
    (OUT / "characters.txt").write_text("".join(c for c in wanted if c in drawn) + "\n")


if __name__ == "__main__":
    main(sys.argv[1])
