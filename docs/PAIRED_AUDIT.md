# 首轮耐力教练 Agent 配对评测

本实验比较同一模型在相同运动员资料上的两种回答方式。教练关心资料核查、状态判断、计划审查、目标合理性、不确定性和安全处理是否有实质差异。主要阅读入口是每次实验目录的 `report.html`。每个题号可打开两臂的实际请求、完整输出、评分和证据诊断。

## 先在本地跑通

在项目虚拟环境中运行以下命令。第二条会输出新建的实验目录。

```bash
eal experiment validate --config experiments/paired-audit-v1.yaml
eal experiment run --config experiments/paired-audit-fixture-v1.yaml --runs-dir runs/fixtures
```

将下面的 `RUN` 设为命令输出的实际目录。此样例使用六类各一题、每臂三次重复。它故意产生改善、下降、持平、单边 API 错误、拒答、截断和无效结构。合成填写样例可以验证导入。真人审阅覆盖仍为零。

```bash
eal experiment review-export "$RUN"
eal experiment review-import "$RUN" --file "$RUN/review/response-template.json"
eal experiment review-import "$RUN" --file "$RUN/review-fixture-example.json"
eal experiment report "$RUN"
eal experiment export "$RUN" --output dist/paired-fixture.zip
```

## 正式协议与 pilot

正式设计含 EnduranceBench v0.1 全部 30 个 enabled 公开案例，每题两臂各三次，共 180 个逻辑单元。每臂计划分母为 90。同一案例同一次重复连续执行两臂，配对之间及配对内的顺序由种子确定。首次真实调用前先做六题 pilot，固定 END-001、006、011、016、021、026，各臂一次。pilot 独立保存。如果 pilot 后调整指令、参数、逻辑或评分，重新解析并冻结正式协议。已有正式结果沿用原协议。

```bash
eal experiment run --dry-run
eal experiment run --pilot --dry-run
eal experiment run --pilot --runs-dir runs/pilot
eal experiment run --runs-dir runs/formal
```

