#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Amazon Connect Customer - Voicemail 一键配置脚本（交互式，适合 AWS CloudShell）

配置内容（全部可重复执行；已存在的资源会复用或更新，不会重复创建）：
  0. 选择实例：先选区域，再从该区域的 Connect 实例列表中选择（均有默认序号）
  1. 检查实例：通话录音 S3 存储、对话分析（Contact Lens）开关
  2. S3 CORS：给通话录音桶追加 voicemail 需要的 GET 规则（与已有规则合并，不覆盖）
  3. 队列：创建/复用 voicemail 专用队列
  4. 路由配置文件：把队列以 TASK 渠道加入所选路由配置文件，并确保 Task 并发 >= 1
  5. 邮件地址：创建发通知用的发件地址（可选）
  6. 安全配置文件：为所选安全配置文件开启 voicemail 录音/转写权限
  7. 流程 1：Voicemail-Task-Handling（对话分析 -> 设置队列 -> 邮件通知 -> 转队列）
  8. 流程 2：Voicemail-IVR-Inbound（菜单：按 1 留言 / 按 2 转人工；按 # 结束留言）
  9. 电话号码：把号码关联到 IVR 流程（可选，默认不改）

用法（CloudShell）：
  python3 connect_voicemail_setup.py
  python3 connect_voicemail_setup.py --dry-run     # 只打印将要做的修改，不改任何资源
  python3 connect_voicemail_setup.py --lang ja-JP  # 直接指定 IVR/留言语言，跳过语言菜单

所需权限：connect:*（上述相关 API）、s3:GetBucketCors / s3:PutBucketCors
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time


def ensure_boto3():
    """CloudShell 自带 boto3。本机缺少时自动安装：

    Homebrew / 系统 Python 受 PEP 668 限制，pip 拒绝全局或 --user 安装，
    因此在脚本目录下创建 .venv，把 boto3 装进去，再用 .venv 的解释器重新执行本脚本。
    """
    import importlib.util
    if importlib.util.find_spec("boto3") is not None:
        return
    if sys.prefix != sys.base_prefix:  # 已在虚拟环境中，可直接安装
        print("缺少 boto3，正在安装到当前虚拟环境 ...")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "boto3"], check=True)
        return
    venv_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv")
    venv_python = os.path.join(venv_dir, "Scripts" if os.name == "nt" else "bin",
                               "python.exe" if os.name == "nt" else "python")
    try:
        if not os.path.exists(venv_python):
            print(f"缺少 boto3，正在创建虚拟环境 {venv_dir} ...")
            subprocess.run([sys.executable, "-m", "venv", venv_dir], check=True)
        if subprocess.run([venv_python, "-c", "import boto3"], capture_output=True).returncode != 0:
            print("正在安装 boto3 到 .venv ...")
            subprocess.run([venv_python, "-m", "pip", "install", "-q", "boto3"], check=True)
    except subprocess.CalledProcessError as e:
        sys.exit(f"自动安装 boto3 失败：{e}\n请手动运行：python3 -m venv .venv && .venv/bin/pip install boto3"
                 f" && .venv/bin/python {os.path.basename(__file__)}")
    print("使用 .venv 重新运行脚本 ...\n")
    os.execv(venv_python, [venv_python, os.path.abspath(__file__)] + sys.argv[1:])


ensure_boto3()
# CloudShell（Amazon Linux 2023）的 python3 是 3.9，boto3 每次创建 client 都会打印弃用警告，打断交互提示
import warnings  # noqa: E402
warnings.filterwarnings("ignore", message=r".*no longer support Python 3\.9.*")
import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

ARN_RE = re.compile(r"^arn:(aws[\w-]*):connect:([a-z0-9-]+):(\d{12}):instance/([0-9a-fA-F-]{36})$")

