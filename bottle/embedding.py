"""BGE-small-zh-v1.5 的 ONNX embedding(onnxruntime + tokenizers,**不需要 torch**)。

模型文件随项目一起打进镜像(`models/bge-small-zh-v1.5/`),运行时不联网、
不需要任何凭证 —— 这是选它而不是 embedding API 的全部理由。

加载失败一律 **fail-open**:`embed_texts` 返回 None,调用方退化成不降权。
漂流瓶是娱乐功能,不该因为一个统计模型加载失败而整体不可用。
但失败**必须记 error 日志**:静默退化等于让 admin 以为降权在生效。

为什么用语义 embedding 而不是字面 n-gram:实测字面 raw TF 的降权下限是 11.8%,
embedding 能到 9.8%(θ=0.50 / α=200)。原因不是 embedding 排序更准(AUC 0.962
vs 0.910 只差一点),而是它的**相似度绝对位置高且集中** —— θ=0.50 能把跨类
(p90=0.516)几乎全部截断到 0,而字面方法的相似度分布太散,截不干净。
"""

from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# 模型目录:项目根/models/bge-small-zh-v1.5/(打包进镜像,运行时不联网)
_MODEL_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "models",
    "bge-small-zh-v1.5",
)
_ONNX_PATH = os.path.join(_MODEL_DIR, "model_quantized.onnx")
_TOKENIZER_PATH = os.path.join(_MODEL_DIR, "tokenizer.json")

# 瓶子正文都很短(标题 6 字 + 内容几十字),128 token 足够;截断只影响极个别长瓶。
MAX_LENGTH = 128
BATCH_SIZE = 32

_session = None
_tokenizer = None
# 加载失败后不再重试:每 15 分钟一次的 density_loop 会把同一个错误刷满日志。
_load_failed = False


def _load() -> bool:
    """懒加载模型。成功返回 True;失败记 error 并置位 _load_failed。"""
    global _session, _tokenizer, _load_failed
    if _session is not None and _tokenizer is not None:
        return True
    if _load_failed:
        return False
    try:
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError as e:
        _load_failed = True
        logger.error(
            "embedding 依赖缺失(%s),语义加权不生效 —— 漂流瓶退回均匀随机抽样。"
            "装齐 onnxruntime / tokenizers / numpy 后重启即可。",
            e,
        )
        return False
    if not os.path.exists(_ONNX_PATH) or not os.path.exists(_TOKENIZER_PATH):
        _load_failed = True
        logger.error(
            "embedding 模型文件缺失(%s / %s),语义加权不生效 —— 漂流瓶退回均匀随机抽样。",
            _ONNX_PATH, _TOKENIZER_PATH,
        )
        return False
    try:
        tok = Tokenizer.from_file(_TOKENIZER_PATH)
        # 刻意不调 enable_truncation / enable_padding:tokenizers 1.0 把它们换成了
        # truncation / padding 属性,0.x 又是另一套,跨大版本不兼容。截断与 padding
        # 放在 embed_texts 里手动做(几行代码),省掉一个升级踩坑点。
        sess = ort.InferenceSession(_ONNX_PATH, providers=["CPUExecutionProvider"])
    except Exception:
        _load_failed = True
        logger.exception(
            "embedding 模型加载失败,语义加权不生效 —— 漂流瓶退回均匀随机抽样。"
        )
        return False
    _tokenizer, _session = tok, sess
    logger.info("embedding 模型就绪: %s", _ONNX_PATH)
    return True


def is_available() -> bool:
    """模型是否可用(测试 / 健康检查用)。"""
    return _load()


def embed_texts(texts: list[str]) -> Optional[list[list[float]]]:
    """批量 embedding,返回 **L2 归一化**向量(所以余弦 = 点积)。

    模型不可用时返回 None —— 调用方必须能处理 None 并退化成不降权,
    不要把它当成「空结果」继续往下算(那会让所有密度变 0,效果等同关闭
    加权,但没人知道加权其实没在工作)。

    空输入返回 [] 而不是 None:这是「没有要算的东西」,不是「模型坏了」。
    """
    if not texts:
        return []
    if not _load():
        return None

    import numpy as np

    in_names = {i.name for i in _session.get_inputs()}
    chunks = []
    for start in range(0, len(texts), BATCH_SIZE):
        batch = texts[start:start + BATCH_SIZE]
        encoded = _tokenizer.encode_batch(batch)
        seqs = [e.ids[:MAX_LENGTH] for e in encoded]
        width = max(len(s) for s in seqs)
        # pad_id=0 是 BERT 词表里 [PAD] 的 id;mask 告诉模型哪些位置是真 token。
        ids = np.zeros((len(seqs), width), dtype=np.int64)
        mask = np.zeros((len(seqs), width), dtype=np.int64)
        for row, seq in enumerate(seqs):
            ids[row, :len(seq)] = seq
            mask[row, :len(seq)] = 1
        feeds = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in in_names:
            feeds["token_type_ids"] = np.zeros_like(ids)
        # BGE 系列用 CLS token 做句向量(不是 mean pooling)
        cls = _session.run(None, feeds)[0][:, 0, :]
        chunks.append(cls / np.linalg.norm(cls, axis=1, keepdims=True))
    return np.vstack(chunks).tolist()
