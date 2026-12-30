import ctypes
import json
import os
import math
from collections import Counter
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from pathlib import Path
from itertools import islice
import re
from threading import Event
from urllib.parse import urlsplit

import httpx
import numpy as np


from .vision import DEFAULT_VISIONS, Vision, GATEWAY
from .documents import MODES
from .installation import PORTABLE_DATA, portable_home, preferred_data_path
from .ranking import MAX_GAP, MIN_COSINE, RERANK_COUNT, RERANK_PASSAGES, normalize, search_terms

VL_MODEL = "qwen3-vl-embedding"
RERANK_BYTES = 3800


@dataclass(frozen=True)
class Profile:
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model: str = "text-embedding-v4"
    dimensions: int = 1024

    def __post_init__(self):
        url = urlsplit(self.base_url)
        _ = url.port
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment):
            raise ValueError("API 地址需要使用 HTTPS，且不能包含账号、查询参数或片段。")
        if not self.model.strip() or not 1 <= self.dimensions <= 4096:
            raise ValueError("请输入模型名称以及 1 至 4096 之间的向量维度。")

        if self.visual and self.dimensions not in (256, 512, 768, 1024, 1536, 2048, 2560):
            raise ValueError("Qwen3-VL 向量维度应为 256、512、768、1024、1536、2048 或 2560。")

    @property
    def visual(self):
        return self.model.lower() == VL_MODEL

    @property
    def identity(self):
        fields = asdict(self)
        if self.visual:
            fields["visual_version"] = 1
        return json.dumps(fields, sort_keys=True)


@dataclass(frozen=True)
class RerankProfile:
    protocol: str = "dashscope"
    url: str = ""
    model: str = "qwen3-rerank"
    share_key: bool = True
    min_score: float = 0.50
    relative_factor: float = 0.65
    candidate_count: int = RERANK_COUNT
    passage_limits: dict[str, int] = field(default_factory=dict, hash=False)

    def __post_init__(self):
        for name, value in (("最低精排分", self.min_score), ("动态系数", self.relative_factor)):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
                raise ValueError(f"{name}须为 0 到 1 之间的数值。")
        if type(self.candidate_count) is not int or self.candidate_count < 1:
            raise ValueError("精排候选文件数须为正整数。")
        if not isinstance(self.passage_limits, dict):
            raise ValueError("各分块方式的精排段数设置无效。")
        for mode, limit in self.passage_limits.items():
            if mode not in MODES or mode == "whole" or type(limit) is not int or limit < 1:
                raise ValueError("各分块方式的精排段数须为正整数。")
        if self.protocol not in {"dashscope", "generic"} or not self.model.strip():
            raise ValueError("请选择精排接口类型并填写模型名称。")
        if self.url:
            Profile(base_url=self.url)
        elif self.protocol == "generic":
            raise ValueError("请填写完整的精排 HTTPS 接口地址。")

    @property
    def service(self):
        # Changing a local filter must not invalidate paid scores.
        return self.protocol, self.url, self.model, self.share_key

    def threshold(self, highest):
        return max(self.min_score, round(highest * self.relative_factor, 12))

    def passage_limit(self, mode):
        return self.passage_limits.get(mode, RERANK_PASSAGES)

    def endpoint(self, embedding):
        if self.url:
            return self.url
        base = urlsplit(embedding.base_url)
        if not base.hostname.endswith((".aliyuncs.com", ".aliyun.com")):
            raise EmbeddingError("请单独配置精排接口地址")
        return base._replace(path="/api/v1/services/rerank/text-rerank/text-rerank").geturl()

    def same_service(self, embedding):
        a, b = urlsplit(embedding.base_url), urlsplit(self.endpoint(embedding))
        return (a.hostname, a.port or 443) == (b.hostname, b.port or 443)