# ---------------------------------------------------------------- 语言
# IVR 提示语、TTS 语音（Polly Neural）、voicemail 对话分析语言按所选语言生成。
# 语言范围参考 connect-cdk-voice-channel/deploy_cli.py 的 LANGUAGE_GROUPS；
# 语音取自其 examples/languages/languages_neural.csv（均支持 Neural 引擎，第一个为默认）。
# analytics: 对话分析（post-call）语言代码，None = 该语言不支持 voicemail 转写
# 支持情况见 https://docs.aws.amazon.com/connect/latest/adminguide/supported-languages.html
_TEXTS_EN = {
    "menu": "Welcome. To leave a voicemail, press 1. To speak with an agent, press 2.",
    "greeting": "Please leave your message after this prompt, and press the pound key when you are finished. Please start now.",
    "vm_ok": "Thank you for your message. We will get back to you soon. Goodbye.",
    "vm_err": "Sorry, we could not save your message. Please call again later.",
    "invalid": "Sorry, we did not recognize your input. Please call again later.",
    "busy": "Sorry, we cannot connect you to an agent right now. Please call again later.",
}
_TEXTS_ES = {
    "vm_ok": "Gracias por su mensaje. Nos pondremos en contacto con usted lo antes posible. Adiós.",
    "vm_err": "Lo sentimos, no se pudo guardar su mensaje. Por favor, llame más tarde.",
    "invalid": "Lo sentimos, no hemos reconocido su selección. Por favor, llame más tarde.",
    "busy": "Lo sentimos, en este momento no podemos comunicarle con un agente. Por favor, llame más tarde.",
}
LANGUAGES = [
    {"code": "zh-CN", "label": "中文普通话 Chinese (Mandarin)", "analytics": "zh-CN", "voices": ["Zhiyu"],
     "texts": {
         "menu": "您好，欢迎致电。留言请按1，转人工服务请按2。",
         "greeting": "请在本提示结束后开始留言，留言完毕请按井号键。现在请开始留言。",
         "vm_ok": "感谢您的留言，我们会尽快与您联系，再见。",
         "vm_err": "抱歉，留言未能成功保存，请稍后再拨。",
         "invalid": "抱歉，未能识别您的输入，请稍后再拨。",
         "busy": "抱歉，暂时无法为您转接人工，请稍后再拨。"}},
    {"code": "yue-CN", "label": "粤语 Chinese (Cantonese)", "analytics": None, "voices": ["Hiujin"],
     "texts": {
         "menu": "你好，歡迎致電。留言請按1，轉接客戶服務員請按2。",
         "greeting": "請喺呢段提示之後開始留言，留言完畢請按井字鍵。而家請開始留言。",
         "vm_ok": "多謝你嘅留言，我哋會盡快同你聯絡，再見。",
         "vm_err": "對唔住，留言未能成功儲存，請稍後再打嚟。",
         "invalid": "對唔住，未能識別你嘅輸入，請稍後再打嚟。",
         "busy": "對唔住，暫時未能為你轉接客戶服務員，請稍後再打嚟。"}},
    {"code": "en-US", "label": "English (US)", "analytics": "en-US",
     "voices": ["Joanna", "Matthew", "Danielle", "Ruth", "Stephen"], "texts": _TEXTS_EN},
    {"code": "en-GB", "label": "English (British)", "analytics": "en-GB",
     "voices": ["Amy", "Emma", "Brian", "Arthur"], "texts": _TEXTS_EN},
    {"code": "en-IN", "label": "English (Indian)", "analytics": "en-IN", "voices": ["Kajal"], "texts": _TEXTS_EN},
    {"code": "ja-JP", "label": "日语 Japanese", "analytics": "ja-JP", "voices": ["Kazuha", "Tomoko", "Takumi"],
     "texts": {
         "menu": "お電話ありがとうございます。伝言を残される方は1を、担当者におつなぎする場合は2を押してください。",
         "greeting": "このご案内の後に伝言をお話しください。終わりましたらシャープを押してください。それでは、お話しください。",
         "vm_ok": "伝言をお預かりしました。折り返しご連絡いたします。お電話ありがとうございました。",
         "vm_err": "申し訳ございません。伝言を保存できませんでした。時間をおいておかけ直しください。",
         "invalid": "申し訳ございません。入力を確認できませんでした。時間をおいておかけ直しください。",
         "busy": "申し訳ございません。ただいま担当者におつなぎできません。時間をおいておかけ直しください。"}},
    {"code": "ko-KR", "label": "韩语 Korean", "analytics": "ko-KR", "voices": ["Seoyeon"],
     "texts": {
         "menu": "전화 주셔서 감사합니다. 음성 메시지를 남기시려면 1번, 상담원 연결은 2번을 눌러 주십시오.",
         "greeting": "안내가 끝나면 메시지를 남겨 주시고, 녹음을 마치시면 우물 정자를 눌러 주십시오. 지금 말씀해 주십시오.",
         "vm_ok": "메시지를 남겨 주셔서 감사합니다. 빠른 시일 내에 연락드리겠습니다. 안녕히 계십시오.",
         "vm_err": "죄송합니다. 메시지를 저장하지 못했습니다. 잠시 후 다시 전화해 주십시오.",
         "invalid": "죄송합니다. 입력을 확인하지 못했습니다. 잠시 후 다시 전화해 주십시오.",
         "busy": "죄송합니다. 지금은 상담원 연결이 어렵습니다. 잠시 후 다시 전화해 주십시오."}},
    {"code": "fr-FR", "label": "法语 French", "analytics": "fr-FR", "voices": ["Lea", "Remi"],
     "texts": {
         "menu": "Bienvenue. Pour laisser un message vocal, appuyez sur 1. Pour parler à un conseiller, appuyez sur 2.",
         "greeting": "Veuillez laisser votre message à la fin de cette annonce, puis appuyez sur la touche dièse lorsque vous avez terminé. Vous pouvez parler maintenant.",
         "vm_ok": "Merci pour votre message. Nous vous recontacterons dans les plus brefs délais. Au revoir.",
         "vm_err": "Désolé, votre message n'a pas pu être enregistré. Veuillez rappeler plus tard.",
         "invalid": "Désolé, nous n'avons pas reconnu votre saisie. Veuillez rappeler plus tard.",
         "busy": "Désolé, nous ne pouvons pas vous mettre en relation avec un conseiller pour le moment. Veuillez rappeler plus tard."}},
    {"code": "de-DE", "label": "德语 German", "analytics": "de-DE", "voices": ["Vicki", "Daniel"],
     "texts": {
         "menu": "Willkommen. Um eine Nachricht zu hinterlassen, drücken Sie die 1. Um mit einem Mitarbeiter zu sprechen, drücken Sie die 2.",
         "greeting": "Bitte hinterlassen Sie Ihre Nachricht nach dieser Ansage und drücken Sie die Rautetaste, wenn Sie fertig sind. Bitte sprechen Sie jetzt.",
         "vm_ok": "Vielen Dank für Ihre Nachricht. Wir melden uns so schnell wie möglich bei Ihnen. Auf Wiederhören.",
         "vm_err": "Leider konnte Ihre Nachricht nicht gespeichert werden. Bitte rufen Sie später erneut an.",
         "invalid": "Leider haben wir Ihre Eingabe nicht erkannt. Bitte rufen Sie später erneut an.",
         "busy": "Leider können wir Sie derzeit nicht mit einem Mitarbeiter verbinden. Bitte rufen Sie später erneut an."}},
    {"code": "es-ES", "label": "西班牙语 Spanish (European)", "analytics": "es-ES", "voices": ["Lucia", "Sergio"],
     "texts": dict(_TEXTS_ES,
                   menu="Bienvenido. Para dejar un mensaje de voz, pulse 1. Para hablar con un agente, pulse 2.",
                   greeting="Deje su mensaje al terminar este aviso y pulse la tecla almohadilla cuando haya terminado. Puede hablar ahora.")},
    {"code": "es-US", "label": "西班牙语 Spanish (US)", "analytics": "es-US", "voices": ["Lupe", "Pedro"],
     "texts": dict(_TEXTS_ES,
                   menu="Bienvenido. Para dejar un mensaje de voz, oprima 1. Para hablar con un agente, oprima 2.",
                   greeting="Deje su mensaje al terminar este aviso y oprima la tecla de numeral cuando haya terminado. Puede hablar ahora.")},
    {"code": "hi-IN", "label": "印地语 Hindi", "analytics": "hi-IN", "voices": ["Kajal"],
     "texts": {
         "menu": "कॉल करने के लिए धन्यवाद। संदेश छोड़ने के लिए 1 दबाएँ। एजेंट से बात करने के लिए 2 दबाएँ।",
         "greeting": "कृपया इस संदेश के बाद अपना संदेश रिकॉर्ड करें, और समाप्त होने पर हैश की दबाएँ। अब बोलना शुरू करें।",
         "vm_ok": "आपके संदेश के लिए धन्यवाद। हम जल्द ही आपसे संपर्क करेंगे। नमस्ते।",
         "vm_err": "क्षमा करें, आपका संदेश सहेजा नहीं जा सका। कृपया बाद में दोबारा कॉल करें।",
         "invalid": "क्षमा करें, हम आपका इनपुट पहचान नहीं पाए। कृपया बाद में दोबारा कॉल करें।",
         "busy": "क्षमा करें, इस समय हम आपको एजेंट से नहीं जोड़ सकते। कृपया बाद में दोबारा कॉल करें।"}},
    {"code": "pt-BR", "label": "葡萄牙语 Portuguese (Brazilian)", "analytics": "pt-BR",
     "voices": ["Camila", "Vitoria", "Thiago"],
     "texts": {
         "menu": "Bem-vindo. Para deixar uma mensagem de voz, pressione 1. Para falar com um atendente, pressione 2.",
         "greeting": "Deixe sua mensagem após este aviso e pressione a tecla jogo da velha quando terminar. Pode falar agora.",
         "vm_ok": "Obrigado pela sua mensagem. Entraremos em contato em breve. Até logo.",
         "vm_err": "Desculpe, não foi possível salvar sua mensagem. Por favor, ligue novamente mais tarde.",
         "invalid": "Desculpe, não reconhecemos sua opção. Por favor, ligue novamente mais tarde.",
         "busy": "Desculpe, no momento não é possível transferir para um atendente. Por favor, ligue novamente mais tarde."}},
    {"code": "it-IT", "label": "意大利语 Italian", "analytics": "it-IT", "voices": ["Bianca", "Adriano"],
     "texts": {
         "menu": "Benvenuto. Per lasciare un messaggio vocale, prema 1. Per parlare con un operatore, prema 2.",
         "greeting": "Lasci il suo messaggio al termine di questo avviso e prema il tasto cancelletto quando ha finito. Può parlare ora.",
         "vm_ok": "Grazie per il suo messaggio. La ricontatteremo al più presto. Arrivederci.",
         "vm_err": "Siamo spiacenti, non è stato possibile salvare il messaggio. La preghiamo di richiamare più tardi.",
         "invalid": "Siamo spiacenti, non abbiamo riconosciuto la sua scelta. La preghiamo di richiamare più tardi.",
         "busy": "Siamo spiacenti, al momento non è possibile metterla in contatto con un operatore. La preghiamo di richiamare più tardi."}},
]
LANG_BY_CODE = {l["code"].lower(): l for l in LANGUAGES}
TEXT_KEYS = ("menu", "greeting", "vm_ok", "vm_err", "invalid", "busy")
# 对话分析脱敏只支持部分语言（中文、日语、韩语、印地语不支持）
REDACTION_LANGS = {"en-US", "en-GB", "en-IN", "en-AU", "es-US", "es-ES", "fr-FR", "fr-CA", "de-DE", "it-IT",
                   "pt-BR", "pt-PT"}

