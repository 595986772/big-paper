# 面向异构边缘环境的低时延任务调度方法研究

华南师范大学计算机类专业硕士论文写作工作区。当前基线为 **2026 年 11 月 26 日的 94 页稿**。中英文摘要、第一至第五章、52 条参考文献和 20 张正文插图均已收录。

**[查看当前双面排版 PDF](大论文_LaTeX排版稿_双面打印版.pdf) · [下载 Overleaf 工程](大论文_Overleaf.zip) · [打开章节源稿](thesis/data/) · [查看两篇作者稿](papers/)**

## 在另一台电脑继续写

- **Overleaf**　下载上方 ZIP，在 Overleaf 中选择“新建项目 → 上传项目”。主文件选 `thesis.tex`，编译器选 **XeLaTeX**，TeX Live 版本选 2026（如可选）。
- **本地**　克隆仓库后打开 `thesis/thesis.tex`。安装带中文支持的 TeX Live 2026 和 Python 3，在仓库根目录执行下面的命令。输出为 `build/latex/thesis.pdf`。

```sh
git clone https://github.com/595986772/big-paper.git
cd big-paper
python tools/thesis.py build
```

在 macOS 或 Linux 上可将 `python` 换为 `python3`。修改后的项目可执行 `python tools/thesis.py pack`，生成 `build/大论文_Overleaf.zip`。每次发布新版时，同时更新根目录的 PDF 和 ZIP。

## 稿件和模板

| 要做的事 | 文件或目录 |
| --- | --- |
| 改中英文摘要、第一至第五章 | [摘要及章节](thesis/data/) |
| 用 Word 批注或改写 | [7 份 Word 稿](word/)，中英文摘要各一份，每个正文章节各一份 |
| 调整引文或替换正文插图 | [参考文献](thesis/ref/references.tex) · [已采用的原生 PDF 图](thesis/figures/) |
| 编辑示意图或核对稿内图号 | [Draw.io、SVG 与图号对照](figure-sources/) · [单独存放的预览和备选图](previews/) |
| 查找本机收集的中文文献 | [14 条中文文献索引](references/国内文献索引.csv) |
| 对照第三章 HERA、第四章 TCOP | [HERA 无标色录用稿](papers/HERA_Computing_录用版.pdf) · [TCOP 投稿稿](papers/TCOP_ICCC2026_投稿版.pdf) |
| 接上前次核对、复查图表数据和实验环境 | [11 月修订记录、实验依据与待核事项](research/README.md) |
| 准备封面、答辩证明、致谢、成果表和声明页 | [封面信息](thesis/data/info.tex) · [随原模板提供的补充页](template-extras/) |

Word 与 LaTeX 分别保存。改写正文时，请将确认后的文字同步到对应章稿。正式排版从 `thesis/` 编译。中文图集是 11 月 24 日的预览；11 月 26 日修订后的图 4.4 以正文采用的 PDF 为准。

补充页尚未编入本版。准备送审或答辩稿时，按实际批次要求选用。在 `template-extras/template-main-example.tex` 可查到原模板的调用顺序。启用封面时将 `title.png` 放入 `thesis/figures/` 并设置 `\graphicspath{{figures/}}`。模板出处见[原维护项目](https://gitee.com/gzchenyin/scnu-cs-thesis)。

## 字体与打印稿

仓库内的 PDF 保存了 11 月 26 日原模板的排版。公开工程默认使用 TeX Live 自带的 Fandol 与 TeX Gyre 字体；本次编译也是 94 页，部分字形和换行位置会有差异。原模板字体的放置方法见[编译说明](thesis/使用说明.txt)。

作者自用的 `换机自用补充资料.zip` 单独迁移。将其解压到仓库根目录可恢复原模板中文字体；新机还需有 Times New Roman、Arial 和 Courier New。包内同时包含本机收集的 14 篇中文参考文献及两份评阅材料，解压后的 `private-materials/` 已列入 Git 忽略规则。
