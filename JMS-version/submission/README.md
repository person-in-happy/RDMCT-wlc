# JMS 英文投稿稿审查记录

## 2026 年 12 月 7 日按作者修订摘要更新投稿材料

英文摘要沿用作者新改的中文摘要顺序，从有限计算时间内兼顾批次工期与加工节奏写起，再说明满片要求为何需要辅助晶圆补位，以及并行与链式加工的换片方式如何增加机械手与各模块的协调难度。模型联合安排配对、搬运和清洁，算法先缩短工期，再在所得工期上界内降低工艺代价。官网录入的摘要为 219 词，JMS 上限为 250 词。两种语言各自保留了原稿末尾的两句实验结论。[作者修订的中文稿](../JMS_Review_CN.tex) · [英文摘要与投稿信息](../output/submission/Submission_Metadata.txt) · [摘要回译](back_translation_zh.md)

投稿信用机械手每次只能访问两个工位解释为什么以晶圆对组织排程，再用表 6 的 75 片批次说明第二目标的意义。清洁阈值从 3 个生产周期提高到 10 个后，工期从 7341.91 秒缩短至 6204 秒，同配方产品的最大非加工驻留极差却从 13 秒增至 17 秒。[英文投稿信](../output/submission/Cover_Letter.docx) · [投稿信、摘要与亮点中文译文](JMS_投稿信_亮点_摘要_中文译文.docx)