# 已知存在的通用权限名（坐席接 task / 在 CCP 播放录音需要）
AGENT_BASE_PERMS = ["BasicAgentAccess", "MyContacts.View"]

# 脚本用到的较新 Connect API；预装的 boto3 太旧时启动即提示升级，避免执行到一半才失败
REQUIRED_CONNECT_APIS = ["create_email_address", "list_phone_numbers_v2", "update_routing_profile_concurrency",
                         "list_security_profile_permissions", "update_contact_flow_content"]

DRY_RUN = False
LANG_ARG = None
SUMMARY = []


# ---------------------------------------------------------------- 交互工具
def ask(prompt, default=None, required=True, validator=None):
    while True:
        suffix = f" [{default}]" if default not in (None, "") else ""
        val = input(f"{prompt}{suffix}: ").strip()
        if not val and default is not None:
            val = str(default)
        if not val and required:
            print("  必填，请输入。")
            continue
        if validator and val:
            msg = validator(val)
            if msg:
                print(f"  {msg}")
                continue
        return val


def yes(prompt, default=True):
    d = "Y/n" if default else "y/N"
    while True:
        v = input(f"{prompt} ({d}): ").strip().lower()
        if not v:
            return default
        if v in ("y", "yes", "是"):
            return True
        if v in ("n", "no", "否"):
            return False


def choose(prompt, options, default_idx=0, multi=False, default_multi=None):
    """options: list[(label, value)]"""
    print(prompt)
    for i, (label, _) in enumerate(options, 1):
        print(f"  {i}. {label}")
    if multi:
        dflt = ",".join(str(i + 1) for i in (default_multi or []))
        while True:
            raw = ask("输入序号，多个用逗号分隔（留空跳过）", default=dflt, required=False)
            if not raw:
                return []
            try:
                idx = sorted({int(x) - 1 for x in raw.split(",") if x.strip()})
                if all(0 <= i < len(options) for i in idx):
                    return [options[i][1] for i in idx]
            except ValueError:
                pass
            print("  序号无效。")
    while True:
        raw = ask("输入序号", default=default_idx + 1)
        try:
            i = int(raw) - 1
            if 0 <= i < len(options):
                return options[i][1]
        except ValueError:
            hit = [v for label, v in options if raw in (label, v)]
            if hit:
                return hit[0]
        print("  序号无效。")


def match_language(raw):
    """按序号、语言代码（如 ja-JP）或名称片段（如 japanese / 日语）匹配，返回 LANGUAGES 中的一项或 None"""
    key = raw.strip().casefold()
    if not key:
        return None
    if key.isdigit():
        i = int(key) - 1
        return LANGUAGES[i] if 0 <= i < len(LANGUAGES) else None
    if key in LANG_BY_CODE:
        return LANG_BY_CODE[key]
    hits = [l for l in LANGUAGES if key in l["label"].casefold()]
    return hits[0] if len(hits) == 1 else None


