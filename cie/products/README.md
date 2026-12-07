# Computers & Industrial Engineering 稿件

以 JMS 中文主稿为论文内容依据。正文表 3 在实验设置处列出混合实例的供片配置。横向附录表 A.1 给出 42 个实例在九组阈值下的完整结果，正文阐述阈值选择方法及主要结果。[中文主稿](../../JMS-version/JMS_Review_CN.tex)

| 用途 | 文件 |
| --- | --- |
| 英文投稿文件 | [下载 CIE_Submission.zip](CIE_Submission.zip)，解压后查看包内的 UPLOAD_README.txt 并按系统角色分项上传 |
| 英文匿名主稿 | [PDF](rdmct_cie_analysis_focused.pdf) · [LaTeX](rdmct_cie_analysis_focused.tex) · [可独立重编的匿名源包](CIE_anonymous_source.zip) |
| 中文审阅稿 | [PDF](rdmct_cie_analysis_focused_zh.pdf) · [LaTeX](rdmct_cie_analysis_focused_zh.tex) |
| 作者与通讯信息 | [独立标题页 PDF](title_page.pdf) · [标题页 LaTeX](title_page.tex) |
| 投稿系统文字 | [英文摘要](abstract_current_en.txt) · [Highlights](highlights_analysis_focused.txt) · [图 1 至图 7 的英文图题](figure_captions.txt) |
| 官方格式及回译核对 | [中文核查记录](CIE_CURRENT_REVIEW_CN.md) |

英文投稿包内含 Manuscript.pdf、CIE_anonymous_source.zip、Title_page.pdf 和可编辑标题页源码、Highlights.docx、Figure_captions.docx、7 个图件、摘要与关键词等投稿系统文字。正式提交时，作者须使用出版社的声明工具完成竞争利益说明并上传导出的 Word 文件。研究数据采用 Option C，须提交仓储链接。若确实无法共享，须在系统说明原因。[期刊作者指南](https://www.sciencedirect.com/journal/computers-and-industrial-engineering/publish/guide-for-authors) · [出版社声明工具](https://declarations.elsevier.com/)

英文兼容入口为 `manuscript_analysis_focused_anonymous.tex`，中文兼容入口为 `rdmct_cie_draft_zh.tex`。当前图件位于 `figures_current/`。匿名源包将主文件 `manuscript.tex`、文献、官方 CAS 单栏模板文件与图件平铺，可按 XeLaTeX、Biber、XeLaTeX 两遍重编。
