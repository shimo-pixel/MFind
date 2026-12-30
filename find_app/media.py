"""Image decoding stays local. Only the caption service receives prepared frames."""
import base64
import hashlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

IMAGES = {".jpg", ".jpeg", ".jfif", ".png", ".gif", ".bmp", ".dib", ".webp",
          ".tif", ".tiff", ".ico", ".avif", ".icns", ".sgi", ".apng"}


def is_image(path):
    return Path(path).suffix.lower() in IMAGES


def digest(data, signature="image-pending"):
    return hashlib.sha256(signature.encode() + b"\0" + data).digest()


def decode(data):
    from PIL import Image
    im = Image.open(BytesIO(data))
    if im.width * im.height > 60_000_000:
        im.close()
        raise ValueError("图片超过 6000 万像素")
    return im


def scaled(im, bounds):
    from PIL import Image, ImageOps
    frame = ImageOps.exif_transpose(im).convert("RGBA")
    frame.thumbnail(bounds, Image.Resampling.LANCZOS)
    bg = Image.new("RGB", frame.size, "white")
    bg.paste(frame, mask=frame.getchannel("A"))
    return bg


@dataclass(frozen=True)
class ImageInput:
    path: Path
    expected: bytes
    signature: str = "image-pending"

    def contents(self, stop):
        from .embedding import Cancelled, EmbeddingError
        try:
            if self.path.is_symlink() or self.path.stat().st_size > 128*1024*1024:
                raise ValueError()
            data = self.path.read_bytes()
            if digest(data, self.signature) != self.expected:
                raise ValueError()
            with decode(data) as im:
                n = getattr(im, "n_frames", 1) if im.format in {"GIF", "WEBP", "PNG"} else 1
                frames = sorted({round(i*(n-1)/3) for i in range(4)})
                size = 768 if n > 1 else 1600
                result = []
                for i in frames:
                    if stop.is_set():
                        raise Cancelled()
                    im.seek(i)
                    buf = BytesIO()
                    scaled(im, (size, size)).save(buf, "JPEG", quality=88)
                    result.append({"image": "data:image/jpeg;base64," +
                                   base64.b64encode(buf.getvalue()).decode("ascii")})
                return result
        except Cancelled:
            raise
        except Exception as exc:
            raise EmbeddingError("图片已变化或无法解码，请检查文件并更新索引") from exc


class Player:
    """Keep just the current frame, decode and resize off the Tk thread."""
    def __init__(self, path):
        self.path = path
        self.image = None

    def next(self, bounds, advance):
        if self.image is None:
            if self.path.is_symlink() or self.path.stat().st_size > 128*1024*1024:
                raise ValueError()
            self.image = decode(self.path.read_bytes())
        im = self.image
        animated = im.format in {"GIF", "WEBP", "PNG"} and getattr(im, "is_animated", False)
        if animated and advance:
            try:
                im.seek(im.tell()+1)
            except EOFError:
                im.seek(0)
        return scaled(im, bounds), max(25, int(im.info.get("duration") or 100)) if animated else 0