def select_language(preset=None):
    if preset:
        L = match_language(preset)
        if not L:
            sys.exit(f"--lang {preset} 不在支持列表中：{', '.join(l['code'] for l in LANGUAGES)}")
        return L
    print("IVR / 留言语言（决定提示语、TTS 语音和对话分析语言）：")
    for i, l in enumerate(LANGUAGES, 1):
        note = "" if l["analytics"] else "（不支持转写）"
        print(f"  {i:>2}. {l['code']:<7} {l['label']}{note}")
    while True:
        raw = ask("输入序号、语言代码（如 ja-JP）或名称", 1)
        L = match_language(raw)
        if L:
            return L
        print(f"  未匹配到唯一的语言「{raw}」，请输入序号或语言代码。")


def select_instance():
    """先选区域，再从该区域 ACTIVE 状态的 Connect 实例中选择。返回 (region, instance_arn)"""
    try:
        base = boto3.session.Session()
    except Exception as e:  # 例如 AWS_PROFILE 指向不存在的 profile
        sys.exit(f"AWS 配置有误：{e}")
    regions = sorted(base.get_available_regions("connect")) or [
        "us-east-1", "us-west-2", "af-south-1", "ap-northeast-1", "ap-northeast-2", "ap-southeast-1",
        "ap-southeast-2", "ca-central-1", "eu-central-1", "eu-west-2"]
    # 默认区域 = 当前区域：CloudShell 设置 AWS_REGION；本机取 AWS_DEFAULT_REGION / ~/.aws/config
    cur = os.environ.get("AWS_REGION") or base.region_name or "us-east-1"
    if cur not in regions:
        regions.append(cur)
    try:
        ident = boto3.client("sts", region_name=cur).get_caller_identity()
    except Exception as e:
        sys.exit(f"AWS 凭证无效或已过期：{e}\n请更新凭证后重试（aws sts get-caller-identity 可检查）。")
    print(f"  当前身份：{ident['Arn']}（账号 {ident['Account']}）")
    while True:
        region = choose("Connect 实例所在区域：", [(r, r) for r in regions], default_idx=regions.index(cur))
        print(f"  正在查询 {region} 的 Connect 实例 ...")
        try:
            insts = [i for i in paginate(boto3.client("connect", region_name=region).list_instances,
                                         "InstanceSummaryList")
                     if i.get("InstanceStatus") == "ACTIVE"]
        except Exception as e:  # 权限不足、未开通的 opt-in 区域、网络错误等
            print(f"  列出实例失败：{code_of(e) or e}")
            if yes("  手动输入实例 ARN？", False):
                arn = ask("  Connect 实例 ARN", validator=lambda v: None if ARN_RE.match(v) and
                          ARN_RE.match(v).group(2) == region else f"ARN 格式不正确或不在 {region}")
                return region, arn
            continue
        if not insts:
            print(f"  {region} 没有 ACTIVE 状态的 Connect 实例，请换一个区域。")
            continue
        insts.sort(key=lambda i: (i.get("InstanceAlias") or "").lower())
        arn = choose(f"{region} 的 Connect 实例：",
                     [(f"{i.get('InstanceAlias') or '-'}  ({i['Id']})", i["Arn"]) for i in insts])
        return region, arn


def step(title):
    print("\n" + "=" * 70 + f"\n▶ {title}\n" + "=" * 70)


def record(kind, name, status, detail=""):
    SUMMARY.append({"type": kind, "name": name, "status": status, "detail": detail})
    print(f"  [{status}] {kind}: {name} {detail}")


def code_of(e):
    return e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""


def paginate(fn, key, **kw):
    out, token = [], None
    while True:
        args = dict(kw)
        if token:
            args["NextToken"] = token
        resp = fn(**args)
        out.extend(resp.get(key, []))
        token = resp.get("NextToken")
        if not token:
            return out


# ---------------------------------------------------------------- 实例检查
def check_instance(cx, iid, arn):
    step("1. 检查实例")
    inst = cx.describe_instance(InstanceId=iid)["Instance"]
    alias = inst.get("InstanceAlias") or ""
    print(f"  实例别名: {alias}  状态: {inst.get('InstanceStatus')}")

    bucket = prefix = None
    cfgs = cx.list_instance_storage_configs(InstanceId=iid, ResourceType="CALL_RECORDINGS").get("StorageConfigs", [])
    for c in cfgs:
        if c.get("StorageType") == "S3" and c.get("S3Config"):
            bucket = c["S3Config"]["BucketName"]
            prefix = c["S3Config"].get("BucketPrefix")
    if bucket:
        record("通话录音存储", bucket, "OK", f"prefix={prefix}")
    else:
        record("通话录音存储", "-", "缺失",
               "未开启：voicemail 会被录下但无法送达。请在 Connect 控制台 > 实例 > Data storage 开启 Call recordings")

    try:
        v = cx.describe_instance_attribute(InstanceId=iid, AttributeType="CONTACT_LENS")["Attribute"]["Value"]
    except ClientError as e:
        v = f"未知({code_of(e)})"
    if v == "true":
        record("对话分析(Contact Lens)", "CONTACT_LENS", "OK")
        lens_ok = True
    else:
        lens_ok = False
        if yes(f"  对话分析当前为 {v}，转写/情感分析需要它。现在开启？", True):
            if not DRY_RUN:
                cx.update_instance_attribute(InstanceId=iid, AttributeType="CONTACT_LENS", Value="true")
            record("对话分析(Contact Lens)", "CONTACT_LENS", "已开启" if not DRY_RUN else "DRY-RUN")
            lens_ok = True
        else:
            record("对话分析(Contact Lens)", "CONTACT_LENS", "跳过", "voicemail 将没有转写")
    return alias, bucket, lens_ok


