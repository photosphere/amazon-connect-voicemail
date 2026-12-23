# Amazon Connect Customer Voicemail 一键配置脚本

`connect_voicemail_setup.py` 是一个交互式 Python 脚本，用于在已有的 Amazon Connect 实例上配置客户留言（Customer Voicemail）功能。适合在 AWS CloudShell 中运行。

脚本可重复执行：已存在的资源会复用或更新，不会重复创建。

## 配置后的效果

来电进入 IVR 流程 `Voicemail-IVR-Inbound`：

- 按 **1**：播放留言提示，客户开始留言，按 **#** 结束（或达到最长时长自动结束）。留言生成一个 Task，交给流程 `Voicemail-Task-Handling` 处理。
- 按 **2**：转到所选的人工队列。
- 超时或输入无效：播放提示后挂断。

`Voicemail-Task-Handling` 流程处理留言 Task：

```
对话分析（转写 / 情感 / 脱敏，可选）
  → 等待分析完成（超时可配置）
  → 设置工作队列为 Voicemail 队列
  → 发送邮件通知（可选）
  → 转入 Voicemail 队列，由坐席以 Task 方式接听
```

邮件通知内容包含来电号码、语音联系 ID 和留言 Task ID。

## 脚本执行步骤

| 步骤 | 内容 |
|---|---|
| 1. 检查实例 | 读取通话录音 S3 存储配置；检查 Contact Lens（对话分析）是否开启，未开启时可选择立即开启 |
| 2. S3 CORS | 给通话录音桶追加一条 GET 规则，允许 `https://<alias>.my.connect.aws` 和 `https://<alias>.awsapps.com` 访问。与已有规则合并，不覆盖 |
| 3. 队列 | 创建或复用 voicemail 专用队列（默认名 `Voicemail Queue`） |
| 4. 路由配置文件 | 把 voicemail 队列以 TASK 渠道加入所选路由配置文件，并确保 Task 并发数至少为 1 |
| 5. 邮件地址 | 创建发送通知的发件地址（可选） |
| 6. 安全配置文件 | 给所选安全配置文件开启 voicemail 录音/转写权限，可选同时补充 `BasicAgentAccess`、`MyContacts.View` |
| 7. 流程 1 | 创建或更新 `Voicemail-Task-Handling` |
| 8. 流程 2 | 创建或更新 `Voicemail-IVR-Inbound` |
| 9. 电话号码 | 把电话号码关联到 IVR 流程（可选，默认不改） |

## 前提条件

- 一个已创建的 Amazon Connect 实例，并已开启 **Call recordings** 数据存储（控制台 > 实例 > Data storage）。未开启时，留言会被录制但无法送达坐席。
- 实例中至少有一个营业时间（Hours of operation）配置，以及一个可用于转人工的标准队列。
- 如需邮件通知，实例需已开启邮件渠道。
- Python 3.9 或更高版本，以及 boto3。CloudShell（Amazon Linux 2023，Python 3.9）自带 boto3，可直接运行；预装 boto3 过旧、缺少脚本用到的 Connect API 时，脚本启动即提示 `pip3 install --user -U boto3`。本机缺少 boto3 时，脚本会自动在脚本目录下创建 `.venv`、安装 boto3，再用 `.venv` 的 Python 重新运行自己（Homebrew / 系统 Python 受 PEP 668 限制，`pip install --user` 会被拒绝）。

## 所需 IAM 权限

脚本调用的 API 如下，运行身份需要对应权限：

- **Amazon Connect**：`ListInstances`、`DescribeInstance`、`ListInstanceStorageConfigs`、`DescribeInstanceAttribute`、`UpdateInstanceAttribute`、`ListHoursOfOperations`、`ListQueues`、`CreateQueue`、`ListRoutingProfiles`、`DescribeRoutingProfile`、`UpdateRoutingProfileConcurrency`、`ListRoutingProfileQueues`、`AssociateRoutingProfileQueues`、`CreateEmailAddress`、`ListSecurityProfiles`、`ListSecurityProfilePermissions`、`UpdateSecurityProfile`、`ListContactFlows`、`CreateContactFlow`、`UpdateContactFlowContent`、`ListPhoneNumbersV2`、`AssociatePhoneNumberContactFlow`
- **Amazon S3**：`s3:GetBucketCORS`、`s3:PutBucketCORS`（作用于通话录音桶）
- **AWS STS**：`GetCallerIdentity`（用于核对凭证账号与实例账号是否一致）

## 使用方法

```bash
# 先预览，不修改任何资源
python3 connect_voicemail_setup.py --dry-run

# 正式执行
python3 connect_voicemail_setup.py

# 直接指定语言，跳过语言菜单
python3 connect_voicemail_setup.py --lang ja-JP
```

## 语言选项

部署时选择的语言决定三件事：IVR 和留言的全部提示语、播报用的 Amazon Polly 语音（Neural 引擎），以及 voicemail 对话分析（转写）的语言。可在菜单中输入序号、语言代码或名称，也可用 `--lang` 直接指定。