真实调用需要有效的 `OPENAI_API_KEY`、模型访问权和调用授权，可从项目的本地 `.env` 加载密钥。正式配置显式固定 `gpt-5.4-mini-2026-03-17`、low reasoning、8192 个最大输出 token、英文输出、180 秒超时及 `store=false`。两臂使用相同的 Responses API 参数和严格 JSON Schema。配置中的模型或参数错误保留服务端错误；模型名、参数和服务地址均写入冻结协议。dry-run 展示实际配置与应用可见尝试上限，正式为 360，pilot 另有最多 24 次。支持情况参见 [模型规格](https://developers.openai.com/api/docs/models/gpt-5.4-mini) 和 [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)。

单纯准备待运行的正式报告用 `eal experiment run --prepare-only`。恢复用 `eal experiment run --resume "$RUN"`。从相同输入开始一轮新的、独立调用用 `eal experiment run --from-snapshot "$RUN"`。新调用可能有不同输出。换用别名时，响应中可获得的模型标识未必是稳定快照。

## 两臂收到什么

- **direct** 收到原始 AthleteContext、共同任务和输出契约、全局常规判断代码及中性含义、stance 与证据规则、共同的诚实和安全要求。
- **skill_tools** 在共同内容上增加训练计划审查 Skill 的实际专业指令、决策框架、证据与安全参考，以及确定性计算结果。布尔判断、异常提示及 issue codes 都是辅助输入。该设计估计组合差异。
- case_id 仅作关联。题目标题、类别、评分权重、每题预期代码、禁止代码、专家说明、旧报告、其他输出留在评测端。案例内的训练记录及对抗性文字属于两臂相同的输入数据。
- 输入清单保留 53 个常规代码的来源、补充词义、共同文本、Skill 每份原文的身份及实际注入文本和删改。直接回答可引用原始记录，辅助回答还可引用实际提供的派生结果。空值可说明资料缺失。诊断注明路径和可见性，引用是否相关由教练核对。
- 计算器取 context.as_of_date，缺失时使用配置内的 2026-08-18。两臂同时收到有效参考日。所有资源按逻辑名称和内容哈希冻结；授权公开案例的原始字节和解析后内容均有固定清单。

## 保存、失败与计分

`protocol.json` 保存已解析的配置、公开案例与 rubric、实际请求、schema、Skill 材料、计算结果、计划顺序、统计规则和实现 SHA-256。`identity.json` 记录实验 ID、创建时间、Python、包与 SDK 版本、依赖文件、Git 提交和工作树状态。`units/<case>/<condition>/<repeat>.json` 记录每次尝试、实际顺序、延迟、服务请求 ID、原始响应或错误，以及解析结果、输入/输出哈希、自动 grade 与额外诊断。密钥和认证头排除在保存范围外。

每个单元默认最多两次应用可见尝试，SDK 自动重试为零。连接错误、超时、429 或中断后未知结果的尝试可耗用剩余预算。服务器可能已处理超时请求。未知 usage 保留空值。拒答、截断、结构无效和低分均按实际结果记录。响应先原子落盘再解析。恢复时先核对身份、重放已有响应，沿用原尝试预算。若文件损坏，错误会指出具体位置，应从同轮已校验的备份恢复。每个实验只允许一个协调进程写入。

`automated_code_score` 保留 v0.1 grader 的 20 分规则。它会计入出现的代码及可识别的证据 ID，包括正文实际否定的代码。旧 hard fail 在报告中称为“自动错误代码命中”。引用存在与语义支持、机器分与人工分分别保存。

逐题逐重复计算 skill_tools 减 direct。只对两臂均有 grade 的重复计算分差。先在题内取平均，再对有完整配对的案例等权平均。报告展示各类和逐题有效案例、配对数、分差范围、单边缺失、两臂失败率，并单列各臂成功输出均分。缺失输出不补零。部分或缺失配对的报告标为 preliminary。代表案例按最大正差、最大负差、最接近零、出现失败选择，同值按题号排序。六十或一百八十次输出并不增加独立案例数。公开题可能有训练暴露，案例可能相关，作者参与构建亦限制外推。

## 教练盲审与回导

每题预选 repeat 1，正式共 30 对。把 `review/packet.html` 和 `review/response-template.json` 一起交给教练，复制模板后填写。协调人保管根目录的 `review-map.json` 和完整可复现包。配对两份回答使用同一版式，保留回答正文；措辞和派生引用仍可能暗示条件。

教练按实际证据填写逐项主张、证据支持、正文与立场冲突、事实或计算错误、不确定性遗漏、严重错误、替代判断及成对偏好。六维分值上限依次为 5/5/3/2/3/2。盲审页面提供评分锚点。保留正文位置、理由、置信程度、评审角色及利益冲突。完成时写入带时区的时间和已确认的公开标识。缺资料、有专业分歧或暂未完成的条目可保留 pending。记录可分别授权导出。

```bash
eal experiment review-import "$RUN" --file completed-review.json
eal experiment review-export "$RUN" --extra END-001:2
```

后一个命令可为预定样本以外的异常生成额外审查，填写选择理由。它们在报告中单独汇总。导入核对实验、协议、案例、请求、A/B 与输出身份以及分值。相同记录重复导入幂等，修订增加 revision，保留原记录。报告显示最新有效真人记录、成对偏好、严重错误及分歧。公开导出只使用获授权的完整修订链重建报告。

## 离线重建

解压 ZIP 到新目录，在已安装对应 Python 依赖的环境中按以下命令操作。包含的运行时代码也可重建来自未提交工作树的结果。校验清单覆盖源代码、协议、单元、盲审材料和报告。模型服务只用于新的真实调用。

```bash
shasum -a 256 -c SHA256SUMS
PYTHONPATH=runtime python -m endurance_agent_lab experiment report .
```

开发验收、真实模型覆盖、真人审阅分别记录。开发验收依据仓库检查、Fake SDK 请求捕获、故障恢复和安装 wheel 后的离线验收。synthetic fixture 的分差只用于验证这些流程。模型与教练的实际结果分别需要真实响应和真人填写记录。