# ---------------------------------------------------------------- S3 CORS
def configure_cors(s3, bucket, alias):
    step("2. 通话录音桶 CORS")
    if not bucket:
        record("CORS", "-", "跳过", "没有录音桶")
        return
    origins = [f"https://{alias}.my.connect.aws", f"https://{alias}.awsapps.com"]
    try:
        rules = s3.get_bucket_cors(Bucket=bucket).get("CORSRules", [])
    except ClientError as e:
        if code_of(e) != "NoSuchCORSConfiguration":
            raise
        rules = []
    for r in rules:
        if "GET" in r.get("AllowedMethods", []) and set(origins) <= set(r.get("AllowedOrigins", [])):
            record("CORS", bucket, "已存在", ", ".join(origins))
            return
    new_rules = rules + [{"AllowedMethods": ["GET"], "AllowedOrigins": origins}]
    print(f"  将追加规则（保留已有 {len(rules)} 条）：GET from {origins}")
    if not DRY_RUN:
        s3.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": new_rules})
    record("CORS", bucket, "已添加" if not DRY_RUN else "DRY-RUN", ", ".join(origins))


# ---------------------------------------------------------------- 队列
def ensure_queue(cx, iid, name, hours_id):
    step("3. Voicemail 队列")
    for q in paginate(cx.list_queues, "QueueSummaryList", InstanceId=iid, QueueTypes=["STANDARD"]):
        if q.get("Name") == name:
            record("队列", name, "已存在", q["Id"])
            return q["Id"], q["Arn"]
    if DRY_RUN:
        record("队列", name, "DRY-RUN", "将创建")
        return "DRY-RUN-QUEUE", "arn:dry-run:queue"
    r = cx.create_queue(InstanceId=iid, Name=name, Description="Queue for voicemail tasks",
                        HoursOfOperationId=hours_id)
    record("队列", name, "已创建", r["QueueId"])
    return r["QueueId"], r["QueueArn"]


# ---------------------------------------------------------------- 路由配置文件
def ensure_routing(cx, iid, rp_ids, queue_id, rp_names):
    step("4. 路由配置文件")
    for rp_id in rp_ids:
        name = rp_names.get(rp_id, rp_id)
        rp = cx.describe_routing_profile(InstanceId=iid, RoutingProfileId=rp_id)["RoutingProfile"]
        mcs = rp.get("MediaConcurrencies", [])
        task = [m for m in mcs if m.get("Channel") == "TASK"]
        if not task or task[0].get("Concurrency", 0) < 1:
            new = [m for m in mcs if m.get("Channel") != "TASK"] + [
                {"Channel": "TASK", "Concurrency": 1,
                 "CrossChannelBehavior": {"BehaviorType": "ROUTE_CURRENT_CHANNEL_ONLY"}}]
            if not DRY_RUN:
                cx.update_routing_profile_concurrency(InstanceId=iid, RoutingProfileId=rp_id, MediaConcurrencies=new)
            record("Task 并发", name, "已开启" if not DRY_RUN else "DRY-RUN", "TASK=1")
        existing = paginate(cx.list_routing_profile_queues, "RoutingProfileQueueConfigSummaryList",
                            InstanceId=iid, RoutingProfileId=rp_id)
        if any(x.get("QueueId") == queue_id and x.get("Channel") == "TASK" for x in existing):
            record("路由队列", name, "已存在", "Voicemail Queue / TASK")
            continue
        if not DRY_RUN:
            cx.associate_routing_profile_queues(
                InstanceId=iid, RoutingProfileId=rp_id,
                QueueConfigs=[{"QueueReference": {"QueueId": queue_id, "Channel": "TASK"},
                               "Priority": 1, "Delay": 0}])
        record("路由队列", name, "已添加" if not DRY_RUN else "DRY-RUN", "Voicemail Queue / TASK")


# ---------------------------------------------------------------- 邮件地址
def ensure_email(cx, iid, address, display):
    step("5. 通知发件地址")
    if DRY_RUN:
        record("邮件地址", address, "DRY-RUN", "将创建")
        return True
    try:
        cx.create_email_address(InstanceId=iid, EmailAddress=address, DisplayName=display,
                                Description="Sender for voicemail notifications")
        record("邮件地址", address, "已创建")
        return True
    except ClientError as e:
        c = code_of(e)
        if c in ("DuplicateResourceException", "ResourceConflictException"):
            record("邮件地址", address, "已存在")
            return True
        record("邮件地址", address, "失败", f"{c}: {e}（实例可能未开启邮件渠道）")
        return False


# ---------------------------------------------------------------- 安全配置文件
def discover_vm_perms(cx, iid, profiles):
    found = set()
    for p in profiles:
        try:
            perms = paginate(cx.list_security_profile_permissions, "Permissions",
                             InstanceId=iid, SecurityProfileId=p["Id"])
        except ClientError:
            continue
        found |= {x for x in perms if "oicemail" in x}
    return sorted(found)


def ensure_permissions(cx, iid, sp_ids, sp_names, vm_perms, add_base):
    step("6. 安全配置文件权限")
    for sp_id in sp_ids:
        name = sp_names.get(sp_id, sp_id)
        cur = set(paginate(cx.list_security_profile_permissions, "Permissions",
                           InstanceId=iid, SecurityProfileId=sp_id))
        want = set(vm_perms) | (set(AGENT_BASE_PERMS) if add_base else set())
        missing = sorted(want - cur)
        if not missing:
            record("权限", name, "已具备")
            continue
        print(f"  {name} 将新增：{missing}")
        if not DRY_RUN:
            try:
                cx.update_security_profile(InstanceId=iid, SecurityProfileId=sp_id,
                                           Permissions=sorted(cur | want))
            except ClientError as e:
                record("权限", name, "失败", f"{code_of(e)}: {e}")
                continue
        record("权限", name, "已更新" if not DRY_RUN else "DRY-RUN", f"+{len(missing)} 项")


# ---------------------------------------------------------------- 流程定义
def _meta(order):
    return {"entryPointPosition": {"x": 20, "y": 40},
            "ActionMetadata": {k: {"position": {"x": 160 + 260 * i, "y": 40 + (i % 2) * 160}}
                               for i, k in enumerate(order)}}


