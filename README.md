<div align="center">
  <img src="./docs/assets/MFind.png" width="80" alt="MFind 图标">

# MFind

**只记得大意，也能找回那份文件。**

Windows 向量检索工具，支持文档、图片和 GIF。

[语义检索](#语义检索) · [快速开始](#快速开始) · [模型与分块](#模型与分块) · [使用手册](./docs/guide.md)

</div>

<picture>
  <source media="(max-width: 600px)" srcset="./docs/assets/semantic-search-mobile.svg">
  <img width="100%" src="./docs/assets/semantic-search.svg" alt="向量检索示例。搜索“怎样把浪花拍成雾？”，找到《海边长曝光》里用减光镜延长曝光时间的段落。">
</picture>

## 语义检索

[《海边长曝光》](./docs/examples/海边长曝光.md)里没有「浪花」这个词。搜 **「怎样把浪花拍成雾？」** 也能找到它。单击结果，右侧预览会跳到原文，高亮拍摄方法。

[![MFind 语义检索实机截图。中间列出两份笔记的相似度和精排分，右侧高亮《海边长曝光》中的拍摄方法，并保留快门换算公式。](./docs/assets/vector-search.png)](./docs/assets/vector-search.png)

**精排改变了顺序。** [《凝固浪花》](./docs/examples/凝固浪花.txt)的向量相似度更高。Rerank 模型把问题和候选段落逐一比较后，将写明减光镜用法的《海边长曝光》排在第一位。

<sub>本次 Windows 实测使用 bge-small-zh-v1.5、bge-reranker-base 和默认筛选阈值。模型在测试环境中本地运行，未随软件打包。</sub>

## 快速开始

1. **选目录**　下载[示例笔记](./docs/examples)，把所在文件夹拖入左侧「搜索目录」。
2. **建索引**　在「工具 → API 配置」中设置向量模型和精排模型，再选择「索引 → 更新当前目录」。
3. **搜一句话**　输入 <code>/vector</code> 并回车，再输入 <code>怎样把浪花拍成雾？</code>，按回车搜索。

[安装与便携版](./docs/guide.md#安装与卸载)　·　[从源码构建](./docs/guide.md#从源代码运行和打包)　·　[管理向量索引](./docs/guide.md#分块和增量更新)

## 模型与分块

| [向量召回与精排](./docs/guide.md#api-与检索) | [文档分块预览](./docs/guide.md#分块和增量更新) |
| :--- | :--- |
| [![API 配置页，可分别选择向量和精排模型，调整相似度、候选文件数和精排阈值。](./docs/assets/model-settings.png)](./docs/assets/model-settings.png) | [![文档分块页，按标题将《海边长曝光》分为拍摄方法和快门换算两块。](./docs/assets/chunk-preview.png)](./docs/assets/chunk-preview.png) |
| 选择模型，调整召回范围和精排门槛。 | 默认按段落分块，支持按标题或整文件等六种方式。 |

MFind 把向量保存在本机，更新时复用未变化的内容。搜索时，先在本地计算余弦相似度，合并关键词结果，再交给精排模型排序。

启用[图片与 GIF 检索](./docs/guide.md#图片与-gif-检索)后，MFind 会把视觉模型生成的描述转成向量。你可以按场景、动作或画面中的文字查找图片。

> [!NOTE]
> 向量检索会向配置的模型服务发送正文和查询，精排会发送候选片段，整文件模式会发送全文。图片理解会发送缩放图或动画抽帧。模型调用可能计费。

## 关键词检索与原文预览

记得原词时，用 <code>/keyword</code> 离线搜索正文。比如搜「日出」，[《海边的清晨》](./docs/examples/海边的清晨.md)正文和表格里的三处命中都会高亮。用「上一个」「下一个」逐处查看，也可以输入序号直接跳转。

[![关键词检索实机截图。左侧是搜索目录和暂存文件夹，中间列出匹配文件，右侧显示 Markdown 笔记及第 1 处命中。](./docs/assets/search.png)](./docs/assets/search.png)

按 <kbd>Shift</kbd> + <kbd>Tab</kbd> 切换检索模式，<kbd>↑</kbd> <kbd>↓</kbd> 选择文件，<kbd>→</kbd> 展开预览，<kbd>←</kbd> 收起。只记得文件名时，用 <code>/file</code> 通过 Everything 搜索。[全部快捷键](./docs/guide.md#窗口托盘及快捷键)
