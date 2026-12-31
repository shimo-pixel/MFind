<div align="center">
  <img src="./docs/assets/MFind.png" width="80" alt="MFind 图标">

# MFind

**只记得大意，也能找回那份文件。**

用向量检索查找 Windows 上的文档、图片和 GIF。

[快速开始](#快速开始)　·　[检索原理](#检索原理)　·　[使用手册](./docs/guide.md)

</div>

<picture>
  <source media="(max-width: 600px)" srcset="./docs/assets/semantic-search-mobile.svg">
  <img width="100%" src="./docs/assets/semantic-search.svg" alt="向量检索示例。搜索“怎样拍出丝绸般的水面？”，查找《海边长曝光》中让海浪变成白雾的拍摄方法。">
</picture>

[《海边长曝光》](./docs/examples/海边长曝光.md)里没写“丝绸”或“水面”。MFind 会根据这句话的意思，查找描述相似画面的段落。

## 快速开始

1. **选目录**　将 [示例笔记](./docs/examples) 下载到本机，把所在文件夹拖入左侧「搜索目录」。
2. **建索引**　在「工具 → API 配置」中设置向量模型和精排模型，再选择「索引 → 更新当前目录」。
3. **搜一句话**　输入 <code>/vector</code> 并回车，再搜 <code>怎样拍出丝绸般的水面？</code>。单击结果，右侧预览会跳到相关段落。

[安装与便携版](./docs/guide.md#安装与卸载)　·　[从源码构建](./docs/guide.md#从源代码运行和打包)　·　[配置模型](./docs/guide.md#api-与检索)

## 检索原理

**向量索引**　MFind 默认按段落调用 Embedding 模型，向量保存在本机。更新时复用未改动的内容。[分块选项](./docs/guide.md#分块和增量更新)

**混合检索**　MFind 在本地比较问题和段落向量的余弦相似度，再合并关键词结果，兼顾语义和人名、编号等原词。

**结果精排**　Rerank 模型按段落与问题的相关性重新排序。你可以筛选向量命中的文件，在预览中逐处查看原文。

**图片与 GIF**　启用[图片理解](./docs/guide.md#图片与-gif-检索)后，MFind 会把视觉模型生成的描述转成向量。你可以按场景、动作或画面中的文字搜索。

<details>
<summary><b>查看实际界面与快捷键</b></summary>

![MFind 的关键词检索界面，左侧选择目录，中间列出搜索结果，右侧预览并高亮“日出”。](./docs/assets/search.png)

按 <kbd>Shift</kbd> + <kbd>Tab</kbd> 切换检索模式，<kbd>↑</kbd> <kbd>↓</kbd> 选择文件，<kbd>→</kbd> 展开预览，<kbd>←</kbd> 收起。[全部快捷键](./docs/guide.md#窗口托盘及快捷键)

</details>

> [!NOTE]
> 向量检索会向配置的模型服务发送正文和查询，精排会发送候选片段，整文件模式会发送全文。图片理解会发送缩放图或动画抽帧。模型调用可能计费。
>
> 无需 API Key 也能用 <code>/keyword</code> 离线搜索正文，或用 <code>/file</code> 通过 Everything 查文件名。