@dataclass
class Settings:
    profile: Profile = Profile()
    api_key: str = field(default="", repr=False)
    directory: str = ""
    rerank: RerankProfile = RerankProfile()
    rerank_key: str = field(default="", repr=False)
    applications: dict = field(default_factory=dict)
    layout: dict = field(default_factory=dict)
    chunk_defaults: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)
    visions: tuple = DEFAULT_VISIONS
    min_cosine: float = MIN_COSINE
    vector_gap: float = MAX_GAP

    def __post_init__(self):
        if type(self.min_cosine) not in (int, float) or not 0 <= self.min_cosine <= 1:
            raise ValueError("最低向量相似度须为 0 到 1 之间的数值。")
        if type(self.vector_gap) not in (int, float) or not 0 <= self.vector_gap <= 1:
            raise ValueError("向量最大分差须为 0 到 1 之间的数值。")

    @property
    def vision(self):
        return self.visions[0]

    @property
    def authorization(self):
        return self.profile.identity + "|" + self.vision.signature + ("|on" if self.vision.key else "|off")

    def same_scoring_service(self, other):
        return (self.profile == other.profile and self.api_key == other.api_key
                and self.rerank.service == other.rerank.service and self.rerank_key == other.rerank_key)


def data_directory():
    base = os.getenv("LOCALAPPDATA") if os.name == "nt" else os.getenv("XDG_DATA_HOME")
    portable = portable_home()
    path = (portable / PORTABLE_DATA if portable else
            preferred_data_path(Path(base) if base else Path.home() / ".local" / "share"))
    path.mkdir(parents=True, exist_ok=True)
    return path


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def dpapi(value, protect):
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    source = ctypes.create_string_buffer(value)
    given = DataBlob(len(value), ctypes.cast(source, ctypes.c_void_p))
    result = DataBlob()
    parameters = [
        ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    operation = library.CryptProtectData if protect else library.CryptUnprotectData
    operation.argtypes = parameters
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(given), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def load_settings(directory):
    from base64 import b64decode

    path = directory / "settings.json"
    if not path.exists():
        return Settings()
    fields = json.loads(path.read_text(encoding="utf-8"))
    rerank = fields.get("rerank", {})
    rerank.pop("passage_bytes", None)
    key = fields.get("protected_key", "")
    second = fields.get("protected_rerank_key", "")
    visions = []
    for entry in fields.get("visions", []):
        protected = entry.pop("protected_key", "")
        key_data = dpapi(b64decode(protected), False).decode("utf-8") if protected and os.name == "nt" else ""
        visions.append(Vision(**entry, key=key_data))
    return Settings(
        Profile(**fields.get("profile", {})),
        dpapi(b64decode(key), False).decode("utf-8") if key and os.name == "nt" else "",
        fields.get("directory", ""),
        RerankProfile(**rerank),
        dpapi(b64decode(second), False).decode("utf-8") if second and os.name == "nt" else "",
        fields.get("applications", {}), fields.get("layout", {}), fields.get("chunk_defaults", {}), fields.get("options", {}),
        tuple(visions) or DEFAULT_VISIONS,
        min_cosine=fields.get("min_cosine", MIN_COSINE),
        vector_gap=fields.get("vector_gap", MAX_GAP),
    )


def save_settings(directory, settings):
    from base64 import b64encode
    from tempfile import NamedTemporaryFile

    key = ""
    if settings.api_key and os.name == "nt":
        key = b64encode(dpapi(settings.api_key.encode("utf-8"), True)).decode("ascii")
    second = ""
    if settings.rerank_key and os.name == "nt":
        second = b64encode(dpapi(settings.rerank_key.encode("utf-8"), True)).decode("ascii")
    visions = []
    for vision in settings.visions:
        entry = asdict(vision)
        secret = entry.pop("key")
        entry["protected_key"] = b64encode(dpapi(secret.encode(), True)).decode() if secret and os.name == "nt" else ""
        visions.append(entry)
    content = dict(visions=visions, profile=asdict(settings.profile), protected_key=key, directory=settings.directory,
                   min_cosine=settings.min_cosine, vector_gap=settings.vector_gap,
                   rerank=asdict(settings.rerank), protected_rerank_key=second,
                   applications=settings.applications, layout=settings.layout, chunk_defaults=settings.chunk_defaults, options=settings.options)
    with NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as file:
        temporary = Path(file.name)
        json.dump(content, file, ensure_ascii=False)
    try:
        temporary.replace(directory / "settings.json")
    finally:
        temporary.unlink(missing_ok=True)


class Cancelled(Exception):
    pass


class EmbeddingError(Exception):
    pass


class EmbeddingLengthError(EmbeddingError):
    pass


class RerankLengthError(EmbeddingError):
    def __init__(self, message):
        super().__init__(message)
        self.document_indices = ()


def exceeds_input_limit(response):
    if response.status_code == 413:
        return True
    if response.status_code not in {400, 422}:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error", body) if isinstance(body, dict) else {}
    if not isinstance(error, dict):
        error = {"message": error}
    details = " ".join(str(error.get(field, ""))[:4000] for field in ("code", "type", "message")).casefold()
    return bool(re.search(
        r"context_length_exceeded|token_limit|too_many_(?:documents|inputs)|input_too_long|"
        r"(?:payload|request|document|input|text).{0,55}(?:too (?:large|long)|(?:length|size|count).{0,25}(?:limit|exceed))|"
        r"(?:token|document|input|context|string).{0,70}(?:exceed|maximum|at most|must be (?:less|no more))|"
        r"(?:range of|valid range for).{0,35}(?:input length|token count)|"
        r"(?:exceeds?|maximum).{0,35}(?:tokens?|context length)|"
        r"(?:超过|超出|过长|过多|上限).{0,40}(?:token|字符|文档|长度|数量)|"
        r"(?:token|字符|文档|长度|数量).{0,40}(?:超过|超出|过长|过多|上限)", details))


EMBED_BYTES = 7600
RERANK_REQUEST_BYTES = 116_000
QWEN_RERANK_DOCUMENTS = 500


def request_parts(text, budget=EMBED_BYTES):
    """Conservative UTF-8 bound without a tokenizer dependency or broken code points."""
    offset = 0
    while offset < len(text):
        part = text[offset:offset + budget]
        if len(part) > budget // 4:
            part = part.encode("utf-8")[:budget].decode("utf-8", "ignore")
        offset += len(part)
        if part.strip():
            yield part


def rerank_excerpt(text, query, budget=RERANK_BYTES):
    if len(text) <= budget // 4 or len(text.encode("utf-8")) <= budget:
        return text
    position = text.lower().find(query.lower())
    start = max(0, position - min(240, budget // 8))
    return next(request_parts(text[start:], budget), text[:budget // 4])


def rerank_excerpts(text, query, limit, budget=RERANK_BYTES):
    first = rerank_excerpt(text, query, budget)
    if first == text or limit == 1:
        yield first
        return

    terms = set(search_terms(query, query=True)[:64])
    alternatives = sorted(terms, key=lambda term: (-len(term), term))
    pattern = re.compile("(?=(" + "|".join(map(re.escape, alternatives)) + "))") if alternatives else None
    windows = []
    frequency = Counter()
    start = 0
    while start < len(text):
        excerpt = text[start:start + budget].encode("utf-8")[:budget].decode("utf-8", "ignore")
        if excerpt.strip():
            hits = set(pattern.findall(normalize(excerpt))) if pattern else set()
            windows.append((excerpt, hits))
            frequency.update(hits)
        if start + len(excerpt) >= len(text):
            break
        start += max(1, len(excerpt) * 2 // 3)

    windows.sort(key=lambda pair: -sum(1 / frequency[term] for term in sorted(pair[1])))
    if normalize(query) in normalize(first):
        yield first
        limit -= 1
    for excerpt, _ in windows[:limit]:
        yield excerpt


class EmbeddingClient:
    def __init__(self, profile, key, rerank_profile=None, rerank_key="", *, vision=None):
        self.vision = vision
        self.profile = profile
        self.rerank_profile = rerank_profile or RerankProfile()
        self._rerank_key = key if self.rerank_profile.share_key else rerank_key
        self.client = httpx.Client(
            headers={"Authorization": f"Bearer {key}"},
            timeout=httpx.Timeout(15, connect=5),
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def rerank(self, query, documents, *, stop=None, full_documents=()):
        cfg = self.rerank_profile
        url = cfg.endpoint(self.profile)
        if urlsplit(url).hostname.rstrip(".") == urlsplit(GATEWAY).hostname:
            raise EmbeddingError("Better Gate 仅用于图片理解。")
        if cfg.share_key and not cfg.same_service(self.profile):
            raise EmbeddingError("跨服务精排需要独立密钥")
        if not self._rerank_key:
            raise EmbeddingError("请填写精排密钥")
        def rerank_batch(batch, offset=0):
            if stop is not None and stop.is_set():
                raise Cancelled()
            try:
                return self._rerank_batch(url, query, batch)
            except RerankLengthError as exc:
                exc.document_indices = range(offset, offset + len(batch))
                raise

        complete = set(full_documents)
        inputs = [text if i in complete else rerank_excerpt(text, query) for i, text in enumerate(documents)]
        # The provider counts the query once per document. Keep ordinary searches
        # in one request, splitting unusually long inputs without truncating more text.
        if cfg.protocol == "dashscope" and cfg.model in {"qwen3-rerank", "qwen3.7-text-rerank"}:
            scores, batch = [], []
            used = 0
            query_bytes = len(query.encode("utf-8"))
            for text in inputs:
                cost = query_bytes + len(text.encode("utf-8"))
                if batch and (used + cost > RERANK_REQUEST_BYTES or len(batch) >= QWEN_RERANK_DOCUMENTS):
                    scores.extend(rerank_batch(batch, len(scores)))
                    batch, used = [], 0
                batch.append(text)
                used += cost
            if batch:
                scores.extend(rerank_batch(batch, len(scores)))
            return scores
        return rerank_batch(inputs)

    def _rerank_batch(self, url, query, documents):
        cfg = self.rerank_profile
        inputs = dict(query=query, documents=documents)
        if cfg.protocol == "generic":
            payload = dict(model=cfg.model, top_n=len(documents), **inputs)
        else:
            payload = dict(model=cfg.model, input=inputs,
                           parameters=dict(top_n=len(documents), return_documents=False))
        try:
            response = self.client.post(url, json=payload, timeout=6,
                                        headers={"Authorization": f"Bearer {self._rerank_key}"})
        except httpx.RequestError as exc:
            raise EmbeddingError("精排服务连接失败或超时") from exc
        if not response.is_success:
            raise self.rerank_error(response, query, documents)
        try:
            body = response.json()
            output = body if cfg.protocol == "generic" else body["output"]
            items = sorted(output["results"], key=lambda item: item["index"])
            if [item["index"] for item in items] != list(range(len(documents))):
                raise ValueError("index")
            scores = [float(item["relevance_score"]) for item in items]
            if not all(math.isfinite(score) and 0 <= score <= 1 for score in scores):
                raise ValueError("relevance_score")
            return scores
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise EmbeddingError("精排结果格式异常") from exc

    def rerank_error(self, response, query, documents):
        cfg = self.rerank_profile
        status = response.status_code
        if exceeds_input_limit(response):
            longest = max((len(text.encode("utf-8")) for text in documents), default=0)
            return RerankLengthError(
                f"精排请求超过模型输入上限（HTTP {status} · {cfg.model}）。\n"
                f"本批 {len(documents):,} 个片段，最长 {longest:,} 字节，查询 {len(query.encode('utf-8')):,} 字节。\n"
                "可在「工具 → API 配置」中减少候选文件数，或选择支持更长输入的精排模型。"
            )
        return EmbeddingError(f"精排服务返回 HTTP {status}")

    def describe(self, frames, stop):
        if not self.vision:
            raise EmbeddingError("未配置图片理解服务。")
        return self.vision.describe(frames, stop)

    def embed_whole(self, text, stop):
        return self._embed_batch([text], stop, attempts=4, timeout=None)

    def embed(self, texts, stop=None, attempts=4, timeout=None):
        stop = stop if stop is not None else Event()
        if not all(isinstance(t, str) for t in texts):
            raise EmbeddingError("向量接口只接收文本，请先生成图片描述。")
        if self.profile.visual and sum(len(t.encode("utf-8")) for t in texts) > 30000 and len(texts) > 1:
            middle = len(texts) // 2
            a, x = self.embed(texts[:middle], stop, attempts, timeout)
            b, y = self.embed(texts[middle:], stop, attempts, timeout)
            return np.concatenate((a, b)), x+y if x is not None and y is not None else None
        if not any(len(text) > EMBED_BYTES // 4 and len(text.encode("utf-8")) > EMBED_BYTES for text in texts):
            return self._embed_batch(texts, stop, attempts, timeout)

        # Split only on the wire. Each stored paragraph still has one unit vector.
        parts = ((i, part) for i, text in enumerate(texts) for part in request_parts(text))
        combined = np.zeros((len(texts), self.profile.dimensions), dtype=np.float64)
        tokens = 0
        while batch := list(islice(parts, 3 if self.profile.visual else 10)):
            vectors, usage = self._embed_batch([part for _, part in batch], stop, attempts, timeout)
            tokens = tokens + usage if tokens is not None and usage is not None else None
            for (i, part), vector in zip(batch, vectors, strict=True):
                combined[i] += vector * len(part)
        norms = np.linalg.norm(combined, axis=1)
        if np.any(norms == 0):
            raise EmbeddingError("长段落向量合并失败")
        return (combined / norms[:, None]).astype("<f4"), tokens

    def _embed_batch(self, texts, stop, attempts, timeout):
        if urlsplit(self.profile.base_url).hostname.rstrip(".") == urlsplit(GATEWAY).hostname:
            raise EmbeddingError("Better Gate 仅用于图片理解。")
        if self.profile.visual:
            url = urlsplit(self.profile.base_url)._replace(
                path="/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding").geturl()
            contents = [{"text": t} for t in texts]
            payload = dict(model=VL_MODEL, input=dict(contents=contents),
                           parameters=dict(dimension=self.profile.dimensions,
                                           enable_fusion=False))
        else:
            url = self.profile.base_url.rstrip("/") + "/embeddings"
            payload = dict(input=texts, model=self.profile.model,
                           dimensions=self.profile.dimensions, encoding_format="float")
        for attempt in range(attempts):
            if stop.is_set():
                raise Cancelled()
            delay = min(8, 2 ** attempt)
            try:
                response = self.client.post(
                    url, json=payload,
                    **({"timeout": timeout} if timeout is not None else {}),
                )
                if response.is_success:
                    return self.decode(response, len(texts))
                if response.status_code in {401, 403}:
                    raise EmbeddingError("向量服务拒绝访问，请检查 API Key、地域和模型权限。")
                if exceeds_input_limit(response):
                    raise EmbeddingLengthError(f"向量模型 {self.profile.model} 拒绝超长输入（HTTP {response.status_code}）")
                error = f"向量接口返回 HTTP {response.status_code}"
                if response.status_code not in {408, 429} and response.status_code < 500:
                    raise EmbeddingError(error)
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isdecimal():
                    delay = min(60, max(delay, int(retry_after)))
            except httpx.RequestError:
                error = "向量服务连接失败或超时"
            if attempt + 1 < attempts and stop.wait(delay):
                raise Cancelled()
        raise EmbeddingError(error)

    def decode(self, response, count):
        try:
            payload = response.json()
            data = payload["output"]["embeddings"] if self.profile.visual else payload["data"]
            items = sorted(data, key=lambda item: item["index"])
            if [item["index"] for item in items] != list(range(count)):
                raise ValueError("index")
            vectors = np.asarray([item["embedding"] for item in items], dtype="<f4")
            if vectors.shape != (count, self.profile.dimensions):
                raise ValueError("shape")
            norms = np.linalg.norm(vectors, axis=1)
            if not np.isfinite(norms).all() or np.any(norms <= 0):
                raise ValueError("norm")
            usage = payload.get("usage") or {}
            tokens = usage.get("total_tokens", usage.get("prompt_tokens"))
            return vectors / norms[:, None], tokens if isinstance(tokens, int) else None
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise EmbeddingError("向量响应无效，请检查模型、接口和向量维度。") from exc