五条研究亮点依次说明辅助片在补位与清洁间的复用、用晶圆对描述两种加工模式、保留配对关系的初解改进、利用变量角色选割，以及工期优先的两阶段求解。各条含空格分别为 82、80、82、75 和 85 个字符，均符合每条最多 85 个字符的要求。行文参考 Cheng 等关于装配约束与字典序排程的 JMS 论文，以及 Yuan 等关于吹扫和晶圆驻留时限的组合设备论文。[英文研究亮点](../output/submission/Highlights.docx) · [JMS 作者指南](https://www.sciencedirect.com/journal/journal-of-manufacturing-systems/publish/guide-for-authors) · [Cheng 等的 Highlights](https://www.sciencedirect.com/science/article/pii/S0278612522001856) · [Yuan 等的 Highlights](https://www.sciencedirect.com/science/article/pii/S1383762122002739)

英文稿共 19 页，中文稿共 16 页。两版摘要均完整位于首页。英文表 3 和附录表 A.1 分别位于第 13、19 页，中文对应为第 10、16 页。英文五份 Word 附件各一页，五条研究亮点各占一行。中文译文第一页为投稿信，第二页为摘要和亮点。完整包内的 16 个文件与单独交付件逐字节一致，LaTeX 源包已在独立目录复编。[英文稿 PDF](../JMS_Submission_EN.pdf) · [中文稿 PDF](../JMS_Review_CN.pdf) · [完整投稿包](../output/submission/JMS_Submission_EN.zip) · [LaTeX 源包](../output/submission/JMS_LaTeX_Source.zip) · [上传说明](../output/submission/UPLOAD_README.txt) · [版式与页码](visual_review.json)

以下各节记录其标题日期对应的历史稿件。

## 2026 年 12 月 3 日英文正式投稿稿

英文稿以当前中文审阅稿为准。四位作者、155 词定性摘要、模型、算法、实验、结论、附录及声明均已同步。表 2 的 42 个实例各含九组阈值，表 3 包含固定预算及 B6 配对时限消融，表 4 列出两种方法以同一排程开始第二阶段后，SCIP 各次求解的累计用时。三张英文甘特图对应 B4、D1 和 F3 的排程。

21 页主稿采用给定的 CAS 双栏模板。表 2 横排，表 3 跨双栏，表 4 的实例名在各自的四行方法间居中。完整包内有可编辑 LaTeX 源码、矢量图、PDF 和五份 Word 附件。源包在独立目录复编通过，Word 附件均已逐页渲染。按所给指南第 5 页，投稿作者在投稿系统中完成 Elsevier 利益声明工具并上传系统生成的 Word 文件。[投稿材料](../output/submission/JMS_Submission_EN.zip) · [排版核验](visual_review.json) · [内容与复编核验](validation.json)

以下为历史版本记录。

## 2026 年 12 月 2 日双栏模板更新

英文稿采用附件 Elsevier CAS 2.4 的双栏类 `cas-dc`。本次保留英文原稿的三位作者、201 词摘要、36 组编号公式、6 张表、7 幅图和 34 项参考文献。两组较宽公式调整了对齐与换行。对照英文原稿核验了摘要、关键词、正文、声明、数值、图题和题录，18 页 PDF 已渲染检查，解压源包独立编译得到的 PDF 各页文字与交付稿一致。[英文原稿备份](../revisions/20261202_jms_cas_cn/english_before/JMS_Submission_EN.tex) · [编译与源包核验](validation.json)

运行 `python -X utf8 JMS-version/tools/build_submission_en.py` 可从英文框架及英文正文重建投稿稿和附件。框架内存放英文稿自己的题录。解压 [英文 LaTeX 源包](../output/submission/JMS_LaTeX_Source.zip) 后也可用 pdfLaTeX 编译三遍。以下记录对应较早的英文版本。

## 2026 年 11 月 30 日定稿

中英文引言按组合设备的搬运与驻留、清洁、有限批次的末端卸片选择、目标优先级和求解方法重新组织。英文摘要为 201 词，项目装配器采用 250 词的编辑控制值。已查阅的 JMS 指南存档要求摘要简洁、独立，未给出数值上限，现行指南页面本次返回 403。[英文主稿](../JMS_Submission_EN.tex) · [投稿 PDF](../JMS_Submission_EN.pdf) · [完整投稿包](../output/submission/JMS_Submission_EN.zip)

| 核对项 | 当前稿件 |
|---|---|
| 逻辑回译 | 从英文回译首页、正文、图表含义、结论和声明后，与中文主稿对照。修正了批末达到阈值后的清洁、链内与链末的适用条件、转腔与卸片的执行主体、按占用区间分配机械手位置、停滞结束时的实际间隙和工期容差的作用对象。详见[逐节回译与复核](back_translation_zh.md)。 |
| 主要术语 | 工期对应 *batch makespan*，以最后一片产品返回来源端口为终点。*Tool release* 还计入设备释放前的操作。*Nonprocessing residence time* 指产品腔内的非加工时间，*within-recipe residence range* 在同配方产品间计算。常规先取前侧晶圆对写为 *front-first unloading*。 |
| 表 3 的阈值比较 | 前侧先卸，2、4 片实例的排程时域为 10 000 s，8、16 片为 100 000 s。每种配方比较九组阈值下的取值极差，工期和工艺目标的变动均在 16 片时最大。[阈值记录](../results/square_grid_20261125/threshold_cells.csv) |
| 表 4 的四种算法 | 五个等量混合配置均采用双源供片、8 片辅助片、100 000 s 排程时域，允许两种末端卸片次序。表中汇总 15 次 RL-DMCT 求解和 45 次对照。每个配置的同一种子共用一份结构化初解，初解准备时间计入各方法用时。对照以同种子 RL-DMCT 的实际用时为上限。两种 16 片配置下，四种方法的平均工期相同，RL-DMCT 的平均工艺目标最低。[实验汇总](../results/table4_spbs_300s_20261129/summary.csv) · [逐种子记录](../results/table4_spbs_300s_20261129/by_seed.csv) |
| 小批次目标下界 | 补充说明 S1 单独给出 2、4、8 片等量混合排程，对应工期分别达到 324、397、552 s 的下界，工艺目标均达到 3 等效秒的下界。2 片工期下界来自对准器容量，4、8 片来自产品路线投影。历史文件 `supplementary_note_S1.tex` |
| 表 5 的组件消融 | 前侧先卸、4 片、$H=10$，排程时域为 10 000 s。关闭候选割重排、移除 SPBS 初解改进，分别使平均工期增加 5.67、8.27 s。各配置平均用时均为 2092.13 s。[等时消融逐种子结果](../results/table4_table5_equal_time_20261129/table5_by_seed.csv) · [默认 SCIP 逐种子结果](../results/square_residence_20261125/table5/table5_seeds.csv) |
| 表 6 与图 5–7 | 第 4.5 节表 6 比较固定资源次序下的 25、50、75 片构造排程，列出构造和线性规划求解用时。第 4.6 节的三幅图分别展示 4 片纯并行、16 片纯并行和 75 片混合实例的资源占用。表 6 末行与图 7 的 75 片批次链式产品端口分配不同，表中 9084 s 对应表内供片分布与固定资源次序。图中末片于 6050 s 回片，设备于 6533 s 释放，平均非加工驻留为 14.69 s，同配方极差为 52 s，工艺目标为 1366.69 等效秒。[图 7 排程核验](../results/chamber_wait_20261126/n75_first_parallel_sync/evidence.json) |
| 随稿材料 | 补充说明 S1 收录小批次目标下界、附加对照及训练设置。补充表 S1 单列前侧先卸的七组对照。随稿数据还含 108 组阈值记录、训练日志及检查点标识，其他支持数据可于发表后向通讯作者合理请求。历史文件 `supplementary_note_S1.tex` · 历史文件 `supplementary_table_S1.csv` |
| 稿件版式 | 两张符号表按内容定宽、跨双栏居中。表 3–5 使用单栏，12 列的表 6 按内容宽度跨栏居中。稿件含 6 张表、7 幅图和 8 个矢量图件。[翻译检查](translation_checks.json) · [构建核验](validation.json) · [页码与表宽](visual_review.json) |

从仓库根目录运行 `python -X utf8 JMS-version/tools/build_submission_en.py --render-docx` 可重建英文主稿、补充材料和投稿包。英文正文与首页分别维护在 [manuscript_body_en.tex](manuscript_body_en.tex) 和 [manuscript_frame_en.tex](manuscript_frame_en.tex)。

## 2026 年 11 月 27 日历史版本

2026 年 11 月 27 日。英文主稿为 [JMS_Submission_EN.tex](../JMS_Submission_EN.tex)，预览见[投稿 PDF](../output/submission/JMS_Submission_EN.pdf)，源文件、图件和投稿附件见[完整交付包](../output/submission/JMS_Submission_EN.zip)。

## 稿件与研究证据

C&IE 两稿的摘要和结论沿用各自期刊版本，方法与实验正文已同步本轮术语、交叉引用及表 3 的修订。JMS 中文稿保留作者给定的摘要，结论首段说明生产补位、清洁与末端卸片的设备背景。JMS 英文稿依照[现行中文稿](../JMS_Review_CN.tex)修订。两轮中文底稿分别见[期刊分稿时快照](../revisions/20261126_journal_sync/JMS_Review_CN.before.tex)和[本轮文字精修前快照](../revisions/20261126_prose_grid/JMS_Review_CN.tex)。

| 审查项 | 核定结果 |
|---|---|
| 目标含义 | Batch makespan 是最后一片产品回到原装载端口的时刻。设备释放还需等待末端清洁、辅助片归还或装载锁复位。Process objective 以等效秒计，包含平均腔内非加工驻留、同配方最大驻留极差的平方惩罚，以及实际清洁时距污染阈值尚余周期数的加权和。 |
| 小批次下界 | 允许两种合法末端卸片次序时，2 片（H=3）、4 片和 8 片（H=3 或 10）等量混合实例分别达到 (324, 3)、(397, 3)、(552, 3)。常规卸片的连续曲线在正文和图题中有单独的适用范围。 |
| 16 片对照 | 常规卸片、H=10、总加工时间均为 810 s。三个求解种子配对后，仅优化总加工时间的工艺目标均值为 2681，两阶段为 934.5 等效秒。降幅 (2681−934.5)/2681 为 65.14%。 |
| 4 片消融 | 匹配预算、三个种子的平均总加工时间分别为 HEM 403 s、完整法 398 s、关闭候选割重排 403.67 s、移除初解分层改进 406.33 s。五种 2 片配置的 45 组另行对照均与 HEM 持平。 |
| 甘特图与规模 | 4 片纯并行实例在 397 s 回片时工艺目标为 0。16 片纯并行实例在 896 s 回片时工艺目标为 78 等效秒。75 片混合实例在 6050 s 回片、6533 s 释放设备，图中排程的工艺目标为 1366.69 等效秒。按作者要求仅替换图件，正文保留前一排程的工艺目标 1417.35 等效秒及其驻留与等待统计。在两腔首次并行工艺加工结束时刻固定时，CH2 与 CH3 至第二次同工艺加工开始的间隔从 313、257 s 缩短至 280、234 s。保留原实例和腔室周期安排，局部调整搬运次序所得的可行排程满足原模型全部 24,271,470 行约束。表 6 末行的 75 片采用另一端口供片配置。 |
| 方法与可复现性 | 正文交代分层初解、选割、两阶段的求解范围、停止条件及训练实例构成。随稿补充 ZIP 含 108 项阈值记录、两份训练日志与检查点标识。 |

[小批次下界与事件重放](../review/reviewer_20261125/README_CN.md) · [16 片配对目标比较](../results/square_table4_20261125/publication.json) · [4 片逐种子消融](../results/square_residence_20261125/table5/table5_seeds.csv)。历史附件名为 `Supplementary_Data.zip`。

## 期刊格式与材料

- JMS 官方指南存档采用单匿名审稿。正文保留署名与通讯作者信息。英文摘要 232 词，独立定义 HEM，六个关键词。文献按正文首次引用顺序以方括号编号。31 条题录均已与 DOI 登记或原会议记录核对。4 条可编辑 Highlights 各含 79、77、81、76 个字符（含空格）。[JMS 官方指南存档，2024-04-14](https://web.archive.org/web/20240414172303/https://www.sciencedirect.com/journal/journal-of-manufacturing-systems/publish/guide-for-authors) · [Elsevier 当前 Highlights 说明](https://www.elsevier.com/researcher/author/tools-and-resources/highlights)
- 稿件嵌入公式、表格和图。源包平铺一个 TeX 文件和九个矢量图件，图 3 包含两个面板。利益冲突文件使用指南链接的出版社 Word 模板，按中文声明选中无已知利益冲突。CRediT、资助、通讯邮箱、数据可用性和 AI 使用披露均与中文稿核对。本轮英文图件重排原矢量图中文字，核验了图形及事件记录。[Elsevier LaTeX 说明](https://www.elsevier.com/researcher/author/policies-and-guidelines/latex-instructions) · [官方利益冲突模板](https://legacyfileshare.elsevier.com/promis_misc/declaration-of-competing-interests.docx) · [AI 政策](https://www.elsevier.com/about/policies-and-standards/generative-ai-policies-for-journals)
- JMS 将制造系统层面的问题列入范围，同时说明一般车间调度与资源优化通常不属其范围。投稿信据实际证据说明同一设备内工艺腔、机械手和辅助片为何必须联合调度，以及卸片次序如何改变产品回片与设备释放。工业现场实施或良率改善未列入贡献，期刊契合度由编辑判定。[JMS 官方范围](https://shop.elsevier.com/journals/journal-of-manufacturing-systems/0278-6125)
- 2026 年 11 月 26 至 27 日访问 JMS 现行作者指南返回 HTTP 403。已核对 2024 年官方全文存档及现行出版社公开说明。指南存档要求推荐 5 位审稿人，提供地址、邮箱、适任理由，并核实利益冲突。现有文件没有作者确认的人选；投稿时由通讯作者按系统当时字段填写，并完成独家投稿、共同作者批准和印刷彩色偏好等声明。[JMS 现行指南入口](https://www.sciencedirect.com/journal/journal-of-manufacturing-systems/publish/guide-for-authors) · [官方投稿系统](https://www.editorialmanager.com/smejms/)
- C&IE 投稿稿使用匿名正文和独立标题页，正文采用 APA 7 作者—年份引文。两刊格式与文件入口见 [C&IE 审查记录](../../cie/products/CIE_CURRENT_REVIEW_CN.md)。

## 构建与核验

JMS 中文 17 页、英文 20 页。中英文 38 组编号公式、1 组未编号界式、4 张结果表全部 53 行数值、72 个标签及 31 篇参考文献完成对照。两张符号表另保留符号和定义。表 3 位于中文第 11 页和英文第 13 页，均占一栏。表 3 的 36 行各对应一种片数、工艺与第一阶段阈值组合，每行并列总加工时间及三个工艺目标值，全部 144 个结果单元格根据 108 条阈值记录保留两位小数。中文公式编号引用从 38 处减至 11 处，20 处章节回指已删除。英文正文共 8 幅图、9 个图件。两稿最终日志均无未定义引用、缺字或越出版心报告。五份 Word 附件均经 Microsoft Word 渲染为单页。英文平铺源包经独立编译，逐页提取文字与交付 PDF 一致。见[翻译检查](translation_checks.json)、[编译与源包核验](validation.json)和[视觉检查](visual_review.json)。

从仓库根目录运行 `python -X utf8 JMS-version/tools/build_submission_en.py --render-docx` 可重建 JMS 英文稿及其附件。装配器从中文源稿取得参考文献，将[英文正文](manuscript_body_en.tex)和[英文首页与声明](manuscript_frame_en.tex)合为独立主文件。中文内容变动后，需核对译文再更新装配器的审阅哈希。本轮工艺目标的[去除清洁项复算](../review/prose_grid_20261126/effect_of_E.json)与[三张甘特图的局部优化及可行性核验](../results/chamber_wait_20261126)保存在审查目录和结果目录中。