def build_task_flow(cfg, queue_arn, include_email):
    analytics = {"Enabled": "True", "AnalyticsLanguages": [cfg["analytics_lang"]], "AnalyticsModes": ["ContactLens"]}
    if cfg["sentiment"]:
        analytics["SentimentConfiguration"] = {"Enabled": "True"}
    if cfg["redaction"]:
        analytics["ConversationalAnalyticsRedactionConfiguration"] = {
            "Enabled": "True", "RedactionResults": "RedactedAndOriginal", "RedactionMaskMode": "PII"}
    after_queue = "sm_render" if include_email else "xfer"
    acts = []
    if cfg["analytics"]:
        acts += [
            {"Identifier": "analytics", "Type": "UpdateContactRecordingAndAnalyticsBehavior",
             "Parameters": {"VoicemailBehavior": {"VoicemailAnalyticsBehavior": analytics}},
             "Transitions": {"NextAction": "proc", "Errors": [
                 {"NextAction": "setq", "ErrorType": "NoMatchingError"},
                 {"NextAction": "setq", "ErrorType": "ChannelMismatch"}]}},
            {"Identifier": "proc", "Type": "StartExistingMessageProcessing",
             "Parameters": {"ProcessingTimeoutSeconds": str(cfg["analytics_timeout"]), "MediaChannel": "Voicemail"},
             "Transitions": {"NextAction": "setq", "Errors": [
                 {"NextAction": "setq", "ErrorType": "NoMatchingError"},
                 {"NextAction": "setq", "ErrorType": "TimeLimitExceeded"}]}},
        ]
    acts.append({"Identifier": "setq", "Type": "UpdateContactTargetQueue", "Parameters": {"QueueId": queue_arn},
                 "Transitions": {"NextAction": after_queue,
                                 "Errors": [{"NextAction": "disc", "ErrorType": "NoMatchingError"}]}})
    if include_email:
        # Send message 块在流程语言里由 3 个 action 组成；StartOutboundEmailContact 的消息字段
        # 未见公开文档，如导入失败脚本会自动去掉邮件步骤重试。
        acts += [
            {"Identifier": "sm_render", "Type": "RenderMessageTemplate", "Parameters": {},
             "Transitions": {"NextAction": "sm_create", "Errors": [
                 {"NextAction": "xfer", "ErrorType": "NoMatchingError"},
                 {"NextAction": "xfer", "ErrorType": "TemplateRenderingError"}]}},
            {"Identifier": "sm_create", "Type": "CreateContact",
             "Parameters": {"Channel": "EMAIL", "RelatedContact": "CURRENT"},
             "Transitions": {"NextAction": "sm_email",
                             "Errors": [{"NextAction": "xfer", "ErrorType": "NoMatchingError"}]}},
            {"Identifier": "sm_email", "Type": "StartOutboundEmailContact",
             "Parameters": {
                 "FromEmailAddress": {"EmailAddress": cfg["email_from"]},
                 "DestinationEmailAddress": {"EmailAddress": cfg["email_to"]},
                 "EmailMessage": {"MessageSourceType": "RAW", "RawMessage": {
                     "Subject": "[Voicemail] New voicemail from $.Attributes.callingNumber",
                     "Body": ("A new voicemail was left and routed to $.Queue.Name.\n"
                              "Caller number: $.Attributes.callingNumber\n"
                              "Voice contact ID: $.Attributes.voiceContactId\n"
                              "Voicemail task ID: $.ContactId"),
                     "ContentType": "text/plain"}}},
             "Transitions": {"NextAction": "xfer",
                             "Errors": [{"NextAction": "xfer", "ErrorType": "NoMatchingError"}]}},
        ]
    acts += [
        {"Identifier": "xfer", "Type": "TransferContactToQueue", "Parameters": {},
         "Transitions": {"NextAction": "disc", "Errors": [
             {"NextAction": "disc", "ErrorType": "QueueAtCapacity"},
             {"NextAction": "disc", "ErrorType": "NoMatchingError"}]}},
        {"Identifier": "disc", "Type": "DisconnectParticipant", "Parameters": {}, "Transitions": {}},
    ]
    return {"Version": "2019-10-30", "StartAction": acts[0]["Identifier"],
            "Metadata": _meta([a["Identifier"] for a in acts]), "Actions": acts}


def build_ivr_flow(cfg, task_flow_arn, agent_queue_arn):
    t = cfg["texts"]

    def msg(i, text, nxt):
        return {"Identifier": i, "Type": "MessageParticipant", "Parameters": {"Text": text},
                "Transitions": {"NextAction": nxt, "Errors": [{"NextAction": nxt, "ErrorType": "NoMatchingError"}]}}

    acts = [
        {"Identifier": "voice", "Type": "UpdateContactTextToSpeechVoice",
         "Parameters": {"TextToSpeechVoice": cfg["voice"], "TextToSpeechEngine": "Neural"},
         "Transitions": {"NextAction": "menu"}},
        {"Identifier": "menu", "Type": "GetParticipantInput",
         "Parameters": {"Text": t["menu"], "StoreInput": "False", "InputTimeLimitSeconds": "8"},
         "Transitions": {"NextAction": "invalid", "Conditions": [
             {"NextAction": "vm", "Condition": {"Operator": "Equals", "Operands": ["1"]}},
             {"NextAction": "setq", "Condition": {"Operator": "Equals", "Operands": ["2"]}}],
             "Errors": [{"NextAction": "invalid", "ErrorType": e} for e in
                        ("InputTimeLimitExceeded", "NoMatchingCondition", "NoMatchingError")]}},
        {"Identifier": "vm", "Type": "TransferToVoicemail",
         "Parameters": {"MaxDurationSeconds": str(cfg["max_duration"]),
                        "GreetingMessage": {"Text": t["greeting"]},
                        "TaskConfiguration": {"Name": "Voicemail", "ContactFlowId": task_flow_arn,
                                              "Description": "Voicemail left via IVR option 1",
                                              "Attributes": {"voiceContactId": "$.ContactId",
                                                             "callingNumber": "$.CustomerEndpoint.Address"}}},
         "Transitions": {"NextAction": "vmok", "Errors": [
             {"NextAction": "vmok", "ErrorType": "TimeLimitExceeded"},
             {"NextAction": "vmerr", "ErrorType": "NoMatchingError"}]}},
        msg("vmok", t["vm_ok"], "disc"),
        msg("vmerr", t["vm_err"], "disc"),
        msg("invalid", t["invalid"], "disc"),
        {"Identifier": "setq", "Type": "UpdateContactTargetQueue", "Parameters": {"QueueId": agent_queue_arn},
         "Transitions": {"NextAction": "xfer", "Errors": [{"NextAction": "busy", "ErrorType": "NoMatchingError"}]}},
        {"Identifier": "xfer", "Type": "TransferContactToQueue", "Parameters": {},
         "Transitions": {"NextAction": "busy", "Errors": [
             {"NextAction": "busy", "ErrorType": "QueueAtCapacity"},
             {"NextAction": "busy", "ErrorType": "NoMatchingError"}]}},
        msg("busy", t["busy"], "disc"),
        {"Identifier": "disc", "Type": "DisconnectParticipant", "Parameters": {}, "Transitions": {}},
    ]
    return {"Version": "2019-10-30", "StartAction": "voice",
            "Metadata": _meta([a["Identifier"] for a in acts]), "Actions": acts}


