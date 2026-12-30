import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import httpx
from PIL import Image

from find_app.documents import ChunkPolicy, document_chunks
from find_app.embedding import Profile, EmbeddingClient, EmbeddingError, VL_MODEL, load_settings
from find_app.index import Index
from find_app.vision import Vision, DEFAULT_VISIONS, format_caption
from find_app.media import ImageInput, Player, digest


class MediaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"
        self.folder = Path(tmp.name) / "docs"
        self.folder.mkdir()
        self.index = Index(self.folder, self.data)
        self.addCleanup(setattr, self.index, "snapshot", None)
        self.profile = Profile(model=VL_MODEL, dimensions=256)
        self.stop = Event()
        self.vision = Vision(key="vision-test")

    def animation(self):
        path = self.folder / "动画.gif"
        frames = [Image.new("RGB", (64, 48), color) for color in ("red","blue","green","white","black")]
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=80, loop=0)
        return path

    def prepare(self, profile):
        p = self.index.prepare(profile, self.stop, lambda _: None, vision=self.vision)
        self.addCleanup(p.close)
        return p

    def test_media_protocol_cache_search_and_rerank(self):
        self.assertEqual(load_settings(self.data).profile.model, "text-embedding-v4")
        self.animation()
        Image.new("RGB", (40, 60), "green").save(self.folder / "a.png")
        (self.folder / "b.png").write_bytes((self.folder / "a.png").read_bytes())
        (self.folder / "notes.txt").write_text("天气预报", encoding="utf8")
        frames = []
        def respond(request):
            body = json.loads(request.content)
            if request.url.path.endswith("/chat/completions"):
                self.assertEqual(body["model"], "claude-sonnet-5-6")
                self.assertEqual(request.url.host,"gateway.better-gate.com")
                self.assertEqual(request.headers["Authorization"],"Bearer vision-test")
                parts = body["messages"][0]["content"]
                self.assertEqual(parts[0]["type"], "text")
                frames.append(len(parts)-1)
                for entry in parts[1:]:
                    self.assertTrue(entry["image_url"]["url"].startswith("data:image/jpeg;base64,"))
                caption = "森林里的动画小猫" if len(parts)>2 else "森林里的松鼠"
                return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps({"scene":caption})}}]})
            self.assertEqual(request.url.path, "/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding")
            body = json.loads(request.content)
            self.assertEqual(body["model"], VL_MODEL)
            self.assertEqual(body["parameters"]["dimension"], 256)
            contents = body["input"]["contents"]
            self.assertTrue(all(set(c)=={"text"} for c in contents))
            self.assertNotIn("base64",str(body))
            rows = [{"index":i, "embedding":[1.0]+[0.0]*255} for i in reversed(range(len(contents)))]
            return httpx.Response(200,json={"output":{"embeddings":rows},"usage":{"total_tokens":42}})
        with EmbeddingClient(self.profile, "test", vision=self.vision) as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            stub = patch("find_app.vision.DirectClient", side_effect=lambda **kw: httpx.Client(
                transport=httpx.MockTransport(respond), **kw))
            stub.start()
            self.addCleanup(stub.stop)
            p = self.prepare(self.profile)
            self.assertEqual((p.pending,p.images),(3,2))
            result = self.index.update(p,self.profile,api,self.stop,lambda _: None)
            self.assertEqual(result.pending,0)
            self.assertEqual(sorted(frames),[1,4])
            self.assertEqual(self.prepare(self.profile).pending,0)
            self.assertEqual(len(self.index.search("森林",self.profile,None,lambda _:None)[0]), 3)
            api.rerank = Mock(side_effect=lambda query, texts: [.91 if "森林" in t else .01 for t in texts])
            found,note = self.index.search("森林",self.profile,api,lambda _:None)
            self.assertFalse(note)
            api.rerank.assert_called_once()
            self.assertEqual(set(api.rerank.call_args.args[1]), {"森林里的松鼠","森林里的动画小猫","天气预报"})
            self.assertEqual({r.path for r in found},{"动画.gif","a.png","b.png"})
            with closing(self.index.connect()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM passages WHERE body LIKE '森林%'").fetchone()[0],3)

    def test_local_images_not_uploaded_to_text_api(self):
        self.animation()
        profile = Profile(base_url="https://example.org/v1")
        p = self.index.prepare(profile,self.stop,lambda _:None)
        self.addCleanup(p.close)
        self.assertEqual(p.pending,0)
        api = Mock()
        self.index.update(p,profile,api,self.stop,lambda _:None)
        api.embed.assert_not_called()
        hits,_ = self.index.search("动画",profile,None,lambda _:None)
        self.assertEqual(hits[0].path,"动画.gif")
        self.assertEqual(self.prepare(self.profile).images,1)

    def test_description_persists_after_embedding_failure_and_copy(self):
        import numpy as np
        path = self.animation()
        profile = Profile(dimensions=2)
        api = Mock()
        api.describe.return_value = "小猫跳上窗台"
        api.embed.side_effect = EmbeddingError("模拟限流")
        result = self.index.update(self.prepare(profile),profile,api,self.stop,lambda _:None)
        self.assertTrue(result.issue)
        self.assertEqual(api.describe.call_count,1)
        self.assertEqual(api.embed.call_args.args[0],["小猫跳上窗台"])
        (self.folder/"复制.gif").write_bytes(path.read_bytes())
        p = self.prepare(profile)
        self.assertEqual((p.images,p.pending),(0,1))
        api.embed.side_effect = None
        api.embed.return_value = (np.array([[1.,0.]], dtype="<f4"),4)
        self.index.update(p,profile,api,self.stop,lambda _:None)
        self.assertEqual(api.describe.call_count,1)
        self.assertEqual(len(self.index.search("窗台",profile,None,lambda _:None)[0]),2)
        self.assertEqual(self.prepare(self.profile).images,0)

    def test_caption_error_is_retried_not_embedded(self):
        self.animation()
        profile = Profile()
        api = Mock()
        api.describe.side_effect = EmbeddingError("图片描述接口 HTTP 403")
        result = self.index.update(self.prepare(profile), profile,api,self.stop,lambda _:None)
        self.assertIn("403",result.issue)
        self.assertEqual(self.prepare(profile).images,1)
        api.embed.assert_not_called()

    def test_text_model_only_receives_description(self):
        self.animation()
        profile = Profile(dimensions=2)
        request_paths = []
        def respond(request):
            body = json.loads(request.content)
            request_paths.append(request.url.path)
            if request.url.path.endswith("/chat/completions"):
                self.assertEqual(body["model"],"claude-sonnet-5-6")
                return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps({"scene":"小狗摇尾巴"})}}]})
            self.assertEqual(body["input"], ["小狗摇尾巴"])
            self.assertEqual(body["model"],"text-embedding-v4")
            return httpx.Response(200,json={"data":[{"index":0,"embedding":[0,1]}]})
        with EmbeddingClient(profile,"test",vision=self.vision) as api:
            api.client.close()
            api.client = httpx.Client(transport=httpx.MockTransport(respond))
            stub = patch("find_app.vision.DirectClient", side_effect=lambda **kw: httpx.Client(
                transport=httpx.MockTransport(respond), **kw))
            stub.start()
            self.addCleanup(stub.stop)
            result = self.index.update(self.prepare(profile),profile,api,self.stop,lambda _:None)
            self.assertEqual(result.pending,0)
            self.assertEqual(request_paths,["/v1/chat/completions","/compatible-mode/v1/embeddings"])

    def test_provider_isolation_and_direct_native_protocol(self):
        for model in ("gpt-5.6-sol", "gpt-6.1-terra", "gpt-6.3-astra"):
            v = Vision(model=model)
            self.assertEqual(v.endpoint, "https://gateway.better-gate.com/v1/chat/completions")
            self.assertNotEqual(v.signature, Vision().signature)
        v = Vision("native","https://example.com/v1","vision","anthropic","secret")
        with patch("find_app.vision.DirectClient") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = httpx.Response(200,json={"content":[{"type":"text","text":json.dumps({"scene":"描述"})}]})
            self.assertEqual(v.describe([{"image":"data:image/jpeg;base64,abcd"}],self.stop),"描述")
            client.assert_called_once_with(trust_env=False,follow_redirects=False,timeout=90)
            self.assertEqual(post.call_args.args[0],"https://example.com/v1/messages")
            self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"],"secret")
            self.assertEqual(post.call_args.kwargs["json"]["messages"][0]["content"][1]["source"]["data"],"abcd")
        self.assertEqual(DEFAULT_VISIONS[1].endpoint,"https://api.deepseek.com/chat/completions")
        with EmbeddingClient(Profile(base_url=self.vision.url),"test") as api:
            with self.assertRaises(EmbeddingError):
                api.embed(["文本"])

    def test_switch_provider_error_preserves_previous_caption(self):
        import numpy as np
        self.animation()
        api = Mock()
        api.describe.return_value = "旧描述"
        api.embed.return_value = (np.array([[1,0]],dtype="<f4"),1)
        profile = Profile(dimensions=2)
        self.index.update(self.prepare(profile),profile,api,self.stop,lambda _:None)
        self.vision = Vision("DeepSeek","https://api.deepseek.com","deepseek-flash",key="other")
        api.describe.side_effect = EmbeddingError("HTTP 403")
        result = self.index.update(self.prepare(profile),profile,api,self.stop,lambda _:None)
        self.assertIn("403",result.issue)
        self.assertEqual(self.index.preview("动画.gif"),"旧描述")
        self.assertEqual(self.prepare(profile).images,1)
        api.describe.side_effect = None
        api.describe.return_value = "新描述"
        self.index.update(self.prepare(profile),profile,api,self.stop,lambda _:None)
        self.assertEqual(self.index.preview("动画.gif"),"新描述")
        self.assertEqual(self.prepare(profile).images,0)

    def test_caption_requires_grounded_identity_and_interpretation(self):
        scene = "左侧发言人名牌写着李明，他举起一张画着红色空电池、配文为我没事的卡片。"
        obj = dict(scene=scene, people=[dict(name="李明",cue="左侧发言人名牌写着李明"),
                                      dict(name="张三",cue="旁边写着张三")],
                   meaning=dict(cue="红色空电池、配文为我没事",confidence="high",
                                reading="空电池和我没事形成反差，表达疲惫时仍在逞强的自嘲。"))
        full = format_caption(json.dumps(obj))
        self.assertIn("图中标注的人物 · 李明",full)
        self.assertNotIn("张三",full)
        self.assertIn("可能的寓意 · 空电池",full)
        for invalid in (None, "象征希望", {}, dict(obj["meaning"],confidence="low"),
                        dict(obj["meaning"],cue="看不见的线索"),
                        dict(obj["meaning"],reading="寓意不明")):
            obj["meaning"] = invalid
            text = format_caption(json.dumps(obj))
            self.assertNotIn("寓意",text)
            self.assertNotIn("逞强",text)
        self.assertEqual(format_caption('{"scene":"桌上有一只杯子","people":[],"meaning":null}'),"桌上有一只杯子")
        inferred = format_caption(json.dumps({
            "scene": "地面出现闪光，烟尘向外膨胀。",
            "inferences": [{"possibility": "可能发生爆炸", "cue": "烟尘向外膨胀"},
                           {"possibility": "可能发生在仓库", "cue": "门上写着仓库"}],
            "meaning": None
        }))
        self.assertIn("可能发生爆炸", inferred)
        self.assertNotIn("仓库", inferred)
        with self.assertRaises(ValueError):
            format_caption("没有依据的回答")

    def test_meaning_is_searchable_and_legacy_captions_refresh_once(self):
        import numpy as np
        import hashlib
        self.animation()
        profile = Profile(dimensions=2)
        api = Mock()
        api.embed.return_value = (np.array([[1,0]],dtype="<f4"),1)
        api.describe.return_value = "旧的画面描述"
        old_data = (self.vision.endpoint, self.vision.model, self.vision.protocol)
        old = "image-caption-v2-" + hashlib.sha256(repr(old_data).encode()).hexdigest()
        with patch.object(Vision, "signature", old):
            self.index.update(self.prepare(profile),profile,api,self.stop,lambda _:None)
        api.describe.return_value = format_caption(json.dumps(dict(scene="空电池旁写着我很好",
            meaning=dict(cue="空电池旁写着我很好",confidence="high",reading="反差体现了强撑的自嘲。"))))
        plan = self.prepare(profile)
        self.assertEqual(plan.images,1)
        self.index.update(plan,profile,api,self.stop,lambda _:None)
        self.assertIn("强撑",api.embed.call_args.args[0][0])
        self.assertEqual(len(self.index.search("自嘲",profile,None,lambda _:None)[0]),1)
        self.assertEqual(self.prepare(profile).pending,0)

    def test_player_and_changed_file(self):
        path = self.animation()
        image = ImageInput(path,digest(path.read_bytes()))
        player = Player(path)
        first, delay = player.next((32,32),False)
        second,_ = player.next((32,32),True)
        self.assertEqual(delay,80)
        self.assertNotEqual(first.getpixel((0,0)),second.getpixel((0,0)))
        path.write_bytes(b"changed")
        with self.assertRaises(EmbeddingError):
            image.contents(self.stop)
        for ext in ("png","jpg","bmp","webp","tiff","ico"):
            file = self.folder / ("preview."+ext)
            Image.new("RGB",(64,64),"red").save(file)
            frame, delay = Player(file).next((30,30),False)
            self.assertEqual(frame.size,(30,30))
            self.assertEqual(delay,0)

    def test_whole_document(self):
        path = self.folder / "doc.txt"
        path.write_bytes("第一行\n\n最后一行".encode())
        policy = ChunkPolicy(mode="whole")
        self.assertEqual(list(document_chunks(path,policy)),["第一行\n\n最后一行"])
        self.index.set_policy(policy)
        p = self.prepare(self.profile)
        self.assertEqual(p.pending,1)
        self.index.update(p,self.profile,None,self.stop,lambda _:None)
        self.assertEqual(self.index.policy()[0],policy)
