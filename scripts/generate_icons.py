#!/usr/bin/env python3
"""Generate the 64x64 SVG icon from a 512x512 8-bit RGBA assets/logo.png and copy both into Resources.

With --from-source, first scale assets/logo-source.png (or a given image) into assets/logo.png;
only that option needs Pillow.
"""
import argparse
import base64
import io
from pathlib import Path
import struct
import sys
import zlib

ROOT = Path(__file__).resolve().parents[1]
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
PNG_BIT_DEPTHS = {
    0: {1, 2, 4, 8, 16},
    2: {8, 16},
    3: {1, 2, 4, 8},
    4: {8, 16},
    6: {8, 16},
}
ADAM7_PASSES = (
    (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
    (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
)
MAX_ICON_IMAGE_BYTES = 64 * 1024 * 1024
ICON_SIZE = 512
# PNG-in-SVG: one 64x64 <image> whose data URI is the byte-identical logo.png.
SVG_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n'
    '<svg xmlns="http://www.w3.org/2000/svg" height="64" viewport-fill-opacity="0" '
    'width="64" xmlns:xlink="http://www.w3.org/1999/xlink">\n\n'
    '  <image height="64" width="64" x="0" xlink:href="data:image/png;base64,')
SVG_FOOTER = '" y="0"/>\n\n</svg>\n'


def _png_scanline_layout(info):
    channels = PNG_CHANNELS[info["color_type"]]
    bits_per_pixel = channels * info["bit_depth"]
    passes = ((0, 0, 1, 1),) if info["interlace"] == 0 else ADAM7_PASSES
    for x0, y0, x_step, y_step in passes:
        pass_width = 0 if info["width"] <= x0 else (info["width"] - x0 + x_step - 1) // x_step
        pass_height = 0 if info["height"] <= y0 else (info["height"] - y0 + y_step - 1) // y_step
        if not pass_width or not pass_height:
            continue
        row_bytes = (pass_width * bits_per_pixel + 7) // 8
        yield pass_height, 1 + row_bytes


def _png_image_bytes(info):
    return sum(rows * row_bytes for rows, row_bytes in _png_scanline_layout(info))


def _check_png_filters(raw, info):
    offset = 0
    for rows, row_bytes in _png_scanline_layout(info):
        for _ in range(rows):
            if raw[offset] > 4:
                raise ValueError("logo.png has an invalid scanline filter")
            offset += row_bytes
    if offset != len(raw):
        raise ValueError("logo.png image data does not match IHDR")


def png_info(png):
    """Return IHDR metadata after validating chunks, CRCs, zlib data and scanlines."""
    if png[:8] != PNG_SIGNATURE:
        raise ValueError("logo.png is not a PNG")
    position = 8
    info = None
    compressed = []
    saw_idat = False
    idat_closed = False
    saw_palette = False
    ended = False
    while position < len(png):
        if position + 12 > len(png):
            raise ValueError("logo.png is truncated")
        length = struct.unpack(">I", png[position:position + 4])[0]
        kind = png[position + 4:position + 8]
        payload = png[position + 8:position + 8 + length]
        if length > 0x7FFFFFFF:
            raise ValueError("logo.png has an invalid chunk length")
        if len(payload) != length or position + 12 + length > len(png):
            raise ValueError("logo.png is truncated")
        checksum = struct.unpack(">I", png[position + 8 + length:position + 12 + length])[0]
        if checksum != zlib.crc32(kind + payload) & 0xFFFFFFFF:
            raise ValueError("logo.png has a corrupt " + kind.decode("latin-1") + " chunk")
        if info is None:
            if kind != b"IHDR" or length != 13:
                raise ValueError("logo.png must start with a 13-byte IHDR")
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", payload)
            if (width, height, bit_depth, color_type, compression, filter_method, interlace) != (512, 512, 8, 6, 0, 0, 0):
                raise ValueError("logo.png must be a non-interlaced 512x512 8-bit RGBA PNG")
            info = {"width": width, "height": height, "bit_depth": bit_depth,
                    "color_type": color_type, "interlace": interlace}
        elif kind == b"IEND":
            if length != 0 or position + 12 + length != len(png):
                raise ValueError("logo.png IEND must be the final empty chunk")
            ended = True
            break
        else:
            if kind == b"IHDR":
                raise ValueError("logo.png has a duplicate IHDR")
            if not all((65 <= byte <= 90) or (97 <= byte <= 122) for byte in kind):
                raise ValueError("logo.png has an invalid chunk type")
            if not (kind[0] & 0x20) and kind not in (b"PLTE", b"IDAT"):
                raise ValueError("logo.png has an unsupported critical chunk " + kind.decode("latin-1"))
            if kind == b"PLTE":
                if saw_idat:
                    raise ValueError("logo.png PLTE must precede IDAT")
                if saw_palette:
                    raise ValueError("logo.png has a duplicate PLTE")
                entries = length // 3
                if (info["color_type"] in (0, 4) or length == 0 or length % 3
                        or entries > 256 or (info["color_type"] == 3
                        and info["bit_depth"] < 8 and entries > 1 << info["bit_depth"])):
                    raise ValueError("logo.png has an invalid PLTE")
                saw_palette = True
            elif kind == b"IDAT":
                if idat_closed:
                    raise ValueError("logo.png IDAT chunks must be consecutive")
                saw_idat = True
                compressed.append(payload)
            elif saw_idat:
                idat_closed = True
        position += length + 12
    if not ended:
        raise ValueError("logo.png is missing IEND")
    if not compressed:
        raise ValueError("logo.png must contain IDAT")
    if info["color_type"] == 3 and not saw_palette:
        raise ValueError("logo.png palette PNG requires PLTE")
    expected = _png_image_bytes(info)
    if expected > MAX_ICON_IMAGE_BYTES:
        raise ValueError("logo.png decoded image data exceeds 64 MiB")
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(b"".join(compressed)) + inflater.flush()
    except zlib.error as error:
        raise ValueError("logo.png has invalid IDAT data") from error
    if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
        raise ValueError("logo.png has invalid IDAT data")
    if len(raw) != expected:
        raise ValueError("logo.png image data does not match IHDR")
    _check_png_filters(raw, info)
    return info


def validate_png(png):
    """Require a well-formed non-interlaced 512x512 8-bit RGBA PNG; ancillary chunks are allowed."""
    png_info(png)


def scale_source(source):
    """Return a 512x512 8-bit RGBA PNG made from any image; a non-square image is centred on transparency."""
    try:
        from PIL import Image
    except ImportError:
        raise ValueError("--from-source needs Pillow: python3 -m pip install pillow")
    source = Path(source)
    if not source.is_file():
        raise ValueError("missing source image: " + str(source))
    with Image.open(source) as image:
        image.load()
        image = image.convert("RGBA")
    if image.size != (ICON_SIZE, ICON_SIZE):
        scale = ICON_SIZE / max(image.size)
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
        canvas.paste(image, ((ICON_SIZE - image.width) // 2, (ICON_SIZE - image.height) // 2))
        image = canvas
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    png = buffer.getvalue()
    validate_png(png)
    return png


def render_svg(png):
    """Build the canonical 64x64 SVG whose single data URI is the byte-identical PNG."""
    return (SVG_HEADER + base64.b64encode(png).decode("ascii") + SVG_FOOTER).encode("utf-8")


def generate(root, check=False, from_source=None):
    """Derive assets/logo.svg and copy logo.png/logo.svg into the component's Resources folder."""
    root = Path(root)
    source = root / "assets"
    directory = root / "llama-cpp" / "Resources"
    if from_source is not None:
        if check:
            raise ValueError("--from-source cannot be combined with --check")
        logo = source / "logo.png"
        if logo.is_symlink():
            raise ValueError("icon destination must not be a symlink: " + str(logo))
        logo.write_bytes(scale_source(from_source))
    png = (source / "logo.png").read_bytes()
    validate_png(png)
    svg = render_svg(png)
    for path, content in ((source / "logo.svg", svg), (directory / "logo.png", png), (directory / "logo.svg", svg)):
        if path.is_symlink():
            raise ValueError("icon destination must not be a symlink: " + str(path))
        if check:
            if not path.is_file() or path.read_bytes() != content:
                raise ValueError("generated icon is missing or stale: " + str(path))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true",
                        help="verify the generated SVG/Resources match assets/logo.png without writing")
    parser.add_argument("--from-source", nargs="?", const="", metavar="IMAGE", type=str,
                        help="first scale IMAGE (default: assets/logo-source.png) into the 512x512 RGBA "
                             "assets/logo.png; needs Pillow")
    args = parser.parse_args()
    from_source = args.from_source
    if from_source == "":
        from_source = Path(args.root) / "assets" / "logo-source.png"
    try:
        generate(args.root, args.check, from_source)
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