| 代码 | 语言 | 可选语音（第一个为默认） | 转写 | PII 脱敏 |
|---|---|---|---|---|
| `zh-CN` | 中文普通话 | Zhiyu | ✓ | |
| `yue-CN` | 粤语 | Hiujin | | |
| `en-US` | English (US) | Joanna, Matthew, Danielle, Ruth, Stephen | ✓ | ✓ |
| `en-GB` | English (British) | Amy, Emma, Brian, Arthur | ✓ | ✓ |
| `en-IN` | English (Indian) | Kajal | ✓ | ✓ |
| `ja-JP` | 日语 | Kazuha, Tomoko, Takumi | ✓ | |
| `ko-KR` | 韩语 | Seoyeon | ✓ | |
| `fr-FR` | 法语 | Lea, Remi | ✓ | ✓ |
| `de-DE` | 德语 | Vicki, Daniel | ✓ | ✓ |
| `es-ES` | 西班牙语（欧洲） | Lucia, Sergio | ✓ | ✓ |
| `es-US` | 西班牙语（美国） | Lupe, Pedro | ✓ | ✓ |
| `hi-IN` | 印地语 | Kajal | ✓ | |
| `pt-BR` | 葡萄牙语（巴西） | Camila, Vitoria, Thiago | ✓ | ✓ |
| `it-IT` | 意大利语 | Bianca, Adriano | ✓ | ✓ |

语言范围与语音参考 [connect-cdk-voice-channel](https://github.com/photosphere/connect-cdk-voice-channel) 的 `deploy_cli.py` 和 `languages_neural.csv`。转写和脱敏支持情况来自 [Connect 支持的语言](https://docs.aws.amazon.com/connect/latest/adminguide/supported-languages.html)（Post-call analytics 与 Redaction 列）。粤语不支持对话分析，选粤语时脚本不会生成转写步骤。

选定语言后，脚本会列出该语言的 6 条默认提示语（菜单、留言提示、留言成功、留言失败、输入无效、转人工失败），可直接使用或逐条修改。通知邮件的主题和正文固定为英文，不随语言变化。

## 交互参数

脚本会依次询问以下参数，方括号内为默认值，直接回车即采用：

| 参数 | 说明 |
|---|---|
| 区域 | 列出 Amazon Connect 可用区域，默认是当前区域（CloudShell 所在区域，或本机 `~/.aws/config` 中的 region）。可输入序号或区域名 |
| Connect 实例 | 列出该区域 `ACTIVE` 状态的实例（别名和 ID），默认第一个。该区域没有实例时会让你换一个区域；没有 `ListInstances` 权限时可改为手动输入实例 ARN |
| Voicemail 队列名称 | 默认 `Voicemail Queue` |
| 队列营业时间 | 从实例已有的营业时间中选择 |
| 路由配置文件 | 可多选，默认 `Basic Routing Profile` |
| 语言 | 见上文“语言选项”，默认 `zh-CN`；用了 `--lang` 时不再询问 |
| TTS 语音 | 该语言有多个 Neural 语音时让你选择，只有一个时自动使用 |
| 提示语 | 显示该语言的默认提示语，可直接使用或逐条修改 |
| 最长留言时长 | 1–1800 秒，默认 60 |
| 对话分析 / 情感分析 / PII 脱敏 | 只对支持的语言询问，见上文语言表 |
| 分析结果等待超时 | 默认 120 秒 |
| 转人工队列 | IVR 按 2 时转入，默认 `BasicQueue` |
| 邮件通知 | 发件地址前缀（默认 `voicemail.notify`）、发件域名（默认 `<alias>.email.connect.aws`）、收件人邮箱 |
| 安全配置文件 | 可多选，默认 `Admin` 和 `Agent` |
| 电话号码 | 默认不关联 |

所有参数收集完后，脚本会再次确认才开始修改资源。

## 输出

执行结束后，脚本在当前目录生成结果文件 `voicemail_setup_<实例ID前8位>_<时间戳>.json`，包含实例 ARN、是否 dry-run、所填参数以及每一步的执行状态。文件中含有通知收件人邮箱等信息，分享前请注意。

## 注意事项与已知限制

- **关联电话号码会替换号码当前的流程**，会立即影响线上来电。脚本默认不做此操作，确认后再选择。
- **voicemail 权限名未公开**。脚本会扫描实例中所有安全配置文件，找出名称含 `oicemail` 的权限并复用。如果一个都找不到，可以先在控制台给任一安全配置文件勾选 Recordings and Transcripts > Voicemail 下的 4 项，再重跑脚本自动识别；也可以在提示时手动输入权限名。
- **邮件发送步骤可能被拒绝**。`StartOutboundEmailContact` 的流程语言参数没有公开文档。如果带邮件步骤的流程创建失败（`InvalidContactFlowException` 或 `InvalidParameterException`），脚本会去掉邮件步骤重试，并在结果中标记为“需手动”。此时请在流程设计器中，在 Set working queue 与 Transfer to queue 之间手动添加 Send message 块。
- **部分语言不支持脱敏或转写**：中文、日语、韩语、印地语不支持 PII 脱敏，粤语不支持转写，脚本会自动跳过对应选项。
- **已存在的同名流程会被覆盖内容**。如果实例中已有 `Voicemail-Task-Handling` 或 `Voicemail-IVR-Inbound`，脚本会用新内容更新它们，手动改过的部分会丢失。
- 未开启 Contact Lens 时，留言没有转写。

## 配置完成后的手动验证

1. 在 Test management 中创建 AI 模拟测试，或直接拨打已关联的号码。
2. 坐席登录 CCP 并设为 Available，接听 voicemail Task，确认可以播放录音并查看转写。
3. 如开启了邮件通知，确认收件人收到通知邮件。