def upsert_flow(cx, iid, name, desc, content):
    existing = {f["Name"]: f for f in paginate(cx.list_contact_flows, "ContactFlowSummaryList",
                                               InstanceId=iid, ContactFlowTypes=["CONTACT_FLOW"])}
    body = json.dumps(content, ensure_ascii=False)
    if DRY_RUN:
        record("流程", name, "DRY-RUN", "更新" if name in existing else "创建")
        return existing.get(name, {}).get("Arn", f"arn:dry-run:contact-flow/{name}")
    if name in existing:
        cx.update_contact_flow_content(InstanceId=iid, ContactFlowId=existing[name]["Id"], Content=body)
        record("流程", name, "已更新", existing[name]["Id"])
        return existing[name]["Arn"]
    r = cx.create_contact_flow(InstanceId=iid, Name=name, Type="CONTACT_FLOW", Description=desc,
                               Content=body, Status="PUBLISHED")
    record("流程", name, "已创建并发布", r["ContactFlowId"])
    return r["ContactFlowArn"]


# ---------------------------------------------------------------- 主流程
def main():
    global DRY_RUN, LANG_ARG
    ap = argparse.ArgumentParser(description="Amazon Connect voicemail setup")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不修改资源")
    ap.add_argument("--lang", help="IVR/留言语言代码，跳过语言菜单。可选："
                    + ", ".join(l["code"] for l in LANGUAGES))
    args = ap.parse_args()
    DRY_RUN, LANG_ARG = args.dry_run, args.lang
    if LANG_ARG and not match_language(LANG_ARG):
        ap.error(f"--lang {LANG_ARG} 不支持。可选：{', '.join(l['code'] for l in LANGUAGES)}")

    print("Amazon Connect Customer - Voicemail 配置向导" + ("（DRY-RUN）" if DRY_RUN else ""))
    step("选择 Connect 实例")
    region, arn = select_instance()
    _, _, _, iid = ARN_RE.match(arn).groups()
    sess = boto3.session.Session(region_name=region)
    cx, s3 = sess.client("connect"), sess.client("s3")
    missing = [m for m in REQUIRED_CONNECT_APIS if not hasattr(cx, m)]
    if missing:
        sys.exit(f"当前 boto3 {boto3.__version__} 太旧，缺少 Connect API：{', '.join(missing)}\n"
                 "请升级后重跑：pip3 install --user -U boto3")

    alias, bucket, lens_ok = check_instance(cx, iid, arn)

    # ---------- 收集参数
    step("参数设置")
    cfg = {}
    queue_name = ask("Voicemail 队列名称", "Voicemail Queue")
    hours = paginate(cx.list_hours_of_operations, "HoursOfOperationSummaryList", InstanceId=iid)
    if not hours:
        sys.exit("实例没有营业时间配置（Hours of operation），无法创建队列。")
    hours_id = choose("选择队列的营业时间：", [(h["Name"], h["Id"]) for h in hours])

    rps = paginate(cx.list_routing_profiles, "RoutingProfileSummaryList", InstanceId=iid)
    rp_names = {r["Id"]: r["Name"] for r in rps}
    dflt = [i for i, r in enumerate(rps) if r["Name"] == "Basic Routing Profile"]
    rp_ids = choose("哪些路由配置文件的坐席接 voicemail task？", [(r["Name"], r["Id"]) for r in rps],
                    multi=True, default_multi=dflt)

    L = select_language(LANG_ARG)
    cfg["lang"] = L["code"]
    cfg["analytics_lang"] = L["analytics"]
    cfg["voice"] = L["voices"][0] if len(L["voices"]) == 1 else choose(
        f"{L['label']} 的 TTS 语音（Polly Neural）：", [(v, v) for v in L["voices"]])
    print(f"  语言 {L['code']}，语音 {cfg['voice']}（Neural）")
    cfg["texts"] = dict(L["texts"])
    print("  该语言的默认提示语：")
    for k in TEXT_KEYS:
        print(f"    {k:<8} {cfg['texts'][k]}")
    if yes("使用以上默认提示语？（否则逐条输入）", True) is False:
        for k in TEXT_KEYS:
            cfg["texts"][k] = ask(f"  提示语 {k}", cfg["texts"][k])
    cfg["max_duration"] = int(ask("最长留言时长（秒，1-1800）", 60,
                                  validator=lambda v: None if v.isdigit() and 1 <= int(v) <= 1800 else "1-1800"))
    if L["analytics"]:
        cfg["analytics"] = yes("开启 voicemail 对话分析（转写）？", lens_ok)
    else:
        print(f"  提示：{L['label']} 不支持对话分析，voicemail 将没有转写。")
        cfg["analytics"] = False
    cfg["sentiment"] = cfg["analytics"] and yes("  开启情感分析？", True)
    cfg["redaction"] = False
    if cfg["analytics"]:
        if L["analytics"] in REDACTION_LANGS:
            cfg["redaction"] = yes("  开启 PII 脱敏？", True)
        else:
            print(f"  提示：{L['analytics']} 不支持对话分析脱敏，已跳过。")
        cfg["analytics_timeout"] = int(ask("  等待分析结果的超时（秒）", 120))

    queues = paginate(cx.list_queues, "QueueSummaryList", InstanceId=iid, QueueTypes=["STANDARD"])
    qopts = [(q["Name"], q["Arn"]) for q in queues if q.get("Name") != queue_name]
    di = next((i for i, (n, _) in enumerate(qopts) if n == "BasicQueue"), 0)
    agent_queue_arn = choose("IVR 按 2 转人工的队列：", qopts, default_idx=di) if qopts else None
    if not agent_queue_arn:
        sys.exit("没有可用于转人工的队列。")

    want_email = yes("新留言时发送邮件通知？", True)
    if want_email:
        local = ask("  发件地址前缀", "voicemail.notify",
                    validator=lambda v: None if re.match(r"^[A-Za-z0-9.]+$", v) else "只能包含字母、数字和点")
        domain = ask("  发件域名", f"{alias}.email.connect.aws")
        cfg["email_from"] = f"{local}@{domain}"
        cfg["email_to"] = ask("  通知收件人邮箱",
                              validator=lambda v: None if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v) else "邮箱格式不正确")

    sps = paginate(cx.list_security_profiles, "SecurityProfileSummaryList", InstanceId=iid)
    sp_names = {p["Id"]: p["Name"] for p in sps}
    dsp = [i for i, p in enumerate(sps) if p["Name"] in ("Admin", "Agent")]
    sp_ids = choose("给哪些安全配置文件开 voicemail 权限？", [(p["Name"], p["Id"]) for p in sps],
                    multi=True, default_multi=dsp)
    vm_perms = discover_vm_perms(cx, iid, sps)
    if vm_perms:
        print(f"  已从实例中识别到 voicemail 权限名：{vm_perms}")
    elif sp_ids:
        print("  未在任何安全配置文件中找到 voicemail 权限名（API 名称未公开）。\n"
              "  可先在控制台给任一配置文件勾选 Recordings and Transcripts > Voicemail 的 4 项后重跑脚本自动识别，\n"
              "  或在此手动输入（逗号分隔，留空则只加基础坐席权限）。")
        raw = ask("  voicemail 权限名", "", required=False)
        vm_perms = [x.strip() for x in raw.split(",") if x.strip()]
    add_base = bool(sp_ids) and yes(f"  同时确保坐席基础权限 {AGENT_BASE_PERMS}？", True)

    phones = []
    try:
        phones = paginate(cx.list_phone_numbers_v2, "ListPhoneNumbersSummaryList", TargetArn=arn)
    except ClientError:
        pass
    phone_id = None
    if phones and yes("把电话号码关联到 IVR 流程？（会替换号码当前的流程，影响线上来电）", False):
        phone_id = choose("选择号码：", [(p["PhoneNumber"], p["PhoneNumberId"]) for p in phones])

    print("\n即将执行以上配置。" + ("（DRY-RUN，不会修改）" if DRY_RUN else ""))
    if not yes("确认继续？", True):
        return

    # ---------- 执行
    configure_cors(s3, bucket, alias)
    queue_id, queue_arn = ensure_queue(cx, iid, queue_name, hours_id)
    if rp_ids:
        ensure_routing(cx, iid, rp_ids, queue_id, rp_names)
    email_ok = ensure_email(cx, iid, cfg["email_from"], "Voicemail Notification") if want_email else False
    if sp_ids:
        ensure_permissions(cx, iid, sp_ids, sp_names, vm_perms, add_base)

    step("7. 流程 Voicemail-Task-Handling")
    try:
        task_flow_arn = upsert_flow(cx, iid, "Voicemail-Task-Handling",
                                    "Voicemail task: analytics, notify, route to voicemail queue",
                                    build_task_flow(cfg, queue_arn, email_ok))
    except ClientError as e:
        if not email_ok or code_of(e) not in ("InvalidContactFlowException", "InvalidParameterException"):
            raise
        print(f"  含邮件步骤的流程被拒绝（{code_of(e)}），去掉邮件步骤重试。")
        print(f"  详情：{getattr(e, 'response', {}).get('problems', e)}")
        task_flow_arn = upsert_flow(cx, iid, "Voicemail-Task-Handling",
                                    "Voicemail task: analytics, route to voicemail queue",
                                    build_task_flow(cfg, queue_arn, False))
        record("邮件通知", cfg["email_to"], "需手动",
               "在流程设计器中于 Set working queue 和 Transfer to queue 之间加 Send message 块")

    time.sleep(2)
    step("8. 流程 Voicemail-IVR-Inbound")
    ivr_arn = upsert_flow(cx, iid, "Voicemail-IVR-Inbound",
                          "IVR: press 1 to leave voicemail (# to finish), 2 for agent",
                          build_ivr_flow(cfg, task_flow_arn, agent_queue_arn))

    if phone_id:
        step("9. 电话号码")
        if not DRY_RUN:
            cx.associate_phone_number_contact_flow(PhoneNumberId=phone_id, InstanceId=iid,
                                                   ContactFlowId=ivr_arn.split("/")[-1])
        record("电话号码", phone_id, "已关联" if not DRY_RUN else "DRY-RUN", "Voicemail-IVR-Inbound")

    # ---------- 汇总
    step("完成")
    out = f"voicemail_setup_{iid[:8]}_{time.strftime('%Y%m%d%H%M%S')}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"instance": arn, "dry_run": DRY_RUN, "config": cfg, "results": SUMMARY},
                  f, ensure_ascii=False, indent=2)
    for s in SUMMARY:
        print(f"  {s['status']:<8} {s['type']:<14} {s['name']}")
    print(f"\n结果已保存到 {out}")
    print("后续手动项：在 Test management 建 AI 模拟测试；坐席设为 Available 接 voicemail task 验证录音与转写。")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消。")
    except ClientError as e:
        print(f"\n✖ AWS 调用失败：{code_of(e)} - {e}")
        sys.exit(1)
